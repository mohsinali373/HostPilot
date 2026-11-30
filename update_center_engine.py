"""Update Center - the tool side.

The tool only PLANS: it puts a runner (uc_runner.py), one job file and one cron file on the server, and later
reads the results back.  The server does the work by itself, so schedules run with the laptop and the browser
off.  Everything a schedule needs lives under /root/.wpsched on that server:

    runner.py   jobs/<id>.json   zips/<id>/*.zip   runs/<id>/<run>.json|.log|live.json   /etc/cron.d/wpsched-<id>

Who may see what is decided here (owner / admin), not on the screen: every read goes through `visible()`.
"""
import hashlib
import html
import json
import os
import re
import shlex
import threading
import time
import uuid
import zipfile

import auth
import mail_relay
import uc_runner
import wp_clean_engine as ce
import wp_migrate_engine as wme
import work_progress

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUNNER_LOCAL = os.path.join(BASE_DIR, "uc_runner.py")
UPLOAD_ROOT = os.path.join(BASE_DIR, "Update Center Data", "uploads")
REMOTE_HOME = "/root/.wpsched"
CRON_DIR = "/etc/cron.d"
MAX_ZIP_BYTES = 100 * 1024 * 1024
with open(RUNNER_LOCAL, encoding="utf-8") as _runner_source:
    RUNNER_VERSION_LOCAL = (re.search(r'RUNNER_VERSION = "([^"]+)"', _runner_source.read()) or [None, ""])[1]
RESCHEDULE_BUFFER = 5 * 60            # a schedule cannot be changed in the last 5 minutes before it starts
SHORT_LEAD = 120                      # a one-time start closer than this is not given to cron (see create_schedule)
MIN_START = 3                         # a new one-time schedule must start at least this many seconds from now
MIN_LEAD = 60                         # a new (or moved) one-time schedule must start at least a minute from now (cron works in minutes)

PENDING, RUNNING, DONE, CANCELLED, MISSED, CONFLICT = "PENDING", "RUNNING", "DONE", "CANCELLED", "MISSED", "SKIPPED_CONFLICT"
FINAL_RUN = {"COMPLETED", "COMPLETED_WITH_ISSUES", "MISSED", "SKIPPED_CONFLICT", "DRY_RUN"}

_db_ready = threading.Lock()
_db_done = {"v": False}


class UCError(Exception):
    """A problem the user can read."""


# ------------------------------------------------------------------------------------------------ database
def init_db():
    with _db_ready:
        if _db_done["v"]:
            return
        auth._exec("""CREATE TABLE IF NOT EXISTS uc_schedules (
            id VARCHAR(40) PRIMARY KEY, owner VARCHAR(191) NOT NULL, batch_id VARCHAR(40), server_id VARCHAR(40),
            server_name VARCHAR(191), kind VARCHAR(10), tz VARCHAR(64), local_date VARCHAR(10), local_time VARCHAR(8),
            weekdays VARCHAR(20), next_run BIGINT, status VARCHAR(24), options TEXT, sites TEXT, zips TEXT,
            created_at BIGINT, updated_at BIGINT, last_status VARCHAR(30), last_run_id VARCHAR(40),
            last_finished BIGINT, last_summary TEXT)""")
        if auth._db_engine == "mysql":
            column = auth._exec("""SELECT CHARACTER_MAXIMUM_LENGTH AS width
                FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA=DATABASE()
                AND TABLE_NAME='uc_schedules' AND COLUMN_NAME='local_time'""", fetch="one")
            if column and column["width"] < 8:
                auth._exec("ALTER TABLE uc_schedules MODIFY local_time VARCHAR(8)")
        auth._exec("""CREATE TABLE IF NOT EXISTS uc_runs (
            id VARCHAR(100) PRIMARY KEY, schedule_id VARCHAR(40), owner VARCHAR(191), server_name VARCHAR(191),
            status VARCHAR(30), started BIGINT, finished BIGINT, summary TEXT, result LONGTEXT)""")
        auth._exec("""CREATE TABLE IF NOT EXISTS uc_hidden (
            username VARCHAR(191) NOT NULL, sched_id VARCHAR(40) NOT NULL, at BIGINT, PRIMARY KEY (username, sched_id))""")
        auth._exec("""CREATE TABLE IF NOT EXISTS uc_summary_hidden (
            username VARCHAR(191) NOT NULL, run_id VARCHAR(100) NOT NULL,
            PRIMARY KEY (username, run_id))""")
        try:
            auth._exec("CREATE INDEX idx_uc_sched_owner ON uc_schedules(owner)")
        except Exception:
            pass
        _db_done["v"] = True


def _row(r):
    if not r:
        return None
    r = dict(r)
    for k in ("options", "sites", "zips", "last_summary"):
        try:
            r[k] = json.loads(r[k]) if r.get(k) else ({} if k != "zips" else [])
        except ValueError:
            r[k] = {} if k != "zips" else []
    return r


def visible(user, sched_id):
    """The schedule if this user may see it (owner, or admin), else None - callers answer 404 either way."""
    init_db()
    r = _row(auth._exec("SELECT * FROM uc_schedules WHERE id=?", (sched_id,), "one"))
    if not r:
        return None
    if user.get("role") == "admin" or str(r["owner"]).lower() == str(user.get("username", "")).lower():
        return r
    return None


def list_schedules(user):
    init_db()
    if user.get("role") == "admin":
        rows = auth._exec("SELECT * FROM uc_schedules ORDER BY COALESCE(next_run, 0) DESC, created_at DESC", (), "all")
    else:
        rows = auth._exec("SELECT * FROM uc_schedules WHERE LOWER(owner)=LOWER(?) ORDER BY COALESCE(next_run, 0) DESC, created_at DESC",
                          (user["username"],), "all")
    hidden = {x["sched_id"] for x in auth._exec("SELECT sched_id FROM uc_hidden WHERE LOWER(username)=LOWER(?)", (user["username"],), "all")}
    schedules = [_row(r) for r in rows if r["id"] not in hidden]
    for schedule in schedules:
        reboot_id = schedule.get("last_run_id") or ""
        if not reboot_id.endswith("-reboot"):
            continue
        update = auth._exec(
            "SELECT id, status, finished, summary FROM uc_runs WHERE id=? AND schedule_id=?",
            (reboot_id[:-len("-reboot")], schedule["id"]), "one")
        if update:
            schedule["reboot_status"] = schedule["last_status"]
            schedule.update(last_run_id=update["id"], last_status=update["status"],
                            last_summary=json.loads(update["summary"] or "{}"))
    cleared = {x["run_id"] for x in auth._exec(
        "SELECT run_id FROM uc_summary_hidden WHERE LOWER(username)=LOWER(?)", (user["username"],), "all")}
    for schedule in schedules:
        schedule["summary_hidden"] = schedule.get("last_run_id") in cleared
    return schedules


def is_finished(s):
    """A row whose work is over and needs nothing more: a run started right now that ended, or a one-time schedule
    that ran or was cancelled.  Pending / running ones and missed / skipped schedules (they wait to be moved) are not."""
    if s["status"] == RUNNING:
        return False
    if s["kind"] == "instant":
        return True
    return s["status"] in (DONE, CANCELLED)


def clear_finished(user):
    """'Clear Summary': the finished results leave this user's list (and so the summary and the Available updates
    list).  Nothing is deleted - Activity Logs still open their run summaries."""
    now = int(time.time())
    n = 0
    insert = "INSERT IGNORE" if auth._db_engine == "mysql" else "INSERT OR IGNORE"
    for s in list_schedules(user):
        if s.get("last_run_id") and not s["summary_hidden"] and s["status"] != RUNNING:
            auth._exec(insert + " INTO uc_summary_hidden (username, run_id) VALUES (?,?)",
                       (user["username"], s["last_run_id"]))
            n += 1
        if is_finished(s):
            try:
                auth._exec("INSERT INTO uc_hidden (username, sched_id, at) VALUES (?,?,?)", (user["username"], s["id"], now))
                if not s.get("last_run_id"):
                    n += 1
            except Exception:       # noqa - already hidden
                pass
    return n


def list_runs(user, sched_id=None, limit=50):
    init_db()
    q, args = "SELECT id, schedule_id, owner, server_name, status, started, finished, summary FROM uc_runs", []
    where = []
    if user.get("role") != "admin":
        where.append("LOWER(owner)=LOWER(?)"); args.append(user["username"])
    if sched_id:
        where.append("schedule_id=?"); args.append(sched_id)
    if where:
        q += " WHERE " + " AND ".join(where)
    rows = auth._exec(q + " ORDER BY started DESC LIMIT %d" % int(limit), tuple(args), "all")
    for r in rows:
        try:
            r["summary"] = json.loads(r["summary"] or "{}")
        except ValueError:
            r["summary"] = {}
    return rows


def get_run(user, run_id):
    init_db()
    r = auth._exec("SELECT * FROM uc_runs WHERE id=?", (run_id,), "one")
    if not r or not (user.get("role") == "admin" or str(r["owner"]).lower() == user["username"].lower()):
        return None
    r = dict(r)
    for k in ("summary", "result"):
        try:
            r[k] = json.loads(r[k] or "{}")
        except ValueError:
            r[k] = {}
    return r


# ------------------------------------------------------------------------------------------------ zips (before upload)
def inspect_zip(path):
    """What a plugin / theme zip is: {type, slug, name, version, size, hits} or {error}."""
    try:
        size = os.path.getsize(path)
        if size > MAX_ZIP_BYTES:
            return {"error": "bigger than %d MB" % (MAX_ZIP_BYTES // 1048576)}
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n and not n.startswith("__MACOSX")]
            if z.testzip():
                return {"error": "the zip is damaged"}
            if any(n.startswith("/") or ".." in n.split("/") for n in names):
                return {"error": "the zip has unsafe file paths"}
            tops = {n.split("/")[0] for n in names}
            if len(tops) != 1 or not any("/" in n for n in names):
                return {"error": "the zip must hold exactly one plugin or theme folder"}
            slug = tops.pop()
            kind, name, ver = "", "", ""

            def head(member):
                return z.read(member)[:8192].decode("utf-8", "replace")

            style = "%s/style.css" % slug
            if style in names:
                h = head(style)
                m = re.search(r"^\s*(?:/\*)?\s*Theme Name:\s*(.+)$", h, re.M | re.I)
                if m:
                    kind, name = "theme", m.group(1).strip()
                    v = re.search(r"^\s*Version:\s*(.+)$", h, re.M | re.I)
                    ver = v.group(1).strip() if v else ""
            if not kind:
                for n in names:
                    if n.count("/") == 1 and n.lower().endswith(".php"):
                        h = head(n)
                        m = re.search(r"^[ \t/*#@]*Plugin Name:\s*(.+)$", h, re.M | re.I)
                        if m:
                            kind, name = "plugin", m.group(1).strip()
                            v = re.search(r"^[ \t/*#@]*Version:\s*(.+)$", h, re.M | re.I)
                            ver = v.group(1).strip() if v else ""
                            break
            if not kind:
                return {"error": "no plugin header (Plugin Name:) and no theme style.css (Theme Name:) found"}
            if not ver:
                return {"error": "the zip has no Version in its header"}
            hits = []
            for n in names:
                if n.lower().endswith((".php", ".js", ".html", ".phtml")) and z.getinfo(n).file_size < 3 * 1048576:
                    for label in ce.scan_text_for_malware(z.read(n).decode("utf-8", "replace")):
                        hits.append({"file": n, "rule": label})
                if len(hits) >= 25:
                    break
            return {"type": kind, "slug": slug, "name": name, "version": ver, "size": size, "hits": hits}
    except zipfile.BadZipFile:
        return {"error": "this is not a zip file"}
    except Exception as e:      # noqa
        return {"error": "%s: %s" % (type(e).__name__, e)}


# ------------------------------------------------------------------------------------------------ server side
_OP = threading.local()


def set_progress(cb):
    """The web layer hands one callback cb(text, percent_or_None, level) to the thread that runs an action, so the page can
    show each step while the request is still working.  None removes it."""
    _OP.cb = cb


def step(text, pct=None, level="INFO"):
    cb = getattr(_OP, "cb", None)
    if cb:
        try:
            cb(text, pct, level)
        except Exception:       # noqa - a progress line must never break the action
            pass


# One SSH connection per server is kept open and shared by every action and every poll (the console and the progress bar
# ask the server every few seconds).  Logging in again each time was what made every click wait.  The engine functions
# still call _connect() ... r.close(); they get a lease on the shared connection and close() only gives it back.
_POOL = {}
_POOL_LOCK = threading.Lock()
_POOL_STATE = {"sweeper": False}
POOL_IDLE = 300             # an unused connection is closed after this many seconds
POOL_PROBE_AFTER = 15       # one idle for longer is tested with a trivial command before it is handed out again


class _Lease(object):
    def __init__(self, entry):
        self._e = entry
        self._open = True

    def __getattr__(self, name):
        return getattr(self._e["r"], name)

    def close(self):
        if not self._open:
            return
        self._open = False
        stale = None
        with _POOL_LOCK:
            self._e["users"] -= 1
            self._e["last"] = time.time()
            if self._e["users"] <= 0 and _POOL.get(self._e["key"]) is not self._e:
                stale = self._e["r"]            # it was dropped from the pool while in use: nobody else will close it
        if stale is not None:
            stale.close()


def _pool_key(server):
    raw = "|".join(str(server.get(k) or "") for k in ("host", "ssh_port", "ssh_user", "ssh_priv_key", "ssh_password", "ssh_passphrase"))
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def _pool_alive(entry):
    r = entry["r"]
    try:
        t = r.client.get_transport() if r.client else None
    except Exception:       # noqa
        t = None
    if not t or not t.is_active():
        return False
    if entry["users"] <= 1 and time.time() - entry["last"] > POOL_PROBE_AFTER:
        try:
            rc, out, _err = r.run("echo ok", timeout=10, retry_on_drop=False)
            return rc == 0 and "ok" in out
        except Exception:       # noqa
            return False
    return True


def _pool_sweep():
    """Close the connections nobody has used for POOL_IDLE seconds."""
    old = []
    with _POOL_LOCK:
        for key, e in list(_POOL.items()):
            if e["users"] <= 0 and time.time() - e["last"] > POOL_IDLE:
                del _POOL[key]
                old.append(e["r"])
    for r in old:
        try:
            r.close()
        except Exception:       # noqa
            pass


def _pool_sweeper():
    while True:
        time.sleep(60)
        _pool_sweep()


def _connect(server):
    name = server.get("name", server.get("host", "server"))
    key = _pool_key(server)
    if not _POOL_STATE["sweeper"]:
        _POOL_STATE["sweeper"] = True
        threading.Thread(target=_pool_sweeper, name="uc-ssh-pool", daemon=True).start()
    _pool_sweep()
    with _POOL_LOCK:
        e = _POOL.get(key)
        if e:
            e["users"] += 1                     # reserved: the sweeper leaves it alone
    if e:
        if _pool_alive(e):
            e["last"] = time.time()
            step("Using the open connection to %s." % name)
            return _Lease(e)
        with _POOL_LOCK:                        # it died (a reboot, a dropped link): forget it and log in again
            e["users"] -= 1
            if _POOL.get(key) is e:
                del _POOL[key]
        if e["users"] <= 0:
            try:
                e["r"].close()
            except Exception:       # noqa
                pass
    step("Connecting to %s over SSH ..." % name)
    r = wme.Remote(dict(server), lambda m, l="INFO": step(m, None, l), "update-center")
    r.connect()
    step("Connected.")
    entry = {"r": r, "users": 1, "last": time.time(), "key": key}
    with _POOL_LOCK:
        other = _POOL.get(key)
        if other:                               # another request connected meanwhile: share that one
            other["users"] += 1
            use = other
        else:
            _POOL[key] = entry
            use = entry
    if use is not entry:
        r.close()
    return _Lease(use)


def _run(r, cmd, timeout=120):
    rc, out, err = r.run(cmd, timeout=timeout)
    return rc, ((out or "") + (err or "")).strip()


def deploy_runner(r):
    """Put the runner on the server (only when its content differs) and create the folders."""
    with open(RUNNER_LOCAL, "rb") as source:
        local = source.read()
    with open(os.path.join(BASE_DIR, "overall_progress.py"), "rb") as source:
        estimator = source.read()
    estimator_hash = hashlib.sha256(estimator).hexdigest()
    _, have_estimator = _run(r, "mkdir -p %s && chmod 700 %s; sha256sum %s/overall_progress.py 2>/dev/null | cut -d' ' -f1"
                            % (REMOTE_HOME, REMOTE_HOME, REMOTE_HOME))
    if have_estimator.strip() != estimator_hash:
        _put_file(r, "%s/overall_progress.py" % REMOTE_HOME, estimator, 0o600)
    want = hashlib.sha256(local).hexdigest()
    step("Checking the helper program on the server ...", 10)
    rc, probe = _run(r, "mkdir -p %s/{jobs,runs,zips,rb} && chmod 700 %s; sha256sum %s/runner.py 2>/dev/null | cut -d' ' -f1; echo '#POSTBOOT#'; cat %s/wpsched-postboot 2>/dev/null"
                     % (REMOTE_HOME, REMOTE_HOME, REMOTE_HOME, CRON_DIR))
    have, _, have_post = probe.partition("#POSTBOOT#")
    have = have.strip()
    if have != want:
        step("Copying the helper program to the server ...", 15)
        _put_file(r, "%s/runner.py" % REMOTE_HOME, local, 0o700)
        rc, out = _run(r, "python3 %s/runner.py version" % REMOTE_HOME)
        if rc != 0 or not out.strip():
            raise UCError("python3 could not start the runner on the server: %s" % out[:200])
    else:
        out = RUNNER_VERSION_LOCAL
    # after a reboot the server finishes what the run started: wait for the services, restart LiteSpeed, say it is back
    post = ("# Update Center: finish a graceful reboot (restart LiteSpeed, send the 'back online' note)\n"
            "SHELL=/bin/bash\n"
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
            "@reboot root /usr/bin/python3 %s/runner.py postboot >> %s/cron.log 2>&1\n" % (REMOTE_HOME, REMOTE_HOME))
    if have_post.strip() != post.strip():
        _put_file(r, "%s/wpsched-postboot" % CRON_DIR, post, 0o644, root=True)
    return out.strip()


def pending_site_claim_servers():
    init_db()
    return {row["server_id"] for row in auth._exec(
        "SELECT DISTINCT server_id FROM uc_schedules WHERE status IN (?, ?) OR (kind='weekly' AND status=?)",
        (PENDING, RUNNING, CONFLICT), "all") if row["server_id"]}


def poll_site_claim(server, admit, idle, upgrade=False, release_sites=None):
    """A fixed SSH mailbox. The runner holds its host lock until all mutations finish."""
    r = _connect(server)
    try:
        if upgrade:
            deploy_runner(r)
        rc, body = _run(r, "if flock -n {0}/run.lock true; then "
                        "if ! compgen -G '{0}/postboot/*.json' >/dev/null; then echo IDLE; fi; "
                        "elif test -f {0}/site-claim.json; then cat {0}/site-claim.json; fi"
                        .format(REMOTE_HOME), 12)
        if rc:
            raise UCError("could not read the site claim mailbox")
        if body == "IDLE":
            idle(server["id"])
            return
        if release_sites:
            rc, completed = _run(r, "cat %s/site-done.json 2>/dev/null" % REMOTE_HOME, 12)
            if rc == 0 and completed:
                progress = json.loads(completed)
                release_sites(server["id"], progress.get("nonce"), progress.get("domains"))
        if not body:
            return
        request = json.loads(body)
        nonce = request["nonce"]
        job_id = request["job"]
        if not re.fullmatch(r"[a-f0-9]{32}", nonce) or not re.fullmatch(r"[a-f0-9]{16}", job_id):
            raise UCError("invalid site claim request")
        response = "%s/site-claim-%s.json" % (REMOTE_HOME, nonce)
        rc, _ = _run(r, "test -f %s" % shlex.quote(response), 12)
        if rc == 0:
            return
        schedule = _row(auth._exec("SELECT * FROM uc_schedules WHERE id=? AND server_id=?",
                                   (job_id, server["id"]), "one"))
        if not schedule:
            return  # an instant run can be launched just before its schedule row is committed
        partial = request.get("partial") is True
        result = "This schedule was cancelled."
        if schedule["status"] != CANCELLED:
            args = (server["id"], nonce, schedule["owner"], request["domains"])
            result = admit(*args, partial=True) if partial else admit(*args)
        response_data = {"error": "", "blocked": result} if isinstance(result, dict) else {"error": result}
        _write_atomic(r, response, json.dumps(response_data))
    finally:
        r.close()


def when_epoch(r, tz, time_text, date_text="", weekdays=None):
    cmd = "python3 %s/runner.py when --tz %s --time %s" % (REMOTE_HOME, shlex.quote(tz), shlex.quote(time_text))
    if date_text:
        cmd += " --date %s" % shlex.quote(date_text)
    if weekdays:
        cmd += " --weekdays %s" % ",".join(str(int(x)) for x in weekdays)
    rc, out = _run(r, cmd, 60)
    out = out.strip().splitlines()[-1] if out.strip() else ""
    if not out.isdigit() or int(out) == 0:
        raise UCError("that date / time / timezone is not valid (%s)" % (out or "no answer"))
    return int(out)


def cron_text(job_id, spec):
    hh, mm = spec["local_time"].split(":")[:2]
    sec = int(spec["local_time"].split(":")[2]) if spec["local_time"].count(":") > 1 else 0
    if spec["kind"] == "once":
        y, mo, d = spec["local_date"].split("-")
        when_part = "%d %d %d %d *" % (int(mm), int(hh), int(d), int(mo))
    else:
        dows = sorted({(int(x) + 1) % 7 for x in spec["weekdays"]})       # python Mon=0  ->  cron Sun=0
        when_part = "%d %d * * %s" % (int(mm), int(hh), ",".join(str(x) for x in dows))
    return ("# Update Center schedule %s - managed by HostPilot\nSHELL=/bin/bash\n"
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\nCRON_TZ=%s\n"
            "%s root %s/usr/bin/python3 %s/runner.py run --job %s >> %s/cron.log 2>&1\n" % (
                job_id, spec["tz"], when_part, ("sleep %d; " % sec) if sec else "", REMOTE_HOME, job_id, REMOTE_HOME))


def _put_file(r, path, text, mode=0o600, root=False):
    """Write a file on the server in ONE round trip: the text goes in through stdin to `<path>.new`, which gets its mode (and
    owner root for /etc/cron.d), is moved over `path`, and the server answers with the sha256 of what it now holds."""
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    new, final = shlex.quote(path + ".new"), shlex.quote(path)
    cmd = "cat > %s && chmod %o %s && %smv -f %s %s && sha256sum %s | cut -d' ' -f1" % (
        new, mode, new, ("chown root:root %s && " % new) if root else "", new, final, final)
    rc, out, err = r.run_input(cmd, data, timeout=120)
    if rc != 0 or out.strip().splitlines()[-1:] != [hashlib.sha256(data).hexdigest()]:
        raise UCError("the server did not keep %s as written%s" % (os.path.basename(path), (": " + err.strip()[:120]) if err.strip() else ""))


def _write_atomic(r, path, text, mode=0o600):
    _put_file(r, path, text, mode)


def install_cron(r, job_id, spec):
    _put_file(r, "%s/wpsched-%s" % (CRON_DIR, job_id), cron_text(job_id, spec), 0o644, root=True)


def remove_cron(r, job_id):
    _run(r, "rm -f %s/wpsched-%s %s/wpsched-%s.new" % (CRON_DIR, job_id, CRON_DIR, job_id))


def _validate_spec(spec):
    if spec.get("kind") not in ("once", "weekly"):
        raise UCError("choose one-time or weekly")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?", str(spec.get("local_time", ""))):
        raise UCError("the time must look like 02:30 (or 02:30:15)")
    if spec["kind"] == "weekly" and len(str(spec["local_time"])) > 5:
        raise UCError("a weekly schedule runs at whole minutes - leave the seconds out")
    if not re.fullmatch(r"[A-Za-z_]+(/[A-Za-z0-9_+\-]+){0,2}", str(spec.get("tz", ""))):
        raise UCError("the timezone is not valid")
    if spec["kind"] == "once" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(spec.get("local_date", ""))):
        raise UCError("pick the date")
    if spec["kind"] == "weekly":
        wd = spec.get("weekdays") or []
        if not wd or any(not isinstance(x, int) or not 0 <= x <= 6 for x in wd):
            raise UCError("pick at least one day of the week")


def _clean_options(o, need_update=True):
    o = o or {}
    out = {k: bool(o.get(k)) for k in ("wp_plugins", "wp_themes", "wp_core", "wc_db", "auto_cleanup", "allow_root_fallback",
                                       "srv_os", "srv_cpanel", "srv_ea", "srv_plugins", "srv_other", "reboot_after", "reboot_only")}
    out["allow_root_fallback"] = bool(o.get("allow_root_fallback", True))
    try:
        out["parallel"] = max(1, min(30, int(o.get("parallel") or 3)))
    except (TypeError, ValueError):
        out["parallel"] = 3
    only = {}                                        # update only these plugins / themes (the page's "Update" button)
    if isinstance(o.get("only"), dict):
        for k in ("plugin", "theme"):
            if o["only"].get(k) is not None:
                only[k] = [x for x in (str(v).strip().lower() for v in (o["only"].get(k) or [])) if SLUG_RE.match(x)][:500]
    if only:
        out["only"] = only
    raw = o.get("emails") or ""
    raw = " ".join(raw) if isinstance(raw, list) else str(raw)
    out["emails"] = [e for e in re.split(r"[,\s;]+", raw) if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e)]
    if out["reboot_only"]:                 # a direct reboot does nothing else
        for k in ("wp_plugins", "wp_themes", "wp_core", "wc_db", "srv_os", "srv_cpanel", "srv_ea", "srv_plugins", "srv_other", "reboot_after"):
            out[k] = False
    elif need_update and not any(out[k] for k in ("wp_plugins", "wp_themes", "wp_core", "wc_db", "srv_os", "srv_cpanel", "srv_ea", "srv_plugins", "srv_other")):
        raise UCError("tick at least one thing to update")
    return out


def _stage_zips(r, job_id, zip_ids, owner):
    """Upload the zips the user dropped in the boxes to this server; returns the job's zip records."""
    recs = []
    if not zip_ids:
        return recs
    _run(r, "mkdir -p %s/zips/%s && chmod 700 %s/zips/%s" % (REMOTE_HOME, job_id, REMOTE_HOME, job_id))
    for zid in zip_ids:
        meta = _upload_meta(zid, owner)
        if meta.get("blocked") and not meta.get("allowed"):
            raise UCError("%s was flagged by the malware scan - review it and press Allow, or remove it" % meta["file"])
        local = os.path.join(UPLOAD_ROOT, zid, meta["file"])
        remote = "%s/zips/%s/%s" % (REMOTE_HOME, job_id, meta["file"])
        tracker = getattr(getattr(_OP, "cb", None), "work", None)
        if tracker is None:
            r.sftp.put(local, remote)
        else:
            with tracker.measure("Uploading " + meta["file"], "bytes", os.path.getsize(local)) as update:
                r.sftp.put(local, remote, callback=update)
        rec = dict((k, meta[k]) for k in ("file", "type", "slug", "name", "version"))
        rec["zid"] = zid
        rec["used"] = False
        recs.append(rec)
    return recs


def _upload_meta(zid, owner):
    if not re.fullmatch(r"[0-9a-f]{12}", str(zid)):
        raise UCError("unknown upload")
    p = os.path.join(UPLOAD_ROOT, zid, "meta.json")
    if not os.path.exists(p):
        raise UCError("an uploaded file is no longer there - upload it again")
    meta = json.load(open(p, encoding="utf-8"))
    if str(meta.get("owner", "")).lower() != str(owner).lower():
        raise UCError("unknown upload")
    return meta


def save_upload(owner, filename, data, keep=False):
    """Keep a dropped zip in the tool's temp folder until a schedule / run takes it.  Returns its record.
    keep=True (the Install dialog): the zip stays in the tool's zip list after an install, until the user removes it."""
    name = re.sub(r"[^A-Za-z0-9._\-]", "_", os.path.basename(filename or "file.zip"))
    if not name.lower().endswith(".zip"):
        raise UCError("%s is not a zip file" % name)
    zid = uuid.uuid4().hex[:12]
    folder = os.path.join(UPLOAD_ROOT, zid)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with open(path, "wb") as f:
        f.write(data)
    info = inspect_zip(path)
    if info.get("error"):
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
        raise UCError("%s: %s" % (name, info["error"]))
    meta = dict(info, id=zid, file=name, owner=owner, blocked=bool(info["hits"]), allowed=False, saved=int(time.time()), keep=bool(keep))
    json.dump(meta, open(os.path.join(folder, "meta.json"), "w", encoding="utf-8"))
    return meta


def list_uploads(owner, kind=None):
    """The zips this user keeps in the tool (newest first), optionally only plugin or theme zips."""
    out = []
    try:
        names = os.listdir(UPLOAD_ROOT)
    except OSError:
        return out
    for zid in names:
        p = os.path.join(UPLOAD_ROOT, zid, "meta.json")
        if not re.fullmatch(r"[0-9a-f]{12}", zid) or not os.path.isfile(p):
            continue
        try:
            m = json.load(open(p, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not m.get("keep") or str(m.get("owner", "")).lower() != str(owner).lower() or (kind and m.get("type") != kind):
            continue
        out.append({k: m.get(k) for k in ("id", "file", "type", "slug", "name", "version", "size", "hits", "blocked", "allowed", "saved")})
    return sorted(out, key=lambda m: m.get("saved") or 0, reverse=True)


def allow_upload(owner, zid):
    meta = _upload_meta(zid, owner)
    meta["allowed"] = True
    json.dump(meta, open(os.path.join(UPLOAD_ROOT, zid, "meta.json"), "w", encoding="utf-8"))
    return meta


def drop_upload(owner, zid):
    import shutil
    _upload_meta(zid, owner)
    shutil.rmtree(os.path.join(UPLOAD_ROOT, zid), ignore_errors=True)


def purge_from_servers(user, meta, server_of):
    """The user removed a zip: delete its copies from every server that still holds it (the zips folders of earlier runs).
    A schedule that is still waiting or running keeps its copy (it needs it).  Returns (servers cleaned, notes)."""
    init_db()
    cleaned, notes = 0, []
    rows = [_row(r) for r in auth._exec("SELECT * FROM uc_schedules WHERE LOWER(owner)=LOWER(?)", (user["username"],), "all")]
    for s in rows:
        mine = [z for z in s["zips"] if z.get("zid") == meta.get("id") or
                (not z.get("zid") and (z.get("file"), z.get("slug"), z.get("version")) == (meta.get("file"), meta.get("slug"), meta.get("version")))]
        if not mine:
            continue
        if s["status"] in (PENDING, RUNNING):
            notes.append("%s: kept, a %s schedule still needs it" % (s["server_name"], "running" if s["status"] == RUNNING else "waiting"))
            continue
        try:
            r = _connect(server_of(s))
        except Exception as e:      # noqa - the server may be gone; the tool's own copy is removed anyway
            notes.append("%s: could not reach the server (%s)" % (s["server_name"], e))
            continue
        try:
            for z in mine:
                _run(r, "rm -f %s" % shlex.quote("%s/zips/%s/%s" % (REMOTE_HOME, s["id"], z["file"])))
            job_path = "%s/jobs/%s.json" % (REMOTE_HOME, s["id"])
            rc, body = _run(r, "cat %s" % shlex.quote(job_path))
            try:
                job = json.loads(body)
                job["zips"] = [z for z in job.get("zips", []) if z not in mine and z.get("file") not in [m["file"] for m in mine]]
                _write_atomic(r, job_path, json.dumps(job, indent=1))
            except ValueError:
                pass
        finally:
            r.close()
        keep = [z for z in s["zips"] if z not in mine]
        auth._exec("UPDATE uc_schedules SET zips=?, updated_at=? WHERE id=?", (json.dumps(keep), int(time.time()), s["id"]))
        cleaned += 1
    return cleaned, notes


def release_uploads(zip_ids):
    """The zips now live on the server; the tool's temp copies are no longer needed (zips the user keeps in the list stay)."""
    import shutil
    for zid in zip_ids or []:
        if re.fullmatch(r"[0-9a-f]{12}", str(zid)):
            try:
                if json.load(open(os.path.join(UPLOAD_ROOT, zid, "meta.json"), encoding="utf-8")).get("keep"):
                    continue
            except (OSError, ValueError):
                pass
            shutil.rmtree(os.path.join(UPLOAD_ROOT, zid), ignore_errors=True)


# ------------------------------------------------------------------------------------------------ schedules
def _job_json(sched_id, owner, server, spec, options, sites, zips, run_at):
    if mail_relay.is_configured():          # the tool mails the result itself: the server's exim stays out of it
        options = dict(options, mail_by_app=True)
    return {"id": sched_id, "owner": owner, "server_name": server.get("name", server.get("host", "")), "version": 1,
            "schedule": {"kind": spec["kind"], "tz": spec["tz"], "time": spec["local_time"], "date": spec.get("local_date", ""),
                         "weekdays": spec.get("weekdays", []), "run_at_utc": run_at, "recurring": bool(spec.get("recurring", True))},
            "options": options, "sites": sites, "zips": zips, "retired_zips": []}


def _server_now(r):
    rc, out = _run(r, "date +%s", 30)
    out = out.strip().splitlines()[-1] if out.strip() else ""
    if not out.isdigit():
        raise UCError("could not read the time of the server")
    return int(out)


def create_schedule(user, server, spec, options, sites, zip_ids=None, batch_id=None, release=True):
    """One schedule on one server.  Raises UCError with a readable message; nothing is left half-done.
    A one-time schedule may use any time, seconds included.  Cron only knows whole minutes and must be set up a bit
    ahead, so a start that is less than SHORT_LEAD seconds away is not given to cron: the server waits in a detached
    shell instead, and the cron.d file only marks the schedule as alive (Cancel / Delete remove it and the waiting
    shell then does not start)."""
    init_db()
    _validate_spec(spec)
    options = _clean_options(options)
    if spec["kind"] == "weekly":
        options["recurring"] = bool(spec.get("recurring", True))
    sites = sites or {"mode": "all"}
    sched_id = uuid.uuid4().hex[:16]
    r = _connect(server)
    saved = False
    try:
        deploy_runner(r)
        step("Working out the start time on the server ...", 30)
        wd = spec.get("weekdays") if spec["kind"] == "weekly" else None
        nxt = when_epoch(r, spec["tz"], spec["local_time"], spec.get("local_date", "") if spec["kind"] == "once" else "", wd)
        server_now, read_at = _server_now(r), time.monotonic()
        short = spec["kind"] == "once" and nxt - server_now < SHORT_LEAD
        if spec["kind"] == "once" and nxt <= server_now + MIN_START:
            raise UCError("that time is already past (or only a moment away) in %s" % spec["tz"])
        if zip_ids:
            step("Sending %d pro zip(s) to the server ..." % len(zip_ids), 45)
        zips = _stage_zips(r, sched_id, zip_ids, user["username"])
        job = _job_json(sched_id, user["username"], server, spec, options, sites, zips, nxt)
        step("Saving the schedule on the server ...", 65)
        _write_atomic(r, "%s/jobs/%s.json" % (REMOTE_HOME, sched_id), json.dumps(job, indent=1))
        step("Saving it in the tool ...", 75)
        now = int(time.time())
        auth._exec("""INSERT INTO uc_schedules (id, owner, batch_id, server_id, server_name, kind, tz, local_date, local_time, weekdays,
                      next_run, status, options, sites, zips, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (sched_id, user["username"], batch_id or "", server.get("id", ""), job["server_name"], spec["kind"], spec["tz"],
                    spec.get("local_date", ""), spec["local_time"], ",".join(str(x) for x in spec.get("weekdays", [])), nxt, PENDING,
                    json.dumps(options), json.dumps(sites), json.dumps(zips), now, now))
        saved = True
        step("Setting the server's alarm ...", 80)
        if short:
            marker = "%s/wpsched-%s" % (CRON_DIR, sched_id)
            _put_file(r, marker, "# Update Center schedule %s - starts at a given second, no cron line\n" % sched_id, 0o644, root=True)
            wait = nxt - (server_now + (time.monotonic() - read_at))      # last, so the writes above are not added to the wait
            if wait < 0:
                raise UCError("the start time passed while the schedule was being prepared - pick a later time")
            wait = max(0, int(wait) - 1)                                   # the launch command itself takes about a second to arrive
            _launch(r, "run --job %s" % sched_id, sched_id, delay=wait, alive=marker)
        else:
            install_cron(r, sched_id, spec)
    except Exception:
        try:
            remove_cron(r, sched_id)
            _run(r, "rm -rf %s/jobs/%s.json %s/zips/%s" % (REMOTE_HOME, sched_id, REMOTE_HOME, sched_id))
        except Exception:
            pass
        if saved:
            auth._exec("DELETE FROM uc_schedules WHERE id=?", (sched_id,))
        raise
    finally:
        r.close()
    if release:
        release_uploads(zip_ids)
    return sched_id


def _guard_editable(s):
    """Pending, or one that did not run (missed / skipped because another task was running) can be changed."""
    if s["kind"] == "instant":
        raise UCError("a run that was started right now cannot be rescheduled - start a new one")
    if s["status"] not in (PENDING, MISSED, CONFLICT):
        raise UCError("only a Pending schedule can be changed (this one is %s)" % s["status"])
    if s["kind"] != "weekly" and s["status"] == PENDING and s["next_run"] and s["next_run"] - time.time() < RESCHEDULE_BUFFER:
        raise UCError("it starts in less than 5 minutes, too late to change")


def reschedule(user, server, sched_id, spec=None, options=None, sites=None, add_zip_ids=None, release=True):
    """Change time / timezone / what to update / new pro zips.  The new job is written and checked on the server
    FIRST; the old schedule is only replaced when that worked."""
    s = visible(user, sched_id)
    if not s:
        raise UCError("schedule not found")
    _guard_editable(s)
    cur = {"kind": s["kind"], "tz": s["tz"], "local_date": s["local_date"], "local_time": s["local_time"],
           "weekdays": [int(x) for x in s["weekdays"].split(",") if x != ""], "recurring": (s["options"] or {}).get("recurring", True)}
    new_spec = dict(cur, **(spec or {}))
    _validate_spec(new_spec)
    new_opts = _clean_options(options if options is not None else s["options"])
    if new_spec["kind"] == "weekly":
        new_opts["recurring"] = bool(new_spec.get("recurring", True))
    new_sites = sites if sites is not None else s["sites"]
    r = _connect(server)
    try:
        deploy_runner(r)
        wd = new_spec.get("weekdays") if new_spec["kind"] == "weekly" else None
        nxt = when_epoch(r, new_spec["tz"], new_spec["local_time"], new_spec.get("local_date", "") if new_spec["kind"] == "once" else "", wd)
        if new_spec["kind"] == "once" and nxt < time.time() + MIN_LEAD:
            raise UCError("that time is already past (or less than a minute away) in %s" % new_spec["tz"])
        job_path = "%s/jobs/%s.json" % (REMOTE_HOME, sched_id)
        _rc, old_job = _run(r, "cat %s" % shlex.quote(job_path))
        try:
            old = json.loads(old_job)
        except ValueError:
            old = {}
        if s["kind"] == "weekly" and s["status"] == PENDING:      # a weekly one may not be changed in the last 5 minutes before its next run
            old_next = when_epoch(r, s["tz"], s["local_time"], "", [int(x) for x in s["weekdays"].split(",") if x != ""] or None)
            if old_next - _server_now(r) < RESCHEDULE_BUFFER:
                raise UCError("it starts in less than 5 minutes, too late to change")
        # the zips that really are on the server (a recurring job gives its zips up after the first run), plus the new ones
        zips = list(old.get("zips", s["zips"])) + _stage_zips(r, sched_id, add_zip_ids, user["username"])
        job = _job_json(sched_id, s["owner"], server, new_spec, new_opts, new_sites, zips, nxt)
        job["retired_zips"] = old.get("retired_zips", [])
        try:
            _write_atomic(r, job_path, json.dumps(job, indent=1))
            install_cron(r, sched_id, new_spec)
        except Exception:
            # the old schedule must stay exactly as it was: put the old job file back
            if old_job.strip():
                try:
                    _write_atomic(r, job_path, old_job)
                except Exception:
                    pass
            raise
    finally:
        r.close()
    if release:
        release_uploads(add_zip_ids)
    auth._exec("""UPDATE uc_schedules SET kind=?, tz=?, local_date=?, local_time=?, weekdays=?, next_run=?, options=?, sites=?, zips=?,
                  status=?, updated_at=? WHERE id=?""",
               (new_spec["kind"], new_spec["tz"], new_spec.get("local_date", ""), new_spec["local_time"],
                ",".join(str(x) for x in new_spec.get("weekdays", [])), nxt, json.dumps(new_opts), json.dumps(new_sites),
                json.dumps(zips), PENDING, int(time.time()), sched_id))
    return nxt


def cancel(user, server, sched_id):
    s = visible(user, sched_id)
    if not s:
        raise UCError("schedule not found")
    r = _connect(server)
    try:
        remove_cron(r, sched_id)
    finally:
        r.close()
    auth._exec("UPDATE uc_schedules SET status=?, updated_at=? WHERE id=?", (CANCELLED, int(time.time()), sched_id))


def delete(user, server, sched_id):
    """Remove the schedule everywhere: cron, job, its zips (they belong to it), and the tool's row."""
    s = visible(user, sched_id)
    if not s:
        raise UCError("schedule not found")
    r = _connect(server)
    try:
        remove_cron(r, sched_id)
        _run(r, "rm -rf %s/jobs/%s.json %s/zips/%s %s/rb/%s" % (REMOTE_HOME, sched_id, REMOTE_HOME, sched_id, REMOTE_HOME, sched_id))
    finally:
        r.close()
    auth._exec("DELETE FROM uc_schedules WHERE id=?", (sched_id,))


def _launch(r, args, job_id=None, delay=0, alive=None):
    """Start the runner fully detached and return at once.  The old 'cd .. && nohup .. &' kept the SSH channel open
    until the run ENDED (its stdin was the channel): the call timed out after 30 s, and the SSH helper then ran the
    same start AGAIN - a second runner that found the lock taken and wrote a 'skipped' record.  So: stdin from
    /dev/null, a new session, and never retried.  If the answer is lost anyway, the server is asked whether it runs."""
    cmd = "cd %s && ( setsid nohup /usr/bin/python3 %s/runner.py %s < /dev/null >> %s/cron.log 2>&1 & ) ; echo STARTED" % (
        REMOTE_HOME, REMOTE_HOME, args, REMOTE_HOME)
    if delay:       # wait first, and only start when the schedule was not cancelled / deleted meanwhile
        wait = "sleep %d; [ -f %s ] && exec /usr/bin/python3 %s/runner.py %s" % (int(delay), shlex.quote(alive), REMOTE_HOME, args)
        cmd = "cd %s && ( setsid nohup sh -c %s < /dev/null >> %s/cron.log 2>&1 & ) ; echo STARTED" % (
            REMOTE_HOME, shlex.quote(wait), REMOTE_HOME)
    try:
        rc, out, err = r.run(cmd, timeout=30, retry_on_drop=False)
        if "STARTED" in (out or ""):
            return True
    except Exception:       # noqa - checked below
        pass
    if job_id:
        rc, out = _run(r, "pgrep -f 'runner.py run --job %s' >/dev/null && echo RUNS || echo NO" % job_id, 30)
        if "RUNS" in out:
            return True
    raise UCError("the server did not confirm the start - press Refresh in a minute to see whether it is running")


def _ensure_idle(r, server):
    """The runner holds run.lock while it works.  Starting another run then only produces a 'skipped' record,
    so say it plainly instead and start nothing."""
    rc, out = _run(r, "flock -n %s/run.lock true && echo IDLE || echo BUSY" % REMOTE_HOME, 30)
    if "BUSY" in out:
        raise UCError("%s is still busy with another Update Center task - wait until it has finished (press Refresh), then start again"
                      % server.get("name", server.get("host", "the server")))


def clean_sites(sites):
    """What the page may ask for: every site, or only some domains of the server.  Paths and users are never taken
    from the page - the runner looks the picked domains up on the server itself.  None = keep what there is."""
    if sites is None:
        return None
    if not isinstance(sites, dict) or sites.get("mode") != "domains":
        return {"mode": "all"}
    doms, seen = [], set()
    for d in sites.get("domains") or []:
        d = str(d).strip().lower()
        if DOMAIN_RE.match(d) and d not in seen:
            seen.add(d)
            doms.append(d)
    if not doms:
        raise UCError("none of the picked sites is a valid domain")
    return {"mode": "domains", "domains": doms[:3000]}


def start_instant(user, server, options, sites, zip_ids=None, dry=False, release=True, ops=None):
    """An ad-hoc run right now (no cron): the job is written and started detached; dry=True only checks."""
    init_db()
    options = _clean_options(options, need_update=not ops)
    sites = sites or {"mode": "all"}
    sched_id = uuid.uuid4().hex[:16]
    spec = {"kind": "instant", "tz": "UTC", "local_time": "", "local_date": "", "weekdays": []}
    r = _connect(server)
    try:
        step("Checking that the server is not busy with another task ...", 8)
        _ensure_idle(r, server)
        deploy_runner(r)
        if zip_ids:
            step("Sending %d pro zip(s) to the server ..." % len(zip_ids), 40)
        zips = _stage_zips(r, sched_id, zip_ids, user["username"])
        job = _job_json(sched_id, user["username"], server, spec, options, sites, zips, int(time.time()))
        if ops:
            job["ops"] = ops
        step("Writing the job on the server ...", 60)
        _write_atomic(r, "%s/jobs/%s.json" % (REMOTE_HOME, sched_id), json.dumps(job, indent=1))
    except Exception:
        _run(r, "rm -rf %s/jobs/%s.json %s/zips/%s" % (REMOTE_HOME, sched_id, REMOTE_HOME, sched_id))
        r.close()
        raise
    try:                    # once started, the job file must stay: the runner reads it again at the end
        step("Starting the %s on the server ..." % ("check" if dry else "update"), 80)
        _launch(r, "run --job %s --now%s" % (sched_id, " --dry-run" if dry else ""), sched_id)
    except UCError:         # it did not start: nothing may be left behind
        _run(r, "rm -rf %s/jobs/%s.json %s/zips/%s" % (REMOTE_HOME, sched_id, REMOTE_HOME, sched_id))
        raise
    finally:
        r.close()
    if release:
        release_uploads(zip_ids)
    step("Started on the server. Now watching its progress.", 98)
    now = int(time.time())
    auth._exec("""INSERT INTO uc_schedules (id, owner, batch_id, server_id, server_name, kind, tz, local_date, local_time, weekdays,
                  next_run, status, options, sites, zips, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (sched_id, user["username"], "", server.get("id", ""), job["server_name"], "instant", "UTC", "", "", "", now, RUNNING,
                json.dumps(dict(options, dry_run=bool(dry), **({"ops": {"action": ops["action"], "kind": ops["kind"], "items": [i["slug"] for i in ops["items"]], "sites": len(sites.get("list", sites.get("domains", [])))}} if ops else {}))),
                json.dumps(sites), json.dumps(zips), now, now))
    return sched_id


def run_now(user, server, sched_id):
    """Start the schedule's job right now, detached on the server (the tool may close)."""
    s = visible(user, sched_id)
    if not s:
        raise UCError("schedule not found")
    if s["owner"] != user["username"]:
        raise UCError("Only the schedule owner can start this run.")
    if s["status"] == CANCELLED:
        raise UCError("This schedule was cancelled.")
    r = _connect(server)
    try:
        _ensure_idle(r, server)
        deploy_runner(r)
        _launch(r, "run --job %s --now" % sched_id, sched_id)
    finally:
        r.close()
    auth._exec("UPDATE uc_schedules SET status=?, updated_at=? WHERE id=?", (RUNNING, int(time.time()), sched_id))


# ------------------------------------------------------------------------------------------------ results
def pull_results(server, sched_ids=None):
    """Read finished runs (and the live progress) from the server and store them under the owner's schedule."""
    init_db()
    rows = [_row(x) for x in auth._exec("SELECT * FROM uc_schedules WHERE server_id=?", (server.get("id", ""),), "all")]
    if sched_ids is not None:
        rows = [x for x in rows if x["id"] in sched_ids]
    # a run that is over and a cancelled schedule get no new result: the server is not asked about them (that is what made
    # Refresh take ~20 s with a few dozen finished rows); a "skipped" one may still be put right by _repair_conflict
    rows = [x for x in rows if x["status"] not in (DONE, CANCELLED) or x.get("last_status") == "SKIPPED_CONFLICT"]
    if not rows:
        return 0
    r = _connect(server)
    got = 0
    try:
        if any(s["kind"] == "weekly" and s["status"] == PENDING for s in rows):
            deploy_runner(r)
        for s in rows:
            rc, out = _run(r, "ls -1 %s/runs/%s/*.json 2>/dev/null | grep -v live.json" % (REMOTE_HOME, s["id"]), 60)
            known = {x["id"] for x in auth._exec("SELECT id FROM uc_runs WHERE schedule_id=?", (s["id"],), "all")}
            fresh = []
            for path in [p for p in out.splitlines() if p.endswith(".json")]:
                run_id = "%s-%s" % (s["id"], os.path.basename(path)[:-5])
                if run_id in known:
                    continue
                rc, body = _run(r, "cat %s" % shlex.quote(path), 60)
                try:
                    res = json.loads(body)
                except ValueError:
                    continue
                if not isinstance(res, dict) or not res.get("status"):
                    continue
                auth._exec("INSERT INTO uc_runs (id, schedule_id, owner, server_name, status, started, finished, summary, result) VALUES (?,?,?,?,?,?,?,?,?)",
                           (run_id, s["id"], s["owner"], s["server_name"], res.get("status"), res.get("started"), res.get("finished"),
                            json.dumps(res.get("summary", {}).get("totals", {})), json.dumps(res)))
                _log_run_end(s, run_id, res)
                _mail_run_end(s, run_id, res)
                fresh.append((run_id, res))
                got += 1
            fresh.sort(key=lambda x: (x[1].get("finished") or x[1].get("started") or 0))
            for run_id, res in fresh:
                _apply_run(s, run_id, res)
                s = _row(auth._exec("SELECT * FROM uc_schedules WHERE id=?", (s["id"],), "one"))
            if s["kind"] == "weekly" and s["zips"]:
                _sync_weekly_zips(r, s)
            if s["status"] == PENDING:
                live_dir = "%s/runs/%s" % (REMOTE_HOME, s["id"])
                rc, body = _run(r, "cat %s/live.json 2>/dev/null" % shlex.quote(live_dir), 30)
                try:
                    live = json.loads(body) if rc == 0 else {}
                except ValueError:
                    live = {}
                if isinstance(live, dict):
                    pid, run_id = live.get("pid"), str(live.get("run_id") or "")
                    if (type(pid) is int and pid > 1 and re.fullmatch(r"[0-9]{8}-[0-9]{6}", run_id)
                            and live.get("phase") in ("finding the sites", "waiting for site ownership", "server updates", "running")):
                        rc, _ = _run(r, "test ! -f %s && kill -0 %d && grep -azFxq -- %s /proc/%d/cmdline" %
                                     (shlex.quote(live_dir + "/" + run_id + ".json"), pid,
                                      shlex.quote(s["id"]), pid), 30)
                        if rc == 0:
                            auth._exec("UPDATE uc_schedules SET status=?, updated_at=? WHERE id=? AND status=?",
                                       (RUNNING, int(time.time()), s["id"], PENDING))
            _repair_conflict(s)
    finally:
        r.close()
    return got


def _sync_weekly_zips(r, schedule):
    """Refresh the dashboard's attachment list from the runner's job file."""
    path = "%s/jobs/%s.json" % (REMOTE_HOME, schedule["id"])
    rc, body = _run(r, "cat %s" % shlex.quote(path), 30)
    if rc:
        return
    try:
        job = json.loads(body)
    except ValueError:
        return
    if not isinstance(job, dict) or job.get("id") != schedule["id"]:
        return
    zips = job.get("zips")
    if not isinstance(zips, list) or any(not isinstance(zip_info, dict) for zip_info in zips):
        return
    if zips != schedule["zips"]:
        auth._exec("UPDATE uc_schedules SET zips=? WHERE id=? AND updated_at=? AND zips=?",
                   (json.dumps(zips), schedule["id"], schedule["updated_at"], json.dumps(schedule["zips"])))


def _log_run_end(s, run_id, res):
    """One activity-log row per finished Update Center run (written once, when the result is first read back from
    the server), so the admin's log shows what each run did, like the other tools' 'run finished' rows."""
    totals = (res.get("summary") or {}).get("totals") or {}
    parts = ["%s: %s" % (s["server_name"], res.get("status"))]
    parts += ["%s %s" % (str(k).replace("_", " ").lower(), v) for k, v in totals.items() if isinstance(v, (int, float)) and v]
    t0, t1 = res.get("started") or 0, res.get("finished") or 0
    if t0 and t1 and t1 >= t0:
        took = int(t1 - t0)
        parts.append("took %dm %ds" % (took // 60, took % 60))
    parts.append("ref " + run_id)
    status = str(res.get("status") or "").upper()
    action = "run failed" if status in ("FAILED", "ERROR", "MISSED") else "run finished"
    auth.log_action(s.get("owner") or "-", "-", "updates", action, " | ".join(parts))


MAIL_SKIP_STATUSES = ("SKIPPED_CONFLICT",)


def _mail_run_end(s, run_id, res):
    """Email the finished run to the schedule's addresses through the saved relay (once: the run row was just
    inserted).  A failure is written to the activity log and never stops the results from being stored."""
    to = (s.get("options") or {}).get("emails") or []
    if not to or not mail_relay.is_configured() or str(res.get("status") or "") in MAIL_SKIP_STATUSES:
        return
    try:
        subj, text, body = uc_runner.build_email({"server_name": s.get("server_name")}, res)
        outcome = mail_relay.send(to, subj, text, body)
    except Exception as e:      # noqa - reported, the run result is already saved
        outcome = "not sent: %s" % (str(e) or type(e).__name__)[:200]
    auth.log_action(s.get("owner") or "-", "-", "updates", "result email",
                    "%s -> %s: %s [ref %s]" % (s.get("server_name"), ", ".join(to)[:200], outcome, run_id))


def due_for_mail(now=None):
    """Schedules whose result email is waiting: an address is set and the run is going on or due."""
    init_db()
    if not mail_relay.is_configured():
        return []
    now = now or int(time.time())
    rows = [_row(x) for x in auth._exec("SELECT * FROM uc_schedules WHERE status IN (?, ?)", (PENDING, RUNNING), "all")]
    return [s for s in rows if (s.get("options") or {}).get("emails")
            and (s["status"] == RUNNING or (s.get("next_run") or 0) <= now)]


def _status_after(s, st, res=None):
    if (res or {}).get("reboot_pending"):
        return RUNNING
    if st in ("REBOOTED", "REBOOT_FAILED"):
        return PENDING if s["kind"] == "weekly" and s.get("next_run") else DONE
    if st in ("COMPLETED", "COMPLETED_WITH_ISSUES"):
        return DONE if (s["kind"] in ("once", "instant") or (res or {}).get("schedule_done")) else PENDING
    if st == "DRY_RUN":     # an instant 'check' is finished by its dry run; a real schedule keeps waiting
        return DONE if s["kind"] == "instant" else s["status"]
    if st == "SKIPPED_CONFLICT" and s["kind"] == "weekly" and (res or {}).get("next_run_utc"):
        return PENDING
    return MISSED if st == "MISSED" else (CONFLICT if st == "SKIPPED_CONFLICT" else s["status"])


def _apply_run(s, run_id, res):
    st = res.get("status")
    if st == "SKIPPED_CONFLICT" and _overlapping_run(s["id"], res):
        return              # its own run was holding the lock: that run's result is what counts
    auth._exec("UPDATE uc_schedules SET status=?, last_status=?, last_run_id=?, last_finished=?, last_summary=?, updated_at=? WHERE id=?",
               (_status_after(s, st, res), st, run_id, res.get("finished"), json.dumps(res.get("summary", {}).get("totals", {})), int(time.time()), s["id"]))
    if s["kind"] == "weekly":       # the runner knows the timezone: it says when this weekly job runs next and which days are left
        if res.get("next_run_utc"):
            auth._exec("UPDATE uc_schedules SET next_run=? WHERE id=?", (int(res["next_run_utc"]), s["id"]))
        if "weekdays_left" in res:
            auth._exec("UPDATE uc_schedules SET weekdays=? WHERE id=?", (",".join(str(x) for x in res["weekdays_left"]), s["id"]))


def _overlapping_run(sched_id, conflict):
    """The newest real run of the same schedule that started before this 'skipped' record and ended after it."""
    best = None
    for x in auth._exec("SELECT id, status, started, finished, summary FROM uc_runs WHERE schedule_id=?", (sched_id,), "all"):
        if x["status"] in ("SKIPPED_CONFLICT", "MISSED"):
            continue
        if (x["started"] or 0) <= (conflict.get("started") or 0) and (x["finished"] or 0) >= (conflict.get("finished") or 0):
            if not best or (x["finished"] or 0) > (best["finished"] or 0):
                best = x
    return best


def _repair_conflict(s):
    """A row that says 'skipped' although its own real run finished later (the old result order) is put right."""
    if not s or s.get("last_status") != "SKIPPED_CONFLICT" or not s.get("last_run_id"):
        return
    c = auth._exec("SELECT started, finished FROM uc_runs WHERE id=?", (s["last_run_id"],), "one")
    best = _overlapping_run(s["id"], dict(c)) if c else None
    if best:
        auth._exec("UPDATE uc_schedules SET status=?, last_status=?, last_run_id=?, last_finished=?, last_summary=?, updated_at=? WHERE id=?",
                   (_status_after(s, best["status"]), best["status"], best["id"], best["finished"], best["summary"] or "{}", int(time.time()), s["id"]))


def read_log(server, sched_id, offset=0, run_id=""):
    """New lines of the schedule's newest run log since byte `offset` (the console shows them while it runs).
    A newer run starts again at 0.  Only whole lines are returned."""
    offset = max(0, int(offset or 0))
    r = _connect(server)
    try:
        rc, name = _run(r, "ls -t %s/runs/%s/*.log 2>/dev/null | head -1" % (REMOTE_HOME, sched_id), 30)
        name = name.strip().splitlines()[0] if name.strip() else ""
        if not name.endswith(".log"):
            return {"run": "", "offset": 0, "lines": []}
        rid = os.path.basename(name)[:-4]
        if rid != run_id:
            offset = 0
        rc, size = _run(r, "stat -c %%s %s" % shlex.quote(name), 30)
        size = int(size.strip() or 0) if size.strip().isdigit() else 0
        if size <= offset:
            return {"run": rid, "offset": offset, "lines": []}
        rc, out, _err = r.run("tail -c +%d %s | head -c 262144" % (offset + 1, shlex.quote(name)), timeout=60)
    finally:
        r.close()
    out = out or ""
    whole = out[:out.rfind("\n") + 1] if "\n" in out else ""
    return {"run": rid, "offset": offset + len(whole.encode("utf-8")), "lines": [x for x in whole.splitlines() if x.strip()]}


_LEGACY_PROGRESS = {}
_LEGACY_PROGRESS_LOCK = threading.Lock()


def _overall_for_legacy(server, sched_id, data):
    data = data if isinstance(data, dict) else {}
    if data.get("overall"):
        return data
    key = (server.get("host"), sched_id, data.get("run_id"))
    with _LEGACY_PROGRESS_LOCK:
        now = time.monotonic()
        for old in [k for k, v in _LEGACY_PROGRESS.items() if now - v[1] > 86400]:
            del _LEGACY_PROGRESS[old]
        tracker = _LEGACY_PROGRESS.get(key, (None, 0))[0]
        if tracker is None:
            tracker = work_progress.WorkTracker("updates_legacy")
        _LEGACY_PROGRESS[key] = (tracker, now)
    status = "finished" if data.get("phase") == "finished" else "running"
    # Older runners have no internal work events. Their whole-run model is
    # explicitly initial; completed site/step totals never feed the estimate.
    overall = tracker.overall.snapshot(status)
    data["overall"] = overall
    return data


def live_progress(server, sched_id):
    r = _connect(server)
    try:
        rc, body = _run(r, "cat %s/runs/%s/live.json 2>/dev/null" % (REMOTE_HOME, sched_id), 30)
    finally:
        r.close()
    try:
        return _overall_for_legacy(server, sched_id, json.loads(body))
    except ValueError:
        return _overall_for_legacy(server, sched_id, {})


def email_test(server, to):
    """Send a test email FROM the server (that is where schedule emails come from)."""
    to = ",".join(e for e in re.split(r"[,\s;]+", str(to or "")) if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e))
    if not to:
        raise UCError("enter a valid email address")
    if mail_relay.is_configured():          # the results are mailed by the tool, so the test goes the same way
        name = server.get("name") or server.get("host") or "the server"
        try:
            return mail_relay.send(to.split(","), "[Update Center] test email for %s" % name,
                                   "This is a test from the Update Center for %s.\nRun results will be sent the same way." % name,
                                   "<p>This is a test from the Update Center for <b>%s</b>.</p>" % html.escape(name))
        except mail_relay.RelayError as e:
            raise UCError("email not sent: %s" % e)
    r = _connect(server)
    try:
        deploy_runner(r)
        rc, out = _run(r, "python3 %s/runner.py email-test --to %s" % (REMOTE_HOME, shlex.quote(to)), 60)
    finally:
        r.close()
    return out.strip().splitlines()[-1] if out.strip() else "no answer"


def trash_zips(user, server, sched_id):
    """Delete the pro zips a schedule still holds on the server (the manual 'Trash' when Auto cleanup was off)."""
    s = visible(user, sched_id)
    if not s:
        raise UCError("schedule not found")
    r = _connect(server)
    try:
        job_path = "%s/jobs/%s.json" % (REMOTE_HOME, sched_id)
        rc, body = _run(r, "cat %s" % shlex.quote(job_path))
        try:
            job = json.loads(body)
            job["zips"] = []
            _write_atomic(r, job_path, json.dumps(job, indent=1))
        except ValueError:
            pass
        _run(r, "rm -rf %s/zips/%s" % (REMOTE_HOME, sched_id))
    finally:
        r.close()
    auth._exec("UPDATE uc_schedules SET zips=?, updated_at=? WHERE id=?", (json.dumps([]), int(time.time()), sched_id))


def reboot_now(user, server, sched_id):
    """Graceful reboot in one minute, LiteSpeed restarted after it (the 'Reboot Server & LiteSpeed' button)."""
    s = visible(user, sched_id)
    if not s:
        raise UCError("schedule not found")
    if s["owner"] != user["username"]:
        raise UCError("Only the schedule owner can start this reboot.")
    r = _connect(server)
    requested = False
    queued = False
    try:
        _ensure_idle(r, server)
        deploy_runner(r)
        auth._exec("UPDATE uc_schedules SET status=?, updated_at=? WHERE id=?", (RUNNING, int(time.time()), sched_id))
        queued = True
        rc, out, _ = r.run("python3 %s/runner.py reboot --job %s" % (REMOTE_HOME, shlex.quote(sched_id)),
                           timeout=190, retry_on_drop=False)
        requested = not rc and "reboot requested" in (out or "")
        if not requested:
            raise UCError("the reboot could not be started: %s" % (out or "").strip()[:160])
    finally:
        if queued and not requested:
            auth._exec("UPDATE uc_schedules SET status=?, updated_at=? WHERE id=? AND status=?",
                       (s["status"], int(time.time()), sched_id, RUNNING))
        r.close()
    return out.strip()


# ------------------------------------------------------------------------------------------------ site names
DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
ACTIONS = ("install", "activate", "deactivate", "uninstall")


def wporg_search(kind, text, page=1):
    """Search the public wordpress.org directory from the tool (the server installs by slug)."""
    import urllib.parse
    import urllib.request
    kind = "theme" if kind == "theme" else "plugin"
    text = str(text or "").strip()[:80]
    if len(text) < 2:
        raise UCError("type at least two letters")
    base = "https://api.wordpress.org/%ss/info/1.2/" % kind
    params = [("action", "query_%ss" % kind), ("request[search]", text), ("request[per_page]", "20"), ("request[page]", str(max(1, int(page or 1)))),
              ("request[fields][short_description]", "1"), ("request[fields][icons]", "1"), ("request[fields][active_installs]", "1"), ("request[fields][rating]", "1")]
    try:
        with urllib.request.urlopen(urllib.request.Request(base + "?" + urllib.parse.urlencode(params), headers={"User-Agent": "AutomationSuite-UpdateCenter"}), timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as e:      # noqa
        raise UCError("wordpress.org did not answer (%s)" % type(e).__name__)
    out = []
    for p in (data.get(kind + "s") or [])[:20]:
        icons = p.get("icons") or {}
        author = p.get("author")
        author = (author.get("display_name") or author.get("user_nicename") or "") if isinstance(author, dict) else author     # themes send an object
        plain = lambda s: html.unescape(re.sub(r"<[^>]+>", "", s or ""))      # wordpress.org sends names with &#8211; style entities
        out.append({"slug": p.get("slug"), "name": plain(p.get("name")), "version": p.get("version", ""),
                    "installs": p.get("active_installs", 0), "rating": p.get("rating", 0), "short": plain(p.get("short_description"))[:160],
                    "icon": icons.get("1x") or icons.get("default") or "", "author": plain(author)[:60]})
    return {"results": out, "pages": (data.get("info") or {}).get("pages", 1)}


def start_ops(user, server, domains, ops, zip_ids=None, options=None, release=True):
    """A bulk install / activate / deactivate / uninstall, run by the server itself.  Each item may name the sites it is
    meant for (the rows the user ticked); the runner looks the domains up on the server - a path from the page is never used."""
    if not isinstance(ops, dict) or ops.get("action") not in ACTIONS or ops.get("kind") not in ("plugin", "theme"):
        raise UCError("pick what to do and whether it is for plugins or themes")
    if ops["action"] == "deactivate" and ops["kind"] == "theme":
        raise UCError("a theme cannot be deactivated - activate another theme instead")
    clean = lambda l: [d for d in dict.fromkeys(str(x).strip().lower() for x in (l or [])) if DOMAIN_RE.match(d)]
    doms = clean(domains)[:500]
    if not doms:
        raise UCError("pick at least one site")
    items = []
    for it in ops.get("items") or []:
        slug = str((it or {}).get("slug", "")).strip().lower()
        src = (it or {}).get("source") or "wporg"
        if not SLUG_RE.match(slug) or src not in ("wporg", "zip"):
            raise UCError("'%s' is not a valid plugin / theme name" % slug)
        if src == "zip" and ops["action"] != "install":
            src = "wporg"
        entry = {"slug": slug, "source": src}
        own = [d for d in clean((it or {}).get("sites")) if d in doms]
        if own:
            entry["sites"] = own
        items.append(entry)
    if not items:
        raise UCError("add at least one plugin or theme")
    sites = {"mode": "domains", "domains": doms}
    opts = {"activate": bool((options or {}).get("activate")), "parallel": (options or {}).get("parallel"), "emails": (options or {}).get("emails"),
            "auto_cleanup": (options or {}).get("auto_cleanup", True)}
    clean_ops = {"action": ops["action"], "kind": ops["kind"], "items": items, "activate": bool(opts["activate"])}
    return start_instant(user, server, opts, sites, zip_ids, False, release, clean_ops)
