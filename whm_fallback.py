"""Keeps every tool working on a server whose WHM / cPanel API is down (expired cPanel licence, cpsrvd stopped).

All engines talk to WHM with urllib.request.urlopen(".../json-api/<func>", "Authorization: whm root:<token>").
install() wraps urlopen once: a WHM call to a saved server with SSH turned on is sent as usual, and when cPanel
does not answer it (connection refused, licence page instead of JSON, licence error) the same call is answered
over SSH by whm_offline_agent.py, which reads cPanel's own data files as root (site lists, docroots, suspension
state) and does file work as the account user.  The answer has the API's own JSON shape, so no caller changes.
A server found down is sent straight to SSH for DOWN_TTL seconds; then one call probes WHM again.

A call that changes something is never run twice: it only goes to SSH when WHM surely did not get it (connection
refused, name not found, cPanel's licence page) or the server is already known to be down, and a broken SSH
channel is only retried before the command was sent.  "version" is never redirected: it is the "is the WHM
token right" check.  401/403 (wrong token) only lets read calls through SSH and keeps the server on WHM.
"""
import http.client
import io
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("whm_fallback")

DOWN_TTL = 180          # seconds a server stays on SSH after cPanel failed to answer
PROBE_TTL = 120         # a probe of WHM older than this lets the next call probe again
CACHE_TTL = 20          # seconds a read answer (site list) is reused
SSH_TIMEOUT = 600
SSH_PARALLEL = 6        # commands per server at once (sshd MaxSessions is 10 by default)
NEVER_REDIRECT = {"version"}
READ_WHM = {"listaccts", "get_domain_info", "getdomainowner", "domainuserdata", "accountsummary",
            "listsshkeys", "listpkgs", "php_get_vhost_versions", "php_get_installed_versions"}
READ_CPANEL = {("DomainInfo", "list_domains"), ("DomainInfo", "domains_data"), ("DomainInfo", "single_domain_data"),
               ("Fileman", "listfiles"), ("Mysql", "list_databases"), ("Mysql", "list_users")}
# cPanel's own licence messages ("Cannot Read License File", "invalid license file", "license has expired", ...)
LICENCE_RE = re.compile(r"(cannot read|invalid|expired|no valid|not (?:a )?valid|unlicensed)\W+(?:\w+\W+){0,2}"
                        r"licen[cs]e|licen[cs]e\W+(?:file\W+)?(?:is\W+|has\W+)?(?:been\W+)?(?:invalid|expired|error|"
                        r"not\W+(?:valid|complete|found|readable|active))", re.I)
_AGENT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whm_offline_agent.py")
LOADER = ("PY=$(command -v python3 || echo /usr/libexec/platform-python); \"$PY\" -c "
          "'import sys,json;d=json.loads(sys.stdin.read());"
          "exec(compile(d[\"src\"],\"whm_offline_agent\",\"exec\"),{\"__name__\":\"__agent__\",\"REQUEST\":d[\"req\"]})'")

_original_urlopen = None
_lookup = None
_lock = threading.Lock()
_down = {}              # host -> {"until": t, "reason": str, "probe": t of the probe in flight or 0}
_cache = {}             # (host, call key) -> (until, body)
_clients = {}           # server key -> paramiko client
_server_locks = {}      # server key -> (connect lock, parallel semaphore)
_agent_src = None


class Call:
    """One WHM / cPanel API call, as parsed from the request URL and body."""

    def __init__(self, host, kind, func, module="", user="", params=None):
        self.host, self.kind, self.func, self.module, self.user = host, kind, func, module, user
        self.params = params or []

    @property
    def read_only(self):
        if self.kind == "whm":
            return self.func in READ_WHM
        return (self.module, self.func) in READ_CPANEL

    def key(self):
        return json.dumps([self.kind, self.func, self.module, self.user, self.params])

    def request(self):
        return {"kind": self.kind, "func": self.func, "module": self.module, "user": self.user,
                "params": self.params}


class _Response(io.BytesIO):
    """Stands in for the http.client response the callers expect (read / with / getcode)."""

    def __init__(self, body, url, status=200):
        super().__init__(body)
        self.status = self.code = status
        self.url = url
        self.headers = http.client.HTTPMessage()

    def getcode(self):
        return self.status

    def geturl(self):
        return self.url

    def info(self):
        return self.headers


# ------------------------------------------------------------------------------------------- parsing
def _pairs(text):
    return urllib.parse.parse_qsl(text or "", keep_blank_values=True)


def parse_call(url, data=None):
    """Call for a WHM json-api request, or None for anything else (Cloudflare, websites, ...)."""
    req = url if isinstance(url, urllib.request.Request) else None
    full = req.full_url if req else str(url)
    if data is None and req is not None:
        data = req.data
    parts = urllib.parse.urlsplit(full)
    match = re.fullmatch(r"/json-api/([A-Za-z0-9_]+)", parts.path or "")
    if not match or parts.scheme != "https" or not parts.hostname:
        return None
    if req is not None and not (req.get_header("Authorization") or "").startswith(("whm ", "Basic ")):
        return None
    body = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else ""
    pairs = [(k, v) for k, v in _pairs(parts.query) + _pairs(body) if k != "api.version"]
    func = match.group(1)
    if func != "cpanel":
        return Call(parts.hostname, "whm", func, params=pairs)
    meta = {k: v for k, v in pairs if k.startswith("cpanel_jsonapi_")}
    rest = [(k, v) for k, v in pairs if not k.startswith("cpanel_jsonapi_")]
    kind = "uapi" if meta.get("cpanel_jsonapi_apiversion", "2") == "3" else "api2"
    return Call(parts.hostname, kind, meta.get("cpanel_jsonapi_func", ""), meta.get("cpanel_jsonapi_module", ""),
                meta.get("cpanel_jsonapi_user", ""), rest)


def _text(body):
    return body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body or "")


def no_api_answer(body, read_only):
    """True when cPanel did not answer this json-api call.  Read: anything that is not JSON, or cPanel's licence
    message.  Write: only cPanel's licence PAGE (not JSON) - a JSON answer to a write is always the API's own answer,
    even when its text mentions a licence (it may echo user text), so a change is never sent twice."""
    text = _text(body)
    try:
        data = json.loads(text)
    except ValueError:
        return read_only or bool(LICENCE_RE.search(text))
    if not read_only:
        return False
    if not isinstance(data, dict):
        return True
    texts = [str((data.get("metadata") or {}).get("reason", "")), str(data.get("error", "")),
             str((data.get("cpanelresult") or {}).get("error", ""))]
    result = data.get("result")
    if isinstance(result, dict):
        texts.append(json.dumps(result.get("errors") or ""))
    return any(LICENCE_RE.search(t) for t in texts)


def _not_sent(exc):
    """True when the request surely never reached WHM (refused, unknown name, no route)."""
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror)) or \
        (isinstance(reason, OSError) and getattr(reason, "errno", None) in (101, 113))   # net / host unreachable


# ------------------------------------------------------------------------------------------- state
def use_ssh(host):
    """True while the host is marked down.  When the mark expires, exactly one caller gets False (it probes
    WHM again); the others keep using SSH until that probe answers."""
    now = time.time()
    with _lock:
        state = _down.get(host)
        if not state:
            return False
        if state["until"] > now:
            return True
        if state["probe"] and now - state["probe"] < PROBE_TTL:
            return True
        state["probe"] = now
        return False


def mark_down(host, reason):
    with _lock:
        state = _down.get(host)
        was = bool(state) and state["until"] > time.time()
        _down[host] = {"until": time.time() + DOWN_TTL, "reason": reason, "probe": 0}
    if not was:
        log.warning("WHM API on %s is not answering (%s); using SSH for the next %ss", host, reason, DOWN_TTL)


def mark_up(host):
    with _lock:
        state = _down.pop(host, None)
    if state:
        log.warning("WHM API on %s answers again; back on WHM", host)


def status():
    """{host: reason} of the servers that are on SSH right now."""
    with _lock:
        return {h: s["reason"] for h, s in _down.items()}


# ------------------------------------------------------------------------------------------- SSH
def _agent():
    global _agent_src
    if _agent_src is None:
        with open(_AGENT_PATH, encoding="utf-8") as handle:
            _agent_src = handle.read()
    return _agent_src


def _key(server):
    return server.get("id") or server.get("host")


def _locks(server):
    with _lock:
        return _server_locks.setdefault(_key(server), (threading.Lock(), threading.BoundedSemaphore(SSH_PARALLEL)))


def _client(server):
    """The shared SSH client of this server; made once (under the server's lock), never replaced while alive."""
    import term_engine
    connect_lock, _sem = _locks(server)
    with connect_lock:
        with _lock:
            client = _clients.get(_key(server))
        transport = client.get_transport() if client else None
        if transport is not None and transport.is_active():
            return client
        client = term_engine.connect(server)
        with _lock:
            _clients[_key(server)] = client
        return client


def _drop_client(server, client):
    """Forget and close this client - only if it is still the pooled one (another thread may have replaced it)."""
    if client is None:
        return
    with _lock:
        if _clients.get(_key(server)) is client:
            del _clients[_key(server)]
    transport = client.get_transport()
    if transport is None or not transport.is_active():
        client.close()


def error_answer(call, message):
    if call.kind == "whm":
        return {"metadata": {"version": 1, "result": 0, "reason": message, "command": call.func, "offline": 1}}
    if call.kind == "uapi":
        return {"apiversion": 3, "module": call.module, "func": call.func,
                "result": {"status": 0, "data": None, "errors": [message]}}
    return {"cpanelresult": {"module": call.module, "func": call.func, "data": [], "error": message,
                             "event": {"result": 0, "reason": message}}}


def _exec(client, payload):
    """(stdout, stderr) of the agent; raises before the command was sent as ChannelError, after it as others."""
    try:
        channel = client.get_transport().open_session(timeout=30)
    except Exception as exc:          # noqa - nothing was sent yet
        raise ChannelError(exc)
    with channel:
        channel.settimeout(SSH_TIMEOUT)
        channel.exec_command(LOADER)
        channel.sendall(payload.encode("utf-8"))
        channel.shutdown_write()
        out, err = channel.makefile("rb").read(), channel.makefile_stderr("rb").read()
    return out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


class ChannelError(Exception):
    pass


def run_over_ssh(server, call):
    """The API answer (dict) for call, worked out on the server over SSH."""
    import term_engine
    payload = json.dumps({"src": _agent(), "req": call.request()})
    _connect_lock, sem = _locks(server)
    last = "no answer"
    with sem:
        for _attempt in range(2):
            client = None
            try:
                client = _client(server)
                out, err = _exec(client, payload)
            except term_engine.TermError as exc:
                return error_answer(call, "cPanel is not answering and SSH failed too: %s" % exc)
            except ChannelError as exc:            # nothing ran yet: reconnect once
                last = "%s: %s" % (type(exc).__name__, exc)
                _drop_client(server, client)
                continue
            except Exception as exc:               # noqa - it may have run: never send it again
                _drop_client(server, client)
                return error_answer(call, "The SSH command broke off (%s: %s); check the result on the server "
                                          "before trying again." % (type(exc).__name__, str(exc)[:160]))
            try:
                return json.loads(out)
            except ValueError:
                return error_answer(call, "The server could not answer over SSH: %s"
                                    % " ".join((err or out).split())[:300])
    return error_answer(call, "cPanel is not answering and SSH failed too: %s" % last)


def _answer_over_ssh(server, call, url):
    ckey = (call.host, call.key())
    if call.read_only:
        with _lock:
            hit = _cache.get(ckey)
        if hit and hit[0] > time.time():
            return _Response(hit[1], url)
    body = json.dumps(run_over_ssh(server, call)).encode("utf-8")
    with _lock:
        if call.read_only:
            _cache[ckey] = (time.time() + CACHE_TTL, body)
        else:                         # a change makes cached site lists of this server stale
            for k in [k for k in _cache if k[0] == call.host]:
                del _cache[k]
    return _Response(body, url)


# ------------------------------------------------------------------------------------------- urlopen
def _rebuilt_http_error(exc, body):
    return urllib.error.HTTPError(exc.url, exc.code, exc.msg, exc.hdrs, io.BytesIO(body))


def urlopen(url, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *args, **kwargs):
    call = parse_call(url, data)
    server = _lookup(call.host) if (call and _lookup and call.func not in NEVER_REDIRECT) else None
    if server is None:
        return _original_urlopen(url, data, timeout, *args, **kwargs)
    full = url.full_url if isinstance(url, urllib.request.Request) else str(url)
    if use_ssh(call.host):
        return _answer_over_ssh(server, call, full)
    try:
        resp = _original_urlopen(url, data, timeout, *args, **kwargs)
    except urllib.error.HTTPError as exc:
        body = exc.read() or b""
        exc.close()
        if no_api_answer(body, call.read_only):
            mark_down(call.host, "HTTP %s without an API answer" % exc.code)
            return _answer_over_ssh(server, call, full)
        if exc.code in (401, 403) and call.read_only:
            log.warning("WHM on %s refused the API token (HTTP %s); %s answered over SSH - fix the token",
                        call.host, exc.code, call.func)
            return _answer_over_ssh(server, call, full)
        raise _rebuilt_http_error(exc, body)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        if not (call.read_only or _not_sent(exc)):
            raise                     # WHM may have got it already - never run a change twice
        mark_down(call.host, "%s: %s" % (type(exc).__name__, str(exc)[:120]))
        return _answer_over_ssh(server, call, full)
    with resp:
        body = resp.read()
        code = getattr(resp, "status", 200)
    if no_api_answer(body, call.read_only):
        mark_down(call.host, "no API answer (licence?)")
        return _answer_over_ssh(server, call, full)
    mark_up(call.host)
    return _Response(body, full, code)


def whm_state(host, token, port=2087, timeout=20):
    """("ok" | "down" | "auth" | "unknown", reason) of a server's real WHM API - never answered over SSH.
    "down" only when cPanel clearly is not serving its API: connection refused / host unreachable / name unknown,
    or its licence message.  A timeout or an odd error page is "unknown" (a network blip must not switch a
    transfer to the SSH route); "auth" = the token is refused."""
    import ssl
    opener = _original_urlopen or urllib.request.urlopen
    req = urllib.request.Request("https://%s:%s/json-api/listaccts?api.version=1&searchtype=user&search=%%5Eroot%%24"
                                 "&want=user" % (host, port), headers={"Authorization": "whm root:" + (token or "").strip()})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with opener(req, timeout=timeout, context=ctx) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() or b""
        exc.close()
        text = " ".join(_text(body).split())
        if LICENCE_RE.search(text):
            return "down", "cPanel licence message (HTTP %s): %s" % (exc.code, text[:160])
        if exc.code in (401, 403):
            return "auth", "WHM refused the API token (HTTP %s)" % exc.code
        return "unknown", "HTTP %s: %s" % (exc.code, text[:160])
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        if _not_sent(exc):
            return "down", "%s: %s" % (type(exc).__name__, str(exc)[:160])
        return "unknown", "%s: %s" % (type(exc).__name__, str(exc)[:160])
    text = " ".join(_text(body).split())
    try:
        json.loads(text)
    except ValueError:
        if LICENCE_RE.search(text):
            return "down", "cPanel licence page: %s" % text[:160]
        return "unknown", "WHM answered with something that is not JSON: %s" % text[:160]
    if no_api_answer(body, True):
        return "down", "cPanel licence message: %s" % text[:160]
    return "ok", ""


def install(lookup):
    """lookup(host) -> saved server dict with SSH turned on, or None.  Safe to call more than once."""
    global _original_urlopen, _lookup
    _lookup = lookup
    if _original_urlopen is None:
        _original_urlopen = urllib.request.urlopen
        urllib.request.urlopen = urlopen
