"""Shared server plumbing for the WordPress migration tool.

Drives the full workflow:

    OLD SERVER                                  NEW SERVER
    backup + SQL export  ->  local cleanup  ->  account + database
                                             ->  clean wp-content
                                             ->  fresh WordPress core
                                             ->  new wp-config.php
                                             ->  import cleaned SQL
                                             ->  WP Toolkit validation
                                             ->  deactivate all plugins

Every step validates itself, repairs what it can and stops with an exact
failure point so the run can be resumed from that step.

All local work happens inside the project folder (``Migration Data/<job>``),
never in C:\\temp.
"""

import io
import os
import work_progress
import re
import ssl
import json
import gzip
import zlib
import time
import shutil
import threading
import urllib.parse
import urllib.request
from datetime import datetime

import wp_clean_engine as ce

try:
    import whm_db_engine
except Exception:  # pragma: no cover
    whm_db_engine = None

_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORK_ROOT = os.path.join(BASE_DIR, "Migration Data")
CHUNK = 256 * 1024

PHP_CANDIDATES = [
    "/opt/cpanel/ea-php84/root/usr/bin/php",
    "/opt/cpanel/ea-php83/root/usr/bin/php",
    "/opt/cpanel/ea-php82/root/usr/bin/php",
    "/opt/cpanel/ea-php81/root/usr/bin/php",
    "/usr/local/cpanel/3rdparty/bin/php",
    "/usr/bin/php",
]



def slugify(s):
    return re.sub(r"[^a-z0-9._-]+", "-", str(s or "").strip().lower()).strip("-") or "site"


def atomic_write_json(path, data, indent=1, attempts=40, pause=0.05):
    """Replace a JSON file in one go, so a reader never catches it half written.

    Windows refuses to rename over a file another handle has open, and the
    reports table reads state.json while a run is writing it. A plain
    truncating write avoids the refusal but hands the reader a broken file;
    renaming never does, so the rename is simply retried for a moment - the
    reader's handle is only open for as long as it takes to parse.

    Returns True when the file was replaced.
    """
    tmp = f"{path}.tmp{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, default=str)
        for attempt in range(max(1, attempts)):
            try:
                os.replace(tmp, path)
                return True
            except PermissionError:
                if attempt + 1 >= attempts:
                    raise
                time.sleep(pause)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False
    return False


def read_json_stable(path, default=None, attempts=20, pause=0.05):
    """Read a JSON file that something else may be replacing right now.

    The other half of atomic_write_json: while the rename is in flight Windows
    can refuse to open the file at all. That is a moment, not a failure, so it
    is worth waiting for rather than reporting as a broken run.
    """
    last = None
    for attempt in range(max(1, attempts)):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                return json.load(f)
        except (PermissionError, FileNotFoundError) as e:
            last = e
            time.sleep(pause)
        except Exception:
            return default
    if isinstance(last, FileNotFoundError):
        return default
    return default


def normalize_domain(d):
    d = (d or "").strip().lower()
    if "://" in d:
        d = d.split("://", 1)[1]
    return d.split("/")[0].split(":")[0].strip()


# --------------------------------------------------------------------------
# WHM / cPanel API
# --------------------------------------------------------------------------

def whm_call(host, token, func, params=None, port=2087, timeout=60):
    query = ("&" + urllib.parse.urlencode(params)) if params else ""
    url = f"https://{host}:{port}/json-api/{func}?api.version=1{query}"
    req = urllib.request.Request(url, headers={"Authorization": f"whm root:{(token or '').strip()}",
                                               "Connection": "close"})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, context=_ctx, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as e:
            last = e
            time.sleep(1 + attempt)
    raise last


def list_accounts(host, token, port=2087):
    res = whm_call(host, token, "listaccts", port=port)
    out = []
    for a in res.get("data", {}).get("acct", []) or []:
        is_susp = str(a.get("suspended", "0")).strip().lower() in ("1", "true", "yes")
        out.append({"user": a.get("user", ""), "domain": (a.get("domain") or "").strip().lower(),
                    "suspended": is_susp,
                    "ip": a.get("ip", ""), "partition": a.get("partition", "")})
    return out


def find_account(host, token, domain, port=2087):
    domain = normalize_domain(domain)
    accts = list_accounts(host, token, port=port)
    for a in accts:
        if a["domain"] == domain:
            return a, accts
    # maybe it is an addon / subdomain
    try:
        res = whm_call(host, token, "domainuserdata", {"domain": domain}, port=port)
        user = res.get("data", {}).get("userdata", {}).get("user", "")
        if user:
            for a in accts:
                if a["user"] == user:
                    return dict(a, domain=domain, docroot=res.get("data", {}).get("userdata", {})
                                .get("documentroot", "")), accts
    except Exception:
        pass
    return None, accts


def domain_docroot(host, token, domain, port=2087):
    try:
        res = whm_call(host, token, "domainuserdata", {"domain": normalize_domain(domain)}, port=port)
        ud = res.get("data", {}).get("userdata", {}) or {}
        return ud.get("documentroot", ""), ud.get("user", "")
    except Exception:
        return "", ""


# --------------------------------------------------------------------------
# SSH
# --------------------------------------------------------------------------

class RemoteError(Exception):
    pass


class Remote:
    """Thin paramiko wrapper: run commands, stream tars, move files."""

    # how many times a dropped SSH connect is retried; a server entry may
    # carry "ssh_connect_attempts" to change it
    CONNECT_ATTEMPTS = 6
    # A lost SYN on a lossy link is never answered, so waiting long for it only
    # delays the retry: a short TCP wait plus more tries gets through sooner.
    # The banner and login keep the long wait - a loaded sshd is slow, not lost.
    TCP_CONNECT_TIMEOUT = 5

    def __init__(self, server, log=None, label="", should_stop=None):
        self.server = server or {}
        self.log = log or (lambda m, l="INFO": None)
        self.label = label or self.server.get("name") or self.server.get("host", "")
        self.should_stop = should_stop or (lambda: False)
        self.client = None
        self._sftp = None
        self._php = ""
        # one connection is now shared by the standing session and whatever
        # reads the servers through it, so two callers must not race to build
        # (or rebuild) the client
        self._conn_lock = threading.RLock()

    # -- connection --------------------------------------------------------
    def connect(self, timeout=20):
        if self.client:
            return self.client
        with self._conn_lock:
            if self.client:
                return self.client
            return self._connect_locked(timeout)

    def _connect_locked(self, timeout):
        import paramiko
        host = (self.server.get("host") or "").strip()
        if not host:
            raise RemoteError("Server host is not configured.")
        port = int(self.server.get("ssh_port", 22) or 22)
        user = self.server.get("ssh_user") or "root"
        pkey = None
        priv = (self.server.get("ssh_priv_key") or "").strip()
        passphrase = self.server.get("ssh_passphrase") or None
        if priv:
            for cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
                try:
                    pkey = cls.from_private_key(io.StringIO(priv), password=passphrase)
                    break
                except Exception:
                    continue
        password = self.server.get("ssh_password") or None
        if not pkey and not password:
            raise RemoteError(f"{self.label}: no SSH key or password configured for this server.")
        # the link to these servers drops SYNs often enough that a single
        # attempt fails the whole run, so a connect gets a few tries
        last = None
        tries = int(self.server.get('ssh_connect_attempts') or self.CONNECT_ATTEMPTS)
        tries = max(1, tries)
        for attempt in range(tries):
            if self.should_stop():
                raise RemoteError(f"{self.label}: stopped before the SSH connection was made.")
            cl = paramiko.SSHClient()
            cl.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                cl.connect(hostname=host, port=port, username=user, pkey=pkey, password=password,
                           timeout=min(timeout, self.TCP_CONNECT_TIMEOUT),
                           banner_timeout=timeout, auth_timeout=timeout,
                           look_for_keys=False, allow_agent=False)
                # an idle link is what a firewall or NAT drops first, and the
                # long commands (zip, rsync, import) say nothing for minutes
                try:
                    cl.get_transport().set_keepalive(30)
                except Exception:
                    pass
                self.client = cl
                return cl
            except paramiko.AuthenticationException as e:
                try:
                    cl.close()
                except Exception:
                    pass
                raise RemoteError(f"{self.label}: SSH login as {user}@{host}:{port} was refused ({e}).")
            except Exception as e:
                try:
                    cl.close()
                except Exception:
                    pass
                last = e
                if attempt + 1 < tries:
                    self.log(f"{self.label}: SSH to {host}:{port} failed "
                             f"({type(e).__name__}: {e}) — retrying "
                             f"({attempt + 2}/{tries})…", "WARN")
                    time.sleep(min(attempt + 1, 3))
        raise RemoteError(f"{self.label}: could not reach {host}:{port} over SSH after "
                          f"{tries} tries "
                          f"({type(last).__name__}: {last}). Check the server is up and "
                          f"port {port} is open to this machine.")

    def close(self):
        with self._conn_lock:
            try:
                if self._sftp:
                    self._sftp.close()
            except Exception:
                pass
            try:
                if self.client:
                    self.client.close()
            except Exception:
                pass
            self._sftp = None
            self.client = None

    @property
    def sftp(self):
        if self._sftp is None:
            with self._conn_lock:
                if self._sftp is None:
                    self._sftp = self.connect().open_sftp()
        return self._sftp

    # -- commands ----------------------------------------------------------
    def run(self, cmd, timeout=300, check=False, retry_on_drop=True, on_line=None):
        """Run a command; a dropped SSH link is reconnected and retried once.

        ``retry_on_drop=False`` for commands that must not run twice
        (database imports, anything that appends).
        """
        attempts = 2 if retry_on_drop else 1
        last = None
        for attempt in range(attempts):
            try:
                cl = self.connect()
                _in, out, err = cl.exec_command(cmd, timeout=timeout)
                if on_line is None:
                    stdout = out.read().decode("utf-8", errors="ignore")
                    stderr = err.read().decode("utf-8", errors="ignore")
                else:
                    # Read stderr concurrently; a full stderr channel must not
                    # block a scanner whose stdout carries live telemetry.
                    stderr_parts = []
                    def drain():
                        stderr_parts.append(err.read().decode("utf-8", errors="ignore"))
                    reader = threading.Thread(target=drain, daemon=True)
                    reader.start()
                    parts = []
                    try:
                        for raw in out:
                            line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
                            parts.append(line)
                            on_line(line.rstrip("\r\n"))
                        reader.join(timeout=5)
                        stdout, stderr = "".join(parts), "".join(stderr_parts)
                    except BaseException:
                        out.channel.close()
                        raise
                rc = out.channel.recv_exit_status()
                if check and rc != 0:
                    raise RemoteError(f"{self.label}: `{cmd.split(chr(10))[0][:90]}` failed (rc={rc}): "
                                      f"{(stderr or stdout).strip()[:300]}")
                return rc, stdout, stderr
            except RemoteError:
                raise
            except Exception as e:
                # Matching class *names* missed the two drops that actually
                # turn up on a flaky link: NoValidConnectionsError and
                # ChannelException are SSHException subclasses whose names
                # never appeared in the list, so the site failed instead of
                # reconnecting. ConnectionResetError, TimeoutError and
                # socket.timeout all come in under OSError.
                import paramiko
                recoverable = (isinstance(e, (EOFError, OSError, paramiko.SSHException))
                               and not isinstance(e, paramiko.AuthenticationException))
                if attempt + 1 >= attempts or not recoverable:
                    raise
                last = e
                self.log(f"{self.label}: SSH link dropped ({type(e).__name__}) - "
                         f"reconnecting...", "WARN")
                self.close()
                time.sleep(2)
        raise last if last else RemoteError("command failed")

    def run_input(self, cmd, data, timeout=300, retry_on_drop=True):
        """Like run(), but ``data`` (text) is sent to the command's stdin - one round trip to put a file on the server
        (``cat > file && ...``) instead of an SFTP open + write + move."""
        payload = data.encode("utf-8") if isinstance(data, str) else data
        attempts = 2 if retry_on_drop else 1
        last = None
        for attempt in range(attempts):
            try:
                cl = self.connect()
                _in, out, err = cl.exec_command(cmd, timeout=timeout)
                _in.write(payload)
                _in.flush()
                _in.channel.shutdown_write()
                stdout = out.read().decode("utf-8", errors="ignore")
                stderr = err.read().decode("utf-8", errors="ignore")
                return out.channel.recv_exit_status(), stdout, stderr
            except RemoteError:
                raise
            except Exception as e:
                import paramiko
                recoverable = (isinstance(e, (EOFError, OSError, paramiko.SSHException))
                               and not isinstance(e, paramiko.AuthenticationException))
                if attempt + 1 >= attempts or not recoverable:
                    raise
                last = e
                self.log(f"{self.label}: SSH link dropped ({type(e).__name__}) - reconnecting...", "WARN")
                self.close()
                time.sleep(2)
        raise last if last else RemoteError("command failed")

    def exists(self, path):
        rc, _o, _e = self.run(f"test -e {shq(path)}", timeout=30)
        return rc == 0

    def is_dir(self, path):
        rc, _o, _e = self.run(f"test -d {shq(path)}", timeout=30)
        return rc == 0

    def read_file(self, path, max_bytes=400000):
        rc, out, err = self.run(f"head -c {int(max_bytes)} {shq(path)}", timeout=60)
        if rc != 0:
            raise RemoteError(f"Cannot read {path}: {err.strip()[:200]}")
        return out

    def write_file(self, path, content, mode=0o644, owner=""):
        tmp = f"/tmp/.wpmig_{int(time.time() * 1000)}"
        sftp = self.sftp
        with sftp.open(tmp, "w") as f:
            f.write(content)
        self.run(f"mv -f {shq(tmp)} {shq(path)} && chmod {oct(mode)[2:]} {shq(path)}", timeout=60, check=True)
        if owner:
            self.run(f"chown {shq(owner)} {shq(path)}", timeout=60)
        return True

    def php_bin(self, prefer=""):
        """A PHP binary WP-CLI can actually use: mysqli must be loaded.

        cPanel ships several CLI builds and some of them (e.g. a freshly added
        ea-php84) have no mysqli, which makes WordPress refuse to boot.
        """
        if self._php:
            return self._php
        cands = ([prefer] if prefer else []) + PHP_CANDIDATES
        fallback = ""
        seen = set()
        for cand in cands:
            if not cand or cand in seen:
                continue
            seen.add(cand)
            rc, out, _e = self.run(
                f"test -x {cand} && {cand} -r 'echo PHP_SAPI,\"|\",(int)extension_loaded(\"mysqli\");'",
                timeout=30)
            txt = strip_php_headers(out).strip()
            if rc != 0 or "|" not in txt:
                continue
            sapi, _sep, has_mysqli = txt.partition("|")
            if has_mysqli.strip().startswith("1"):
                self._php = cand
                self.log(f"WP-CLI will use {cand} ({sapi.strip()}, mysqli available)", "INFO")
                return cand
            fallback = fallback or cand
        self._php = fallback or "php"
        if fallback:
            self.log(f"No PHP binary with mysqli found - falling back to {fallback}", "WARN")
        return self._php

    def domain_php_bin(self, domain):
        """The PHP build assigned to this domain in WHM, when it has mysqli."""
        rc, out, _e = self.run(
            "whmapi1 php_get_vhost_versions --output=json 2>/dev/null", timeout=120)
        try:
            data = json.loads(out or "{}")
        except Exception:
            return ""
        for row in (data.get("data", {}) or {}).get("versions", []) or []:
            if str(row.get("vhost", "")).lower() == str(domain).lower():
                ver = row.get("version", "")
                if ver.startswith("ea-php"):
                    return f"/opt/cpanel/{ver}/root/usr/bin/php"
        return ""

    def wp(self, cpuser, path, args, timeout=300, domain=""):
        """Run WP-CLI as the site owner with a php binary that has mysqli."""
        php = self.php_bin(prefer=self.domain_php_bin(domain) if domain else "")
        cmd = (f"cd {shq(path)} && sudo -u {shq(cpuser)} {php} /usr/local/bin/wp {args} "
               f"--path={shq(path)} --skip-plugins --skip-themes 2>&1")
        rc, out, err = self.run(cmd, timeout=timeout)
        return rc, strip_php_headers(out), err

    # -- transfers ---------------------------------------------------------
    def stream_to_file(self, cmd, local_path, progress=None, timeout=7200, gunzip=False):
        """Run a command and stream its stdout into a local file.

        Reads to real EOF (a channel can still hold buffered data after the
        exit status arrives) and drains stderr on a side thread so the remote
        command never blocks on a full stderr buffer.
        """
        cl = self.connect()
        chan = cl.get_transport().open_session()
        chan.settimeout(timeout)
        chan.exec_command(cmd)

        err_chunks = []

        def drain_err():
            try:
                ef = chan.makefile_stderr("rb", 32768)
                while True:
                    block = ef.read(32768)
                    if not block:
                        break
                    err_chunks.append(block.decode("utf-8", errors="ignore"))
            except Exception:
                pass

        th = threading.Thread(target=drain_err, daemon=True)
        th.start()

        os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if gunzip else None
        fh = chan.makefile("rb", CHUNK)
        total = 0
        written = 0
        started = time.time()
        next_tick = 1024 * 1024
        with open(local_path, "wb") as f:
            while True:
                data = fh.read(CHUNK)
                if not data:
                    break
                total += len(data)
                out = decomp.decompress(data) if decomp else data
                if out:
                    f.write(out)
                    written += len(out)
                if progress and total >= next_tick:
                    next_tick = total + 1024 * 1024
                    progress(total, time.time() - started)
                    if self.should_stop():
                        chan.close()
                        raise RemoteError("Transfer aborted by the user.")
            if decomp:
                try:
                    tail = decomp.flush()
                    if tail:
                        f.write(tail)
                        written += len(tail)
                except Exception:
                    pass
        rc = chan.recv_exit_status()
        th.join(timeout=5)
        chan.close()
        return rc, total, "".join(err_chunks)

    @work_progress.measured_upload
    def put_resumable(self, local_path, remote_path, progress=None, retries=2):
        """Upload that survives a dropped link: skip, resume or retry."""
        size = os.path.getsize(local_path)
        for attempt in range(retries + 1):
            try:
                try:
                    st = self.sftp.stat(remote_path)
                    remote_size = st.st_size
                except IOError:
                    remote_size = 0
                if remote_size == size:
                    self.log(f"{os.path.basename(local_path)} is already on the server "
                             f"({ce.human(size)}) - skipping the upload.", "INFO")
                    return size
                if 0 < remote_size < size:
                    self.log(f"Resuming upload at {ce.human(remote_size)} of {ce.human(size)}...", "INFO")
                    done = remote_size
                    with open(local_path, "rb") as f:
                        f.seek(remote_size)
                        with self.sftp.open(remote_path, "ab") as rf:
                            rf.set_pipelined(True)
                            while True:
                                block = f.read(CHUNK)
                                if not block:
                                    break
                                rf.write(block)
                                done += len(block)
                                if progress:
                                    progress(done, size)
                                if self.should_stop():
                                    raise RemoteError("Upload aborted by the user.")
                    return size
                if remote_size > size:
                    self.run(f"rm -f {shq(remote_path)}", timeout=60)
                return self.put(local_path, remote_path, progress=progress)
            except RemoteError:
                raise
            except Exception as e:
                if attempt >= retries:
                    raise
                self.log(f"Upload interrupted ({e}) - reconnecting and continuing...", "WARN")
                self.close()
                time.sleep(3)
        return size

    @work_progress.measured_upload
    def put(self, local_path, remote_path, progress=None):
        size = os.path.getsize(local_path)
        state = {"last": 0}

        def cb(done, _total):
            if done - state["last"] >= 1024 * 1024 or done == size:
                state["last"] = done
                if progress:
                    progress(done, size)
                if self.should_stop():
                    raise RemoteError("Upload aborted by the user.")
        self.sftp.put(local_path, remote_path, callback=cb)
        return size


def shq(s):
    """POSIX single-quote a value for safe shell use."""
    return "'" + str(s).replace("'", "'\\''") + "'"


# The same "Quick" dump as plain mysqldump, but it does not lock the tables of a live
# site while it runs, and it runs at low CPU / disk priority (nice / ionice only when
# the server has them).
LOW_PRIORITY_DUMP = (
    'PRI=""; command -v nice >/dev/null 2>&1 && PRI="nice -n 19"; '
    'command -v ionice >/dev/null 2>&1 && PRI="$PRI ionice -c2 -n7"; '
    '$PRI mysqldump --single-transaction --quick --skip-lock-tables')


PHP_HEADER_RE = re.compile(r"^(?:X-Powered-By:.*|Content-type:.*|Status:.*)\r?\n", re.I | re.M)


def strip_php_headers(text):
    """cPanel's /usr/local/bin/php is CGI - drop the HTTP headers it prints."""
    if not text:
        return ""
    return PHP_HEADER_RE.sub("", text).lstrip("\r\n")


# --------------------------------------------------------------------------
# Discovery helpers used by the web layer
# --------------------------------------------------------------------------

def list_wp_sites(server, log=None):
    """Every WordPress installation on a server (WP Toolkit first, SSH fallback)."""
    log = log or (lambda m, l="INFO": None)
    host = server.get("host", "")
    token = server.get("token", "")
    port = int(server.get("port", 2087) or 2087)
    acct_list = list_accounts(host, token, port=port)
    accts_by_domain = {a["domain"]: a for a in acct_list}
    accts_by_user = {a["user"]: a for a in acct_list if a.get("user")}
    sites = []
    r = Remote(server, log, "source")
    try:
        r.connect()
        rc, out, _e = r.run("wp-toolkit --list -format json 2>/dev/null", timeout=180)
        rows = []
        if rc == 0 and out.strip().startswith("["):
            try:
                rows = json.loads(out.strip())
            except Exception:
                rows = []
        for row in rows:
            full = (row.get("fullPath") or "").rstrip("/")
            url = row.get("siteUrl") or ""
            domain = normalize_domain(url)
            path_user = full.split("/")[2] if full.startswith("/home/") else ""
            acct = accts_by_domain.get(domain) or (accts_by_user.get(path_user) if path_user else {}) or {}
            user = acct.get("user") or path_user
            is_susp = bool(acct.get("suspended", False))
            sites.append({
                "domain": domain or full, "user": user,
                "docroot": full, "wp_version": row.get("version", ""),
                "state": row.get("stateText", ""), "broken": bool(row.get("broken")),
                "infected": bool(row.get("infected")), "suspended": is_susp,
                "source": "wp-toolkit",
            })
        if not sites:
            rc, out, _e = r.run(
                "for f in /home/*/public_html/wp-config.php; do "
                "[ -f \"$f\" ] && dirname \"$f\"; done", timeout=180)
            for path in [x.strip() for x in out.splitlines() if x.strip()]:
                user = path.split("/")[2] if path.startswith("/home/") else ""
                acct = accts_by_user.get(user, {})
                domain = acct.get("domain") or user
                is_susp = bool(acct.get("suspended", False))
                sites.append({"domain": domain or user, "user": user, "docroot": path,
                              "wp_version": "", "state": "", "broken": False,
                              "infected": False,
                              "suspended": is_susp,
                              "source": "scan"})
    finally:
        r.close()
    sites.sort(key=lambda s: s["domain"])
    return sites


def inspect_site(server, domain, log=None):
    """Read the facts the migration needs before it starts (read-only)."""
    log = log or (lambda m, l="INFO": None)
    host, token = server.get("host", ""), server.get("token", "")
    port = int(server.get("port", 2087) or 2087)
    domain = normalize_domain(domain)
    acct, _all = find_account(host, token, domain, port=port)
    if not acct:
        raise RemoteError(f"No cPanel account found for {domain} on {host}.")
    docroot, _u = domain_docroot(host, token, domain, port=port)
    docroot = docroot or f"/home/{acct['user']}/public_html"
    r = Remote(server, log, "source")
    info = {"domain": domain, "user": acct["user"], "docroot": docroot,
            "suspended": acct.get("suspended", False)}
    try:
        r.connect()
        if not r.exists(f"{docroot}/wp-config.php"):
            raise RemoteError(f"wp-config.php not found in {docroot}")
        cfg = ce.parse_wp_config(r.read_file(f"{docroot}/wp-config.php"))
        info["db_name"] = cfg.get("DB_NAME", "")
        info["config"] = {"DB_HOST": cfg.get("DB_HOST", ""), "DB_CHARSET": cfg.get("DB_CHARSET", ""),
                          "table_prefix": cfg.get("table_prefix", "")}
        # du skips nested paths it already counted, so each path gets its own call
        rc, out, _e = r.run("; ".join(
            f"du -sb {shq(p)} 2>/dev/null" for p in (
                docroot, f"{docroot}/wp-content", f"{docroot}/wp-content/uploads",
                f"{docroot}/wp-content/plugins", f"{docroot}/wp-content/themes")), timeout=600)
        sizes = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[0].strip().isdigit():
                sizes[parts[1].strip().replace(docroot, "").strip("/") or "docroot"] = int(parts[0])
        info["sizes"] = {k: {"bytes": v, "h": ce.human(v)} for k, v in sizes.items()}
        rc, out, _e = r.run(f"ls {shq(docroot)}/wp-content/plugins 2>/dev/null", timeout=120)
        info["plugins"] = [x.strip() for x in out.splitlines() if x.strip() and not x.endswith(".php")]
        rc, out, _e = r.run(f"ls {shq(docroot)}/wp-content/themes 2>/dev/null", timeout=120)
        info["themes"] = [x.strip() for x in out.splitlines() if x.strip() and not x.endswith(".php")]
        rc, out, _e = r.run(f"ls {shq(docroot)}/wp-content 2>/dev/null", timeout=120)
        info["wp_content"] = [x.strip() for x in out.splitlines() if x.strip()]
        db = info["db_name"]
        if db:
            rc, out, _e = r.run(
                f"mysql -N -e \"SELECT COUNT(*), ROUND(SUM(data_length+index_length)/1048576,1) "
                f"FROM information_schema.tables WHERE table_schema='{db}'\"", timeout=180)
            parts = out.split()
            if len(parts) >= 2:
                info["db_tables"] = int(parts[0])
                info["db_mb"] = parts[1]
            rc, out, _e = r.run(
                f"mysql -N -e \"SELECT table_name FROM information_schema.tables "
                f"WHERE table_schema='{db}' ORDER BY table_name\"", timeout=180)
            info["tables"] = [x.strip() for x in out.splitlines() if x.strip()]
        prefix = info.get("config", {}).get("table_prefix", "")
        if db and prefix:
            rc, out, _e = r.run(
                f"mysql -N -e \"SELECT option_value FROM \\`{db}\\`.\\`{prefix}options\\` "
                f"WHERE option_name IN ('stylesheet','template','siteurl') ORDER BY option_name\"",
                timeout=180)
            vals = [x.strip() for x in out.splitlines() if x.strip()]
            if len(vals) >= 3:
                info["siteurl"], info["active_stylesheet"], info["active_template"] = vals[0], vals[1], vals[2]
    finally:
        r.close()
    return info


_JOB_SIZE_CACHE = {}
_JOB_SIZE_TTL = 60


def _job_size(job_dir, ttl=_JOB_SIZE_TTL):
    """Folder size with a short cache - walking 16k extracted files is slow."""
    now = time.time()
    hit = _JOB_SIZE_CACHE.get(job_dir)
    if hit and now - hit[0] < ttl:
        return hit[1]
    size = ce.dir_size(job_dir)
    _JOB_SIZE_CACHE[job_dir] = (now, size)
    return size


def _steps_total():
    """How many steps a run has, asked of the pipeline rather than typed out.

    The reports table used to print "/18" as a literal, which quietly became a
    lie the moment a step was added or removed.
    """
    try:
        import wp_server_migrate
        return len(wp_server_migrate.STEPS)
    except Exception:
        return 0


def auto_kept(result):
    """What an auto-cleanup run left on purpose: only the new server's earlier public_html / database,
    moved aside before it was overwritten (runs from before this was listed kept their whole list)."""
    bak = (((result or {}).get("state") or {}).get("new") or {}).get("docroot_backup", "")
    return [i for i in (result or {}).get("leftovers") or [] if bak and i.get("path") == bak]


def list_jobs(work_root=None):
    root = work_root or WORK_ROOT
    out = []
    if not os.path.isdir(root):
        return out
    names = sorted(os.listdir(root),
                   key=lambda n: os.path.getmtime(os.path.join(root, n))
                   if os.path.isdir(os.path.join(root, n)) else 0, reverse=True)
    for name in names:
        d = os.path.join(root, name)
        if not os.path.isdir(d) or name.startswith("_"):
            continue
        state = {}
        sp = os.path.join(d, "state.json")
        if os.path.isfile(sp):
            # a run may be replacing this file as the table reads it
            state = read_json_stable(sp, default={}) or {}
        size = _job_size(d)
        results = state.get("results")
        if results is not None:                      # server-side bulk run
            ok = [r for r in results if r.get("ok")]
            bad = [r.get("domain") for r in results if not r.get("ok")]
            domains = state.get("domains") or [r.get("domain") for r in results]
            # one entry per site, so every site gets its own row and its own
            # report instead of the whole run collapsing into a single line
            sites = []
            for r in results:
                steps = (r.get("state") or {}).get("steps", {}) or {}
                failed = [k for k, v in steps.items() if v.get("status") == "FAILED"]
                mode = r.get("cleanup_mode", "")
                left = auto_kept(r) if mode == "auto" else (r.get("leftovers") or [])
                # A site that failed never reached the cleanup step, so it has
                # no leftover list - but its files are still sitting on the
                # servers. Saying "cleaned" there would be a lie, so the row
                # says the state is unknown until the report is opened.
                st_old = (r.get("state") or {}).get("old", {}) or {}
                st_new = (r.get("state") or {}).get("new", {}) or {}
                made_something = any(st_old.get(k) for k in
                                     ("backup_tar", "backup_sql", "extract_root")) \
                    or bool(st_new.get("landing"))
                # a stamp is left every time the tool actually looked at the
                # servers - a report opened, a purge run, a check run - and it
                # beats guessing from the cleanup mode, which cannot know
                # whether the files are really gone
                junk = r.get("junk") or {}
                checked = bool(junk) and not junk.get("partial")
                if checked:
                    n_left = int(junk.get("count") or 0)
                    b_left = int(junk.get("bytes") or 0)
                    st = "present" if n_left else "clean"
                else:
                    n_left = len(left)
                    b_left = sum(i.get("bytes", 0) for i in left)
                    # "auto" = cleanup ran and removed them; "manual" = kept on
                    # purpose; "" with files made = never got there
                    st = ("kept" if mode == "auto" and left else
                          "removed" if mode == "auto" else
                          "kept" if mode == "manual" else
                          "unknown" if made_something else "none")
                sites.append({
                    "domain": r.get("domain", ""),
                    "ok": bool(r.get("ok")),
                    "steps_done": len([v for v in steps.values()
                                       if v.get("status") == "SUCCESS"]),
                    "failed_step": failed[0] if failed else "",
                    "leftover_count": n_left,
                    "leftover_bytes": b_left,
                    "leftover_h": ce.human(b_left),
                    "cleanup_mode": mode,
                    "leftover_state": st,
                    "checked_at": junk.get("at", "") if checked else "",
                    # nothing to delete once the servers came back empty, and
                    # nothing was ever made when the run did not get that far
                    "can_purge": st not in ("clean", "none"),
                })
            for dom in domains:
                if not any(s["domain"] == dom for s in sites):
                    sites.append({"domain": dom, "ok": False, "steps_done": 0,
                                  "failed_step": "never ran", "leftover_count": 0,
                                  "leftover_bytes": 0, "leftover_h": "0 B",
                                  "cleanup_mode": "", "leftover_state": "none",
                                  "checked_at": "",
                                  "can_purge": False})
            out.append({
                "job": name, "dir": d, "steps_total": _steps_total(),
                "owner": state.get("owner", ""),
                "domain": domains[0] if len(domains) == 1 else f"{len(domains)} sites",
                "dest_domain": state.get("destination", ""), "started": state.get("started", ""),
                "sites": len(domains), "sites_done": len(ok), "steps_done": len(ok),
                "failed_step": (f"{len(bad)} failed" if bad else ""),
                "bytes": size, "size_h": ce.human(size),
                "site_rows": sites,
            })
            continue
        steps = state.get("steps", {})
        done = [k for k, v in steps.items() if v.get("status") == "SUCCESS"]
        failed = [k for k, v in steps.items() if v.get("status") == "FAILED"]
        out.append({
            "job": name, "dir": d, "steps_total": _steps_total(),
            "owner": state.get("owner", ""),
            "domain": state.get("domain", ""),
            "dest_domain": state.get("dest_domain", ""), "started": state.get("started", ""),
            "steps_done": len(done), "failed_step": failed[0] if failed else "",
            "bytes": size, "size_h": ce.human(size),
        })
    return out


def job_files(job_dir, limit=300):
    """Downloadable artifacts of a job.

    The extracted working copy holds tens of thousands of files, so it is
    summarised as a single folder row instead of being listed file by file.
    """
    out = []
    folders = []
    for name in sorted(os.listdir(job_dir)):
        path = os.path.join(job_dir, name)
        if os.path.isdir(path) and name in ("extract",):
            size = ce.dir_size(path)
            files, dirs = ce.count_entries(path)
            folders.append({"name": f"{name}/", "kind": "folder", "bytes": size,
                            "size_h": ce.human(size),
                            "modified": f"{files} files, {dirs} folders (working copy)"})
            continue
        if os.path.isdir(path):
            for cur, _dirs, files in os.walk(path):
                for f in files:
                    full = os.path.join(cur, f)
                    rel = os.path.relpath(full, job_dir).replace("\\", "/")
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    out.append({"name": rel, "kind": "file", "bytes": st.st_size,
                                "size_h": ce.human(st.st_size),
                                "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")})
        elif os.path.isfile(path):
            st = os.stat(path)
            out.append({"name": name, "kind": "file", "bytes": st.st_size,
                        "size_h": ce.human(st.st_size),
                        "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")})
    out.sort(key=lambda x: x["name"])
    truncated = max(0, len(out) - limit)
    out = out[:limit]
    if truncated:
        out.append({"name": f"... and {truncated} more file(s) in this job folder",
                    "kind": "note", "bytes": 0, "size_h": "", "modified": ""})
    return folders + out
