import io
import json
import ssl
import re
import time
import threading
import urllib.parse
import urllib.request
import requests
import cf_ip_migrator_engine
import term_engine
import transfer_plan
import transfer_ssh
import whm_fallback
from transfer_ssh import _domains_by_user

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

_STAGED_CONNECTIONS = {}
_LINKS_LOCK = threading.RLock()
# This installation's id (web_app sets it). The temporary key names carry it and the server pair, so a PC copy and
# the live app - or two pairs sharing a server - never remove each other's key.
INSTANCE = ""
LINK_TTL = 300          # a user's "Test Server Connection" holds the link 5 idle minutes; a running transfer holds it until it ends
ON_LINK = None          # web_app hook: ON_LINK("transfer", src_host, dest_host, opened) - remembers links across restarts
LEGACY_KEY = "tool_xfer_temp_key"


def _tag(host):
    return re.sub(r"[^0-9A-Za-z]+", "_", str(host or "")).strip("_")


def temp_key_names(src_host, dest_host):
    """(the key file the destination uses, the key name imported on the source) for this pair."""
    if not INSTANCE:
        return LEGACY_KEY, LEGACY_KEY
    return (f"tool_xfer_{INSTANCE}_{_tag(src_host)}", f"tool_xfer_{INSTANCE}_{_tag(dest_host)}")

def _ip_of(host):
    """The IPv4 of a WHM host that is either an IP already or a name; '' when it cannot be found."""
    import socket
    host = (host or "").strip()
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass
    try:
        return socket.gethostbyname(host)
    except OSError:
        return ""

def _connect_ssh(host, port=22, user="root", pkey_str="", passphrase="", password="", timeout=8):
    try:
        import paramiko
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        k = None
        if pkey_str and pkey_str.strip():
            for key_cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
                try:
                    k = key_cls.from_private_key(io.StringIO(pkey_str.strip()), password=passphrase or None)
                    break
                except Exception:
                    continue
        client.connect(hostname=host, port=int(port or 22), username=user or "root",
                       pkey=k, password=password or None, timeout=timeout, banner_timeout=timeout, auth_timeout=timeout)
        return client
    except Exception:
        return None

def _src_already_trusts(src_server, pub_line):
    """True when the source's root authorized_keys already holds this public key (read over the source's
    own SSH settings). False when it does not or cannot be read - then the key is imported as before."""
    parts = (pub_line or "").split()
    if len(parts) < 2 or not src_server.get("ssh_priv_key"):
        return False
    blob = parts[1]
    if not re.fullmatch(r"[A-Za-z0-9+/=]+", blob):
        return False
    cl = _connect_ssh(src_server.get("host", "").strip(), port=src_server.get("ssh_port", 22),
                      pkey_str=src_server.get("ssh_priv_key", ""), passphrase=src_server.get("ssh_passphrase", ""))
    if not cl:
        return False
    try:
        _i, out, _e = cl.exec_command(f"grep -qF '{blob}' ~/.ssh/authorized_keys && echo TRUSTED || echo NO", timeout=30)
        return "TRUSTED" in out.read().decode("utf-8", "ignore")
    except Exception:
        return False
    finally:
        cl.close()

def _whm_call(host, token, func, params=None, port=2087, timeout=45):
    query = ("&" + urllib.parse.urlencode(params)) if params else ""
    url = f"https://{host}:{port}/json-api/{func}?api.version=1{query}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"whm root:{token.strip()}",
        "Connection": "close"
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as e:
            if attempt == 2:
                raise e
            time.sleep(1)

def _get_dest_key_name(dest_server):
    if not isinstance(dest_server, dict):
        return ""
    name = (dest_server.get("ssh_key_name") or "").strip()
    if name:
        return name
    dest_host = dest_server.get("host", "").strip()
    dest_token = dest_server.get("token", "").strip()
    dest_port = int(dest_server.get("port", 2087) or 2087)
    if dest_host and dest_token:
        try:
            res = _whm_call(dest_host, dest_token, "listsshkeys", port=dest_port, timeout=12)
            keys = res.get("data", {}).get("keys", []) or []
            for k in keys:
                if k.get("private") == 1:
                    fn = k.get("file", "")
                    return fn[:-4] if fn.endswith(".pub") else fn
            for k in keys:
                fn = k.get("file", "")
                if fn:
                    return fn[:-4] if fn.endswith(".pub") else fn
        except Exception:
            pass
    return ""

def _get_dest_pub_key(dest_server):
    if not isinstance(dest_server, dict):
        return ""
    pub = (dest_server.get("ssh_pub_key") or "").strip()
    if pub:
        return pub
    dest_host = dest_server.get("host", "").strip()
    dest_token = dest_server.get("token", "").strip()
    dest_port = int(dest_server.get("port", 2087) or 2087)
    if dest_host and dest_token:
        try:
            res = _whm_call(dest_host, dest_token, "listsshkeys", port=dest_port, timeout=12)
            keys = res.get("data", {}).get("keys", []) or []
            for k in keys:
                txt = (k.get("text") or "").strip()
                if txt:
                    return txt
        except Exception:
            pass
    return ""

def _decrypt_priv_key(priv_str, passphrase=""):
    if not priv_str or not priv_str.strip():
        return ""
    try:
        import paramiko
        for key_cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
            try:
                k = key_cls.from_private_key(io.StringIO(priv_str.strip()), password=passphrase or None)
                out = io.StringIO()
                k.write_private_key(out)
                return out.getvalue()
            except Exception:
                continue
    except Exception:
        pass
    return priv_str

def _stage_temp_auth(dest_server, src_server):
    info = {"dest_key_name": "", "dest_added": False, "src_whm_file": ""}
    if not isinstance(dest_server, dict) or not isinstance(src_server, dict):
        return info

    dest_pub = _get_dest_pub_key(dest_server)
    dest_priv = (dest_server.get("ssh_priv_key") or "").strip()
    dest_pass = dest_server.get("ssh_passphrase") or ""
    dest_host = dest_server.get("host", "").strip()
    dest_port = int(dest_server.get("ssh_port", 22) or 22)

    src_host = src_server.get("host", "").strip()
    src_token = src_server.get("token", "").strip()
    src_port = int(src_server.get("port", 2087) or 2087)

    existing_dest_key = _get_dest_key_name(dest_server)
    dest_name, src_name = temp_key_names(src_server.get("host", ""), dest_server.get("host", ""))

    if dest_priv and dest_host:
        ssh_dest = _connect_ssh(dest_host, port=dest_port, pkey_str=dest_priv, passphrase=dest_pass)
        if ssh_dest:
            try:
                sftp = ssh_dest.open_sftp()
                staged_key = _decrypt_priv_key(dest_priv, dest_pass)
                try:
                    sftp.remove(f"/root/.ssh/{dest_name}")
                except Exception:
                    pass
                with sftp.open(f"/root/.ssh/{dest_name}", "w") as f:
                    f.write(staged_key)
                sftp.chmod(f"/root/.ssh/{dest_name}", 0o600)
                info["dest_added"] = True
                sftp.close()
                info["dest_key_name"] = dest_name
            except Exception:
                pass
            finally:
                ssh_dest.close()

    if not info["dest_key_name"]:
        info["dest_key_name"] = existing_dest_key or "id_rsa"

    if dest_pub and src_host and src_token and _src_already_trusts(src_server, dest_pub):
        # the source already lets this key in on its own: nothing to add - and nothing to remove later
        # (WHM's deletesshkey drops every authorized line with the same key, the source's own one too)
        info["src_preauthorized"] = True
    elif dest_pub and src_host and src_token:
        try:
            temp_name = src_name
            _whm_call(src_host, src_token, "importsshkey", params={"name": temp_name, "key": dest_pub}, port=src_port, timeout=20)
            _whm_call(src_host, src_token, "authorizesshkey", params={"file": f"{temp_name}.pub", "authorize": 1}, port=src_port, timeout=20)
            info["src_whm_file"] = f"{temp_name}.pub"
        except Exception:
            pass

    return info

def _unstage_temp_auth(dest_server, src_server, info):
    if not info or not isinstance(dest_server, dict) or not isinstance(src_server, dict):
        return

    dest_priv = (dest_server.get("ssh_priv_key") or "").strip()
    dest_pass = dest_server.get("ssh_passphrase") or ""
    dest_host = dest_server.get("host", "").strip()
    dest_port = int(dest_server.get("ssh_port", 22) or 22)

    src_host = src_server.get("host", "").strip()
    src_token = src_server.get("token", "").strip()
    src_port = int(src_server.get("port", 2087) or 2087)

    if info.get("src_whm_file") and src_host and src_token:
        try:
            _whm_call(src_host, src_token, "deletesshkey", params={"file": info["src_whm_file"]}, port=src_port, timeout=20)
        except Exception:
            pass

    if info.get("dest_added") and dest_priv and dest_host:
        ssh_dest = _connect_ssh(dest_host, port=dest_port, pkey_str=dest_priv, passphrase=dest_pass)
        if ssh_dest:
            try:
                sftp = ssh_dest.open_sftp()
                try:
                    sftp.remove(f"/root/.ssh/{info.get('dest_key_name') or LEGACY_KEY}")
                except Exception:
                    pass
                sftp.close()
            except Exception:
                pass
            finally:
                ssh_dest.close()

def fetch_source_accounts(host, token, port=2087, skip_suspended=False):
    data = _whm_call(host, token, "listaccts", port=port, timeout=45)
    raw = data.get("data", {}).get("acct", []) or []
    accounts = []
    for a in raw:
        is_susp = str(a.get("suspended", "0")).lower() in ("1", "true", "yes")
        if skip_suspended and is_susp:
            continue
        accounts.append({
            "user": a.get("user", ""),
            "domain": (a.get("domain") or "").strip().lower(),
            "ip": a.get("ip", ""),
            "plan": a.get("plan", "default"),
            "suspended": is_susp,
            "email": a.get("email", ""),
            "diskused": a.get("diskused", "-")
        })
    accounts.sort(key=lambda x: x["domain"] or x["user"])
    return accounts

def _notify(src_host, dest_host, opened):
    if ON_LINK:
        try:
            ON_LINK("transfer", src_host, dest_host, opened)
        except Exception:
            pass


def acquire_link(dest_server, src_server, holder, auth_type="key"):
    """A hold on this pair's temporary keys (staged on the first hold). (stage_info, key name, newly staged)."""
    key = (src_server.get("host", "").strip(), dest_server.get("host", "").strip(), auth_type)
    with _LINKS_LOCK:
        staged = _STAGED_CONNECTIONS.get(key)
        if staged:
            staged["holders"][holder] = time.time()
            return staged["stage_info"], staged["key_name"], False
        stage_info = _stage_temp_auth(dest_server, src_server)
        key_name = stage_info.get("dest_key_name") or _get_dest_key_name(dest_server) or "id_rsa"
        _STAGED_CONNECTIONS[key] = {"stage_info": stage_info, "key_name": key_name, "created_at": time.time(),
                                    "dest_server": dest_server, "src_server": src_server,
                                    "holders": {holder: time.time()}}
    _notify(key[0], key[1], True)
    return stage_info, key_name, True


def release_link(dest_server, src_server, holder, auth_type="key"):
    """Drop one hold; the keys leave the servers when nobody (no user, no running transfer) holds them.
    Returns (keys removed, the holders that keep them)."""
    key = (src_server.get("host", "").strip(), dest_server.get("host", "").strip(), auth_type)
    with _LINKS_LOCK:
        staged = _STAGED_CONNECTIONS.get(key)
        if not staged:
            return False, []
        staged["holders"].pop(holder, None)
        if staged["holders"]:
            return False, sorted(staged["holders"])
        _STAGED_CONNECTIONS.pop(key, None)
    try:
        _unstage_temp_auth(staged["dest_server"], staged["src_server"], staged["stage_info"])
    except Exception:
        pass
    _notify(key[0], key[1], False)
    return True, []


def expire_links():
    """Users' holds end LINK_TTL after their Test Server Connection; a transfer's own hold lasts until it ends.
    Keys nobody holds any more are removed from both servers."""
    now = time.time()
    gone = []
    with _LINKS_LOCK:
        for key, staged in list(_STAGED_CONNECTIONS.items()):
            for h, t in list(staged["holders"].items()):
                if h.startswith("user:") and now - t > LINK_TTL:
                    staged["holders"].pop(h, None)
            if not staged["holders"]:
                gone.append((key, _STAGED_CONNECTIONS.pop(key)))
    for key, staged in gone:
        try:
            _unstage_temp_auth(staged["dest_server"], staged["src_server"], staged["stage_info"])
        except Exception:
            pass
        _notify(key[0], key[1], False)
    return [k for k, _s in gone]


def scrub_link(dest_server, src_server):
    """Remove this pair's temporary keys (and old-style ones without a pair name) from both servers."""
    dest_name, src_name = temp_key_names(src_server.get("host", ""), dest_server.get("host", ""))
    for dn, sn in {(dest_name, src_name), (LEGACY_KEY, LEGACY_KEY)}:
        try:
            _unstage_temp_auth(dest_server, src_server, {"src_whm_file": f"{sn}.pub", "dest_added": True,
                                                         "dest_key_name": dn})
        except Exception:
            pass


def _check_ssh_route(dest_server, src_server, why):
    """Test Server Connection while the source's cPanel is down: can Start transfer over SSH?"""
    dest_host = dest_server.get("host", "").strip()
    state, dwhy = whm_fallback.whm_state(dest_host, dest_server.get("token", ""), int(dest_server.get("port", 2087) or 2087))
    if state != "ok":
        return False, (f"The source's cPanel is not answering ({why}), and the destination's cPanel is not answering "
                       f"either ({dwhy}). The destination needs a working cPanel to restore accounts.")
    missing = [s.get("name") or s.get("host") for s in (src_server, dest_server)
               if not (s.get("ssh_enabled") and (s.get("ssh_priv_key") or "").strip())]
    if missing:
        return False, (f"The source's cPanel is not answering ({why}). Transfers can run over SSH instead, but SSH "
                       f"is not turned on for: {', '.join(missing)}.")
    try:
        for client in transfer_ssh.connect_pair(src_server, dest_server):
            client.close()
    except transfer_ssh.XferError as exc:
        return False, f"The source's cPanel is not answering ({why}), and {exc}"
    return True, (f"The source's cPanel is not answering ({why}). Start will transfer over SSH: both servers answer "
                  f"over SSH and the destination's cPanel is working.")


def test_transfer_connection(dest_server, src_server, auth_type="key", password="", ssh_port=22, holder="user:-"):
    if isinstance(dest_server, dict) and isinstance(src_server, dict) and src_server.get("token"):
        state, why = whm_fallback.whm_state(src_server.get("host", "").strip(), src_server["token"],
                                            int(src_server.get("port", 2087) or 2087))
        if state == "down":
            return _check_ssh_route(dest_server, src_server, why)
    dest_host = dest_server["host"] if isinstance(dest_server, dict) else dest_server
    dest_token = dest_server["token"] if isinstance(dest_server, dict) else ""
    dest_port = dest_server.get("port", 2087) if isinstance(dest_server, dict) else 2087

    src_host = src_server["host"] if isinstance(src_server, dict) else src_server
    sport = int(ssh_port or (src_server.get("ssh_port", 22) if isinstance(src_server, dict) else 22))

    if auth_type == "password":
        if not password or not str(password).strip():
            return False, "Please enter the root password for the source server."
    elif auth_type == "key":
        dest_kname = _get_dest_key_name(dest_server)
        dest_priv = (dest_server.get("ssh_priv_key") or "").strip() if isinstance(dest_server, dict) else ""
        if not dest_kname and not dest_priv:
            dname = dest_server.get("name") or dest_host if isinstance(dest_server, dict) else dest_host
            return False, f"Destination server '{dname}' has no SSH Key configured. Please edit this server in WHM Settings and configure its SSH Key, or use Root Password."

    key_name = "id_rsa"
    held = False
    if auth_type == "key" and isinstance(dest_server, dict) and isinstance(src_server, dict):
        _info, key_name, _new = acquire_link(dest_server, src_server, holder, auth_type)
        held = True

    params = {
        "host": src_host,
        "user": "root",
        "port": sport,
        "remote_server_type": "cpanel",
        "unrestricted_restore": 1
    }
    if auth_type == "password":
        params["password"] = password
    else:
        params["sshkey_name"] = key_name
        if not key_name.startswith("tool_xfer_"):
            dest_pass = (dest_server.get("ssh_passphrase") or "") if isinstance(dest_server, dict) else ""
            if dest_pass:
                params["sshkey_passphrase"] = dest_pass

    verified_ok = False
    try:
        res = _whm_call(dest_host, dest_token, "create_remote_root_transfer_session", params=params, port=dest_port, timeout=30)
        meta = res.get("metadata", {})
        if meta.get("result") == 1:
            session_id = res.get("data", {}).get("transfer_session_id")
            if session_id:
                try:
                    _whm_call(dest_host, dest_token, "abort_transfer_session", params={"transfer_session_id": session_id}, port=dest_port, timeout=10)
                except Exception:
                    pass
            verified_ok = True
            return True, "SSH and WHM connection verified successfully. Connection is active for all transfers."
        else:
            reason = meta.get("reason") or "Unknown connection failure"
            return False, reason
    except Exception as e:
        return False, str(e)
    finally:
        if held and not verified_ok:
            release_link(dest_server, src_server, holder, auth_type)

def disconnect_transfer_connection(dest_server, src_server, auth_type="key", holder="user:-"):
    dest_host = dest_server["host"] if isinstance(dest_server, dict) else dest_server
    src_host = src_server["host"] if isinstance(src_server, dict) else src_server
    with _LINKS_LOCK:
        known = (src_host, dest_host, auth_type) in _STAGED_CONNECTIONS
    if known:
        removed, others = release_link(dest_server, src_server, holder, auth_type)
        if removed:
            return True, "Connection cancelled and temporary keys wiped from servers."
        users = [h.split(":", 1)[1] for h in others if h.startswith("user:")]
        runs = sum(1 for h in others if h.startswith("job:"))
        why = ", ".join(([f"{len(users)} other user(s)"] if users else []) + ([f"{runs} running transfer(s)"] if runs else []))
        return True, (f"Connection cancelled for you. The temporary keys stay while {why} use them - they are "
                      f"wiped when the last one lets go.")
    if isinstance(dest_server, dict) and isinstance(src_server, dict):
        scrub_link(dest_server, src_server)
    return True, "Connection cancelled and temporary keys wiped from servers."

def is_connection_active(dest_server, src_server, auth_type="key", holder=None):
    dest_host = dest_server["host"] if isinstance(dest_server, dict) else dest_server
    src_host = src_server["host"] if isinstance(src_server, dict) else src_server
    with _LINKS_LOCK:
        staged = _STAGED_CONNECTIONS.get((src_host, dest_host, auth_type))
        if not staged:
            return False
        if holder is None:
            return True
        t = staged["holders"].get(holder)
        return bool(t and (not holder.startswith("user:") or time.time() - t < LINK_TTL))


import re

def _clean_whm_msg(raw):
    if isinstance(raw, list):
        text = " ".join(str(x) for x in raw)
    else:
        text = str(raw or "")
    for bad in ("\xa0", "\ufffd", "\u00e2", "\u0080", "\u009c", "\u009d", "\u201c", "\u201d", "\u2018", "\u2019"):
        text = text.replace(bad, "")
    return text.strip()

LOST_CONTACT_SECONDS = 30 * 60    # no session state for this long: stop watching (the session keeps running)
ENDED_RETRIES = 5                  # reads of a finished session's log / account list before giving up


def _name_is_free(host, token, port, name):
    """WHM's own answer whether a new account name is free: True / False, None when WHM cannot be asked."""
    try:
        res = _whm_call(host, token, "verify_new_username", params={"user": name}, port=port, timeout=20)
    except Exception:
        return None
    meta = res.get("metadata") or {}
    if meta.get("result") == 1:
        return True
    reason = str(meta.get("reason", ""))
    if not meta or re.search(r"unknown app|access denied|permission|not allowed|privilege", reason, re.I):
        return None                      # the check itself is not available - do not guess
    return False                         # WHM says this name cannot be used (taken, reserved, invalid)


def cf_point_to_dest(row, dest_ip, src_ip, cf_accounts, log):
    """Point the transferred domain's Cloudflare A records at the destination; notes the result on the row."""
    try:
        result = cf_ip_migrator_engine.replace_domain_a_records_ip(
            row["domain"], dest_ip, cf_accounts, log_cb=lambda m, l="INFO": log(f"  [CF] {m}", l), old_ip=src_ip)
        row["details"] += (" | Cloudflare IP Updated" if result.get("status") == "SUCCESS"
                           else f" | CF Warning: {result.get('reason', '')}")
    except Exception as exc:
        log(f"Cloudflare update failed for {row['domain']}: {exc}", "WARN")
        row["details"] += " | Cloudflare update failed"


def _transfer_over_ssh(source_server, dest_server, target_accounts, why, overwrite, cf_sync, cf_accounts, mode,
                       log, row_cb, progress_cb, site_done, should_stop):
    """The source's cPanel does not answer: back up / copy / restore over SSH (transfer_ssh), if the destination's
    cPanel answers and both servers have SSH turned on."""
    dest_host, dest_token = dest_server.get("host", "").strip(), dest_server.get("token", "").strip()
    dest_port = int(dest_server.get("port", 2087) or 2087)
    state, dwhy = whm_fallback.whm_state(dest_host, dest_token, dest_port)
    if state != "ok":
        err = ("The source server's cPanel is not answering, and neither is the destination's (%s). A transfer needs "
               "a working cPanel licence at least on the destination, which restores the account." % dwhy)
        log(err, "ERROR")
        return {"ok": False, "error": err}
    missing = [s.get("name") or s.get("host") for s in (source_server, dest_server)
               if not (s.get("ssh_enabled") and (s.get("ssh_priv_key") or "").strip())]
    if missing:
        err = ("The source server's cPanel is not answering (%s). A transfer can still run over SSH, but SSH is not "
               "turned on for: %s. Turn it on in WHM Server Settings." % (why, ", ".join(missing)))
        log(err, "ERROR")
        return {"ok": False, "error": err}
    log(f"Source cPanel is not answering ({why}). Using SSH transfer: cPanel backup on the source, direct copy, "
        f"cPanel restore on the destination.", "WARN")
    if mode.lower() == "live":
        log("Live Transfer extras (WHM's source-side proxying) need the source's cPanel; the accounts are copied "
            "as a normal transfer.", "WARN")
    dest_ip, src_ip = (_ip_of(dest_host), _ip_of(source_server.get("host", ""))) if cf_sync and cf_accounts else (None, None)

    def whm(server, func, params=None):
        return _whm_call(server["host"].strip(), server["token"].strip(), func, params=params,
                         port=int(server.get("port", 2087) or 2087), timeout=60)

    def on_success(row, _account):
        if dest_ip:
            cf_point_to_dest(row, dest_ip, src_ip, cf_accounts, log)

    return transfer_ssh.run_job(source_server, dest_server, target_accounts, overwrite, whm, log,
                                row_cb or (lambda r: None), progress_cb or (lambda *a, **k: None),
                                site_done or (lambda d: None), should_stop or (lambda: False), on_success)


def run_transfer_job(source_server, dest_server, account_names, mode="live", auth_type="key",
                     password="", ssh_port=22, overwrite=False,
                     cf_sync=False, cf_accounts=None, log_cb=None, row_cb=None, progress_cb=None,
                     holder="job:-", site_done=None, should_stop=None):
    def log(msg, level="INFO"):
        if log_cb:
            log_cb(msg, level)
        else:
            print(f"[{level}] {msg}")

    src_host = source_server.get("host", "").strip()
    src_token = source_server.get("token", "").strip()
    src_port = int(source_server.get("port", 2087) or 2087)

    dest_host = dest_server.get("host", "").strip()
    dest_token = dest_server.get("token", "").strip()
    dest_port = int(dest_server.get("port", 2087) or 2087)

    if not src_host or not src_token:
        return {"ok": False, "error": "Source server is not configured."}
    if not dest_host or not dest_token:
        return {"ok": False, "error": "Destination server is not configured."}
    if src_host == dest_host:
        return {"ok": False, "error": "Source and Destination servers cannot be the same server."}

    wanted_names = set(a.strip().lower() for a in account_names if a and a.strip())
    if not wanted_names:
        return {"ok": False, "error": "No accounts selected for transfer."}

    log(f"Fetching account metadata from Source server ({src_host})...", "INFO")
    try:
        all_src = fetch_source_accounts(src_host, src_token, port=src_port)
    except Exception as e:
        log(f"Failed to fetch accounts from source server: {e}", "ERROR")
        return {"ok": False, "error": str(e)}

    target_accounts = [a for a in all_src if a["user"].lower() in wanted_names or a["domain"].lower() in wanted_names]
    if not target_accounts:
        log("None of the targeted accounts were found on the source server.", "ERROR")
        return {"ok": False, "error": "No matching accounts found on source server."}

    total_items = len(target_accounts)
    src_state, src_why = whm_fallback.whm_state(src_host, src_token, src_port)
    if src_state == "down":
        return _transfer_over_ssh(source_server, dest_server, target_accounts, src_why, overwrite, cf_sync,
                                  cf_accounts, mode, log, row_cb, progress_cb, site_done, should_stop)
    log(f"Matched {total_items} account(s) on Source server. Initializing WHM Transfer Session on Destination server ({dest_host})...", "INFO")

    if auth_type == "password":
        if not password or not str(password).strip():
            return {"ok": False, "error": "Root password is required for password authentication."}
    elif auth_type == "key":
        dest_kname = _get_dest_key_name(dest_server)
        dest_priv = (dest_server.get("ssh_priv_key") or "").strip()
        if not dest_kname and not dest_priv:
            return {"ok": False, "error": f"Destination server '{dest_server.get('name') or dest_host}' has no SSH Key configured. Please edit the server in WHM Settings and configure its SSH Key."}

    key_name = "id_rsa"
    transfer_session_id = None

    # the run holds the pair's temporary keys until it ends - a user cancelling the connection meanwhile
    # (or the connection's hour running out) cannot pull them from under it
    held = False
    if auth_type == "key":
        _info, key_name, fresh = acquire_link(dest_server, source_server, holder, auth_type)
        held = True
        log("Setting up zero-storage secure SSH transfer session..." if fresh else
            "Reusing active persistent SSH link. Starting transfer session...", "INFO" if fresh else "SUCCESS")

    sport = int(ssh_port or source_server.get("ssh_port", 22) or 22)
    xfer_threads = min(max(total_items, 4), 20)
    restore_threads = min(max(total_items, 4), 15)
    session_params = {
        "host": src_host,
        "user": "root",
        "port": sport,
        "remote_server_type": "cpanel",
        "unrestricted_restore": 1,
        "transfer_threads": xfer_threads,
        "restore_threads": restore_threads,
        "compressed": 0,
        "uncompressed": 1,
        "low_priority": 0,
        "unencrypted": 0,
        "copy_reseller_privs": 0
    }
    if auth_type == "password":
        session_params["password"] = password
    else:
        session_params["sshkey_name"] = key_name
        if not key_name.startswith("tool_xfer_"):
            dest_pass = dest_server.get("ssh_passphrase") or ""
            if dest_pass:
                session_params["sshkey_passphrase"] = dest_pass

    try:
        session_res = _whm_call(dest_host, dest_token, "create_remote_root_transfer_session", params=session_params, port=dest_port, timeout=45)
        meta = session_res.get("metadata", {})
        if meta.get("result") != 1:
            err = meta.get("reason") or "Failed to create transfer session on destination server."
            log(f"Transfer Session Creation Failed: {err}", "ERROR")
            for acc in target_accounts:
                r = {
                    "domain": acc["domain"],
                    "user": acc["user"],
                    "source_ip": src_host,
                    "dest_ip": dest_host,
                    "mode": mode.upper(),
                    "status": "FAILED",
                    "progress": 0,
                    "src_disk": acc.get("diskused", "-"),
                    "dest_disk": "Not Found",
                    "details": err
                }
                if row_cb:
                    row_cb(r)
            return {"ok": False, "error": err, "rows": []}
        transfer_session_id = session_res.get("data", {}).get("transfer_session_id")
        log(f"Transfer session created successfully! (ID: {transfer_session_id})", "SUCCESS")
    except Exception as e:
        log(f"Network error creating transfer session: {e}", "ERROR")
        return {"ok": False, "error": str(e)}

    try:
        rows_state = {}
        is_live = (mode.lower() == "live")

        for acc in target_accounts:
            u = acc["user"]
            d = acc["domain"]
            src_disk = acc.get("diskused", "-")
            rows_state[u] = {
                "domain": d,
                "user": u,
                "source_ip": src_host,
                "dest_ip": dest_host,
                "mode": "LIVE" if is_live else "CUSTOM",
                "status": "QUEUED",
                "progress": None,
                "src_disk": src_disk,
                "dest_disk": "-",
                "details": f"Enqueued in session (Size: {src_disk})"
            }
            if row_cb:
                row_cb(rows_state[u])

        skipped = set()
        failed_early = set()
        try:
            dest_accounts = {a["user"]: a["domain"] for a in fetch_source_accounts(dest_host, dest_token, port=dest_port)}
            dest_owner = {d: u for u, ds in _domains_by_user(_whm_call(dest_host, dest_token, "get_domain_info",
                                                                       port=dest_port, timeout=60)).items() for d in ds}
            src_domains = _domains_by_user(_whm_call(src_host, src_token, "get_domain_info", port=src_port, timeout=60))
        except Exception as e:
            err = f"Could not read the accounts and domains on both servers first ({e}); nothing was transferred."
            log(err, "ERROR")
            for row in rows_state.values():
                row.update(status="FAILED", progress=0, dest_disk="Not Found", details=err)
                if row_cb:
                    row_cb(row)
            return {"ok": False, "error": err, "rows": list(rows_state.values())}

        plans = transfer_plan.plan_all(target_accounts, dest_accounts, src_domains, dest_owner,
                                       lambda name: _name_is_free(dest_host, dest_token, dest_port, name))
        dest_has_ssh = bool(dest_server.get("ssh_enabled") and (dest_server.get("ssh_priv_key") or "").strip())
        for acc in target_accounts:
            u = acc["user"]
            plan = plans[u]
            if plan.renamed_from and not plan.clash and not dest_has_ssh:
                plan.clash = (f"The name {u} is used on the destination by another site, so this site would need a "
                              f"new name - and then its WordPress settings must be updated over SSH, which is off for "
                              f"{dest_server.get('name') or dest_host}. Turn SSH on there and transfer again. Nothing "
                              f"was copied.")
            rows_state[u]["dest_user"] = plan.local_user
            if plan.clash:
                failed_early.add(u)
                rows_state[u].update(status="FAILED", progress=0, dest_disk="Not Found", details=plan.clash)
                log(f"[{u}] {plan.clash}", "ERROR")
            elif plan.exists and not overwrite:
                skipped.add(u)
                rows_state[u].update({"status": "SKIPPED", "progress": 0,
                                      "details": "Already exists on the destination - nothing was copied. "
                                                 "Tick 'Overwrite existing accounts' to replace it."})
                log(f"[{u}] already exists on the destination and Overwrite is off - skipped.", "WARN")
            elif plan.renamed_from:
                note = transfer_plan.rename_note(plan, dest_accounts)
                rows_state[u]["details"] = "Enqueued: " + note
                log(f"[{u}] {note}.", "WARN")
            else:
                continue
            if u in skipped or u in failed_early:
                if site_done:
                    site_done(rows_state[u]["domain"])
            if row_cb:
                row_cb(rows_state[u])
        to_enqueue = [a for a in target_accounts if a["user"] not in skipped and a["user"] not in failed_early]
        log(f"Enqueuing {len(to_enqueue)} item(s) into transfer session (Mode: {'Live Transfer' if is_live else 'Custom'})...", "INFO")
        def _enqueue_one(acc):
            u = acc["user"]
            # overwrite only ever reaches the same account (same name AND domain) - never another site
            replace = 1 if (overwrite and plans[u].exists) else 0
            enqueue_params = {
                "transfer_session_id": transfer_session_id,
                "module": "AccountRemoteRoot",
                "user": u,
                "localuser": plans[u].local_user,
                "live_transfer": 1 if is_live else 0,
                "overwrite_with_delete": replace,
                "overwrite_all_dbs": replace,
                "overwrite_sameowner_dbs": replace,
                "overwrite_all_dbusers": replace,
                "force": replace,
                "skiphomedir": 0,
                "skipacctdb": 0,
                "skipbwdata": 0,
                "skipres": 0,
                "skipemail": 0,
                "skipsubdomains": 0,
                "update_dns_zone": 1
            }
            try:
                enq_res = _whm_call(dest_host, dest_token, "enqueue_transfer_item", params=enqueue_params, port=dest_port, timeout=30)
                warn = enq_res.get("metadata", {}).get("reason", "") or ""
                if enq_res.get("metadata", {}).get("result") != 1 and "SQLITE" in warn.upper():
                    # WHM's own session database was busy - one more try after a short pause
                    time.sleep(2)
                    enq_res = _whm_call(dest_host, dest_token, "enqueue_transfer_item", params=enqueue_params, port=dest_port, timeout=30)
                if enq_res.get("metadata", {}).get("result") != 1:
                    warn = enq_res.get("metadata", {}).get("reason", "Enqueue failed")
                    log(f"Failed to enqueue account {u}: {warn}", "ERROR")
                    rows_state[u]["status"] = "FAILED"
                    rows_state[u]["dest_disk"] = "Not Found"
                    rows_state[u]["details"] = f"Enqueue failed: {warn}"
                    if row_cb:
                        row_cb(rows_state[u])
                    if site_done:
                        site_done(rows_state[u]["domain"])
                    return False
                return True
            except Exception as e:
                log(f"Error enqueuing {u}: {e}", "ERROR")
                rows_state[u]["status"] = "FAILED"
                rows_state[u]["dest_disk"] = "Not Found"
                rows_state[u]["details"] = f"Enqueue error: {e}"
                if row_cb:
                    row_cb(rows_state[u])
                return False

        # One at a time: WHM creates the session's item table on the first enqueue, and several
        # enqueues at once made one of them fail with "table AccountRemoteRoot already exists".
        # Enqueuing only adds a row - the transfer itself still runs in parallel inside WHM.
        results = [_enqueue_one(acc) for acc in to_enqueue]
        enqueued_count = sum(1 for r in results if r)

        if enqueued_count == 0:
            fails = sum(1 for r in rows_state.values() if r["status"] == "FAILED")
            if skipped or failed_early:
                parts = ([f"{len(skipped)} already on the destination (Overwrite is off)"] if skipped else []) + \
                        ([f"{fails} failed"] if fails else [])
                summary = "Transfer finished: nothing transferred - " + ", ".join(parts) + "."
                log(summary, "WARN")
                return {"ok": fails == 0, "summary": summary, "error": None if fails == 0 else summary,
                        "total": total_items, "success": 0, "failed": fails, "skipped": len(skipped),
                        "rows": list(rows_state.values())}
            log("No accounts could be enqueued into transfer session.", "ERROR")
            return {"ok": False, "error": "No accounts could be enqueued into transfer session.", "rows": list(rows_state.values())}

        log("Starting remote transfer execution on Destination server...", "INFO")
        try:
            start_res = _whm_call(dest_host, dest_token, "start_transfer_session", params={"transfer_session_id": transfer_session_id}, port=dest_port, timeout=30)
            if start_res.get("metadata", {}).get("result") != 1:
                err = start_res.get("metadata", {}).get("reason", "Failed to start transfer session.")
                log(f"Transfer start failed: {err}", "ERROR")
                for u in rows_state:
                    rows_state[u]["status"] = "FAILED"
                    rows_state[u]["dest_disk"] = "Not Found"
                    rows_state[u]["details"] = f"Start failed: {err}"
                    if row_cb:
                        row_cb(rows_state[u])
                return {"ok": False, "error": err, "rows": list(rows_state.values())}
        except Exception as e:
            # A lost response cannot tell us whether WHM received the start call.
            log(f"Transfer start reply was lost: {e}; checking WHM session state.", "WARN")

        log("Transfer engine running in background. Monitoring progress...", "INFO")
        account_progress = {acc["user"]: None for acc in target_accounts}
        if progress_cb:
            progress_cb(0, 0, current="WHM transfer engine active; waiting for transfer telemetry")

        finalized = set()
        dest_ip, src_ip = (_ip_of(dest_host), _ip_of(src_host)) if cf_sync and cf_accounts else (None, None)

        whm_failed = {}                          # source user -> WHM's failure text
        by_name = {}                             # name in WHM's log (source or destination name) -> source user
        for src_user, plan in plans.items():
            by_name[src_user] = by_name[plan.local_user] = src_user

        def landed(user, accounts):
            """The destination account that IS this site: its planned name AND its main domain."""
            want_user, want_domain = plans[user].local_user.lower(), rows_state[user]["domain"].lower()
            return next((a for a in accounts if a["user"].lower() == want_user
                         and (a.get("domain") or "").lower() == want_domain), None)

        def finalize_account(user, account):
            row = rows_state[user]
            src_disk = row.get("src_disk", "-")
            dest_disk = account.get("diskused", "-")
            renamed = ""
            if plans[user].renamed_from:
                local = plans[user].local_user
                try:
                    client = term_engine.connect(dest_server)
                    try:
                        note = transfer_ssh.fix_renamed_site(client, user, local, row["domain"].lower())
                    finally:
                        client.close()
                except (transfer_ssh.XferError, term_engine.TermError) as exc:
                    log(f"[{user}] {exc}", "ERROR")
                    row.update(status="FAILED", progress=0, dest_disk=dest_disk, details=str(exc))
                    whm_failed[user] = str(exc)
                    if site_done:
                        site_done(row["domain"])
                    if row_cb:
                        row_cb(row)
                    return
                renamed = f" | Restored as {local} (the name {user} belongs to another site there); {note}"
            row.update(status="SUCCESS", progress=100, dest_disk=dest_disk,
                       details=f"Complete & Verified (Source: {src_disk} | Dest: {dest_disk}){renamed}")
            domain = row["domain"]
            if dest_ip:
                cf_point_to_dest(row, dest_ip, src_ip, cf_accounts, log)
            finalized.add(user)
            if site_done:
                site_done(domain)
            if row_cb:
                row_cb(row)

        restore_complete = set()
        state_name, ended_errors, last_contact, log_read_after_end = "", 0, time.time(), False
        while True:
            time.sleep(2)
            ended = False
            if time.time() - last_contact > LOST_CONTACT_SECONDS:
                log("No answer from the destination's transfer session for %d minutes - stopped watching it."
                    % (LOST_CONTACT_SECONDS // 60), "ERROR")
                state_name = state_name or "NO ANSWER"
                break
            try:
                state_res = _whm_call(dest_host, dest_token, "get_transfer_session_state",
                                      params={"transfer_session_id": transfer_session_id}, port=dest_port, timeout=12)
                data = state_res.get("data", {})
                state_name = str(data.get("state_name") or data.get("state") or "").upper()
                last_contact = time.time()
                # the log is read once more after the session ended: a quick session (WHM refusing an account
                # takes a second) is often over at the first look, and its refusals are only in that log
                ended = state_name in ("COMPLETED", "FAILED", "ERROR", "ABORTED", "CANCELED")

                try:
                    ml_res = _whm_call(dest_host, dest_token, "fetch_transfer_session_log",
                                       params={"transfer_session_id": transfer_session_id, "logfile": "master.log"},
                                       port=dest_port, timeout=8)
                    m_raw = ml_res.get("data", {}).get("log") or ml_res.get("data", {}).get("contents") or ""
                except Exception:
                    if ended:
                        raise                     # after the end the log must be read: try again
                    m_raw = ""
                if ended:
                    log_read_after_end = True

                active_user = None
                active_msg = ""
                for line in m_raw.splitlines():
                    try:
                        j = json.loads(line)
                        c = j.get("contents", {})
                        u = by_name.get(c.get("item")) or by_name.get(c.get("local_item"))
                        q = str(c.get("queue") or "").upper()
                        act = str(c.get("action") or "").lower()
                        failure = transfer_plan.whm_failure(c) if u and u not in finalized else ""
                        if failure:
                            # WHM refused this account (e.g. "A user named ... already exists") - final, never
                            # turned into a success by the checks below
                            whm_failed[u] = failure
                            rows_state[u].update(status="FAILED", progress=0, dest_disk="Not Found",
                                                 details=f"WHM refused it: {failure}")
                            if row_cb:
                                row_cb(rows_state[u])
                            continue
                        if j.get("type") == "control" and u in rows_state and q == "RESTORE" and act == "success-item":
                            restore_complete.add(u)
                        if u and u in rows_state and rows_state[u]["status"] not in ("SUCCESS", "FAILED"):
                            if q == "TRANSFER":
                                if act in ("start", "start-item", "process-item"):
                                    rows_state[u]["status"] = "TRANSFERRING"
                                    rows_state[u]["details"] = "Streaming package from source server..."
                                    active_user = u
                                    active_msg = rows_state[u]["details"]
                                elif act in ("complete", "success-item"):
                                    rows_state[u]["details"] = "Transferred to destination, ready to restore"
                            elif q == "RESTORE":
                                if act in ("start", "start-item", "process-item"):
                                    rows_state[u]["status"] = "RESTORING"
                                    rows_state[u]["details"] = "Restoring account and databases..."
                                    active_user = u
                                    active_msg = rows_state[u]["details"]
                                elif act in ("complete", "success-item"):
                                    rows_state[u]["status"] = "RESTORING"
                                    rows_state[u]["details"] = "Restore completed, finalizing..."
                            rows_state[u]["progress"] = account_progress[u]
                            if row_cb:
                                row_cb(rows_state[u])
                    except Exception:
                        pass

                to_verify = restore_complete - finalized - set(whm_failed)
                if to_verify:
                    try:
                        now_there = fetch_source_accounts(dest_host, dest_token, port=dest_port)
                    except Exception:
                        if ended:
                            raise
                        now_there = []            # checked again on the next poll / after the end
                    for user in sorted(to_verify):
                        account = landed(user, now_there)
                        if account:
                            finalize_account(user, account)

                if ended and state_name == "COMPLETED":
                    for u in account_progress:
                        account_progress[u] = 100
                    if progress_cb:
                        progress_cb(100, 100, current="Transfer session finished; checking the accounts")
                    break
                if ended:
                    for u in rows_state:
                        if rows_state[u]["status"] not in ("SUCCESS", "SKIPPED", "FAILED"):
                            rows_state[u]["status"] = "FAILED"
                            rows_state[u]["dest_disk"] = "Not Found"
                            rows_state[u]["details"] = f"Transfer session ended: {state_name}"
                            if row_cb:
                                row_cb(rows_state[u])
                    break
                if progress_cb:
                    if active_user and active_msg:
                        progress_cb(0, 0, current=f"[{active_user}]: {active_msg}")
                    else:
                        progress_cb(0, 0, current="WHM transfer engine is processing the transfer session")
            except Exception:
                if ended:
                    ended_errors += 1
                    if ended_errors >= ENDED_RETRIES:
                        log("The finished transfer session could not be read completely; checking the accounts "
                            "directly.", "WARN")
                        break

        log("Transfer session completed on Destination server. Verifying accounts on destination...", "INFO")
        dest_accts = []
        try:
            dest_accts = fetch_source_accounts(dest_host, dest_token, port=dest_port)
        except Exception as e:
            log(f"Warning verifying destination accounts: {e}", "WARN")

        for u, row in rows_state.items():
            if u in finalized:
                continue
            settled = u in skipped or u in failed_early or u in whm_failed or (
                row["status"] == "FAILED" and row.get("details", "").startswith("Enqueue"))
            if not settled:
                account = landed(u, dest_accts)
                # an overwritten account was already there before: only WHM's own log can prove it was replaced
                proven = log_read_after_end or not plans[u].exists
                if state_name == "COMPLETED" and row["status"] != "FAILED" and account and proven:
                    finalize_account(u, account)
                    continue
                why = (f"the destination has no account {plans[u].local_user} with {row['domain']}" if not account else
                       "WHM's transfer log could not be read, so the overwrite cannot be confirmed - check the "
                       "account on the destination")
                row.update(status="FAILED", progress=0, dest_disk="Not Found" if not account else row.get("dest_disk"),
                           details=f"Restore was not verified: {why} ({state_name or 'no state'})")
                if row_cb:
                    row_cb(row)
            if site_done:
                site_done(row["domain"])

        if progress_cb:
            progress_cb(100, 100, current="Transfer completed")

        success_count = sum(1 for r in rows_state.values() if r["status"] == "SUCCESS")
        skip_count = sum(1 for r in rows_state.values() if r["status"] == "SKIPPED")
        fail_count = sum(1 for r in rows_state.values() if r["status"] not in ("SUCCESS", "SKIPPED"))
        summary = (f"Transfer finished: {success_count} succeeded, {fail_count} failed"
                   + (f", {skip_count} skipped (already on the destination)" if skip_count else "")
                   + f" out of {total_items} total.")
        log(summary, "SUCCESS" if fail_count == 0 and skip_count == 0 else "WARN")

        return {
            "ok": True,
            "summary": summary,
            "total": total_items,
            "success": success_count,
            "failed": fail_count,
            "skipped": skip_count,
            "rows": list(rows_state.values())
        }
    finally:
        if held:
            removed, _others = release_link(dest_server, source_server, holder, auth_type)
            if removed:
                log("Temporary transfer keys removed from both servers (Zero-Storage).", "INFO")
