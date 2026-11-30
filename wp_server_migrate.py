"""Server-side WordPress migration: nothing is downloaded to this machine.

    old server                                   new server
    ----------                                   ----------
    home dir backup + SQL dump (kept here)
    staging copy (hardlinks)   --- rsync --->    public_html/wp-content
    cleaned SQL dump           --- rsync --->    imported + verified
                                                 fresh WordPress core from
                                                 the zip you provide

The tool only sends commands over SSH: cleaning, the database dump and the
transfer all happen on the servers themselves, so the speed of the operator's
internet line does not matter. Many sites run in parallel.
"""

import io
import os
import work_progress
import re
import json
import time
import shutil
import threading
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

import wp_clean_engine as ce
import wp_migrate_engine as wme
from wp_migrate_engine import Remote, RemoteError, shq, strip_php_headers, normalize_domain

try:
    import whm_db_engine
except Exception:  # pragma: no cover
    whm_db_engine = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORK_ROOT = os.path.join(BASE_DIR, "Migration Data")
WP_PACKAGE_DIR = os.path.join(WORK_ROOT, "_wordpress")

KEY_MARKER = "wpmig-transfer-key"
# This installation's id (web_app sets it from its database). The temporary key of each server pair carries it, so
# two pairs sharing a server - or a PC copy and the live app on the same servers - never remove each other's key.
INSTANCE = ""
SESSION_IDLE = 300      # a user's hold on a link ends 5 idle minutes after their last Connect / health check / finished run
ON_LINK = None          # web_app hook: ON_LINK("wpmig", src_host, dest_host, opened) - remembers links across restarts

# Where the tool keeps its own scratch on a server. A WHM box is driven as
# root, so these come out as /root/.wpmig and friends - but the login account
# is now named once, here, instead of being spelled "/root" and "root@" into a
# dozen separate commands where a different ssh_user would silently break them.


def ssh_login(server):
    """The account the tool logs into this server as."""
    return ((server or {}).get("ssh_user") or "root").strip() or "root"


def ssh_home(server):
    user = ssh_login(server)
    return "/root" if user == "root" else f"/home/{user}"


def tool_dir(server):
    return f"{ssh_home(server)}/.wpmig"


def extract_dir(server):
    return f"{ssh_home(server)}/.wpmig-extract"


def _host_tag(host):
    return re.sub(r"[^0-9A-Za-z]+", "_", str(host or "")).strip("_")


def key_path(server, src_host=""):
    """Where the new server keeps its half of the temporary key for links from src_host."""
    if INSTANCE and src_host:
        return f"{ssh_home(server)}/.wpmig_transfer_key_{INSTANCE}_{_host_tag(src_host)}"
    return f"{ssh_home(server)}/.wpmig_transfer_key"


def key_marker(dest_host=""):
    """The comment that marks the temporary key in the old server's authorized_keys - one per pair."""
    if INSTANCE and dest_host:
        return f"{KEY_MARKER}-{INSTANCE}-{_host_tag(dest_host)}"
    return KEY_MARKER


def authorized_keys(server):
    return f"{ssh_home(server)}/.ssh/authorized_keys"


# There is no site-size limit anywhere in this pipeline. Long jobs are not
# capped by a clock: a progress loop only gives up when the thing it is
# watching stops growing for STALL_MINUTES, so a 20 GB site simply takes
# longer than a 200 MB one.
LONG_OP = 86400          # default ceiling on one SSH command (options: *_timeout)

# The blocks cPanel itself writes into a site's .htaccess (MultiPHP Manager: which PHP version
# runs the site; MultiPHP INI Editor: php_value / php_flag settings). A cleaned .htaccess keeps
# these - without them the site falls back to the server's default PHP.
_CPANEL_BLOCK_LINE = re.compile(
    r"^\s*(#.*|<IfModule\s+[\w.!-]+>|</IfModule>|AddHandler\s+application/x-httpd-[\w.-]+(\s+\.\w+)*"
    r"|php_(flag|value)\s+[\w.]+\s+.*)?\s*$")


def cpanel_htaccess_blocks(text):
    """(the cPanel-generated blocks of an .htaccess, joined; how many blocks were dropped)."""
    kept, dropped = cpanel_htaccess_block_list(text)
    return "\n\n".join(kept), dropped


def cpanel_htaccess_block_list(text):
    """([each cPanel-generated block of an .htaccess], how many blocks were dropped).

    A block whose lines are not the plain directives cPanel writes is dropped: an infected
    .htaccess must not carry anything else over under a cPanel heading."""
    kept, dropped, cur = [], 0, None
    for line in (text or "").splitlines():
        if cur is None:
            if "BEGIN cPanel-generated" in line:
                cur = [line]
            continue
        cur.append(line)
        if "END cPanel-generated" in line:
            if all(_CPANEL_BLOCK_LINE.match(x) for x in cur):
                kept.append("\n".join(cur))
            else:
                dropped += 1
            cur = None
    if cur is not None:
        dropped += 1                    # a BEGIN with no END: not something cPanel wrote
    return kept, dropped


# "wp rewrite flush --hard" only writes WordPress' .htaccess rules when PHP reports mod_rewrite, which
# it does not under LiteSpeed / CGI - the flush then quietly wrote nothing and pretty links gave 404.
WP_HTACCESS_FLUSH = "eval " + shq('require_once ABSPATH . "wp-admin/includes/misc.php"; '
                                  'add_filter("got_rewrite", "__return_true"); flush_rewrite_rules(true);')


def site_http_code(remote, server, domain, path="/"):
    """HTTP status of a site as its own server answers it. Asked on the server's public IP: through
    127.0.0.1 LiteSpeed can answer from its default vhost, so a broken site looked fine."""
    import socket
    host = (server or {}).get("host", "").strip()
    try:
        ip = host if re.fullmatch(r"[0-9.]+", host) else socket.gethostbyname(host)
    except OSError:
        ip = ""
    target = (f"--resolve {shq(f'{domain}:80:{ip}')} {shq(f'http://{domain}{path}')}" if ip else
              f"-H {shq('Host: ' + domain)} {shq(f'http://127.0.0.1{path}')}")
    code = "000"
    for _attempt in range(3):
        _rc, out, _e = remote.run(f"curl -s -o /dev/null -w '%{{http_code}}' -m 30 {target}", timeout=90)
        code = (out.strip() or "000")[-3:]
        if code.isdigit() and 0 < int(code) < 500:
            return code
        time.sleep(5)
    return code


def vhost_php_version(remote, domain):
    """The ea-phpXX WHM runs this site on ("" when unknown)."""
    _rc, out, _e = remote.run("whmapi1 php_get_vhost_versions --output=json 2>/dev/null", timeout=120)
    try:
        rows = (json.loads(out or "{}").get("data") or {}).get("versions") or []
    except ValueError:
        return ""
    return next((r.get("version", "") for r in rows if str(r.get("vhost", "")).lower() == domain.lower()), "")


def php_runs_wordpress(remote, ver):
    """Whether this server's ea-phpXX has mysqli - without it WordPress stops with "Requirements Not Met"."""
    _rc, out, _e = remote.run(
        f"for b in /opt/cpanel/{shq(ver)}/root/usr/bin/php /opt/cpanel/{shq(ver)}/root/usr/bin/lsphp; do "
        f"[ -x $b ] && $b -m 2>/dev/null | grep -qix mysqli && echo HAS_MYSQLI && break; done", timeout=60)
    return "HAS_MYSQLI" in out


def cpanel_handler_version(blocks):
    """The ea-phpXX package an .htaccess handler block selects, or ""."""
    m = re.search(r"AddHandler\s+application/x-httpd-(ea-php\d+)", blocks or "")
    return m.group(1) if m else ""
STALL_MINUTES = 20       # default; override with the "stall_minutes" option

STEPS = [
    ("prepare", "Read site & config"),
    ("backup", "Backup home dir + database (old server)"),
    ("extract", "Extract backup: wp-content + wp-config values"),
    ("strip", "Keep plugins/active theme/year uploads (moved out, never deleted)"),
    ("media", "Uploads: move unused images out, delete empty folders"),
    ("virus", "Virus / malware scan of wp-content"),
    ("zip", "Package wp-content into one zip"),
    ("sqlclean", "Clean the database dump (cache + orphan tables/rows)"),
    ("sqlvirus", "Virus / malware scan of the cleaned database"),
    ("provision", "Create account & database"),
    ("transfer", "Bring wp-content.zip + cleaned SQL over, unzip into public_html"),
    ("import", "Import the cleaned database"),
    ("core", "Install fresh WordPress"),
    ("config", "Write wp-config.php"),
    ("verify", "Verify (WP Toolkit + WP-CLI)"),
    ("deactivate", "Deactivate all plugins"),
    ("cleanup", "Delete scratch on both servers"),
    ("secure", "Apply the WP Toolkit security measures"),
]
STEP_LABELS = {k: v for k, v in STEPS}
# a failure here never invalidates a migration that is otherwise complete
OPTIONAL_STEPS = {"cleanup"}


def mysql_host_args(db_host):
    """WordPress accepts "localhost:3306" in DB_HOST; the mysql client does not
    - it reads the whole string as a hostname and fails with "Unknown server
    host". Split it so a test uses the same server WordPress will."""
    host = (db_host or "localhost").strip()
    if host.startswith("/"):                      # a socket path
        return f"--socket={shq(host)}"
    if host.count(":") == 1:
        name, _, port = host.partition(":")
        if port.isdigit():
            return f"-h {shq(name)} -P {shq(port)}"
    return f"-h {shq(host)}"


def _set_wp_constant(text, const, value):
    """Set a define() in wp-config.php, replacing any existing one."""
    pat = r"define\s*\(\s*['\"]" + re.escape(const) + r"['\"]"
    line = f"define( '{const}', {value} );"
    if re.search(pat, text):
        return re.sub(pat + r"\s*,[^)]*\)\s*;", line, text, count=1)
    block = f"\n/* Security measure - WP Migration & Cleanup tool */\n{line}\n"
    m = re.search(r"^[ \t]*\$table_prefix\s*=.*$", text, re.M)
    return (text[:m.end()] + "\n" + block + text[m.end():]) if m else text.rstrip() + "\n" + block


class SiteFailure(Exception):
    def __init__(self, message, hint=""):
        super().__init__(message)
        self.hint = hint


# --------------------------------------------------------------------------
# Where a server stands before anything runs on it (read-only)
# --------------------------------------------------------------------------
GB = 1024 ** 3
DISK_WARN_PCT, DISK_WARN_FREE = 85, 20 * GB
DISK_STOP_PCT, DISK_STOP_FREE = 97, 5 * GB


def server_health(remote):
    """Load, disk and memory of one server. Reads only, and never raises."""
    try:
        rc, txt, _e = remote.run(
            "nproc 2>/dev/null; cat /proc/loadavg; "
            "df -P -B1 / /home 2>/dev/null | tail -n +2; free -b 2>/dev/null | sed -n 2p",
            timeout=60)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    h = {"ok": True, "cores": 1, "load": None, "disks": [], "mem": None}
    seen = set()
    for raw in txt.splitlines():
        p = raw.split()
        if not p:
            continue
        try:
            if len(p) == 1 and p[0].isdigit():
                h["cores"] = max(1, int(p[0]))
            elif len(p) >= 5 and "/" in p[3] and "." in p[0]:
                h["load"] = (float(p[0]), float(p[1]), float(p[2]))
            elif len(p) >= 6 and p[4].endswith("%"):
                if p[0] in seen:             # / and /home on the same device
                    continue
                seen.add(p[0])
                h["disks"].append({"mount": p[5], "total": int(p[1]), "used": int(p[2]),
                                   "avail": int(p[3]), "pct": int(p[4].rstrip("%"))})
            elif p[0] == "Mem:" and len(p) >= 7:
                h["mem"] = {"total": int(p[1]), "avail": int(p[6])}
        except (ValueError, IndexError):
            continue
    return h


def health_lines(label, h):
    """The report as (level, text) lines, ready for the console."""
    if not h.get("ok"):
        return [("WARN", f"{label}: could not read load and disk ({h.get('error', '?')})")]
    out = []
    if h.get("load"):
        l1, l5, l15 = h["load"]
        busy = l1 / h["cores"]
        out.append(("WARN" if busy > 1.5 else "INFO",
                    f"{label}: load average {l1:.2f} / {l5:.2f} / {l15:.2f} on {h['cores']} core(s)"
                    + (" - already busy" if busy > 1.5 else "")))
    for d in h["disks"]:
        lvl = ("ERROR" if d["pct"] >= DISK_STOP_PCT or d["avail"] < DISK_STOP_FREE else
               "WARN" if d["pct"] >= DISK_WARN_PCT or d["avail"] < DISK_WARN_FREE else "INFO")
        out.append((lvl, f"{label}: disk {d['mount']} {ce.human(d['used'])} used of "
                         f"{ce.human(d['total'])} ({d['pct']}%), {ce.human(d['avail'])} free"
                         + (" - almost full" if lvl == "ERROR" else
                            " - getting full" if lvl == "WARN" else "")))
    if h.get("mem"):
        out.append(("INFO", f"{label}: memory {ce.human(h['mem']['avail'])} available "
                            f"of {ce.human(h['mem']['total'])}"))
    return out


def health_blocker(h):
    """Why a run must not start here, or "" when it can."""
    for d in (h.get("disks") or []):
        if d["pct"] >= DISK_STOP_PCT or d["avail"] < DISK_STOP_FREE:
            return (f"disk {d['mount']} is {d['pct']}% full with only "
                    f"{ce.human(d['avail'])} free")
    return ""


# --------------------------------------------------------------------------
# One-time SSH trust so the new server can pull straight from the old one
# --------------------------------------------------------------------------

class TransferLink:
    """Temporary key pair: destination -> source, removed when the run ends."""

    def __init__(self, src_remote, dest_remote, src_host, src_ssh_port=22, log=None):
        self.src = src_remote
        self.dest = dest_remote
        self.src_host = src_host
        self.src_port = int(src_ssh_port or 22)
        # who the new server logs into the old one as, and where each side
        # keeps its half of the temporary key
        self.src_user = ssh_login(src_remote.server)
        self.src_keys = authorized_keys(src_remote.server)
        self.key = key_path(dest_remote.server, src_host)
        self.marker = key_marker((dest_remote.server or {}).get("host", ""))
        self.log = log or (lambda m, l="INFO": None)
        self.opened = False
        self._lock = threading.Lock()

    def _generate(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
        key = ed25519.Ed25519PrivateKey.generate()
        priv = key.private_bytes(serialization.Encoding.PEM,
                                 serialization.PrivateFormat.OpenSSH,
                                 serialization.NoEncryption()).decode()
        pub = key.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                            serialization.PublicFormat.OpenSSH).decode()
        return priv, pub

    def open(self):
        with self._lock:
            if self.opened:
                return
            priv, pub = self._generate()
            entry = f"{pub.strip()} {self.marker}"
            ks = shq(self.src_keys)
            kd = shq(os.path.dirname(self.src_keys))
            self.src.run(f"mkdir -p {kd} && chmod 700 {kd} && touch {ks} && chmod 600 {ks}",
                         timeout=60, check=True)
            self.src.run(f"sed -i '/{self.marker}$/d' {ks}; "
                         f"printf '%s\\n' {shq(entry)} >> {ks}", timeout=60, check=True)
            self.dest.write_file(self.key, priv if priv.endswith("\n") else priv + "\n",
                                 mode=0o600)
            rc, out, err = self.dest.run(f"ssh -i {shq(self.key)} -o BatchMode=yes "
                                         f"-o StrictHostKeyChecking=no "
                                         f"-o UserKnownHostsFile=/dev/null -o ConnectTimeout=15 "
                                         f"-p {self.src_port} {self.src_login} 'echo WPMIG_LINK_OK'",
                                         timeout=120)
            if "WPMIG_LINK_OK" not in out:
                raise SiteFailure(
                    f"The new server could not reach the old server over SSH: {(err or out).strip()[:200]}",
                    "Check that port 22 of the old server accepts connections from the new server's IP "
                    "(firewall / CSF).")
            self.opened = True
            self.log(f"Direct server-to-server link ready ({self.dest.label} -> {self.src_host})", "SUCCESS")

    @property
    def ssh_cmd(self):
        return (f"ssh -i {self.key} -o BatchMode=yes -o StrictHostKeyChecking=no "
                f"-o UserKnownHostsFile=/dev/null -o ConnectTimeout=20 -p {self.src_port}")

    @property
    def src_login(self):
        """"user@host" for the old server, as the new server addresses it."""
        return f"{self.src_user}@{self.src_host}"

    def close(self):
        with self._lock:
            if not self.opened:
                return
            try:
                self.src.run(f"sed -i '/{self.marker}$/d' {shq(self.src_keys)}", timeout=60)
            except Exception:
                pass
            try:
                self.dest.run(f"rm -f {shq(self.key)}", timeout=60)
            except Exception:
                pass
            self.opened = False
            self.log("Temporary server-to-server key removed from both servers.", "INFO")


# --------------------------------------------------------------------------
# Standing session (the Connect / Disconnect button in the form)
# --------------------------------------------------------------------------
# While a session is open the temporary key lives on both servers and
# migrations can move files between them. Closing it wipes the key, so nothing
# can travel from the old server to the new one any more.

_SESSIONS = {}
_SESSIONS_LOCK = threading.Lock()


def _session_key(src_server, dest_server):
    return ((src_server or {}).get("host", ""), (dest_server or {}).get("host", ""))


def get_session(src_server, dest_server):
    with _SESSIONS_LOCK:
        return _SESSIONS.get(_session_key(src_server, dest_server))


def session_active(src_server, dest_server, holder=None):
    """holder given: is THIS holder (a user or a run) using the link; else: is the link open at all."""
    sess = get_session(src_server, dest_server)
    return bool(sess) and (holder is None or holder in sess["holders"])


def session_status(src_server, dest_server, holder=None):
    sess = get_session(src_server, dest_server)
    if not sess or (holder is not None and holder not in sess["holders"]):
        return {"connected": False}
    return {"connected": True,
            "source": sess["src_name"], "destination": sess["dest_name"],
            "seconds": int(time.time() - sess["opened_at"])}


def _notify(src_server, dest_server, opened):
    if ON_LINK:
        try:
            ON_LINK("wpmig", (src_server or {}).get("host", ""), (dest_server or {}).get("host", ""), opened)
        except Exception:
            pass


def open_session(src_server, dest_server, log=None, holder="user:-"):
    """Put the one-time key on both servers and leave it there until the last holder lets go.
    Several users (and their runs) share one link per server pair; each one only adds a hold."""
    log = log or (lambda m, l="INFO": None)
    src_host, dest_host = _session_key(src_server, dest_server)
    if not src_host or not dest_host:
        return False, "Select both the old and the new server first."
    if src_host == dest_host:
        return False, "The old and the new server cannot be the same."
    if hold_session(src_server, dest_server, holder):
        return True, (f"Connected: {src_server.get('name') or src_host} -> "
                      f"{dest_server.get('name') or dest_host}. Migrations can run while this stays open.")

    src = Remote(src_server, log, "old server")
    dest = Remote(dest_server, log, "new server")
    try:
        src.connect()
        dest.connect()
        link = TransferLink(src, dest, src_host, src_server.get("ssh_port", 22), log)
        link.open()
    except SiteFailure as e:
        src.close()
        dest.close()
        return False, str(e)
    except Exception as e:
        src.close()
        dest.close()
        return False, f"{type(e).__name__}: {e}"

    with _SESSIONS_LOCK:
        other = _SESSIONS.get(_session_key(src_server, dest_server))
        if other:                      # someone else opened the same pair meanwhile: join theirs
            other["holders"][holder] = time.time()
        else:
            _SESSIONS[_session_key(src_server, dest_server)] = {
                "link": link, "src": src, "dest": dest,
                "src_name": src_server.get("name") or src_host,
                "dest_name": dest_server.get("name") or dest_host,
                "opened_at": time.time(), "holders": {holder: time.time()}}
    if other:
        for c in (src, dest):
            c.close()
    else:
        _notify(src_server, dest_server, True)
    return True, (f"Connected: {src_server.get('name') or src_host} -> "
                  f"{dest_server.get('name') or dest_host}. Migrations can run while this stays open.")


def hold_session(src_server, dest_server, holder):
    """Add a hold on an open link (a run that starts, a second user connecting). False when none is open."""
    with _SESSIONS_LOCK:
        sess = _SESSIONS.get(_session_key(src_server, dest_server))
        if not sess:
            return False
        sess["holders"][holder] = time.time()
        return True


def touch_session(src_server, dest_server, holder):
    """Restart the idle clock of a hold that is still there (a user whose run just finished)."""
    with _SESSIONS_LOCK:
        sess = _SESSIONS.get(_session_key(src_server, dest_server))
        if sess and holder in sess["holders"]:
            sess["holders"][holder] = time.time()


def _close(sess, log):
    try:
        sess["link"].close()
    except Exception as e:
        log(f"Could not remove the key cleanly: {e}", "WARN")
    for side in ("src", "dest"):
        try:
            sess[side].close()
        except Exception:
            pass


def release_session(src_server, dest_server, holder, log=None):
    """Drop one hold. The key leaves the servers only when nobody (no user, no run) holds the link.
    Returns (closed, the holders that keep it open)."""
    log = log or (lambda m, l="INFO": None)
    key = _session_key(src_server, dest_server)
    with _SESSIONS_LOCK:
        sess = _SESSIONS.get(key)
        if not sess:
            return False, []
        sess["holders"].pop(holder, None)
        if sess["holders"]:
            return False, sorted(sess["holders"])
        _SESSIONS.pop(key, None)
    _close(sess, log)
    _notify(src_server, dest_server, False)
    return True, []


def close_session(src_server, dest_server, log=None, holder="user:-"):
    """Disconnect for this holder; the key is scrubbed once nobody else holds the link."""
    log = log or (lambda m, l="INFO": None)
    if get_session(src_server, dest_server):
        closed, others = release_session(src_server, dest_server, holder, log)
        if closed:
            return True, "Disconnected. The temporary key was removed from both servers."
        users = sorted(h.split(":", 1)[1] for h in others if h.startswith("user:"))
        runs = sum(1 for h in others if h.startswith("job:"))
        why = ", ".join(([f"{len(users)} other user(s)"] if users else [])
                        + ([f"{runs} running migration(s)"] if runs else []))
        return True, (f"Disconnected for you. The link stays open while {why} use it - the key is removed "
                      f"when the last one lets go.")
    # nothing registered here - scrub anyway, a crashed run may have left a key
    scrub_link(src_server, dest_server, log)
    return True, "No session was open. Both servers were scrubbed anyway."


def scrub_link(src_server, dest_server, log=None):
    """Remove this pair's temporary key from both servers (and an old-style key without a pair name)."""
    log = log or (lambda m, l="INFO": None)
    dest_host = (dest_server or {}).get("host", "")
    src_host = (src_server or {}).get("host", "")
    marker = key_marker(dest_host)
    cmds = ((src_server, "old server",
             f"sed -i '/{marker}$/d; / {KEY_MARKER}$/d' {shq(authorized_keys(src_server))}"),
            (dest_server, "new server",
             f"rm -f {shq(key_path(dest_server, src_host))} {shq(key_path(dest_server))}"))
    for server, label, cmd in cmds:
        remote = Remote(server, log, label)
        try:
            remote.run(cmd, timeout=60)
        except Exception:
            pass
        finally:
            remote.close()


def expire_sessions(log=None):
    """Users' holds end SESSION_IDLE after their last Connect / finished run (a run's own hold never
    expires while it runs). A link nobody holds any more is closed and its key scrubbed."""
    now = time.time()
    closed = []
    with _SESSIONS_LOCK:
        items = list(_SESSIONS.items())
    for key, sess in items:
        with _SESSIONS_LOCK:
            for h, t in list(sess["holders"].items()):
                if h.startswith("user:") and now - t > SESSION_IDLE:
                    sess["holders"].pop(h, None)
            if sess["holders"] or _SESSIONS.get(key) is not sess:
                continue
            _SESSIONS.pop(key, None)
        _close(sess, log or (lambda m, l="INFO": None))
        if ON_LINK:
            try:
                ON_LINK("wpmig", key[0], key[1], False)
            except Exception:
                pass
        closed.append(key)
    return closed


# --------------------------------------------------------------------------
# Per-site pipeline
# --------------------------------------------------------------------------

class SiteMigration:
    # the pipeline a subclass can replace (the same-server rebuild tool does)
    STEPS = STEPS
    LABELS = STEP_LABELS
    OPTIONAL_STEPS = OPTIONAL_STEPS

    def __init__(self, domain, ctx):
        self.domain = normalize_domain(domain)
        self.ctx = ctx                      # BulkMigration
        self.o = ctx.options
        self.state = {"domain": self.domain, "steps": {}, "old": {}, "new": {}}
        self.report = {}

    # -- helpers ---------------------------------------------------------
    def log(self, msg, level="INFO"):
        self.ctx.log(f"[{self.domain}] {msg}", level)

    def disk_need(self, home_bytes):
        """(room for the archive, room for the unpacked copy) a backup needs."""
        return int(home_bytes * 0.7), int(home_bytes * 0.6)

    def on_failure(self, key, error):
        """Called once when a step that must not fail has failed. The rebuild
        tool puts the old site back here."""

    def row(self, step, status, detail="", extra=None):
        data = {"domain": self.domain, "step": self.LABELS.get(step, step), "key": step,
                "status": status, "detail": detail,
                "user": self.state["old"].get("cpanel_user", ""),
                "new_user": self.state["new"].get("cpanel_user", "")}
        if extra:
            data.update(extra)
        self.ctx.row(data)

    def run(self):
        tracker = getattr(self.ctx, "work_tracker", None)
        with tracker.scope(self.domain) if tracker else work_progress.bind(None):
            return self._run_with_progress()

    def _run_with_progress(self):
        started = time.time()
        for i, (key, label) in enumerate(self.STEPS, 1):
            if self.ctx.stopped():
                self.row(key, "STOPPED", "Aborted by the user")
                return False
            self.row(key, "RUNNING", f"{i}/{len(self.STEPS)} {label}")
            t0 = time.time()
            optional = key in self.OPTIONAL_STEPS
            try:
                with work_progress.span(key):
                    detail = getattr(self, f"step_{key}")() or "done"
            except SiteFailure as e:
                if optional:
                    self.log(f"{label} could not finish ({e}) - the migration itself is done.", "WARN")
                    self.state["steps"][key] = {"status": "WARN", "detail": str(e)}
                    continue
                self.state["steps"][key] = {"status": "FAILED", "detail": str(e)}
                self.row(key, "FAILED", str(e), {"hint": getattr(e, "hint", ""),
                                                 "seconds": round(time.time() - started, 1)})
                self.log(f"{label} failed: {e}", "ERROR")
                self.on_failure(key, e)
                self.ctx.finish_site(self, False)
                return False
            except Exception as e:
                if optional:
                    self.log(f"{label} could not finish ({type(e).__name__}: {e}) - "
                             f"the migration itself is done.", "WARN")
                    self.state["steps"][key] = {"status": "WARN", "detail": f"{type(e).__name__}: {e}"}
                    continue
                self.state["steps"][key] = {"status": "FAILED", "detail": f"{type(e).__name__}: {e}"}
                self.row(key, "FAILED", f"{type(e).__name__}: {e}",
                         {"seconds": round(time.time() - started, 1)})
                self.log(f"{label} crashed: {type(e).__name__}: {e}", "ERROR")
                self.on_failure(key, e)
                self.ctx.finish_site(self, False)
                return False
            self.state["steps"][key] = {"status": "SUCCESS", "detail": detail,
                                        "seconds": round(time.time() - t0, 1)}
            self.log(f"{label}: {detail}", "SUCCESS")
        self.row("cleanup", "SUCCESS", self.summary(), {"seconds": round(time.time() - started, 1)})
        self.ctx.finish_site(self, True)
        return True

    def summary(self):
        new = self.state["new"]
        old = self.state["old"]
        sql = self.report.get("sql", {}) or {}
        # nothing is deleted - the strip step moves extras to removed/ and the
        # media step moves dead uploads to removed/images, so that is the total
        moved = int(old.get("moved_bytes") or 0) + int(old.get("unused_bytes") or 0)
        return (f"{new.get('cpanel_user', '')} | {new.get('tables', '?')} tables | "
                f"moved out {ce.human(moved)} files, "
                f"{len(sql.get('dropped', []))} tables dropped | "
                f"{len(new.get('plugins_deactivated') or [])} plugins deactivated")

    # -- steps -----------------------------------------------------------
    def stall_seconds(self):
        """How long a growing file may sit still before it counts as dead."""
        try:
            return max(60, int(self.o.get("stall_minutes") or STALL_MINUTES) * 60)
        except (TypeError, ValueError):
            return STALL_MINUTES * 60

    def step_prepare(self):
        src = self.ctx.src_conn()
        host, token, port = self.ctx.src_api
        acct, _all = wme.find_account(host, token, self.domain, port=port)
        if not acct:
            raise SiteFailure(f"No cPanel account found for {self.domain} on the old server.")
        user = acct["user"]
        docroot, _u = wme.domain_docroot(host, token, self.domain, port=port)
        docroot = docroot or f"/home/{user}/public_html"
        if not src.exists(f"{docroot}/wp-config.php"):
            raise SiteFailure(f"wp-config.php not found in {docroot} - this is not a WordPress site.")
        self.state["old"].update({"cpanel_user": user, "docroot": docroot})
        return f"{user} @ {docroot}"

    def step_backup(self):
        """The two artefacts cPanel's own buttons produce - "Download a Home
        Directory Backup" and phpMyAdmin's Quick export - built on the old
        server and left there. Nothing is downloaded to this machine."""
        import paramiko
        src = self.ctx.src_conn()
        user = self.state["old"]["cpanel_user"]
        docroot = self.state["old"]["docroot"]
        home = f"/home/{user}"

        cfg = ce.parse_wp_config(src.read_file(f"{docroot}/wp-config.php"))
        db_name = cfg.get("DB_NAME", "")
        charset = cfg.get("DB_CHARSET") or "utf8mb4"
        if not db_name:
            raise SiteFailure("wp-config.php carries no DB_NAME.")
        self.log(f"Database: {db_name} (charset {charset}, "
                 f"prefix {cfg.get('table_prefix', '?')})", "INFO")

        rc, out, _e = src.run(f"du -sb {shq(home)} | cut -f1; df -h /home | tail -1")
        lines = [x for x in out.splitlines() if x.strip()]
        home_bytes = int(lines[0]) if lines and lines[0].strip().isdigit() else 0
        self.log(f"Home directory: {ce.human(home_bytes)} - disk: "
                 f"{lines[1].strip() if len(lines) > 1 else '?'}", "INFO")
        need_home, need_scratch = self.disk_need(home_bytes)
        room, dev, left = self.ctx.disk_reserve(self.domain, src, need_home, need_scratch)
        if not room:
            raise SiteFailure(
                f"Not enough free disk space on the old server for {ce.human(home_bytes)} of "
                f"backup plus its unpacked copy ({dev}: only {ce.human(max(left, 0))} left after "
                f"the other sites' share).",
                "Purge the old backups and scratch folders, or turn Auto cleanup on, then run "
                "this site again.")

        # ---- 1. home directory backup -----------------------------------
        stamp = datetime.now().strftime("%m.%d.%Y_%H-%M-%S")
        tar_path = f"{home}/backup-{stamp}_{user}.tar.gz"
        rc_file = f"{ssh_home(self.ctx.src_server)}/.wpmig-tar-{user}.rc"
        self.log(f"Building the home directory backup on the server -> {tar_path}", "INFO")
        t0 = time.time()
        src.run(f"rm -f {shq(rc_file)}", timeout=60)
        # detached, so the console can watch the archive grow instead of
        # sitting on one long command with nothing to show
        inner = (f"tar --exclude={shq(user + '/backup-*.tar.gz')} "
                 f"--exclude={shq(user + '/*.sql')} --warning=no-file-changed "
                 f"-czf {shq(tar_path)} {shq(user)}; echo $? > {shq(rc_file)}")
        # anything that goes wrong from here until the archive is verified
        # leaves an unfinished backup-*.tar.gz behind, so it is taken back out
        try:
            # the cd goes inside: `cd /home && setsid ... &` backgrounds the whole
            # list in a subshell that keeps the SSH channel open until tar ends,
            # so a big site timed out here and the retry started a second tar on
            # the same archive - hence also no retry
            src.run(f"setsid nohup sh -c {shq('cd /home && ' + inner)} </dev/null >/dev/null 2>&1 &",
                    timeout=120, retry_on_drop=False)

            last_seen, tar_rc = -1, "?"
            link_down = 0
            last_change = time.time()
            while True:
                if self.ctx.stopped():
                    raise SiteFailure("Backup aborted by the user.")
                time.sleep(3 if not link_down else min(30, 3 * link_down))
                try:
                    rc, out, _e = src.run(f"stat -c %s {shq(tar_path)} 2>/dev/null || echo 0; "
                                          f"cat {shq(rc_file)} 2>/dev/null || echo RUNNING",
                                          timeout=60)
                except (RemoteError, EOFError, OSError, paramiko.SSHException) as e:
                    # the tar runs detached on the server and does not care that
                    # this link dropped - reconnect and keep watching; only the
                    # stall rule below decides that it is over
                    if not link_down:
                        self.log(f"  lost the SSH link while watching the archive "
                                 f"({type(e).__name__}: {e}) - tar keeps running on the "
                                 f"server, reconnecting...", "WARN")
                    link_down += 1
                    src.close()
                    if time.time() - last_change > self.stall_seconds():
                        raise SiteFailure(
                            f"No word from the old server for {self.stall_seconds() // 60} "
                            f"minutes while the archive was at {ce.human(max(last_seen, 0))} "
                            f"({type(e).__name__}).",
                            "The SSH link to the old server keeps dropping - check it, "
                            "then run the site again.")
                    continue
                if link_down:
                    self.log(f"  SSH link back after {link_down} failed poll(s) - "
                             f"still watching the archive.", "INFO")
                    link_down = 0
                parts = [x.strip() for x in out.splitlines() if x.strip()]
                size = int(parts[0]) if parts and parts[0].isdigit() else 0
                state = parts[1] if len(parts) > 1 else "RUNNING"
                if size != last_seen:
                    # Compressed output size is not a percentage of input work.
                    self.log(f"  archive written: {ce.human(size)}", "INFO")
                    last_seen, last_change = size, time.time()
                if state != "RUNNING":
                    tar_rc = state
                    break
                # no clock limit - a 20 GB site just takes longer. Only a dead tar
                # (nothing written for STALL_MINUTES) ends the wait.
                if time.time() - last_change > self.stall_seconds():
                    raise SiteFailure(
                        f"The archive stopped growing for {self.stall_seconds() // 60} minutes at "
                        f"{ce.human(last_seen)} - tar looks dead.",
                        "Check disk space and the load on the old server.")

            src.run(f"rm -f {shq(rc_file)}", timeout=60)
            rc, out, _e = src.run(f"chown {shq(user)}:{shq(user)} {shq(tar_path)}; "
                                  f"stat -c %s {shq(tar_path)}; "
                                  f"tar -tzf {shq(tar_path)} >/dev/null 2>&1 && echo OK || echo BAD; "
                                  f"tar -tzf {shq(tar_path)} | wc -l", timeout=1800)
            parts = [x.strip() for x in out.splitlines() if x.strip()]
            tar_bytes = int(parts[0]) if parts and parts[0].isdigit() else 0
            verdict = parts[1] if len(parts) > 1 else "BAD"
            entries = parts[2] if len(parts) > 2 else "?"
            # tar returns 1 when a file changed while it was read - normal on a live
            # site, so the integrity check above is what actually decides
            if verdict != "OK":
                raise SiteFailure(f"The archive failed its integrity check ({tar_path}).")
            if str(tar_rc) not in ("0", "1"):
                raise SiteFailure(f"tar exited with {tar_rc}.")
            if str(tar_rc) == "1":
                self.log("tar reported a file changed while reading (normal on a live site); "
                         "the archive still passed its integrity check.", "WARN")
        except BaseException:
            self._drop_partial_tar(src, tar_path, rc_file)
            raise
        self.log(f"Home directory backup ready: {os.path.basename(tar_path)} - "
                 f"{ce.human(tar_bytes)} - {entries} entries", "SUCCESS")

        # ---- 2. database export (phpMyAdmin "Quick") --------------------
        sql_path = f"{home}/{db_name}.sql"
        self.log(f"Exporting {db_name} with the Quick preset -> {sql_path}", "INFO")
        rc, out, err = src.run(
            f"{wme.LOW_PRIORITY_DUMP} --default-character-set={shq(charset)} {shq(db_name)} > {shq(sql_path)} "
            f"2>/tmp/.wpmig_dumperr; echo RC=$?; head -c 300 /tmp/.wpmig_dumperr",
            timeout=3600, retry_on_drop=False)
        dump_rc = next((l.split("=", 1)[1].strip() for l in out.splitlines()
                        if l.startswith("RC=")), "?")
        if dump_rc != "0":
            tail = "\n".join(l for l in out.splitlines() if not l.startswith("RC="))
            raise SiteFailure(f"mysqldump failed (rc={dump_rc}): {(tail or err).strip()[:250]}")
        rc, out, _e = src.run(f"chown {shq(user)}:{shq(user)} {shq(sql_path)}; "
                              f"stat -c %s {shq(sql_path)}; "
                              f"grep -c '^CREATE TABLE' {shq(sql_path)}; "
                              f"tail -1 {shq(sql_path)}", timeout=600)
        parts = [x.strip() for x in out.splitlines() if x.strip()]
        sql_bytes = int(parts[0]) if parts and parts[0].isdigit() else 0
        tables = parts[1] if len(parts) > 1 else "?"
        if "Dump completed" not in (parts[2] if len(parts) > 2 else ""):
            raise SiteFailure("The dump has no 'Dump completed' marker - it is truncated.")
        self.log(f"Database export ready: {os.path.basename(sql_path)} - "
                 f"{ce.human(sql_bytes)} - {tables} tables", "SUCCESS")

        self.state["old"].update({"backup_tar": tar_path, "backup_sql": sql_path,
                                  "backup_bytes": tar_bytes + sql_bytes,
                                  "backup_entries": entries, "backup_tables": tables})
        return (f"{ce.human(tar_bytes)} home backup ({entries} entries) + "
                f"{ce.human(sql_bytes)} database ({tables} tables), both kept on the old server")

    def _drop_partial_tar(self, src, tar_path, rc_file):
        """Stop a detached tar and delete its half-written archive. Best effort:
        the SSH link may be the very thing that failed."""
        # anchored on the command line, so it matches tar and its `sh -c tar ...`
        # wrapper but not the shell running this pkill
        pat = "^(sh -c )?tar .*" + tar_path.replace(".", "[.]")
        try:
            src.run(f"pkill -f {shq(pat)}; sleep 2; pkill -9 -f {shq(pat)}; "
                    f"rm -f {shq(tar_path)} {shq(rc_file)}", timeout=90)
            self.log(f"Unfinished archive removed from the old server: {tar_path}", "WARN")
        except Exception as e:
            self.log(f"Could not remove the unfinished archive {tar_path} "
                     f"({type(e).__name__}: {e}) - delete it by hand.", "WARN")

    def _drop_partial_extract(self, src, extract_root, rc_file):
        """Stop a detached untar and remove its half-written folder. Best effort:
        the SSH link may be the very thing that failed."""
        # the trailing space ends the folder name: "sixtydigital" must not also
        # match the extraction of "sixtydigitalacom" running next to it
        pat = "^(sh -c )?tar -xzf .* -C " + extract_root.replace(".", "[.]") + " "
        try:
            src.run(f"pkill -f {shq(pat)}; sleep 2; pkill -9 -f {shq(pat)}; "
                    f"rm -rf {shq(extract_root)}; rm -f {shq(rc_file)}", timeout=120)
            self.log(f"Unfinished extraction removed from the old server: {extract_root}", "WARN")
        except Exception as e:
            self.log(f"Could not remove the unfinished extraction {extract_root} "
                     f"({type(e).__name__}: {e}) - delete it by hand.", "WARN")

    def step_extract(self):
        """Unpack the home-directory backup and take the only two things the
        new site needs from it: wp-content, and the three wp-config values that
        carry over (DB_HOST, DB_CHARSET, table_prefix). Everything else in the
        archive is the old server's business and stays there."""
        src = self.ctx.src_conn()
        user = self.state["old"]["cpanel_user"]
        docroot = self.state["old"]["docroot"]
        tar_path = self.state["old"].get("backup_tar", "")

        if not tar_path or not src.exists(tar_path):
            rc, out, _e = src.run(f"ls -1t /home/{shq(user)}/backup-*.tar.gz 2>/dev/null | head -1")
            tar_path = out.strip().splitlines()[0].strip() if out.strip() else ""
            if not tar_path:
                raise SiteFailure("No home-directory backup found to extract.",
                                  "The backup step has to run before this one.")
            self.log(f"Using the newest archive on the server: {tar_path}", "INFO")

        # paths as they are stored inside the archive (tar was made from /home)
        inside = docroot[len("/home/"):].rstrip("/") if docroot.startswith("/home/") else docroot
        want_content = f"{inside}/wp-content"
        want_config = f"{inside}/wp-config.php"
        extract_root = f"{extract_dir(self.ctx.src_server)}/{user}"

        rc, out, _e = src.run(f"stat -c %s {shq(tar_path)}")
        tar_bytes = int(out.strip()) if out.strip().isdigit() else 0
        self.log(f"Extracting {os.path.basename(tar_path)} ({ce.human(tar_bytes)}) "
                 f"-> {extract_root}", "INFO")
        self.log(f"Taking only {want_content} and {want_config} from it.", "INFO")

        src.run(f"rm -rf {shq(extract_root)} && mkdir -p {shq(extract_root)} "
                f"&& chmod 700 {shq(extract_root)}", timeout=600, check=True)

        import paramiko
        rc_file = f"{ssh_home(self.ctx.src_server)}/.wpmig-untar-{user}.rc"
        src.run(f"rm -f {shq(rc_file)}", timeout=60)
        inner = (f"tar -xzf {shq(tar_path)} -C {shq(extract_root)} "
                 f"{shq(want_content)} {shq(want_config)}; echo $? > {shq(rc_file)}")
        # anything that goes wrong until the archive is unpacked leaves a half
        # extraction behind, so it is taken back out
        try:
            src.run(f"setsid nohup sh -c {shq(inner)} </dev/null >/dev/null 2>&1 &",
                    timeout=120, retry_on_drop=False)

            t0 = time.time()
            last_seen, untar_rc = -1, "?"
            link_down = 0
            last_change = time.time()
            while True:
                if self.ctx.stopped():
                    raise SiteFailure("Extraction aborted by the user.")
                time.sleep(3 if not link_down else min(30, 3 * link_down))
                try:
                    rc, out, _e = src.run(f"du -sb {shq(extract_root)} 2>/dev/null | cut -f1; "
                                          f"cat {shq(rc_file)} 2>/dev/null || echo RUNNING",
                                          timeout=60)
                except (RemoteError, EOFError, OSError, paramiko.SSHException) as e:
                    # tar runs detached on the server and does not care that this
                    # link dropped - reconnect and keep watching; only the stall
                    # rule below decides that it is over
                    if not link_down:
                        self.log(f"  lost the SSH link while watching the extraction "
                                 f"({type(e).__name__}: {e}) - tar keeps running on the "
                                 f"server, reconnecting...", "WARN")
                    link_down += 1
                    src.close()
                    if time.time() - last_change > self.stall_seconds():
                        raise SiteFailure(
                            f"No word from the old server for {self.stall_seconds() // 60} "
                            f"minutes while the extraction was at {ce.human(max(last_seen, 0))} "
                            f"({type(e).__name__}).",
                            "The SSH link to the old server keeps dropping - check it, "
                            "then run the site again.")
                    continue
                if link_down:
                    self.log(f"  SSH link back after {link_down} failed poll(s) - "
                             f"still watching the extraction.", "INFO")
                    link_down = 0
                parts = [x.strip() for x in out.splitlines() if x.strip()]
                size = int(parts[0]) if parts and parts[0].isdigit() else 0
                state = parts[1] if len(parts) > 1 else "RUNNING"
                if size != last_seen:
                    self.log(f"  extracted: {ce.human(size)}", "INFO")
                    last_seen, last_change = size, time.time()
                if state != "RUNNING":
                    untar_rc = state
                    break
                # same rule as the backup: size never decides, only a stall does
                if time.time() - last_change > self.stall_seconds():
                    raise SiteFailure(
                        f"The extraction stopped growing for {self.stall_seconds() // 60} minutes at "
                        f"{ce.human(last_seen)}.",
                        "Check disk space on the old server.")
            src.run(f"rm -f {shq(rc_file)}", timeout=60)
            if str(untar_rc) != "0":
                raise SiteFailure(f"tar could not unpack the archive (exit {untar_rc}).")
        except BaseException:
            self._drop_partial_extract(src, extract_root, rc_file)
            raise
        self.ctx.disk_release(self.domain)       # everything big has been written

        # ---- what came out of the archive -------------------------------
        content_dir = f"{extract_root}/{want_content}"
        config_file = f"{extract_root}/{want_config}"
        rc, out, _e = src.run(
            f"for d in plugins themes uploads; do test -d {shq(content_dir)}/$d "
            f"&& echo OK_$d || echo MISS_$d; done; "
            f"test -f {shq(config_file)} && echo OK_config || echo MISS_config; "
            f"du -sb {shq(content_dir)} 2>/dev/null | cut -f1; "
            f"find {shq(content_dir)} | wc -l", timeout=1800)
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        missing = [x[5:] for x in lines if x.startswith("MISS_")]
        if missing:
            raise SiteFailure(f"The archive is missing {', '.join(missing)} under {want_content}.")
        nums = [x for x in lines if x.isdigit()]
        content_bytes = int(nums[0]) if nums else 0
        entries = nums[1] if len(nums) > 1 else "?"
        self.log(f"wp-content extracted: {ce.human(content_bytes)} - {entries} entries "
                 f"(plugins, themes, uploads all present)", "SUCCESS")

        # ---- the three values that carry over ---------------------------
        cfg = ce.parse_wp_config(src.read_file(config_file))
        keep = {"DB_HOST": cfg.get("DB_HOST") or "localhost",
                "DB_CHARSET": cfg.get("DB_CHARSET") or "utf8mb4",
                "table_prefix": cfg.get("table_prefix") or "wp_"}
        for k, v in keep.items():
            self.log(f"  wp-config -> {k} = {v}", "SUCCESS")
        self.log("Nothing else is taken from the old wp-config: the new DB name, user "
                 "and password come from the new server, and the salts are fresh.", "INFO")

        self.state["old"].update({
            "extract_root": extract_root,
            "extract_content": content_dir,
            "extract_config": config_file,
            "extract_bytes": content_bytes,
            "db_name": cfg.get("DB_NAME", ""),
            "keep_values": keep,
            "prefix": keep["table_prefix"],
        })
        return (f"wp-content {ce.human(content_bytes)} ({entries} entries) + "
                f"DB_HOST={keep['DB_HOST']}, DB_CHARSET={keep['DB_CHARSET']}, "
                f"table_prefix={keep['table_prefix']}")

    def step_strip(self):
        """Reduce the extracted wp-content to what the new site actually needs.

        Nothing is ever deleted here: everything that goes is *moved out* of
        wp-content into a sibling ``removed/`` folder, so it can be looked at
        or put back. The downloaded backup archive is not touched either."""
        src = self.ctx.src_conn()
        content = self.state["old"].get("extract_content", "")
        extract_root = self.state["old"].get("extract_root", "")
        if not content or not src.exists(content):
            raise SiteFailure("No extracted wp-content to work on.",
                              "The extract step has to run before this one.")
        moved_root = f"{extract_root}/removed"
        opts = self.ctx.clean_options()
        keep_upload_dirs = [d.lower() for d in (opts.get("uploads_keep_dirs") or ["elementor"])]

        def move_out(items, src_dir, bucket, why):
            """Move a list of names out of wp-content, never delete them."""
            if not items:
                return 0, 0
            dest = f"{moved_root}/{bucket}"
            src.run(f"mkdir -p {shq(dest)}", timeout=120, check=True)
            moved_bytes = 0
            for name in items:
                path = f"{src_dir}/{name}"
                rc, out, _e = src.run(f"du -sb {shq(path)} 2>/dev/null | cut -f1", timeout=300)
                size = int(out.strip()) if out.strip().isdigit() else 0
                rc, _o, err = src.run(f"mv -f {shq(path)} {shq(dest)}/", timeout=600)
                if rc != 0:
                    raise SiteFailure(f"Could not move {name} out of wp-content: {err.strip()[:160]}")
                moved_bytes += size
                self.log(f"  moved out ({why}): {name} - {ce.human(size)} -> removed/{bucket}/",
                         "INFO")
            return len(items), moved_bytes

        before = self.state["old"].get("extract_bytes", 0)
        total_moved = 0
        summary = []

        # ---- 1. wp-content: keep plugins, themes, uploads ---------------
        self.log(f"wp-content: keeping only {', '.join(sorted(ce.WP_CONTENT_KEEP))} "
                 f"- everything else moves out.", "INFO")
        rc, out, _e = src.run(f"ls -A {shq(content)}", timeout=300)
        entries = [x.strip() for x in out.splitlines() if x.strip()]
        extras = [x for x in entries if x.lower() not in ce.WP_CONTENT_KEEP]
        n, moved = move_out(extras, content, "wp-content", "not plugins/themes/uploads")
        total_moved += moved
        summary.append(f"{n} wp-content item(s)")
        self.log(f"wp-content: {n} item(s) moved out ({ce.human(moved)}), "
                 f"{len(entries) - n} kept.", "SUCCESS")

        # ---- 2. themes: keep the active theme (and its parent) ----------
        themes_dir = f"{content}/themes"
        db_name = self.state["old"].get("db_name", "")
        prefix = self.state["old"].get("prefix", "") or "wp_"
        active = []
        if db_name:
            rc, out, _e = src.run(
                f"mysql -N -e \"SELECT option_value FROM \\`{db_name}\\`.\\`{prefix}options\\` "
                f"WHERE option_name IN ('template','stylesheet')\" 2>/dev/null", timeout=300)
            active = [x.strip() for x in out.splitlines() if x.strip()]
        if not active:
            raise SiteFailure("Could not read the active theme from the database.",
                              "Without it the tool cannot tell which theme to keep.")
        active_low = {a.lower() for a in active}
        self.log(f"themes: active theme is {' + parent '.join(dict.fromkeys(active))} "
                 f"- every other theme moves out.", "INFO")
        rc, out, _e = src.run(f"ls -A {shq(themes_dir)} 2>/dev/null", timeout=300)
        themes = [x.strip() for x in out.splitlines() if x.strip()]
        extra_themes = [t for t in themes if t.lower() not in active_low]
        n, moved = move_out(extra_themes, themes_dir, "themes", "theme not active")
        total_moved += moved
        summary.append(f"{n} theme(s)")
        self.log(f"themes: {n} moved out ({ce.human(moved)}), "
                 f"kept {', '.join(t for t in themes if t.lower() in active_low)}.", "SUCCESS")

        # ---- 3. uploads: keep the year folders + the keep list ----------
        uploads_dir = f"{content}/uploads"
        self.log(f"uploads: keeping the YYYY year folders and {', '.join(keep_upload_dirs)} "
                 f"- everything else moves out.", "INFO")
        rc, out, _e = src.run(f"ls -A {shq(uploads_dir)} 2>/dev/null", timeout=300)
        up_entries = [x.strip() for x in out.splitlines() if x.strip()]
        def is_year(name):
            return len(name) == 4 and name.isdigit() and name.startswith(("19", "20"))
        candidates = [u for u in up_entries if not is_year(u) and u.lower() not in keep_upload_dirs]
        in_use = self._uploads_in_use(src, content) if candidates else set()
        if in_use is None:
            self.log("uploads: could not read which uploads folders the database uses - "
                     "nothing in uploads is moved out, to be safe.", "WARN")
            extra_uploads = []
        else:
            used_here = [u for u in candidates if u.lower() in in_use]
            if used_here:
                self.log(f"uploads: kept because the site uses them: {', '.join(used_here[:12])}"
                         f"{' ...' if len(used_here) > 12 else ''}", "INFO")
            extra_uploads = [u for u in candidates if u.lower() not in in_use]
        n, moved = move_out(extra_uploads, uploads_dir, "uploads", "not a year folder / keep list / used by the site")
        total_moved += moved
        summary.append(f"{n} uploads item(s)")
        kept_up = [u for u in up_entries if u not in extra_uploads]
        self.log(f"uploads: {n} moved out ({ce.human(moved)}), kept "
                 f"{len([u for u in kept_up if is_year(u)])} year folder(s) + "
                 f"{', '.join(u for u in kept_up if not is_year(u)) or 'nothing else'}.", "SUCCESS")

        # ---- what is left ------------------------------------------------
        rc, out, _e = src.run(f"du -sb {shq(content)} | cut -f1; find {shq(content)} | wc -l; "
                              f"du -sb {shq(moved_root)} 2>/dev/null | cut -f1", timeout=1800)
        nums = [x.strip() for x in out.splitlines() if x.strip().isdigit()]
        after = int(nums[0]) if nums else 0
        after_entries = nums[1] if len(nums) > 1 else "?"
        moved_total = int(nums[2]) if len(nums) > 2 else total_moved

        self.log(f"wp-content is now {ce.human(before)} -> {ce.human(after)} "
                 f"({after_entries} entries).", "SUCCESS")
        self.log(f"{ce.human(moved_total)} was moved to {moved_root} - nothing was deleted, "
                 f"and the backup archive is untouched.", "SUCCESS")

        self.state["old"].update({
            "moved_root": moved_root, "moved_bytes": moved_total,
            "stripped_bytes": after, "active_theme": active[0] if active else "",
            "active_themes": active,
        })
        return (f"{ce.human(before)} -> {ce.human(after)}; moved out: "
                f"{', '.join(summary)} = {ce.human(moved_total)} (kept in removed/, not deleted)")

    def _dump_path(self, src):
        """The database dump of the old site on the old server, or ""."""
        sql_path = self.state["old"].get("work_sql") or self.state["old"].get("backup_sql", "")
        if sql_path and src.exists(sql_path):
            return sql_path
        user = self.state["old"].get("cpanel_user", "")
        rc, out, _e = src.run(f"ls -1t /home/{shq(user)}/*.sql 2>/dev/null | head -1")
        return out.strip().splitlines()[0].strip() if user and out.strip() else ""

    def _uploads_in_use(self, src, content):
        """Lower-case names of the uploads/ folders and files the database points at; None when unknown."""
        sql_path = self._dump_path(src)
        if not sql_path:
            return None
        try:
            rep = self._run_scanner(src, f"--mode uploadrefs --content {shq(content)} --sql {shq(sql_path)}",
                                    timeout=self.o.get("media_timeout", LONG_OP))
        except SiteFailure as e:
            self.log(f"uploads: {e}", "WARN")
            return None
        return {str(x).lower() for x in rep.get("entries") or []}

    def _run_scanner(self, src, args, timeout):
        """Run wp_media_scan.py on the old server and stream its lines out."""
        self.ctx.ensure_cleaner(src)
        measurement = work_progress.StreamMeasurement(getattr(self.ctx, "work_tracker", None),
                                                      f"[{self.domain}] ")
        def on_line(line):
            if line.startswith("::WORK::"):
                try:
                    measurement.event(json.loads(line[len("::WORK::"):]))
                except (ValueError, TypeError):
                    pass
            elif line.startswith("::LOG::"):
                parts = line.split("::", 3)
                if len(parts) >= 4:
                    self.log(parts[3], parts[2])
        try:
            rc, out, err = src.run(
                f"cd {tool_dir(self.ctx.src_server)} && python3 -u wp_media_scan.py {args}",
                timeout=timeout, on_line=on_line, retry_on_drop=False)
        finally:
            measurement.close()
        report = None
        for line in out.splitlines():
            if line.startswith("::LOG::"):
                pass  # already delivered live, not replayed at the end
            elif line.startswith("::REPORT::"):
                try:
                    report = json.loads(line[len("::REPORT::"):])
                except Exception:
                    report = None
            elif line.startswith("::ERROR::"):
                raise SiteFailure(line[len("::ERROR::"):][:300])
        if rc != 0 or not report or not report.get("ok"):
            raise SiteFailure(f"The scanner failed on the old server: "
                              f"{(err or out).strip()[-300:]}")
        return report

    def step_media(self):
        """Work out which files the site really uses, move the dead ones out of
        uploads, then delete the folders that are left empty. Only empty folders
        are ever deleted - every file is moved, never removed."""
        if not self.o.get("prune_images", True):
            self.log("'Move unused images out of uploads' is off - every image stays where it is.", "INFO")
            self.state["old"].update({"unused_images": 0, "unused_bytes": 0, "empty_dirs_removed": 0})
            return "skipped - unused images left in place (option is off)"
        src = self.ctx.src_conn()
        content = self.state["old"].get("extract_content", "")
        extract_root = self.state["old"].get("extract_root", "")
        if not content or not src.exists(content):
            raise SiteFailure("No extracted wp-content to scan.",
                              "The extract step has to run before this one.")
        sql_path = self._dump_path(src)
        if not sql_path:
            raise SiteFailure("No database dump found to check the media against.",
                              "The backup step has to run before this one.")

        images_out = f"{extract_root}/removed/images"
        self.log(f"Unused images will be moved to {images_out} - outside wp-content, "
                 f"nothing is deleted.", "INFO")
        rep = self._run_scanner(
            src,
            f"--mode media --content {shq(content)} --sql {shq(sql_path)} "
            f"--out {shq(images_out)}",
            timeout=self.o.get("media_timeout", LONG_OP))

        moved, moved_bytes = rep.get("moved", 0), rep.get("moved_bytes", 0)
        empties = rep.get("empty_dirs_removed", []) or []
        self.state["old"].update({
            "images_out": images_out, "unused_images": moved,
            "unused_bytes": moved_bytes, "empty_dirs_removed": len(empties),
            "uploads_bytes": rep.get("uploads_bytes", 0),
            "referenced_media": rep.get("referenced", 0),
        })
        return (f"{rep.get('kept', 0)} file(s) in use kept, {moved} dead file(s) "
                f"({ce.human(moved_bytes)}) moved to removed/images, "
                f"{len(empties)} empty folder(s) deleted")

    def step_virus(self):
        """Scan the cleaned wp-content and leave a readable report behind."""
        src = self.ctx.src_conn()
        content = self.state["old"].get("extract_content", "")
        extract_root = self.state["old"].get("extract_root", "")
        if not content or not src.exists(content):
            raise SiteFailure("No wp-content to scan.")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        report_path = f"{extract_root}/virus-scan-{wme.slugify(self.domain)}-{stamp}.txt"

        remove = bool(self.o.get("remove_threats", True))
        quarantine = f"{extract_root}/quarantine" if remove else ""
        if remove:
            self.log(f"Anything rated HIGH is taken out of wp-content at once and put in "
                     f"{quarantine} - removed from the site, kept for inspection.", "INFO")
        else:
            self.log("Threat removal is off - everything found is only reported, "
                     "nothing is touched.", "WARN")
        rep = self._run_scanner(
            src,
            f"--mode virus --content {shq(content)} --report {shq(report_path)} "
            f"--domain {shq(self.domain)}"
            + (f" --quarantine {shq(quarantine)}" if remove else ""),
            timeout=self.o.get("scan_timeout", LONG_OP))

        total, high, review = rep.get("total", 0), rep.get("high", 0), rep.get("review", 0)
        gone = rep.get("removed", 0)
        self.state["old"].update({
            "virus_report": report_path, "virus_total": total,
            "virus_high": high, "virus_review": review,
            "virus_findings": rep.get("findings", []),
        })
        self.report = dict(self.report or {})
        self.report.setdefault("clean", {})
        self.report["clean"]["malware"] = rep.get("findings", [])
        self.state["old"]["virus_removed"] = gone
        self.state["old"]["quarantine"] = rep.get("quarantine", "")
        if gone:
            self.log(f"✓ {gone} threat(s) removed from the site and quarantined.",
                     "SUCCESS")
            return (f"✓ {total} finding(s): {gone} removed and quarantined, "
                    f"{review} left in place - report at {os.path.basename(report_path)}")
        if high:
            return (f"{total} finding(s): {high} HIGH, {review} review - "
                    f"report at {os.path.basename(report_path)}")
        if not total:
            return f"clean - nothing found, report at {os.path.basename(report_path)}"
        return (f"no threats - {total} item(s) to review, none rated high, all left in place; "
                f"report at {os.path.basename(report_path)}")

    def step_zip(self):
        """wp-content is finished - pack it into one zip for the hop over."""
        src = self.ctx.src_conn()
        content = self.state["old"].get("extract_content", "")
        extract_root = self.state["old"].get("extract_root", "")
        if not content or not src.exists(content):
            raise SiteFailure("No cleaned wp-content to package.")
        zip_path = f"{extract_root}/wp-content.zip"
        parent = os.path.dirname(content)

        rc, out, _e = src.run(f"du -sb {shq(content)} | cut -f1; find {shq(content)} -type f | wc -l")
        nums = [x.strip() for x in out.splitlines() if x.strip().isdigit()]
        raw_bytes = int(nums[0]) if nums else 0
        files = nums[1] if len(nums) > 1 else "?"
        self.log(f"Packaging wp-content ({ce.human(raw_bytes)}, {files} files) "
                 f"-> {zip_path}", "INFO")

        src.run(f"rm -f {shq(zip_path)}", timeout=120)
        rc, out, err = src.run(
            f"cd {shq(parent)} && (command -v zip >/dev/null "
            f"&& zip -rq -1 {shq(zip_path)} wp-content && echo ZIP_OK "
            f"|| python3 -c \"import sys; sys.path.insert(0, {shq(tool_dir(self.ctx.src_server))}); "
            f"import wp_clean_engine as ce; ce.zip_directory({shq(content)}, {shq(zip_path)}); "
            f"print('ZIP_OK')\")", timeout=self.o.get("zip_timeout", LONG_OP))
        if "ZIP_OK" not in out:
            raise SiteFailure(f"Could not package wp-content: {(err or out).strip()[-250:]}")

        rc, out, _e = src.run(f"stat -c %s {shq(zip_path)}; "
                              f"unzip -t {shq(zip_path)} >/dev/null 2>&1 && echo OK || echo BAD; "
                              f"unzip -l {shq(zip_path)} | tail -1", timeout=1800)
        parts = [x.strip() for x in out.splitlines() if x.strip()]
        zip_bytes = int(parts[0]) if parts and parts[0].isdigit() else 0
        if len(parts) > 1 and parts[1] == "BAD":
            raise SiteFailure("The wp-content zip failed its integrity check.")
        saved = max(0, raw_bytes - zip_bytes)
        self.log(f"wp-content.zip ready: {ce.human(zip_bytes)} "
                 f"({ce.human(raw_bytes)} raw, {ce.human(saved)} smaller) - verified.", "SUCCESS")
        self.state["old"].update({"content_zip": zip_path, "content_zip_bytes": zip_bytes})
        return f"wp-content.zip {ce.human(zip_bytes)} (from {ce.human(raw_bytes)}), integrity checked"

    def step_sqlclean(self):
        """WordPress' own tables stay untouched. An installed plugin's tables
        stay. A removed plugin's tables and rows go, and cache tables and rows
        go whether their plugin is still installed or not."""
        src = self.ctx.src_conn()
        content = self.state["old"].get("extract_content", "")
        user = self.state["old"]["cpanel_user"]
        sql_path = self.state["old"].get("work_sql") or self.state["old"].get("backup_sql", "")
        extract_root = self.state["old"].get("extract_root", "")
        if not sql_path or not src.exists(sql_path):
            rc, out, _e = src.run(f"ls -1t /home/{shq(user)}/*.sql 2>/dev/null | head -1")
            sql_path = out.strip().splitlines()[0].strip() if out.strip() else ""
            if not sql_path:
                raise SiteFailure("No database dump to clean.",
                                  "The backup step has to run before this one.")
        cleaned = f"{extract_root}/cleaned-site.sql"
        flags = ""
        if not self.o.get("drop_unknown_tables", False):
            flags += " --keep-unknown"
        if not self.o.get("drop_foreign_tables", True):
            flags += " --keep-foreign"
        self.log("Cache tables and cache/transient rows are always dropped, "
                 "installed or not.", "INFO")

        rep = self._run_scanner(
            src,
            f"--mode sqlclean --content {shq(content)} --sql {shq(sql_path)} "
            f"--out {shq(cleaned)}{flags}",
            timeout=self.o.get("sql_timeout", LONG_OP))

        self.state["old"].update({
            "cleaned_sql": cleaned, "sql_dropped": rep.get("dropped", []),
            "sql_kept": rep.get("kept", []), "sql_counts": rep.get("counts", {}),
            "sql_option_rows_removed": rep.get("option_rows_removed", 0),
            "sql_bytes_after": rep.get("bytes_after", 0),
        })
        self.report = dict(self.report or {})
        self.report["sql"] = rep
        counts = rep.get("counts", {})
        unknown = rep.get("unknown_tables") or []
        gone_rows = sum(int(t.get("rows") or 0) for t in unknown) if rep.get("unknown_dropped") else 0
        unk_note = ""
        if unknown:
            unk_note = (f", {len(unknown)} unrecognised table(s) DROPPED ({gone_rows} row(s) - only in "
                        f"the full backup)" if rep.get("unknown_dropped")
                        else f", {len(unknown)} unrecognised table(s) kept")
        return (f"{len(rep.get('dropped', []))} table(s) dropped "
                f"(cache {counts.get('cache', 0)}, orphan {counts.get('orphan', 0)}), "
                f"{len(rep.get('kept', []))} kept, "
                f"{rep.get('option_rows_removed', 0)} cache row(s) removed, "
                f"{ce.human(rep.get('bytes_before', 0))} -> {ce.human(rep.get('bytes_after', 0))}"
                + unk_note)

    def step_sqlvirus(self):
        """Read every table and row of the cleaned dump looking for injections."""
        src = self.ctx.src_conn()
        cleaned = self.state["old"].get("cleaned_sql", "")
        extract_root = self.state["old"].get("extract_root", "")
        if not cleaned or not src.exists(cleaned):
            raise SiteFailure("No cleaned dump to scan.",
                              "The database cleaning step has to run before this one.")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        report_path = f"{extract_root}/virus-scan-db-{wme.slugify(self.domain)}-{stamp}.txt"

        remove = bool(self.o.get("remove_threats", True))
        if not remove:
            self.log("Threat removal is off - infected rows are only reported, "
                     "the dump is left exactly as it is.", "WARN")
        rep = self._run_scanner(
            src,
            f"--mode sqlvirus --sql {shq(cleaned)} --report {shq(report_path)} "
            f"--domain {shq(self.domain)}" + ("" if remove else " --report-only"),
            timeout=self.o.get("scan_timeout", LONG_OP))

        total = rep.get("total", 0)
        gone = rep.get("rows_removed", 0)
        self.state["old"].update({
            "db_virus_report": report_path, "db_virus_total": total,
            "db_virus_removed": gone,
            "db_virus_dropped_per_table": rep.get("dropped_per_table", {}),
            "db_virus_findings": rep.get("findings", []),
        })
        self.report = dict(self.report or {})
        self.report.setdefault("sql", {})
        self.report["sql"]["malware"] = rep.get("findings", [])
        self.report["sql"]["rows_removed"] = gone
        if gone:
            self.log(f"✓ {gone} infected row(s) removed before the dump goes anywhere "
                     f"near the new server.", "SUCCESS")
            return (f"✓ {total} finding(s), {gone} infected row(s) removed from "
                    f"{len(rep.get('dropped_per_table') or {})} table(s) - "
                    f"see {os.path.basename(report_path)}")
        if total:
            return (f"{total} suspicious entr(y/ies) across {rep.get('tables', 0)} table(s) - "
                    f"see {os.path.basename(report_path)}")
        return (f"clean - nothing suspicious in {rep.get('tables', 0)} table(s) / "
                f"{rep.get('rows', 0)} row(s), report at {os.path.basename(report_path)}")

    def step_provision(self):
        if whm_db_engine is None:
            raise SiteFailure("whm_db_engine is not available.")
        host, token, port = self.ctx.dest_api
        dest_domain = self.o.get("dest_domain_map", {}).get(self.domain, self.domain)
        accts = self.ctx.dest_accounts()
        existing = {a["user"]: {"domain": a["domain"], "user": a["user"]} for a in accts}
        match = next((a for a in accts if a["domain"] == dest_domain), None)
        if not match and not self.o.get("create_account", True):
            raise SiteFailure(f"{dest_domain} does not exist on the new server.",
                              "Switch on 'create the cPanel account'.")
        if not match:
            self.log(f"Creating the cPanel account with contact email "
                     f"'{self.o.get('cpanel_email') or f'admin@{dest_domain}'}'"
                     + (" and the password you entered." if self.o.get("cpanel_pass")
                        else " and a generated password."), "INFO")

        def provision():
            return whm_db_engine.provision_single_site_db(
                dest_domain, host, token,
                cpanel_pass=self.o.get("cpanel_pass") or None,
                cpanel_email=self.o.get("cpanel_email") or None,
                plan=self.o.get("plan") or "default",
                existing_accts=existing,
                log_cb=lambda m, l="INFO": self.log(m, l))

        res = provision()
        reason = str(res.get("error_reason") or "")
        if res.get("status") not in ("SUCCESS", "WARNING_UNVERIFIED") and "DNS entry" in reason:
            # A leftover zone from an old attempt blocks the name. It only
            # counts as leftover when no cPanel account on this server owns the
            # domain - if one does, the zone is real and we must not touch it.
            owner = next((a for a in accts if a["domain"] == dest_domain), None)
            if owner:
                raise SiteFailure(
                    f"{dest_domain} already belongs to cPanel account '{owner['user']}' "
                    f"on the new server.", "Remove that account first, or migrate to a "
                    "different domain.")
            self.log(f"A DNS zone for {dest_domain} exists on the new server but no cPanel "
                     f"account owns it - it is left over from an earlier attempt. "
                     f"Removing the zone and creating the account.", "WARN")
            try:
                kill = wme.whm_call(host, token, "killdns", {"domain": dest_domain}, port=port)
                ok = kill.get("metadata", {}).get("result") == 1
                self.log(f"Orphan DNS zone removed: {ok and 'yes' or kill.get('metadata', {}).get('reason')}",
                         "SUCCESS" if ok else "WARN")
            except Exception as e:
                raise SiteFailure(f"Could not remove the orphan DNS zone: {e}",
                                  "Delete it in WHM under DNS Functions, then run this site again.")
            res = provision()

        if res.get("status") not in ("SUCCESS", "WARNING_UNVERIFIED"):
            raise SiteFailure(res.get("error_reason") or "Could not create the account / database.")
        docroot, _u = wme.domain_docroot(host, token, dest_domain, port=port)
        self.state["new"].update({
            "domain": dest_domain, "cpanel_user": res["cpanel_user"],
            "db_name": res["db_name"], "db_user": res["db_user"], "db_pass": res["db_pass"],
            "cpanel_pass": res.get("cpanel_pass", ""),
            "docroot": docroot or f"/home/{res['cpanel_user']}/public_html",
            "created": not bool(match),
        })
        self.ctx.remember_account(res["cpanel_user"], dest_domain)
        new = self.state["new"]
        self.log(f"cPanel user   : {new['cpanel_user']}  "
                 f"({'created now' if not match else 'already existed'})", "SUCCESS")
        self.log(f"Document root : {new['docroot']}", "SUCCESS")
        self.log(f"Database      : {new['db_name']}", "SUCCESS")
        self.log(f"Database user : {new['db_user']} (ALL PRIVILEGES granted)", "SUCCESS")
        self.log(f"WHM package   : {self.o.get('plan') or 'default'}  -  contact "
                 f"{self.o.get('cpanel_email') or f'admin@{dest_domain}'}", "INFO")
        self.log("Passwords are kept in the run's state file, never printed here.", "INFO")
        return (f"{res['cpanel_user']} | db {res['db_name']}"
                + (" (new account)" if not match else " (existing account)"))

    def _dest_backup_dir(self, docroot):
        """One backup folder per site and run, shared by everything that replaces existing files on the
        new server (wp-content, public_html leftovers, the old database dump)."""
        new = self.state["new"]
        if not new.get("docroot_backup"):
            new["docroot_backup"] = f"{docroot}.bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        return new["docroot_backup"]

    def step_core(self):
        dest = self.ctx.dest_conn()
        user = self.state["new"]["cpanel_user"]
        docroot = self.state["new"]["docroot"]
        zip_remote = self.ctx.ensure_wp_zip(dest)

        # wp-content was put there on purpose by the transfer step - it is the
        # whole point of the migration and must survive this
        keep_here = (".well-known", "cgi-bin", ".htaccess", "index.html",
                     "default.html", "robots.txt", "wp-content")
        rc, out, _e = dest.run(f"ls -A {shq(docroot)} 2>/dev/null | head -50")
        junk = [x.strip() for x in out.splitlines() if x.strip() and x.strip() not in keep_here]
        if junk:
            if not self.o.get("overwrite_dest"):
                raise SiteFailure(f"{docroot} already has {len(junk)} entries "
                                  f"besides wp-content: {', '.join(junk[:6])}",
                                  "Switch on 'overwrite the destination public_html'.")
            bak = self._dest_backup_dir(docroot)
            excl = " ".join(f"! -name {shq(n)}" for n in keep_here)
            dest.run(f"mkdir -p {shq(bak)} && find {shq(docroot)} -mindepth 1 -maxdepth 1 "
                     f"{excl} -exec mv -t {shq(bak)} {{}} + 2>/dev/null", timeout=900)
            self.state["new"]["docroot_backup"] = bak
            self.log(f"{len(junk)} pre-existing entr(y/ies) moved to {bak} "
                     f"- wp-content was left alone.", "WARN")

        rc, out, _e = dest.run(f"find {shq(docroot)}/wp-content -type f 2>/dev/null | wc -l")
        wc_before = int(out.strip()) if out.strip().isdigit() else 0
        self.log(f"Unpacking {os.path.basename(zip_remote)} into {docroot} "
                 f"(wp-content excluded - the migrated one stays)...", "INFO")
        rc, out, err = dest.run(
            f"mkdir -p {shq(docroot)} && cd {shq(docroot)} && unzip -q -o {shq(zip_remote)} "
            f"-x 'wp-content/*' 'wordpress/wp-content/*'", timeout=1800)
        if rc != 0:
            raise SiteFailure(f"Could not unpack the WordPress package: {(err or out).strip()[:200]}")
        # some packages carry a wordpress/ wrapper folder; drop any wp-content
        # shell inside it first so the merge cannot touch the migrated one
        dest.run(f"cd {shq(docroot)} && if [ -d wordpress ] && [ -f wordpress/wp-settings.php ]; then "
                 f"rm -rf wordpress/wp-content && cp -a wordpress/. . && rm -rf wordpress; fi",
                 timeout=900)
        rc, out, _e = dest.run(f"find {shq(docroot)}/wp-content -type f 2>/dev/null | wc -l")
        wc_after = int(out.strip()) if out.strip().isdigit() else 0
        if wc_before and wc_after < wc_before:
            raise SiteFailure(f"The WordPress package overwrote the migrated wp-content "
                              f"({wc_before} files before, {wc_after} after).")
        self.log(f"WordPress core unpacked - wp-content untouched ({wc_after} files).",
                 "SUCCESS")
        rc, out, _e = dest.run(
            f"for f in wp-settings.php wp-load.php wp-login.php index.php wp-admin wp-includes; do "
            f"test -e {shq(docroot)}/$f || echo MISSING:$f; done")
        missing = [x.split(":", 1)[1] for x in out.splitlines() if x.startswith("MISSING:")]
        if missing:
            raise SiteFailure(f"The WordPress package is incomplete, missing: {missing[:5]}")
        # the new site's wp-config.php is the one from the zip - it is only
        # filled in later, never written from scratch
        if not dest.exists(f"{docroot}/wp-config.php"):
            raise SiteFailure(
                "The WordPress package has no wp-config.php.",
                "Put a fresh wp-config.php inside the zip - the tool fills its values in "
                "but never invents the file.")
        dest.run(f"mkdir -p {shq(docroot)}/wp-content && "
                 f"chown -R {shq(user)}:{shq(user)} {shq(docroot)} && "
                 f"chown {shq(user)}:nobody {shq(docroot)}", timeout=900)
        rc, ver, _e = dest.run(
            f"grep -m1 \"wp_version = \" {shq(docroot)}/wp-includes/version.php | "
            f"sed -E \"s/.*'([^']+)'.*/\\1/\"")
        self.state["new"]["wp_version"] = ver.strip()
        return f"WordPress {ver.strip() or '(core)'} from {os.path.basename(self.ctx.wp_zip_local)}"

    def step_transfer(self):
        """Pull the two finished artefacts straight from the old server over the
        session's one-time key, then unpack wp-content into public_html."""
        dest = self.ctx.dest_conn()
        link = self.ctx.link()
        src_host = self.ctx.src_host
        user = self.state["new"]["cpanel_user"]
        docroot = self.state["new"]["docroot"]
        zip_remote = self.state["old"].get("content_zip", "")
        sql_remote = self.state["old"].get("cleaned_sql", "")
        if not zip_remote or not sql_remote:
            raise SiteFailure("The packaged wp-content or the cleaned dump is missing.",
                              "The zip and database cleaning steps have to run first.")

        landing = f"/home/{user}/.wpmig-incoming"
        dest.run(f"mkdir -p {shq(landing)} && chmod 700 {shq(landing)}", timeout=120, check=True)
        local_zip = f"{landing}/wp-content.zip"
        local_sql = f"{landing}/cleaned-site.sql"

        for label, remote, local in (("wp-content.zip", zip_remote, local_zip),
                                     ("cleaned-site.sql", sql_remote, local_sql)):
            self.log(f"Pulling {label} from {src_host} (server to server, "
                     f"nothing passes through the tool)...", "INFO")
            t0 = time.time()
            rc, out, err = dest.run(
                f"rsync -a --partial --inplace -e {shq(link.ssh_cmd)} "
                f"{link.src_login}:{shq(remote)} {shq(local)}",
                timeout=self.o.get("transfer_timeout", LONG_OP))
            if rc != 0:
                raise SiteFailure(
                    f"Could not copy {label}: {(err or out).strip()[:250]}",
                    "Usually the old server's firewall blocks the new server's IP on port 22.")
            rc, out, _e = dest.run(f"stat -c %s {shq(local)}")
            got = int(out.strip()) if out.strip().isdigit() else 0
            secs = max(time.time() - t0, 0.1)
            self.log(f"{label}: {ce.human(got)} in {secs:.0f}s "
                     f"({ce.human(got / secs)}/s)", "SUCCESS")

        # ---- unpack wp-content into public_html --------------------------
        self.log(f"Unpacking wp-content into {docroot} ...", "INFO")
        rc, out, err = dest.run(
            f"unzip -t {shq(local_zip)} >/dev/null 2>&1 && echo ZIP_OK || echo ZIP_BAD", timeout=1800)
        if "ZIP_OK" not in out:
            raise SiteFailure("The wp-content zip did not survive the copy (integrity check failed).")
        # An existing site's wp-content is never deleted here. A wp-content this migration placed itself
        # (an earlier, unfinished run of the same site) is told by the marker in the incoming folder.
        marker = f"{landing}/.wpcontent-placed"
        if not dest.exists(marker):
            rc, out, _e = dest.run(f"find {shq(docroot)}/wp-content -mindepth 1 -maxdepth 2 2>/dev/null | head -1")
            if out.strip():
                if not self.o.get("overwrite_dest"):
                    raise SiteFailure(
                        f"{docroot}/wp-content already holds a site's files, and this migration did not put them there.",
                        "Nothing was deleted. Switch on 'Overwrite destination public_html if files exist' to replace it "
                        "(the old wp-content is moved to a .bak folder, not deleted), or migrate to a different domain.")
                bak = self._dest_backup_dir(docroot)
                dest.run(f"mkdir -p {shq(bak)} && mv {shq(docroot)}/wp-content {shq(bak)}/wp-content",
                         timeout=1800, check=True)
                self.log(f"The existing wp-content was moved to {bak}/wp-content (not deleted).", "WARN")
            dest.run(f"touch {shq(marker)}", timeout=60, check=True)
        dest.run(f"mkdir -p {shq(docroot)} && rm -rf {shq(docroot)}/wp-content", timeout=900)
        rc, out, err = dest.run(
            f"cd {shq(docroot)} && unzip -q -o {shq(local_zip)} && echo UNZIP_OK",
            timeout=self.o.get("unzip_timeout", LONG_OP))
        if "UNZIP_OK" not in out:
            raise SiteFailure(f"Could not unpack wp-content: {(err or out).strip()[:250]}")

        rc, out, _e = dest.run(
            f"for d in plugins themes uploads; do test -d {shq(docroot)}/wp-content/$d "
            f"&& echo OK_$d || echo MISS_$d; done; "
            f"du -sb {shq(docroot)}/wp-content | cut -f1; "
            f"find {shq(docroot)}/wp-content -type f | wc -l", timeout=1800)
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        missing = [x[5:] for x in lines if x.startswith("MISS_")]
        if missing:
            raise SiteFailure(f"wp-content landed incomplete - missing {', '.join(missing)}.")
        nums = [x for x in lines if x.isdigit()]
        wc_bytes = int(nums[0]) if nums else 0
        files = nums[1] if len(nums) > 1 else "?"

        dest.run(f"chown -R {shq(user)}:{shq(user)} {shq(docroot)}/wp-content && "
                 f"find {shq(docroot)}/wp-content -type d -exec chmod 755 {{}} + && "
                 f"find {shq(docroot)}/wp-content -type f -exec chmod 644 {{}} +", timeout=1800)
        self.log(f"wp-content is in place: {ce.human(wc_bytes)}, {files} files, "
                 f"owned by {user}.", "SUCCESS")

        # the archive has done its job here - the copy on the old server stays
        rc, _o, _e = dest.run(f"rm -f {shq(local_zip)}", timeout=120)
        if rc == 0:
            self.log(f"wp-content.zip removed from the new server "
                     f"({ce.human(self.state['old'].get('content_zip_bytes', 0))} freed). "
                     f"The original stays on the old server.", "SUCCESS")
        else:
            self.log(f"Could not remove {local_zip} from the new server.", "WARN")

        self.state["new"].update({"sql_remote": local_sql, "landing": landing,
                                  "wp_content_bytes": wc_bytes, "wp_content_files": files})
        return (f"wp-content.zip + cleaned-site.sql copied and unpacked into "
                f"{docroot}/wp-content ({ce.human(wc_bytes)}, {files} files)")

    def step_import(self):
        """Load the cleaned dump into the database made in the provision step."""
        dest = self.ctx.dest_conn()
        new = self.state["new"]
        db = new["db_name"]
        sql = new.get("sql_remote", "")
        charset = self.state["old"].get("keep_values", {}).get("DB_CHARSET") or "utf8mb4"
        prefix = self.state["old"].get("keep_values", {}).get("table_prefix", "wp_")
        if not sql:
            raise SiteFailure("No cleaned dump on the new server to import.")

        # The dump drops and recreates every table it carries, so a database that already holds a site is
        # only touched when 'Overwrite' is on - and its contents are saved first. A database this migration
        # filled itself (an earlier, unfinished run) is told by the marker in the incoming folder.
        landing = new.get("landing", "")
        marker = f"{landing}/.db-import-started" if landing else ""
        if not (marker and dest.exists(marker)):
            rc, out, _e = dest.run(f"mysql -N -e \"SELECT COUNT(*) FROM information_schema.tables "
                                   f"WHERE table_schema='{db}'\"", timeout=120)
            have = int(out.strip()) if out.strip().isdigit() else 0
            if have:
                if not self.o.get("overwrite_dest"):
                    raise SiteFailure(
                        f"Database {db} on the new server already has {have} table(s), and this migration did not create them.",
                        "Nothing was changed. Switch on 'Overwrite destination public_html if files exist' to replace "
                        "the database (it is saved to the .bak folder first), or migrate to a different domain.")
                bak = self._dest_backup_dir(new["docroot"])
                saved = f"{bak}/db-before-import.sql"
                rc, out, err = dest.run(
                    f"mkdir -p {shq(bak)} && {wme.LOW_PRIORITY_DUMP} {shq(db)} > {shq(saved)} "
                    f"2>/tmp/.wpmig_predumperr; echo RC=$?; head -c 300 /tmp/.wpmig_predumperr",
                    timeout=self.o.get("import_timeout", LONG_OP), retry_on_drop=False)
                if "RC=0" not in out:
                    raise SiteFailure(f"Could not save the existing database before overwriting it: {out.strip()[-250:]}",
                                      "Nothing was changed.")
                self.log(f"The existing database ({have} tables) was saved to {saved} before it is overwritten.", "WARN")
            if marker:
                dest.run(f"touch {shq(marker)}", timeout=60)

        rc, out, _e = dest.run(f"stat -c %s {shq(sql)}")
        sql_bytes = int(out.strip()) if out.strip().isdigit() else 0
        self.log(f"Importing {os.path.basename(sql)} ({ce.human(sql_bytes)}) into {db} "
                 f"with charset {charset}...", "INFO")
        t0 = time.time()
        rc, out, err = dest.run(
            f"mysql --default-character-set={shq(charset)} {shq(db)} < {shq(sql)} "
            f"2>/tmp/.wpmig_imperr; echo RC=$?; head -c 300 /tmp/.wpmig_imperr",
            timeout=self.o.get("import_timeout", LONG_OP), retry_on_drop=False)
        imp_rc = next((l.split("=", 1)[1].strip() for l in out.splitlines()
                       if l.startswith("RC=")), "?")
        if imp_rc != "0":
            tail = "\n".join(l for l in out.splitlines() if not l.startswith("RC="))
            raise SiteFailure(f"Import failed (rc={imp_rc}): {(tail or err).strip()[:300]}")

        rc, out, _e = dest.run(
            f"mysql -N -e \"SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema='{db}'\"; "
            f"mysql -N -e \"SELECT option_value FROM \\`{db}\\`.\\`{prefix}options\\` "
            f"WHERE option_name='siteurl' LIMIT 1\"; "
            f"mysql -N -e \"SELECT COUNT(*) FROM \\`{db}\\`.\\`{prefix}posts\\`\"", timeout=600)
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        tables = int(lines[0]) if lines and lines[0].isdigit() else 0
        siteurl = lines[1] if len(lines) > 1 else ""
        posts = lines[2] if len(lines) > 2 else "?"
        expected = len(self.state["old"].get("sql_kept", []) or [])
        if tables < 10 or not siteurl:
            raise SiteFailure(f"Only {tables} table(s) imported (siteurl: {siteurl or 'missing'}).")
        if expected and tables != expected:
            self.log(f"The dump held {expected} table(s) but {tables} are in the database.",
                     "WARN")

        secs = time.time() - t0
        self.log(f"Imported in {secs:.0f}s - {tables} table(s), {posts} row(s) in "
                 f"{prefix}posts, siteurl {siteurl}", "SUCCESS")
        new.update({"tables": tables, "siteurl": siteurl, "posts": posts})
        return f"{tables} tables imported into {db} (siteurl {siteurl})"

    def step_config(self):
        dest = self.ctx.dest_conn()
        user = self.state["new"]["cpanel_user"]
        docroot = self.state["new"]["docroot"]
        keep = self.state["old"].get("keep_values", {})
        new = self.state["new"]

        cfg_path = f"{docroot}/wp-config.php"
        if not dest.exists(cfg_path):
            raise SiteFailure(
                "wp-config.php from the WordPress package is not on the new server.",
                "Include a fresh wp-config.php in the zip you upload.")
        template = dest.read_file(cfg_path)
        if "wp-settings.php" not in template:
            raise SiteFailure(
                "The wp-config.php that came with the package is not a real WordPress config.",
                "Use a stock wp-config.php (the one that requires wp-settings.php).")
        self.log(f"Filling in the wp-config.php that came with your package "
                 f"({len(template)} bytes) - it is never written from scratch.", "INFO")
        self.log("  from the NEW server (created in the provision step):", "INFO")
        self.log(f"    DB_NAME     = {new['db_name']}", "SUCCESS")
        self.log(f"    DB_USER     = {new['db_user']}", "SUCCESS")
        self.log(f"    DB_PASSWORD = <{len(new['db_pass'])} characters, not printed>", "SUCCESS")
        self.log("  carried over from the OLD site's wp-config:", "INFO")
        self.log(f"    DB_HOST     = {keep.get('DB_HOST') or 'localhost'}", "SUCCESS")
        self.log(f"    DB_CHARSET  = {keep.get('DB_CHARSET') or 'utf8mb4'}", "SUCCESS")
        self.log(f"    table_prefix= {keep.get('table_prefix') or 'wp_'}", "SUCCESS")

        salts = ""
        rc, out, _e = dest.run("curl -fsS --max-time 15 https://api.wordpress.org/secret-key/1.1/salt/", timeout=40)
        if rc == 0 and "AUTH_KEY" in out:
            salts = out.strip()
        self.log("  security salts: " + ("fresh set from api.wordpress.org"
                                         if salts else "generated locally"), "INFO")

        content = ce.fill_wp_config(
            template, db_name=new["db_name"], db_user=new["db_user"], db_pass=new["db_pass"],
            db_host=keep.get("DB_HOST") or "localhost",
            db_charset=keep.get("DB_CHARSET") or "utf8mb4",
            db_collate=keep.get("DB_COLLATE") or "",
            prefix=keep.get("table_prefix") or "wp_", salts=salts)
        dest.write_file(cfg_path, content, mode=0o600, owner=f"{user}:{user}")

        check = ce.parse_wp_config(dest.read_file(cfg_path))
        if check.get("DB_NAME") != new["db_name"] or check.get("table_prefix") != (keep.get("table_prefix") or "wp_"):
            raise SiteFailure("wp-config.php does not carry the expected values after writing.")
        php = dest.php_bin(prefer=dest.domain_php_bin(new["domain"]))
        rc, out, _e = dest.run(f"{php} -l {shq(cfg_path)}")
        if rc != 0:
            raise SiteFailure(f"wp-config.php has a PHP syntax error: {strip_php_headers(out).strip()[:200]}")
        self.log("wp-config.php written, re-read and PHP syntax checked.", "SUCCESS")

        # prove the credentials as written in the file open the database - read
        # back from wp-config so a badly escaped password cannot slip through
        rc, out, _e = dest.run(
            f"mysql -u {shq(check.get('DB_USER') or '')} "
            f"-p{shq(check.get('DB_PASSWORD') or '')} "
            f"{mysql_host_args(check.get('DB_HOST'))} -N -e "
            f"\"SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema='{new['db_name']}'\" 2>&1 | tail -1", timeout=120)
        answer = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if answer.isdigit() and int(answer) > 0:
            self.log(f"Database connection test passed - {answer} table(s) reachable "
                     f"with these credentials.", "SUCCESS")
        else:
            raise SiteFailure(f"The credentials in wp-config.php do not open the database: "
                              f"{answer[:200]}")
        return (f"db {new['db_name']}, prefix {check.get('table_prefix')}, "
                f"charset {check.get('DB_CHARSET')}, host {check.get('DB_HOST')} - connection verified")

    # -- verification -----------------------------------------------------

    def _toolkit_scan(self, dest):
        """Ask WP Toolkit to look at the site. Returns (issues, toolkit row)."""
        new = self.state["new"]
        user, docroot, domain = new["cpanel_user"], new["docroot"], new["domain"]
        issues, tk = [], {}

        rc, out, _e = dest.run(
            f"test -f {shq(docroot)}/wp-config.php || echo MISSING:wp-config.php; "
            f"for d in wp-admin wp-includes wp-content/plugins wp-content/themes "
            f"wp-content/uploads; do test -d {shq(docroot)}/$d || echo MISSING:$d; done; "
            f"stat -c '%U' {shq(docroot)}", timeout=600)
        issues += [f"missing {x.split(':', 1)[1]}" for x in out.splitlines()
                   if x.startswith("MISSING:")]
        owner = [x.strip() for x in out.splitlines()
                 if x.strip() and not x.startswith("MISSING:")]
        if owner and owner[-1] != user:
            issues.append(f"wrong owner on public_html: {owner[-1]} (should be {user})")

        rc, out, err = self.ctx.wp(dest, self, "core is-installed", timeout=600)
        if rc != 0:
            issues.append("WordPress is not answering WP-CLI: " + (out or err).strip()[:150])

        if self.o.get("register_toolkit", True):
            dest.run(f"wp-toolkit --register -domain-name {shq(domain)} -path / -format json",
                     timeout=1800)
            rc, out, _e = dest.run(
                f"wp-toolkit --list -domain-name {shq(domain)} -format json", timeout=1800)
            try:
                rows = json.loads(out.strip() or "[]")
            except Exception:
                rows = []
            tk = next((r for r in rows
                       if str(r.get("fullPath", "")).rstrip("/") == docroot.rstrip("/")),
                      rows[0] if rows else {})
            if not tk:
                issues.append("WP Toolkit did not detect the installation")
            else:
                if tk.get("broken"):
                    issues.append(f"WP Toolkit reports the installation as broken "
                                  f"({tk.get('stateText') or '?'})")
                if tk.get("infected"):
                    issues.append("WP Toolkit reports the installation as infected")
        return issues, tk

    def _recheck_pipeline(self, dest):
        """Walk back over every earlier step, say what is wrong and put it
        right. Returns the list of repairs that were actually applied."""
        new, old = self.state["new"], self.state["old"]
        user, docroot = new["cpanel_user"], new["docroot"]
        repairs = []

        def ok(step, msg):
            self.log(f"  ✓ {step}: {msg}", "SUCCESS")

        def bad(step, msg):
            self.log(f"  ✗ {step}: {msg}", "WARN")

        # ---- transfer: is the migrated wp-content all there? -------------
        rc, out, _e = dest.run(
            f"for d in plugins themes uploads; do test -d {shq(docroot)}/wp-content/$d "
            f"&& echo OK_$d || echo MISS_$d; done; "
            f"find {shq(docroot)}/wp-content -type f | wc -l", timeout=LONG_OP)
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        missing = [x[5:] for x in lines if x.startswith("MISS_")]
        now_files = int(lines[-1]) if lines and lines[-1].isdigit() else 0
        want_files = int(old.get("content_files") or new.get("wp_content_files") or 0)
        if missing:
            bad("transfer", f"wp-content is missing {', '.join(missing)} - pulling it again")
            self.step_transfer()
            repairs.append("re-pulled and unpacked wp-content")
        elif want_files and now_files < want_files:
            bad("transfer", f"wp-content has {now_files} files, {want_files} were unpacked "
                            f"- pulling it again")
            self.step_transfer()
            repairs.append("re-pulled and unpacked wp-content")
        else:
            ok("transfer", f"wp-content complete ({now_files} files)")

        # ---- core: is WordPress itself complete? -------------------------
        rc, out, _e = dest.run(
            f"for f in wp-settings.php wp-load.php wp-login.php index.php wp-admin "
            f"wp-includes wp-includes/version.php; do "
            f"test -e {shq(docroot)}/$f || echo MISSING:$f; done", timeout=600)
        core_missing = [x.split(":", 1)[1] for x in out.splitlines() if x.startswith("MISSING:")]
        if core_missing:
            bad("core", f"WordPress is missing {', '.join(core_missing[:4])} - unpacking again")
            self.step_core()
            repairs.append("re-unpacked the WordPress core")
        else:
            ok("core", "WordPress core files all present")

        # ---- config: does wp-config open the database? -------------------
        cfg_path = f"{docroot}/wp-config.php"
        cfg_bad = ""
        if not dest.exists(cfg_path):
            cfg_bad = "wp-config.php is gone"
        else:
            php = dest.php_bin(prefer=dest.domain_php_bin(new["domain"]))
            rc, out, _e = dest.run(f"{php} -l {shq(cfg_path)}", timeout=300)
            if rc != 0:
                cfg_bad = "wp-config.php has a PHP syntax error"
            else:
                check = ce.parse_wp_config(dest.read_file(cfg_path))
                want_prefix = old.get("keep_values", {}).get("table_prefix") or "wp_"
                if check.get("DB_NAME") != new["db_name"]:
                    cfg_bad = f"DB_NAME is {check.get('DB_NAME')}, should be {new['db_name']}"
                elif check.get("table_prefix") != want_prefix:
                    cfg_bad = (f"table_prefix is {check.get('table_prefix')}, "
                               f"should be {want_prefix}")
                else:
                    # test exactly what WordPress will use, not what the tool
                    # thinks it wrote - a re-run of provision resets the
                    # database password and leaves an older file behind
                    rc, out, _e = dest.run(
                        f"mysql -u {shq(check.get('DB_USER') or '')} "
                        f"-p{shq(check.get('DB_PASSWORD') or '')} "
                        f"{mysql_host_args(check.get('DB_HOST'))} "
                        f"{shq(check.get('DB_NAME') or '')} -N -e "
                        f"\"SELECT 1\" 2>&1 | tail -1", timeout=300)
                    answer = out.strip().splitlines()[-1].strip() if out.strip() else ""
                    if answer != "1":
                        cfg_bad = (f"the credentials written in wp-config.php do not open "
                                   f"the database ({answer[:120]})")
        if cfg_bad:
            bad("config", f"{cfg_bad} - writing wp-config.php again")
            self.step_config()
            repairs.append("rewrote wp-config.php")
        else:
            ok("config", "wp-config.php valid and the database opens")

        # ---- import: is the data actually in the database? ---------------
        db, prefix = new["db_name"], old.get("keep_values", {}).get("table_prefix", "wp_")
        rc, out, _e = dest.run(
            f"mysql -N -e \"SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema='{db}'\"; "
            f"mysql -N -e \"SELECT option_value FROM \\`{db}\\`.\\`{prefix}options\\` "
            f"WHERE option_name='siteurl' LIMIT 1\" 2>/dev/null", timeout=900)
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        tables = int(lines[0]) if lines and lines[0].isdigit() else 0
        siteurl = lines[1] if len(lines) > 1 else ""
        expected = len(old.get("sql_kept", []) or [])
        if tables < 10 or not siteurl or (expected and tables < expected):
            bad("import", f"{tables} table(s) in the database"
                          + (f", {expected} expected" if expected else "")
                          + (", siteurl missing" if not siteurl else "")
                          + " - importing again")
            self.step_import()
            repairs.append("re-imported the database")
        else:
            ok("import", f"{tables} table(s), siteurl {siteurl}")

        # ---- ownership and permissions -----------------------------------
        rc, out, _e = dest.run(
            f"find {shq(docroot)} ! -user {shq(user)} -print -quit; "
            f"stat -c %a {shq(cfg_path)} 2>/dev/null", timeout=LONG_OP)
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        stray = [x for x in lines if x.startswith("/")]
        if stray:
            bad("ownership", f"{stray[0]} is not owned by {user} - fixing the whole tree")
            dest.run(f"chown -R {shq(user)}:{shq(user)} {shq(docroot)} && "
                     f"find {shq(docroot)} -type d -exec chmod 755 {{}} + && "
                     f"find {shq(docroot)} -type f -exec chmod 644 {{}} + && "
                     f"chmod 600 {shq(cfg_path)} && chmod 750 {shq(docroot)} && "
                     f"chown {shq(user)}:nobody {shq(docroot)}", timeout=LONG_OP)
            repairs.append("reset ownership and permissions")
        else:
            ok("ownership", f"everything under public_html belongs to {user}")

        # ---- leftovers that stop WordPress booting ------------------------
        rc, out, _e = dest.run(
            f"for f in wp-content/object-cache.php wp-content/advanced-cache.php "
            f"wp-content/db.php .maintenance; do "
            f"test -e {shq(docroot)}/$f && echo $f; done", timeout=300)
        dropins = [x.strip() for x in out.splitlines() if x.strip()]
        if dropins:
            bad("leftovers", f"{', '.join(dropins)} left behind by a cache plugin - removing")
            dest.run("rm -f " + " ".join(shq(f"{docroot}/{d}") for d in dropins), timeout=300)
            repairs.append(f"removed {len(dropins)} stale drop-in(s)")
        else:
            ok("leftovers", "no stale cache drop-ins")

        return repairs

    def step_verify(self):
        """Scan in WP Toolkit. If the scan fails, go back over every earlier
        step, repair what is actually wrong, and scan again."""
        dest = self.ctx.dest_conn()
        new = self.state["new"]
        attempts = max(1, int(self.o.get("verify_attempts", 3)))

        for attempt in range(1, attempts + 1):
            self.log(f"Scanning {new['domain']} in WP Toolkit "
                     f"(attempt {attempt} of {attempts})...", "INFO")
            issues, tk = self._toolkit_scan(dest)
            if not issues:
                new["toolkit"] = {k: tk.get(k) for k in
                                  ("id", "version", "siteUrl", "stateText", "broken", "infected")}
                self.log(f"✓ WP Toolkit scan passed - {tk.get('stateText') or 'working'}"
                         + (f", WordPress {tk.get('version')}" if tk.get("version") else ""),
                         "SUCCESS")
                self.log(f"✓ {new['domain']} is registered in WP Toolkit and healthy.",
                         "SUCCESS")
                return (f"✓ WP Toolkit: {tk.get('stateText', 'detected')} "
                        f"(WordPress {tk.get('version', '')})")

            self.log(f"✗ WP Toolkit scan failed - {len(issues)} problem(s):", "ERROR")
            for i in issues:
                self.log(f"    - {i}", "ERROR")
            if attempt == attempts:
                break

            self.log("Going back over every earlier step to find where it went wrong...",
                     "INFO")
            repairs = self._recheck_pipeline(dest)
            if repairs:
                self.log(f"Repaired: {'; '.join(repairs)}. Scanning again...", "SUCCESS")
            else:
                self.log("Every earlier step checks out, so the fault is in WP Toolkit "
                         "itself - re-registering and scanning again.", "WARN")
                dest.run(f"wp-toolkit --remove -domain-name {shq(new['domain'])} -path / "
                         f"-format json 2>/dev/null", timeout=900)
            time.sleep(3)

        raise SiteFailure(
            "WP Toolkit scan still fails after repairing every earlier step: "
            + "; ".join(issues[:3]),
            "The console above lists which step was rechecked and what was repaired.")

    def _wptk_cli(self, dest, args, timeout=1800):
        """Run a WP-CLI command through WP Toolkit; fall back to plain WP-CLI.
        Returns (rc, output, which) so the console can say what was used."""
        domain = self.state["new"]["domain"]
        rc, out, _e = dest.run(
            f"wp-toolkit --wp-cli -domain-name {shq(domain)} -path / -- {args}", timeout=timeout)
        text = strip_php_headers(out)
        if rc == 0:
            return rc, text, "WP Toolkit"
        rc2, out2, _e2 = self.ctx.wp(dest, self, args, timeout=timeout)
        return rc2, strip_php_headers(out2), "WP-CLI"

    def step_deactivate(self):
        """Turn every plugin off through WP Toolkit's own WP-CLI, so the site
        opens in a clean state on the new server."""
        if not self.o.get("deactivate_plugins", True):
            return "skipped (switched off)"
        dest = self.ctx.dest_conn()
        new = self.state["new"]

        rc, out, via = self._wptk_cli(dest, "plugin list --field=name", timeout=900)
        installed = [x.strip() for x in out.splitlines() if x.strip()]
        rc, out, _v = self._wptk_cli(dest, "plugin list --status=active --field=name", timeout=900)
        active_before = [x.strip() for x in out.splitlines() if x.strip()]
        self.log(f"{len(installed)} plugin(s) installed, {len(active_before)} active "
                 f"(read through {via}).", "INFO")
        if active_before:
            self.log("    active: " + ", ".join(active_before[:40])
                     + (f" … (+{len(active_before) - 40} more)" if len(active_before) > 40 else ""),
                     "INFO")

        if not active_before:
            new["plugins_total"] = len(installed)
            self.log("✓ No plugin was active - nothing to turn off.", "SUCCESS")
            return f"{len(installed)} plugin(s) installed, none were active"

        self.log("Deactivating every plugin through WP Toolkit's WP-CLI...", "INFO")
        rc, out, via = self._wptk_cli(dest, "plugin deactivate --all", timeout=1800)
        if rc != 0:
            raise SiteFailure(f"Could not deactivate the plugins: {out.strip()[:250]}")
        self.log(f"Deactivate command ran via {via}.", "SUCCESS")

        rc, out, _v = self._wptk_cli(dest, "plugin list --status=active --field=name", timeout=900)
        still = [x.strip() for x in out.splitlines() if x.strip()]
        if still:
            raise SiteFailure(f"{len(still)} plugin(s) are still active: {', '.join(still[:5])}")
        self.log(f"✓ All {len(active_before)} plugin(s) are off - verified by reading the "
                 f"active list back.", "SUCCESS")
        new["plugins_total"] = len(installed)
        new["plugins_deactivated"] = active_before

        # a plugin that was live during the scan can put its cache tables back
        dropped = []
        if self.o.get("drop_cache_tables", True):
            db = new["db_name"]
            prefix = self.state["old"].get("keep_values", {}).get("table_prefix", "")
            if db and prefix:
                rc, out, _e = dest.run(
                    f"mysql -N -e \"SELECT table_name FROM information_schema.tables "
                    f"WHERE table_schema='{db}' AND table_name LIKE '{prefix}%'\"", timeout=900)
                for table in [x.strip() for x in out.splitlines() if x.strip()]:
                    if not ce.is_safe_ident(table):     # a hacked DB can carry a table named like a command
                        self.log(f"Skipped table with an unsafe name: {table[:60]!r}", "WARN")
                        continue
                    rest = table[len(prefix):].lower()
                    if any(rest.startswith(t) or t in rest for t in ce.CACHE_TABLE_TOKENS):
                        rc2, _o, _e2 = dest.run(
                            f"mysql -e \"DROP TABLE IF EXISTS \\`{db}\\`.\\`{table}\\`\"",
                            timeout=300)
                        if rc2 == 0:
                            dropped.append(table)
        if dropped:
            self.log(f"{len(dropped)} cache table(s) a plugin recreated during the scan were "
                     f"dropped again: {', '.join(dropped[:6])}", "SUCCESS")

        extra = f", {len(dropped)} recreated cache table(s) dropped" if dropped else ""
        already_off = max(0, len(installed) - len(active_before))
        return (f"✓ {len(active_before)} active plugin(s) deactivated via {via}"
                + (f" ({already_off} of the {len(installed)} installed were already off)"
                   if already_off else "") + extra)

    # -- security measures -------------------------------------------------
    # WP Toolkit does not put these in .htaccess - it writes one Apache vhost
    # include per domain and its own checkers read that file back. So the tool
    # writes the very same file, byte for byte, and the Security tab in WP
    # Toolkit then shows the measures as applied.
    #
    #   /etc/apache2/conf.d/userdata/{std,ssl}/2_4/<user>/<domain>/wp-toolkit.conf
    #
    # Twelve measures live in that file; the other six are wp-config constants
    # and database values, handled below.

    WPT_CONF_NAME = "wp-toolkit.conf"
    WPT_CONF_DIRS = ("/etc/apache2/conf.d/userdata/std/2_4",
                     "/etc/apache2/conf.d/userdata/ssl/2_4")

    def _wpt_instance_id(self, dest):
        """WP Toolkit's own id for this installation - it goes in the file's
        'revert this measure for installation #N' comments."""
        domain = self.state["new"]["domain"]
        docroot = self.state["new"]["docroot"].rstrip("/")
        rc, out, _e = dest.run(
            f"timeout 300 wp-toolkit --list -domain-name {shq(domain)} -format json 2>/dev/null",
            timeout=600)
        try:
            rows = json.loads(out.strip() or "[]")
        except Exception:
            rows = []
        row = next((r for r in rows
                    if str(r.get("fullPath", "")).rstrip("/") == docroot), rows[0] if rows else {})
        return str(row.get("id") or "")

    def step_secure(self):
        """Apply the measures from WP Toolkit's Security tab, in WP Toolkit's
        own format, so its UI reports them as applied."""
        if not self.o.get("apply_security", True):
            return "skipped (switched off)"
        dest = self.ctx.dest_conn()
        new, old = self.state["new"], self.state["old"]
        user, docroot, domain = new["cpanel_user"], new["docroot"].rstrip("/"), new["domain"]
        db = new["db_name"]
        prefix = old.get("keep_values", {}).get("table_prefix") or "wp_"
        applied, skipped = [], []

        def done(name):
            applied.append(name)
            self.log(f"  ✓ {name}", "SUCCESS")

        def skip(name, why):
            skipped.append(name)
            self.log(f"  - {name}: {why}", "WARN")

        tmpl_path = os.path.join(BASE_DIR, "wpt_security.conf.tmpl")
        if not os.path.isfile(tmpl_path):
            raise SiteFailure(f"The security template is missing ({tmpl_path}).")
        with open(tmpl_path, "r", encoding="utf-8") as f:
            template = f.read()

        instance_id = self._wpt_instance_id(dest)
        if not instance_id:
            raise SiteFailure("WP Toolkit does not know this installation yet.",
                              "The verify step registers it - run that first.")
        self.log(f"WP Toolkit installation id: #{instance_id}", "INFO")
        new["wpt_instance_id"] = instance_id

        # ---- the twelve vhost measures -----------------------------------
        # These are written straight into WP Toolkit's own include file,
        # because this WP Toolkit build ships no CLI command for applying a
        # security measure. Apache honours them, but WP Toolkit's database
        # never learns about them, so its Security tab keeps listing them as
        # "to apply". That is reported below rather than glossed over.
        VHOST_MEASURES = (
            "Block access to wp-config.php", "Block access to xmlrpc.php",
            "Block directory browsing",
            "Forbid execution of PHP scripts in the wp-content/uploads directory",
            "Forbid execution of PHP scripts in the wp-includes directory",
            "Disable scripts concatenation for WordPress admin panel",
            "Block author scans", "Block access to sensitive files",
            "Block access to potentially sensitive files",
            "Disable PHP execution in cache directories",
            "Block access to .htaccess and .htpasswd", "Enable bot protection")

        conf = template.replace("{docroot}", docroot).replace("{instance_id}", instance_id)
        written = []
        for base in self.WPT_CONF_DIRS:
            d = f"{base}/{user}/{domain}"
            dest.run(f"mkdir -p {shq(d)}", timeout=300, check=True)
            dest.write_file(f"{d}/{self.WPT_CONF_NAME}", conf, mode=0o644)
            written.append(f"{d}/{self.WPT_CONF_NAME}")

        # the rules only bite once Apache picks the include up
        self.log("Rebuilding the Apache configuration so the rules take effect...", "INFO")
        rc, out, err = dest.run(
            f"/scripts/ensure_vhost_includes --user={shq(user)} 2>&1 | tail -3; "
            f"/usr/sbin/apachectl configtest 2>&1 | tail -2", timeout=LONG_OP)
        if "Syntax OK" not in out:
            raise SiteFailure(f"Apache refused the security rules: {(out or err).strip()[-250:]}",
                              "The vhost include was written but not activated.")
        dest.run("/usr/sbin/apachectl graceful 2>&1 | tail -2", timeout=LONG_OP)

        # claimed only once the file is really on disk and Apache took it
        files = " ".join(shq(w) for w in written)
        rc, out, _e = dest.run(
            f"for f in {files}; do [ -f \"$f\" ] || exit 1; done; echo CONF_OK",
            timeout=300)
        if "CONF_OK" not in out:
            skip_all = "the vhost include is not on disk after writing it"
            for name in VHOST_MEASURES:
                skip(name, skip_all)
        else:
            for name in VHOST_MEASURES:
                done(name)
            self.log("Apache reloaded - the vhost rules are live.", "SUCCESS")
            # this WP Toolkit build has no CLI to record a measure, so the flags
            # go into its database here - right after the rules are live, not at
            # the end of the whole run, or its Security tab lists all twelve as
            # "to apply" for as long as the run lasts
            try:
                recorded = self.ctx.record_wpt_security(dest, instance_id, domain)
            except Exception as e:
                recorded = False
                self.log(f"  could not record the measures in WP Toolkit - {type(e).__name__}: {e}",
                         "WARN")
            new["wpt_security_recorded"] = bool(recorded)
            if not recorded:
                self.log("Note: WP Toolkit's Security tab may still list these 12 as \"to apply\". "
                         "The rules are active in Apache. Pressing \"Apply All\" there is safe - it "
                         "rewrites the same file.", "WARN")
        # ---- the six that are not vhost rules ----------------------------
        # 1. file and directory permissions
        dest.run(f"find {shq(docroot)} -type d -exec chmod 755 {{}} + && "
                 f"find {shq(docroot)} -type f -exec chmod 644 {{}} + && "
                 f"chmod 600 {shq(docroot)}/wp-config.php && chmod 750 {shq(docroot)} && "
                 f"chown -R {shq(user)}:{shq(user)} {shq(docroot)} && "
                 f"chown {shq(user)}:nobody {shq(docroot)}", timeout=LONG_OP, check=True)
        done("Restrict access to files and directories")

        # 2. the wp-config constants: no dashboard file editing, and the one
        #    that makes "Disable scripts concatenation" actually work. The
        #    vhost rule above answers 403 for wp-admin/load-styles.php, and
        #    WordPress keeps asking for that file until this constant is set -
        #    which is why the admin used to come up with no CSS at all.
        cfg_path = f"{docroot}/wp-config.php"
        text = dest.read_file(cfg_path)
        for const, value in (("DISALLOW_FILE_EDIT", "true"),
                             ("CONCATENATE_SCRIPTS", "false")):
            text = _set_wp_constant(text, const, value)
        dest.write_file(cfg_path, text, mode=0o600, owner=f"{user}:{user}")
        php = dest.php_bin(prefer=dest.domain_php_bin(domain))
        rc, out, _e = dest.run(f"{php} -l {shq(cfg_path)}", timeout=300)
        if rc != 0:
            raise SiteFailure(f"wp-config.php broke while adding DISALLOW_FILE_EDIT: "
                              f"{strip_php_headers(out).strip()[:200]}")
        done("Disable file editing in WordPress Dashboard")

        # 3. security keys - step_config already wrote a fresh set
        keys = len(re.findall(r"define\s*\(\s*['\"](AUTH_KEY|SECURE_AUTH_KEY|LOGGED_IN_KEY|"
                              r"NONCE_KEY|AUTH_SALT|SECURE_AUTH_SALT|LOGGED_IN_SALT|NONCE_SALT)",
                              text))
        if keys >= 8:
            done(f"Configure security keys ({keys} fresh keys/salts)")
        else:
            skip("Configure security keys", f"only {keys} in wp-config.php")

        # 4. pingbacks
        for opt, val in (("default_ping_status", "closed"), ("default_pingback_flag", "0")):
            dest.run(f"mysql -e \"UPDATE \\`{db}\\`.\\`{prefix}options\\` "
                     f"SET option_value='{val}' WHERE option_name='{opt}'\"", timeout=600)
        done("Turn off pingbacks")

        # 5. table prefix
        if prefix.lower() in ("wp_", ""):
            skip("Change default database table prefix",
                 "still the default wp_ - renaming every table is not done automatically")
        else:
            done(f"Change default database table prefix (already {prefix})")

        # 6. the default administrator name
        rc, out, _e = dest.run(
            f"mysql -N -e \"SELECT ID FROM \\`{db}\\`.\\`{prefix}users\\` "
            f"WHERE user_login='admin' LIMIT 1\"", timeout=600)
        admin_id = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not admin_id.isdigit():
            done("Change default administrator's username (no user called 'admin')")
        else:
            suffix = str(self.o.get("admin_rename_suffix") or "_adm")
            new_login = f"{user}{suffix}"
            dest.run(f"mysql -e \"UPDATE \\`{db}\\`.\\`{prefix}users\\` "
                     f"SET user_login='{new_login}' WHERE ID={admin_id}\"", timeout=600)
            self.log(f"  ✓ Change default administrator's username: 'admin' -> "
                     f"'{new_login}' (write this down - 'admin' no longer logs in)", "WARN")
            applied.append("Change default administrator's username")
            new["admin_renamed_to"] = new_login

        # the tool used to drop its own .htaccess rules here; WP Toolkit keeps
        # everything in the vhost include, and a leftover .htaccess would be
        # wiped the moment the permalinks are saved
        dest.run(f"rm -f {shq(docroot)}/wp-includes/.htaccess "
                 f"{shq(docroot)}/wp-content/uploads/.htaccess "
                 f"{shq(docroot)}/wp-content/litespeed/.htaccess", timeout=300)
        rc, out, _e = dest.run(f"grep -l 'WPMIG security measures' {shq(docroot)}/.htaccess "
                               f"2>/dev/null && rm -f {shq(docroot)}/.htaccess && echo REMOVED",
                               timeout=300)

        new["security_applied"] = applied
        new["security_skipped"] = skipped
        new["security_conf"] = [f"{b}/{user}/{domain}/{self.WPT_CONF_NAME}"
                                for b in self.WPT_CONF_DIRS]
        self.log(f"✓ {len(applied)} of {len(applied) + len(skipped)} security measures "
                 f"applied, in WP Toolkit's own format.", "SUCCESS")
        if skipped:
            self.log(f"Not applied: {'; '.join(skipped)}", "WARN")
        return (f"✓ {len(applied)} security measure(s) applied"
                + (f", {len(skipped)} skipped" if skipped else ""))

    def _save_scan_reports(self):
        """Pull the two scan reports off the old server into the run's folder,
        so they live inside the tool and no cleanup can lose them."""
        saved = []
        src = self.ctx.src_conn()
        for key in ("virus_report", "db_virus_report"):
            remote = self.state["old"].get(key, "")
            if not remote or not src.exists(remote):
                continue
            try:
                body = src.read_file(remote, max_bytes=4 * 1024 * 1024)
            except Exception as e:
                self.log(f"Could not read {os.path.basename(remote)}: {e}", "WARN")
                continue
            local_dir = os.path.join(self.ctx.dir, "scan-reports")
            os.makedirs(local_dir, exist_ok=True)
            local = os.path.join(local_dir, os.path.basename(remote))
            with open(local, "w", encoding="utf-8", errors="replace") as f:
                f.write(body)
            saved.append(local)
            self.state["old"][key + "_local"] = local
        if saved:
            self.log(f"{len(saved)} scan report(s) kept inside the tool "
                     f"({os.path.join(self.ctx.dir, 'scan-reports')}) - cleanup never "
                     f"touches these.", "SUCCESS")
        return saved

    def _leftover_inventory(self):
        """Everything this run left on either server, with sizes, per site."""
        new, old = self.state["new"], self.state["old"]
        user = old.get("cpanel_user", "")
        new_user = new.get("cpanel_user", "")
        items = []

        def look(remote, server_label, paths, why):
            if not paths:
                return
            listing = "; ".join(f"du -sb {shq(p)} 2>/dev/null" for p in paths)
            try:
                rc, out, _e = remote.run(listing, timeout=LONG_OP)
            except Exception:
                return
            for line in out.splitlines():
                parts = line.strip().split("\t", 1)
                if len(parts) == 2 and parts[0].strip().isdigit():
                    items.append({"domain": self.domain, "server": server_label,
                                  "path": parts[1].strip(), "bytes": int(parts[0]),
                                  "size_h": ce.human(int(parts[0])), "what": why})

        src = self.ctx.src_conn()
        look(src, f"old server ({self.ctx.src_host})",
             [p for p in (old.get("backup_tar"), old.get("backup_sql")) if p],
             "cPanel backup taken in step 2")
        look(src, f"old server ({self.ctx.src_host})",
             [old.get("extract_root")] if old.get("extract_root") else [],
             "extracted copy, moved-out files, zip and cleaned SQL")

        dest = self.ctx.dest_conn()
        look(dest, f"new server ({self.dest_host_label()})",
             [new.get("landing")] if new.get("landing") else [],
             "cleaned SQL copied over for the import")
        look(dest, f"new server ({self.dest_host_label()})",
             [new.get("docroot_backup")] if new.get("docroot_backup") else [],
             "what was in public_html before the migration")
        return items

    def dest_host_label(self):
        return (self.ctx.dest_server or {}).get("host", "new server")

    def _htaccess_cpanel_part(self, dest, docroot):
        """The cPanel blocks the new site's .htaccess keeps: the PHP version the old site ran on
        (set on the new server through WHM, so cPanel's record and its .htaccess agree) and the
        old site's PHP ini settings - each only when the new server can run that PHP version."""
        _rc, mine, _e = dest.run(f"cat {shq(docroot)}/.htaccess 2>/dev/null", timeout=60)
        mine_blocks, _n = cpanel_htaccess_block_list(mine)
        old_root = self.state["old"].get("docroot", "")
        theirs = ""
        if old_root:
            try:
                _rc, theirs, _e = self.ctx.src_conn().run(f"cat {shq(old_root)}/.htaccess 2>/dev/null",
                                                          timeout=60)
            except Exception as e:
                self.log(f"  .htaccess: could not read the old site's file ({e}) - the new server's "
                         f"own PHP settings are kept.", "WARN")
        src_blocks, dropped = cpanel_htaccess_block_list(theirs)
        if dropped:
            self.log(f"  .htaccess: {dropped} cPanel block(s) of the old site held unexpected lines "
                     f"and were not copied.", "WARN")
        ver = cpanel_handler_version("\n".join(src_blocks))
        # the handler is never copied as text - WHM is told to run that version instead
        carry = [b for b in src_blocks if "x-httpd-" not in b]
        self._php_switched = None
        domain = self.state["new"].get("domain") or self.domain
        before = vhost_php_version(dest, domain) if ver else ""
        if ver and ver != before:
            _rc, out, _e = dest.run(f"test -d /opt/cpanel/{shq(ver)} && echo HAVE", timeout=60)
            if "HAVE" not in out or not php_runs_wordpress(dest, ver):
                carry = [b for b in carry if ver not in b]
                why = "is not installed" if "HAVE" not in out else "has no mysqli (WordPress cannot run on it)"
                self.log(f"  PHP: the old site ran on {ver}, which {why} on the new server - its {ver} "
                         f"settings were not copied and the site stays on the new server's "
                         f"{before or 'default'} PHP.", "WARN")
            else:
                _rc, out, _e = dest.run(f"whmapi1 php_set_vhost_versions version={shq(ver)} "
                                        f"vhost={shq(domain)} --output=json 2>/dev/null", timeout=300)
                try:
                    ok = json.loads(out or "{}").get("metadata", {}).get("result") == 1
                except ValueError:
                    ok = False
                if ok:
                    self._php_switched = (ver, before)
                    _rc, mine, _e = dest.run(f"cat {shq(docroot)}/.htaccess 2>/dev/null", timeout=60)
                    mine_blocks, _n = cpanel_htaccess_block_list(mine)
                    self.log(f"  PHP: the old site ran on {ver} - the new site is set to {ver} as well.",
                             "INFO")
                else:
                    carry = [b for b in carry if ver not in b]
                    self.log(f"  PHP: could not set {ver} for the new site ({(out or '').strip()[:120]}) - "
                             f"it runs on the new server's PHP.", "WARN")
        # PHP ini settings: the new server's own block wins; else the old site's, with its home path
        old_user = self.state["old"].get("cpanel_user", "")
        new_user = self.state["new"].get("cpanel_user", "")
        if old_user and new_user and old_user != new_user:
            carry = [b.replace(f"/home/{old_user}/", f"/home/{new_user}/") for b in carry]
        has_ini = any("php ini directives" in b for b in mine_blocks)
        carry = [b for b in carry if not ("php ini directives" in b and has_ini)]
        if carry:
            self.log("  .htaccess: the old site's PHP ini settings were copied.", "INFO")
        return "\n\n".join(mine_blocks + carry)

    def _htaccess_rewrite(self, dest, docroot, user, keep):
        """Write the cPanel blocks back, then let WordPress add its permalink rules (if it uses any)."""
        if keep:
            dest.write_file(f"{docroot}/.htaccess", keep + "\n", mode=0o644,
                            owner=f"{user}:{user}" if user else "")
            self.log("  .htaccess: cPanel's PHP settings kept.", "INFO")
        try:
            self.ctx.wp(dest, self, WP_HTACCESS_FLUSH, timeout=600)
        except Exception as e:
            self.log(f"  .htaccess: WordPress could not write its permalink rules ({e}).", "WARN")
        host = self.state["new"].get("domain") or self.domain
        code = site_http_code(dest, self.ctx.dest_server, host)
        if code.isdigit() and 0 < int(code) < 500:
            return
        switched = getattr(self, "_php_switched", None)
        if switched and switched[1]:
            # the old site's PHP version does not work here: back to what the new server had
            dest.run(f"whmapi1 php_set_vhost_versions version={shq(switched[1])} vhost={shq(host)} "
                     f"--output=json >/dev/null 2>&1", timeout=300)
        if keep or switched:
            # the copied PHP settings broke the site: back to the new server's own settings
            _rc, mine, _e = dest.run(f"cat {shq(docroot)}/.htaccess 2>/dev/null", timeout=60)
            own = [b for b in cpanel_htaccess_block_list(mine)[0] if "php ini directives" not in b]
            dest.run(f"rm -f {shq(docroot)}/.htaccess", timeout=60)
            if switched and own:
                dest.write_file(f"{docroot}/.htaccess", "\n\n".join(own) + "\n", mode=0o644,
                                owner=f"{user}:{user}" if user else "")
            try:
                self.ctx.wp(dest, self, WP_HTACCESS_FLUSH, timeout=600)
            except Exception:
                pass
            code2 = site_http_code(dest, self.ctx.dest_server, host)
            self.log(f"  .htaccess: the site answered HTTP {code} with the old site's PHP settings"
                     + (f" ({switched[0]})" if switched else "") + f", so they were undone - now HTTP {code2}.",
                     "WARN")
        else:
            self.log(f"  the site answers HTTP {code} after the .htaccess was written.", "WARN")

    def step_cleanup(self):
        """Tidy up. The scan reports are saved into the tool first, and the
        server scratch only goes when auto cleanup is on - otherwise every
        leftover is listed per site so it can be checked by hand."""
        removed, kept = [], []
        dest = self.ctx.dest_conn()
        docroot = self.state["new"].get("docroot", "")
        user = self.state["new"].get("cpanel_user", "")

        self._save_scan_reports()

        # the site's own leftovers always go: a plugin wrote them while the
        # site was loaded for the checks. The .htaccess is written fresh: the
        # cPanel PHP blocks plus WordPress' own permalink rules.
        if docroot:
            keep = self._htaccess_cpanel_part(dest, docroot)
            dest.run(f"rm -f {shq(docroot)}/.htaccess {shq(docroot)}/.htaccess.bk "
                     f"{shq(docroot)}/error_log {shq(docroot)}/wp-content/debug.log "
                     f"{shq(docroot)}/wp-content/advanced-cache.php "
                     f"{shq(docroot)}/wp-content/object-cache.php", timeout=600)
            removed.append("plugin-generated .htaccess and logs")
            self._htaccess_rewrite(dest, docroot, user, keep)
            dest.run(f"find {shq(docroot)}/wp-content/uploads -mindepth 1 -type d -empty -delete",
                     timeout=LONG_OP)
            removed.append("empty upload folders")
            if user:
                dest.run(f"chown -R {shq(user)}:{shq(user)} {shq(docroot)}/wp-content",
                         timeout=LONG_OP)

        inventory = self._leftover_inventory()
        self.state["leftovers"] = inventory
        total = sum(i["bytes"] for i in inventory)

        if not self.o.get("auto_cleanup", True):
            for i in inventory:
                self.log(f"  kept: {i['path']}  {i['size_h']}  [{i['server']}] - {i['what']}",
                         "INFO")
            self.log(f"Auto cleanup is off - {len(inventory)} item(s), {ce.human(total)} left "
                     f"in place for {self.domain}. The report lists them per site.", "WARN")
            kept = [i["path"] for i in inventory]
            self.state["new"]["cleanup_mode"] = "manual"
            return (f"kept {len(inventory)} item(s) ({ce.human(total)}) for a manual check - "
                    + ", ".join(os.path.basename(p) for p in kept[:4]))

        # auto cleanup on - the scratch goes, the reports are already saved
        src = self.ctx.src_conn()
        gone = set()
        for path, label in ((self.state["old"].get("extract_root"), "extracted copy and moved-out files"),
                            (self.state["old"].get("backup_tar"), "cPanel home backup"),
                            (self.state["old"].get("backup_sql"), "database dump")):
            if not path:
                continue
            rc, _o, _e = src.run(f"rm -rf {shq(path)}", timeout=LONG_OP)
            if rc == 0:
                removed.append(f"old server: {label}")
                gone.add(path)
        landing = self.state["new"].get("landing", "")
        if landing:
            rc, _o, _e = dest.run(f"rm -rf {shq(landing)}", timeout=LONG_OP)
            if rc == 0:
                removed.append("new server: copied SQL")
                gone.add(landing)
        self.state["new"]["cleanup_mode"] = "auto"
        # What auto cleanup does not delete stays listed (the report and the runs table count it): the
        # new server's own earlier public_html / database, moved aside before it was overwritten, is a
        # backup of a live site - it is only removed by hand with Purge.
        kept = [i for i in inventory if i["path"] not in gone]
        self.state["leftovers"] = kept
        self.log(f"Auto cleanup removed {ce.human(total - sum(i['bytes'] for i in kept))} of scratch from both "
                 f"servers.", "SUCCESS")
        for i in kept:
            self.log(f"  kept: {i['path']}  {i['size_h']}  [{i['server']}] - {i['what']} (remove it with "
                     f"Purge once the new site is checked)", "WARN")
        return ("removed: " + ", ".join(removed)
                + (f"; kept {len(kept)} backup(s) of what the new server had before - see the report" if kept else ""))


class BulkMigration:
    SITE_CLASS = SiteMigration
    REQUIRE_SESSION = True              # the same-server rebuild has no second server

    def __init__(self, options, log_cb=None, row_cb=None, progress_cb=None, should_stop=None, site_done=None, deferred_sites=None):
        self.work_tracker = work_progress.current()
        self.options = dict(options or {})
        self.o = self.options
        self._log = log_cb or (lambda m, l="INFO": None)
        self._row = row_cb or (lambda r: None)
        self._progress = progress_cb or (lambda done, total, current="": None)
        self._site_done = site_done or (lambda domain: None)
        self._deferred_sites = deferred_sites
        self._should_stop = should_stop or (lambda: False)

        self.domains = [normalize_domain(d) for d in (self.o.get("domains") or []) if str(d).strip()]
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        owner = str(self.o.get("owner") or "").strip().lower()
        clean_owner = re.sub(r"[^a-zA-Z0-9_-]", "", owner)
        pfx = f"{clean_owner}-" if clean_owner else ""
        default_name = (f"{pfx}{self.domains[0]}-{stamp}" if len(self.domains) == 1
                        else f"{pfx}bulk-{len(self.domains)}-sites-{stamp}")
        if self.o.get("run_suffix"):
            default_name += "-" + self.o["run_suffix"]
        self.job_id = self.o.get("job_dir_name") or default_name
        self.dir = os.path.join(self.o.get("work_root") or WORK_ROOT, self.job_id)
        os.makedirs(self.dir, exist_ok=True)

        self.src_server = self.o.get("src_server") or {}
        self.dest_server = self.o.get("dest_server") or {}
        self.src_host = self.src_server.get("host", "")
        self.src_api = (self.src_server.get("host", ""), self.src_server.get("token", ""),
                        int(self.src_server.get("port", 2087) or 2087))
        self.dest_api = (self.dest_server.get("host", ""), self.dest_server.get("token", ""),
                         int(self.dest_server.get("port", 2087) or 2087))
        self.wp_zip_local = self.o.get("wp_zip_path", "")

        self._local = threading.local()
        self._lock = threading.Lock()
        # held across an upload, so the workers queue behind the first one
        # instead of all uploading the same file at once; separate locks
        # because the cleaner goes to the old server and the zip to the new,
        # and those two have no reason to wait for each other
        self._cleaner_lock = threading.Lock()
        self._zip_lock = threading.Lock()
        self._wpt_lock = threading.Lock()
        self._cleaner_ready = set()
        # free space promised to sites that have not written their files yet,
        # per device, so eight workers cannot all count the same free bytes
        self._disk_lock = threading.Lock()
        self._disk_held = {}
        self._zip_remote = ""
        self._accounts = None
        self._done = 0
        self._results = []

    # -- infrastructure --------------------------------------------------
    def log(self, msg, level="INFO"):
        self._log(msg, level)

    def row(self, data):
        self._row(data)

    def stopped(self):
        return bool(self._should_stop())

    def src_conn(self):
        if getattr(self._local, "src", None) is None:
            self._local.src = Remote(self.src_server, self.log, "old server",
                                     should_stop=self._should_stop)
            self._local.src.connect()
        return self._local.src

    def dest_conn(self):
        if getattr(self._local, "dest", None) is None:
            self._local.dest = Remote(self.dest_server, self.log, "new server",
                                      should_stop=self._should_stop)
            self._local.dest.connect()
        return self._local.dest

    def close_thread_conns(self):
        for attr in ("src", "dest"):
            conn = getattr(self._local, attr, None)
            if conn:
                conn.close()
                setattr(self._local, attr, None)

    def link(self):
        """The copy only runs over the session the user opened in the form."""
        sess = get_session(self.src_server, self.dest_server)
        if not sess:
            raise SiteFailure(
                "The server-to-server session is closed.",
                "Press 'Connect Servers' in the form - nothing can move between "
                "the servers while it is disconnected.")
        sess["link"].open()     # a no-op while it is already open
        return sess["link"]

    def dest_accounts(self):
        with self._lock:
            if self._accounts is None:
                host, token, port = self.dest_api
                self._accounts = wme.list_accounts(host, token, port=port)
            return list(self._accounts)

    def remember_account(self, user, domain):
        with self._lock:
            if self._accounts is None:
                self._accounts = []
            if not any(a["user"] == user for a in self._accounts):
                self._accounts.append({"user": user, "domain": domain, "suspended": False})

    def disk_reserve(self, domain, remote, need_home, need_scratch):
        """Hold back the room a site's backup and extraction will need.

        The archive goes to /home and the unpacked copy to the SSH user's home,
        which can be two different disks. Free space is read from the server and
        what other sites are still about to write is taken off it first."""
        scratch = ssh_home(self.src_server)
        try:
            rc, out, _e = remote.run(f"df -P -B1 /home {shq(scratch)} | tail -n +2", timeout=60)
        except Exception:
            return True, "", 0                   # cannot tell - never block on a guess
        rows = [l.split() for l in out.splitlines() if len(l.split()) >= 6]
        if len(rows) < 2:
            return True, "", 0
        (dev_a, free_a), (dev_b, free_b) = ((rows[0][0], int(rows[0][3])),
                                            (rows[1][0], int(rows[1][3])))
        need = {dev_a: need_home}
        need[dev_b] = need.get(dev_b, 0) + need_scratch
        free = {dev_a: free_a, dev_b: free_b}
        with self._disk_lock:
            for dev, want in need.items():
                held = sum(v.get(dev, 0) for d, v in self._disk_held.items() if d != domain)
                if free[dev] - held < want + 1 * GB:
                    return False, dev, free[dev] - held
            self._disk_held[domain] = need
        return True, "", 0

    def disk_release(self, domain):
        with self._disk_lock:
            self._disk_held.pop(domain, None)

    def preflight(self):
        """Report load and disk of both servers in the console before any site
        starts, and refuse only a disk that cannot hold a run at all."""
        blockers = []
        for label, host, conn in (("Old server", self.src_host, self.src_conn),
                                  ("New server", self.dest_server.get("host", ""), self.dest_conn)):
            try:
                h = server_health(conn())
            except Exception as e:
                h = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            for lvl, msg in health_lines(f"{label} ({host})", h):
                self.log(msg, lvl)
            why = health_blocker(h)
            if why:
                blockers.append(f"{label.lower()}: {why}")
        return "; ".join(blockers)

    def ensure_cleaner(self, src):
        """Upload the cleaner to the old server once per run.

        Keyed by the server, not by the connection: every worker thread holds
        its own Remote, so keying on the object meant these three files went up
        once per worker. The lock is also held across the upload rather than
        only around the check, or every worker walks through the open gate
        together and they all upload at once.
        """
        key = self.src_host or src.label
        with self._cleaner_lock:
            if key in self._cleaner_ready:
                return
            tdir = tool_dir(self.src_server)
            src.run(f"mkdir -p {shq(tdir)} && chmod 700 {shq(tdir)}", timeout=60, check=True)
            for name in ("wp_clean_engine.py", "wp_remote_driver.py", "wp_media_scan.py"):
                with open(os.path.join(BASE_DIR, name), "r", encoding="utf-8") as f:
                    src.write_file(f"{tdir}/{name}", f.read(), mode=0o600)
            rc, out, err = src.run(f"cd {shq(tdir)} && python3 -c 'import wp_clean_engine; print(\"CLEANER_OK\")'",
                                   timeout=120)
            if "CLEANER_OK" not in out:
                raise SiteFailure(f"python3 on the old server cannot load the cleaner: {(err or out)[:200]}",
                                  "Install python3 on the old server (it is part of every cPanel/AlmaLinux box).")
            self._cleaner_ready.add(key)
        self.log("Cleaner uploaded to the old server.", "INFO")

    def ensure_wp_zip(self, dest):
        """Push the WordPress package to the new server once per run.

        The lock covers the upload itself. Checking under a lock and then
        letting go of it meant every worker saw "not uploaded yet" and they all
        wrote the same remote path at the same time - and put_resumable appends
        when it finds a partial file, so the zip ended up corrupt and the whole
        run died on `unzip -t`.
        """
        with self._zip_lock:
            if self._zip_remote:
                return self._zip_remote
            if not self.wp_zip_local or not os.path.isfile(self.wp_zip_local):
                raise SiteFailure("No WordPress package selected.",
                                  f"Put your WordPress zip in {WP_PACKAGE_DIR} and pick it in the form.")
            tdir = tool_dir(self.dest_server)
            remote = f"{tdir}/{os.path.basename(self.wp_zip_local)}"
            dest.run(f"mkdir -p {shq(tdir)}", timeout=60, check=True)
            size = os.path.getsize(self.wp_zip_local)
            self.log(f"Uploading {os.path.basename(self.wp_zip_local)} ({ce.human(size)}) to the new server "
                     f"(once for all sites)...", "INFO")
            dest.put_resumable(self.wp_zip_local, remote,
                               progress=lambda d, t: self._progress(
                                   self._done, len(self.domains),
                                   f"Uploading WordPress package: {ce.human(d)} / {ce.human(t)}"))
            rc, out, _e = dest.run(f"unzip -t {shq(remote)} >/dev/null 2>&1 && echo ZIP_OK")
            if "ZIP_OK" not in out:
                raise SiteFailure("The WordPress package is not a readable zip file.")
            self._zip_remote = remote
            return remote

    def _wpt_id_for(self, dest, domain, docroot):
        """WP Toolkit's own id for a site, matched on the docroot it reports."""
        try:
            rc, out, _e = dest.run(
                f"timeout 300 wp-toolkit --list -domain-name {shq(domain)} -format json "
                f"2>/dev/null", timeout=600)
            rows = json.loads(out.strip() or "[]")
        except Exception:
            return ""
        want = (docroot or "").rstrip("/")
        row = next((r for r in rows
                    if str(r.get("fullPath", "")).rstrip("/") == want), rows[0] if rows else {})
        return str(row.get("id") or "")

    # WP Toolkit keeps each security measure as a flag in its own SQLite, and
    # has no CLI to set them. These are the flags that match the twelve rules
    # the vhost include really implements, plus the checker names behind the
    # ticks in its Security tab.
    WPT_DB = "/usr/local/cpanel/3rdparty/wp-toolkit/var/wp-toolkit.sqlite3"
    WPT_SECURITY_FLAGS = (
        "isConfigSecured", "isXmlRpcSecured", "isIndexingSecured",
        "isDirectoryContentSecured", "isDirectoryIncludesSecured",
        "isScriptsConcatenationSecured", "isBlockedAuthorsScan",
        "isBlockedSensitiveFiles", "isBlockedPotentiallySensitiveFiles",
        "isBlockedHtFiles", "isBotProtectionEnabled", "isScriptInCacheDisabled")
    WPT_SECURITY_CHECKERS = (
        "secureConfig", "secureXmlRpc", "secureIndexing", "secureContent",
        "secureIncludes", "scriptsConcatenation", "blockAuthorsScan",
        "blockSensitiveFiles", "blockPotentiallySensitiveFiles",
        "blockHtFiles", "botProtection", "disableScriptInCache")

    def record_wpt_security(self, dest, inst, domain, quiet=False):
        """Tell WP Toolkit about the measures its database cannot see.

        The rules live in WP Toolkit's own vhost include and Apache honours
        them, but this build has no CLI for recording a measure, so its
        Security tab keeps listing all twelve as "to apply". Writing the flags
        it would have written itself is what makes the tab agree with reality,
        and it stays honest: WP Toolkit re-checks every measure against the
        server and flips any of them straight back if the rule is not there.

        Anything going wrong here is reported and then dropped - a flag in
        someone else's database is never worth failing a finished migration.
        """
        flags = "".join(
            f"INSERT INTO InstanceProperties (instanceId,name,value) "
            f"VALUES ({inst},'{n}','true') "
            f"ON CONFLICT(instanceId,name) DO UPDATE SET value='true';"
            for n in self.WPT_SECURITY_FLAGS)
        merge = json.dumps({c: "resolved" for c in self.WPT_SECURITY_CHECKERS},
                           separators=(",", ":"))
        script = os.path.join(BASE_DIR, "wpt_record_security.py")
        with open(script, "r", encoding="utf-8") as f:
            body = f.read()
        remote_py = f"{tool_dir(self.dest_server)}/wpt_record_security.py"
        dest.write_file(remote_py, body, mode=0o600)
        rc, out, err = dest.run(
            f"sqlite3 -cmd '.timeout 15000' {shq(self.WPT_DB)} {shq(flags)} && "
            f"python3 {shq(remote_py)} {shq(self.WPT_DB)} {shq(str(inst))} {shq(merge)}",
            timeout=600)
        if "WPT_SEC_OK" in out:
            if not quiet:
                self.log(f"  {domain}: {len(self.WPT_SECURITY_FLAGS)} security measure(s) "
                         f"recorded in WP Toolkit - its Security tab shows them as applied", "SUCCESS")
            return True
        self.log(f"  {domain}: could not record the measures in WP Toolkit - "
                 f"{(err or out).strip()[:140]}. The rules are live in Apache; its "
                 f"Security tab will just still list them.", "WARN")
        return False

    def refresh_wpt(self, results=None):
        """Refresh every migrated site in WP Toolkit, one at a time.

        WP Toolkit caches what it knew before the migration - the WordPress
        version, the plugin list, the SSL state - and keeps showing that until
        something clears it. After a migration the cache is simply wrong: a
        site freshly moved onto 7.1.2 still reads as 7.1.1 "Outdated WP" until
        it is refreshed. This runs at the end of the whole run, whichever steps
        were switched on, and reports each site on its own line.
        """
        # a site that finished earlier was already refreshed by its own worker
        rows = [r for r in (self._results if results is None else results)
                if (r.get("state") or {}).get("new", {}).get("domain")
                and not (r.get("state") or {}).get("new", {}).get("wpt_refreshed")]
        if not rows:
            return
        self.log(f"Refreshing {len(rows)} site(s) in WP Toolkit...", "INFO")
        dest = None
        try:
            dest = self.dest_conn()
        except Exception as e:
            self.log(f"WP Toolkit refresh skipped - no link to the new server ({e}).", "WARN")
            return
        done = sum(1 for r in rows if self.refresh_site_wpt(dest, r.get("state") or {}))
        self.log(f"WP Toolkit refreshed {done}/{len(rows)} site(s).",
                 "SUCCESS" if done == len(rows) else "WARN")

    def refresh_site_wpt(self, dest, state):
        """Clear WP Toolkit's cache for one finished site and write its security
        flags again (the cache clear can rebuild them). Serialised, because
        WP Toolkit's CLI and its sqlite are shared by every worker."""
        new = state.get("new", {})
        domain = new.get("domain", "")
        with self._wpt_lock:
            inst = str(new.get("wpt_instance_id") or "").strip()
            if not inst.isdigit():
                # a run with security switched off never looked it up, and
                # -domain-name alone is no good here: WP Toolkit joins -path
                # onto the home directory and ends up looking for
                # public_html/public_html
                inst = self._wpt_id_for(dest, domain, new.get("docroot", ""))
            if not inst:
                self.log(f"  {domain}: not registered in WP Toolkit - nothing to refresh", "WARN")
                return False
            try:
                rc, out, err = dest.run(
                    f"timeout 300 wp-toolkit --clear-cache -instance-id {shq(inst)} 2>&1",
                    timeout=600)
                msg = (out or err).strip().splitlines()[-1][:120] if (out or err).strip() else ""
                if rc == 0 and "cleared" in msg.lower():
                    new["wpt_refreshed"] = True
                    self.log(f"  refreshed {domain} in WP Toolkit", "SUCCESS")
                    # only for a site whose vhost rules really went in
                    if "Block access to wp-config.php" in (new.get("security_applied") or []):
                        self.record_wpt_security(dest, inst, domain, quiet=True)
                    return True
                self.log(f"  {domain}: WP Toolkit refresh did not run - {msg}", "WARN")
            except Exception as e:
                self.log(f"  {domain}: WP Toolkit refresh failed - {type(e).__name__}: {e}", "WARN")
        return False

    def drop_remote_package(self):
        """The WordPress zip is never left on the new server after a run."""
        with self._lock:
            remote = self._zip_remote
            self._zip_remote = ""
        if not remote:
            return
        try:
            self.dest_conn().run(f"rm -f {shq(remote)}", timeout=120)
            self.log(f"WordPress package removed from the new server ({remote}).", "INFO")
        except Exception as e:
            self.log(f"Could not remove {remote} from the new server: {e}", "WARN")

    def wp(self, dest, site, args, timeout=300):
        """WP-CLI for a site: direct first, WP Toolkit as the fallback."""
        new = site.state["new"]
        rc, out, err = dest.wp(new["cpanel_user"], new["docroot"], args,
                               timeout=timeout, domain=new["domain"])
        text = strip_php_headers(out)
        if rc != 0 and ("mysqli" in text.lower() or "php" in text.lower()[:300]):
            rc2, out2, err2 = dest.run(
                f"wp-toolkit --wp-cli -domain-name {shq(new['domain'])} -path / -- {args}", timeout=timeout)
            if rc2 == 0:
                return rc2, strip_php_headers(out2), err2
        return rc, text, err

    def clean_options(self):
        """Only the uploads keep-list is still a choice; everything else the
        new pipeline decides for itself."""
        keep = self.o.get("uploads_keep_dirs")
        if isinstance(keep, str):
            keep = [x.strip() for x in keep.replace(",", " ").split() if x.strip()]
        return {"uploads_keep_dirs": keep or ce.DEFAULT_UPLOADS_KEEP}

    def finish_site(self, site, ok):
        self.disk_release(site.domain)
        if ok and site.state.get("new", {}).get("domain"):
            # refreshed now, by the worker that built the site, instead of in
            # one long queue after the last site: WP Toolkit shows the final
            # state per site as it finishes and the run ends right after the
            # last site
            try:
                self.refresh_site_wpt(self.dest_conn(), site.state)
            except Exception as e:
                self.log(f"  {site.domain}: WP Toolkit refresh skipped - {type(e).__name__}: {e}",
                         "WARN")
        with self._lock:
            self._done += 1
            self._results.append({"domain": site.domain, "ok": ok, "state": site.state,
                                  # what this run left behind, so the report can
                                  # list it per site when auto cleanup is off
                                  "leftovers": site.state.get("leftovers", []),
                                  "cleanup_mode": site.state.get("new", {}).get("cleanup_mode", ""),
                                  "scan_reports": [site.state["old"].get(k + "_local", "")
                                                   for k in ("virus_report", "db_virus_report")
                                                   if site.state["old"].get(k + "_local")],
                                  "report": {k: v for k, v in (site.report or {}).items()
                                             if k in ("clean", "sql", "tables", "analysis",
                                                      "plugins", "themes_kept")}})
            done, total = self._done, len(self.domains)
        self._progress(done, total, f"{done}/{total} sites finished")
        self.save_state()

    def save_state(self):
        """Write the run's state whole, or not at all.

        The reports table reads this file while the run is still going, and a
        plain truncating write hands it a half file. Writing beside it and
        renaming is atomic, so a reader sees either the old state or the new
        one. The junk stamps a report or a purge left on disk are carried over
        too - they only live in the file, so a rewrite from memory would drop
        them and the table would forget that a site had been checked.
        """
        path = os.path.join(self.dir, "state.json")
        try:
            stamps = {}
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for r in (json.load(f).get("results") or []):
                        if r.get("junk"):
                            stamps[(r.get("domain") or "").lower()] = r["junk"]
            except Exception:
                pass
            results = self._results
            if stamps:
                results = [dict(r, junk=stamps[(r.get("domain") or "").lower()])
                           if not r.get("junk") and (r.get("domain") or "").lower() in stamps
                           else r
                           for r in self._results]
            wme.atomic_write_json(path, {
                "job_id": self.job_id,
                "started": getattr(self, "started_at", ""),
                "owner": self.o.get("owner", ""),
                "source": self.src_server.get("name", ""),
                "destination": self.dest_server.get("name", ""),
                "domains": self.domains,
                "results": results})
        except Exception:
            pass

    # -- the queue --------------------------------------------------------
    # Workers pull from one ordered list instead of a fixed map(), so a site
    # that is still waiting can be held back: the workers simply skip it and
    # take the next one. Resuming puts it back in line, and it starts as soon
    # as a worker frees up. A site that is already running is never interrupted
    # - it finishes its 18 steps.

    def _queue_init(self, domains):
        self._q_cv = threading.Condition(threading.Lock())
        self._pending = list(domains)
        self._paused = set()
        self._running_now = set()
        self._finished_set = set()

    def _queue_take(self):
        """Next domain a worker may start, or None when there is no more work."""
        with self._q_cv:
            while True:
                if self.stopped():
                    return None
                for d in self._pending:
                    if d not in self._paused:
                        self._pending.remove(d)
                        self._running_now.add(d)
                        return d
                if not self._pending:
                    return None                  # everything has been taken
                # only paused sites are left - hold the worker until one of
                # them is resumed, or until the run is stopped
                self._q_cv.wait(timeout=2)

    def _queue_release(self, domain):
        with self._q_cv:
            self._running_now.discard(domain)
            self._finished_set.add(domain)
            self._q_cv.notify_all()

    def pause_site(self, domain):
        domain = normalize_domain(domain)
        with self._q_cv:
            if domain in self._running_now:
                return False, f"{domain} is already migrating - it will finish its steps."
            if domain in self._finished_set:
                return False, f"{domain} is already done."
            if domain not in self._pending:
                return False, f"{domain} is not in this run."
            self._paused.add(domain)
            self._q_cv.notify_all()
        self.log(f"{domain} paused - the workers will skip it and take the next site.", "WARN")
        self.row({"domain": domain, "status": "PAUSED", "step": "Paused - skipped in the queue",
                  "detail": "Press Resume to put it back in line"})
        return True, f"{domain} paused."

    def resume_site(self, domain):
        domain = normalize_domain(domain)
        with self._q_cv:
            if domain not in self._paused:
                return False, f"{domain} is not paused."
            self._paused.discard(domain)
            position = self._pending.index(domain) + 1 if domain in self._pending else 0
            self._q_cv.notify_all()
        self.log(f"{domain} resumed - it starts as soon as a worker is free.", "SUCCESS")
        self.row({"domain": domain, "status": "QUEUED",
                  "step": f"Back in the queue (position {position})", "detail": ""})
        return True, f"{domain} is back in the queue."

    def queue_state(self):
        with self._q_cv:
            return {"pending": [d for d in self._pending if d not in self._paused],
                    "paused": sorted(self._paused),
                    "running": sorted(self._running_now),
                    "finished": sorted(self._finished_set)}

    # -- run -------------------------------------------------------------
    def run(self):
        self.started_at = datetime.now().isoformat(timespec="seconds")
        if not self.domains and self._deferred_sites:
            self.domains = self._deferred_sites()
            self._deferred_sites = None
        total = len(self.domains)
        if not total:
            return {"ok": False, "summary": "No sites selected."}
        if self.work_tracker:
            self.work_tracker.plan(self.domains, tuple(k for k, _label in self.SITE_CLASS.STEPS))
        if self.REQUIRE_SESSION and not session_active(self.src_server, self.dest_server):
            return {"ok": False,
                    "summary": "The server-to-server session is closed.",
                    "error": "Press 'Connect Servers' first - the migration needs that link."}
        with work_progress.span("preflight"):
            stop_why = self.preflight()
        if stop_why:
            self.close_thread_conns()
            return {"ok": False, "summary": f"Not started - {stop_why}.",
                    "error": f"Not started - {stop_why}. "
                             + (getattr(self, "stop_hint", "")
                                or "Free some space (purge old backups) and start again.")}
        asked = int(self.o.get("workers", 0) or 0)
        # "Sites at once" on the page: a number is taken as it is (never more than there are sites);
        # 0 = Auto, a sensible number for the size of the queue
        workers = asked or (2 if total <= 2 else 4 if total <= 8 else 6 if total <= 24 else 8)
        workers = max(1, min(workers, total))
        self._queue_init(self.domains)

        # every site shows up in the table straight away, so the queue can be
        # seen and reordered before its turn comes
        for i, domain in enumerate(self.domains, 1):
            self.row({"num": i, "key": "queued", "domain": domain, "status": "QUEUED",
                      "step": f"Waiting in the queue (position {i})", "detail": ""})

        self.log(f"Starting {total} site(s) with {workers} parallel worker(s). "
                 f"Everything runs on the servers - nothing is downloaded here.", "INFO")
        self._progress(0, total, f"0/{total} sites finished")

        waiting_for_refresh = set()
        refreshed_through = 0

        def refresh_and_release():
            nonlocal refreshed_through
            self.refresh_wpt(self._results[refreshed_through:])
            refreshed_through = len(self._results)
            for domain in waiting_for_refresh:
                self._site_done(domain)
            waiting_for_refresh.clear()

        def worker():
            while True:
                domain = self._queue_take()
                if domain is None:
                    return
                try:
                    site = self.SITE_CLASS(domain, self)
                    site.run()
                    new_site = site.state.get("new") or {}
                    # Keep the claim if batch finalization can still refresh WP Toolkit.
                    if not new_site.get("domain") or new_site.get("wpt_refreshed"):
                        self._site_done(domain)
                    else:
                        with self._q_cv:
                            waiting_for_refresh.add(domain)
                finally:
                    self._queue_release(domain)
                    self.close_thread_conns()

        try:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for f in [ex.submit(worker) for _ in range(workers)]:
                    f.result()
            if self._deferred_sites and not self.stopped():
                refresh_and_release()
                extra = self._deferred_sites()
                if extra:
                    with self._q_cv:
                        self._pending.extend(extra)
                    self.domains.extend(extra)
                    total += len(extra)
                    if self.work_tracker:
                        self.work_tracker.plan(extra, tuple(k for k, _label in self.SITE_CLASS.STEPS))
                    for domain in extra:
                        self.row({"key": "queued", "domain": domain, "status": "QUEUED",
                                  "step": "Site lock released. Waiting in queue.", "detail": ""})
                    with ThreadPoolExecutor(max_workers=workers) as ex:
                        for f in [ex.submit(worker) for _ in range(workers)]:
                            f.result()
            failed = [r["domain"] for r in self._results if not r["ok"]]
            with self._q_cv:
                unfinished = sorted(self._paused | set(self._pending))
            if failed or unfinished:
                # a retry would otherwise have to push the package over the slow
                # link again, so it stays put until the whole queue is green
                why = (f"{len(failed)} site(s) failed" if failed else "") \
                    + (" and " if failed and unfinished else "") \
                    + (f"{len(unfinished)} site(s) never ran" if unfinished else "")
                self.log(f"{why} - the WordPress package is kept on the new server so a "
                         f"retry does not upload it again.", "WARN")
            else:
                self.drop_remote_package()

            refresh_and_release()
        finally:
            # the link belongs to the session, so it stays open until the user
            # presses Disconnect - only this run's own connections are dropped
            self.close_thread_conns()

        never_ran = sorted(self._paused | set(self._pending))
        if never_ran:
            self.log(f"{len(never_ran)} site(s) were still paused when the run ended: "
                     f"{', '.join(never_ran[:6])}", "WARN")
        ok = sum(1 for r in self._results if r["ok"])
        failed = [r["domain"] for r in self._results if not r["ok"]]
        self.save_state()
        summary = (f"{ok}/{total} site(s) migrated and cleaned"
                   + (f"; failed: {', '.join(failed[:5])}" if failed else "")
                   + (f"; {len(never_ran)} left paused" if never_ran else ""))
        return {"ok": not failed and not never_ran, "summary": summary,
                "job_id": self.job_id, "dir": self.dir, "results": self._results,
                "paused": never_ran}
