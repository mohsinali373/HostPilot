import os
import re
import json
import time
import uuid
import secrets
import socket
import functools
import threading
from collections import Counter
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from flask import Flask, request, jsonify, render_template, session, redirect, g

import ssl_engine
import cf_setup_engine
import whm_db_engine
import cf_ip_migrator_engine
import cf_cache_purge_engine
import cf_dns_manager_engine
import wp_engine
import redirect_engine
import suspend_engine
import whm_domains
import whm_fallback
import server_router
import auth
import secret_store
import transfer_engine
import wp_clean_engine
import wp_migrate_engine
import wp_server_migrate
import wp_site_builder
import work_progress

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = auth.ensure_seed()



def _init_secrets():
    """Credentials are stored encrypted (secret_store). Load the key first and prove it opens what is
    stored - a missing or wrong secret.key stops the app here instead of saving over the credentials."""
    on_disk = False
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
            on_disk = "\"enc1:" in f.read()
    except OSError:
        pass
    secret_store.init(on_disk or auth.stored_secrets_encrypted())
    auth.load_servers()
    auth.load_cf_accounts()


try:
    _init_secrets()
except secret_store.SecretKeyError as e:
    print(f"\n[secret_store] {e}\n", flush=True)
    raise
app.config["PERMANENT_SESSION_LIFETIME"] = 60 * 60 * 12
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024
# waitress runs with debug off, which makes Jinja keep the compiled template in
# memory - an edit to index.html would then need a full restart to show up
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True
if os.environ.get("HTTPS_ONLY", "").lower() in ("1", "true", "yes"):
    app.config["SESSION_COOKIE_SECURE"] = True

_PUBLIC_ENDPOINTS = {"login_page", "api_login", "static"}
LOGIN_MAX_BODY = 16 * 1024          # a sign-in is a few hundred bytes; the 512 MB limit is for uploads only
# Web worker threads: every user's request, poll and long-running call takes one. Raise it with the THREADS
# environment variable when more people work at the same time; it is not a limit on users.
WEB_THREADS = max(16, int(os.environ.get("THREADS", "256")))
_WHM_TEST_SLOTS = threading.BoundedSemaphore(max(4, WEB_THREADS // 4))   # connection tests may not eat every thread

def _auth_fail(msg):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": msg, "auth": False}), 401
    return redirect("/login")

@app.after_request
def _api_never_cached(resp):
    """A GET like /api/wpmig/jobs answered from a cache is how the reports table
    kept showing what was there before a purge until the page was reloaded."""
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    # same-origin framing only (clickjacking), no MIME sniffing, no referrer leaks to other sites
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp

@app.before_request
def _require_login():
    ep = request.endpoint or ""
    if ep == "api_login":
        request.max_content_length = LOGIN_MAX_BODY     # anyone can reach this route, so keep its body small
    if ep in _PUBLIC_ENDPOINTS:
        return None
    u = session.get("user")
    if not u:
        return _auth_fail("Not authenticated.")

    # One account per browser. Every page sends the account it was opened for (X-Suite-User). If another
    # tab has since signed a different account in, this page is stale: refuse the request (it must never
    # act as, or sign out, the new account) and let the page send itself to the login screen.
    sent = request.headers.get("X-Suite-User")
    if sent and sent.strip().lower() != (u.get("username") or "").strip().lower():
        return jsonify({"ok": False, "auth": False, "switched": True,
                        "error": "Another account signed in on this browser, so this tab was signed out."}), 401

    if not auth.session_valid(session.get("sid"), u.get("username")):
        session.clear()             # signed out, or the password changed, since this cookie was issued
        return _auth_fail("Session ended. Please sign in again.")

    if time.time() - session.get("login_at", 0) > auth.SESSION_HOURS * 3600:
        session.clear()
        return _auth_fail("Session expired. Please sign in again.")

    fresh = auth.get_user(u["username"])
    if not fresh or not fresh.get("enabled"):
        session.clear()
        return _auth_fail("Your access has been disabled.")
    if fresh.get("role") != "admin" and set(fresh.get("tools") or []) != set(u.get("tools") or []):
        session.clear()
        return _auth_fail("Your tool access was changed by the administrator. Please sign in again.")
    return None

def current_user():
    return session.get("user")

def is_admin():
    u = session.get("user")
    return bool(u and u.get("role") == "admin")

def audit(tool, action, detail=""):
    u = session.get("user") or {}
    auth.log_action(u.get("username", "-"), u.get("role", "-"), tool, action, detail)

def admin_required(fn):
    @functools.wraps(fn)
    def wrap(*a, **k):
        if not is_admin():
            return jsonify({"ok": False, "error": "Admin access required."}), 403
        return fn(*a, **k)
    return wrap

def tool_required(tool_id):
    def deco(fn):
        @functools.wraps(fn)
        def wrap(*a, **k):
            u = session.get("user") or {}
            if u.get("role") == "admin" or tool_id in (u.get("tools") or []):
                return fn(*a, **k)
            return jsonify({"ok": False, "error": "You do not have access to this tool."}), 403
        return wrap
    return deco

engine = ssl_engine.SSLEngine(CONFIG_FILE)
_engine_lock = threading.Lock()

def _overlay_from_store():
    try:
        srv = auth.load_servers()
        if srv:
            engine.config["whm_servers"] = srv
            active = next((s for s in srv if s.get("active")), None)
            if active:
                engine.config["whm_config"] = {
                    "host": active.get("host", ""), "port": active.get("port", 2087),
                    "token": active.get("token", ""), "username": active.get("username", "root")}
    except Exception:
        pass
    try:
        cf = auth.load_cf_accounts()
        if cf:
            engine.config["cf_accounts"] = cf
    except Exception:
        pass

try:
    if not auth.load_servers():
        auth.save_servers(engine.config.get("whm_servers", []))
    if not auth.load_cf_accounts():
        auth.save_cf_accounts(engine.config.get("cf_accounts", []))
except Exception:
    pass

_orig_load_config = engine.load_config
def _load_config_synced():
    _orig_load_config()
    _overlay_from_store()
engine.load_config = _load_config_synced

_orig_save_config = engine.save_config
def _save_config_synced():
    try:
        auth.save_servers(engine.config.get("whm_servers", []))
        auth.save_cf_accounts(engine.config.get("cf_accounts", []))
    except Exception:
        pass
    try:
        _orig_save_config()
    except Exception:
        pass
engine.save_config = _save_config_synced

_overlay_from_store()

cur_out = engine.config.setdefault("settings", {}).get("output_dir")
if not cur_out or not os.path.exists(cur_out):
    engine.config["settings"]["output_dir"] = BASE_DIR
try:
    engine.save_config()
except Exception:
    pass
STORAGE_ROOT = os.path.join(engine.config.get("settings", {}).get("output_dir") or BASE_DIR, "Sites SSL Data")


# ---- temporary server-to-server keys (Transfer "Test Server Connection", WP Migration "Connect Servers") ------
# Every user (and every running transfer / migration) holds a link on its own; the key leaves the servers only
# when the last holder lets go, a user's hold runs out after an hour, and links still open when the app stopped
# are scrubbed at the next start - none stays on a server unnoticed.
_LINK_REC_KEY = "open_links"
_LINK_REC_LOCK = threading.Lock()


def _link_records():
    try:
        v = json.loads(auth._get_meta(_LINK_REC_KEY) or "[]")
        return [tuple(x) for x in v if isinstance(x, list) and len(x) == 3]
    except ValueError:
        return []


def _on_link(kind, src_host, dest_host, opened):
    with _LINK_REC_LOCK:
        recs = [r for r in _link_records() if r != (kind, src_host, dest_host)]
        if opened:
            recs.append((kind, src_host, dest_host))
        auth._upsert_meta(_LINK_REC_KEY, json.dumps([list(r) for r in recs]))


def _creds_by_host(host):
    s = next((x for x in _all_whm_servers() if (x.get("host") or "").strip() == host), None)
    return _server_creds_by_id(s.get("id")) if s else None


def _scrub_stale_links():
    """Links recorded as open belong to a run of the app that has ended: nobody holds them now."""
    for kind, src_host, dest_host in _link_records():
        src, dest = _creds_by_host(src_host), _creds_by_host(dest_host)
        if src and dest:
            try:
                if kind == "transfer":
                    with transfer_engine._LINKS_LOCK:
                        if not any(k[0] == src_host and k[1] == dest_host for k in transfer_engine._STAGED_CONNECTIONS):
                            transfer_engine.scrub_link(dest, src)
                else:
                    if not wp_server_migrate.get_session(src, dest):
                        wp_server_migrate.scrub_link(src, dest)
                auth.log_action("-", "-", "transfer" if kind == "transfer" else "wp_migrate",
                                "temporary key removed after restart", f"{src_host} -> {dest_host}")
            except Exception as e:
                print(f"[links] could not scrub {src_host} -> {dest_host}: {e}", flush=True)
                continue
        _on_link(kind, src_host, dest_host, False)


def _link_reaper():
    while True:
        time.sleep(60)
        for fn, tool in ((wp_server_migrate.expire_sessions, "wp_migrate"), (transfer_engine.expire_links, "transfer")):
            try:
                for pair in fn() or []:
                    auth.log_action("-", "-", tool, "temporary key removed (connection idle 5 minutes)",
                                    f"{pair[0]} -> {pair[1]}")
            except Exception as e:
                print(f"[links] expiry check failed: {e}", flush=True)


transfer_engine.INSTANCE = wp_server_migrate.INSTANCE = auth.instance_id()
transfer_engine.ON_LINK = wp_server_migrate.ON_LINK = _on_link
threading.Thread(target=lambda: (_scrub_stale_links(), _link_reaper()), daemon=True).start()


def _holder():
    u = current_user() or {}
    return "user:" + (u.get("username") or "-")

def _persist_config():
    try:
        try:
            auth.save_servers(engine.config.get("whm_servers", []))
            auth.save_cf_accounts(engine.config.get("cf_accounts", []))
        except Exception:
            pass
        engine.save_config()
        return True, None
    except Exception as e:
        return False, str(e)

JOBS = {}
_jobs_lock = threading.Lock()

# job type -> the tool id its activity-log entries are filed under
_JOB_TOOL = {"wp_scan": "wp", "redirect_scan": "redirect", "suspend_scan": "suspend"}

# Each domain holds one claim per active run. All claims for a domain belong to the same user.
_DOM_CLAIMS = {}

# job type -> the name shown to the user in the "domain is busy" popup
_JOB_LABEL = {"ssl": "SSL", "cf_setup": "Cloudflare Setup", "whm_db": "WHM Database", "site_builder": "Site Builder",
              "migrator": "IP Migrator", "purge": "Cache Purge", "wp": "WordPress Users", "redirect": "Redirect",
              "suspend": "Suspend", "transfer": "Transfer", "wp_migrate": "WP Migrate", "wp_rebuild": "WP Rebuild"}

def _dom_key(x):
    s = str(x or "").strip().lower()
    if "://" in s:
        s = s.split("://", 1)[1]
    s = re.split(r"[/?:#]", s, maxsplit=1)[0].strip().rstrip(".")
    return s[4:] if s.startswith("www.") else s

_UC_SITE_CLAIMS_KEY = "update_center_site_claims"


def _remote_claims():
    # Durable across web restarts, unlike local workers that stop with the app.
    return json.loads(auth._get_meta(_UC_SITE_CLAIMS_KEY, "{}"))


def _site_conflict(key, owner, remote_claims):
    local = next(iter(_DOM_CLAIMS.get(key, {}).values()), None)
    if local and local["user"] != owner:
        return local
    return next((record for record in remote_claims.values()
                 if record["user"] != owner
                 and key in record["domains"]), None)


def _admit_uc_claim(server_id, nonce, owner, domains, partial=False):
    if (not isinstance(domains, list) or len(domains) > 50000
            or any(not isinstance(domain, str) or len(domain) > 253 for domain in domains)):
        return "The runner returned an invalid site inventory."
    keys = sorted({_dom_key(domain) for domain in domains})
    if any(not uce.DOMAIN_RE.fullmatch(key) for key in keys):
        return "The runner returned a site without a valid domain."
    blocked = {}
    with _jobs_lock:
        records = _remote_claims()
        current = records.get(server_id)
        if current and current["nonce"] == nonce:
            return {domain: current["blocked"][_dom_key(domain)] for domain in domains
                    if _dom_key(domain) in current.get("blocked", {})} if partial else ""
        # This runner holds the server's exclusive run.lock. A different
        # nonce means the previous runner already exited.
        records.pop(server_id, None)
        for key in keys:
            busy = _site_conflict(key, owner, records)
            if busy:
                message = _busy_message({"domain": key, **busy})
                if not partial:
                    return message
                blocked[key] = message
        admitted = [key for key in keys if key not in blocked]
        records[server_id] = {"nonce": nonce, "user": owner, "domains": admitted, "blocked": blocked,
                              "tool": "Update Center", "since": int(time.time())}
        if keys or current:
            payload = json.dumps(records)
            if len(payload.encode("utf-8")) > 60000:
                return "The combined site inventory exceeds the claim record limit."
            auth._upsert_meta(_UC_SITE_CLAIMS_KEY, payload)
    return {domain: blocked[_dom_key(domain)] for domain in domains
            if _dom_key(domain) in blocked} if partial else ""

def _release_uc_sites(server_id, nonce, domains):
    if not isinstance(domains, list) or any(not isinstance(domain, str) for domain in domains):
        return
    keys = {_dom_key(domain) for domain in domains}
    with _jobs_lock:
        records = _remote_claims()
        current = records.get(server_id)
        if not current or nonce != current["nonce"]:
            return
        remaining = [domain for domain in current["domains"] if domain not in keys]
        if remaining != current["domains"]:
            current["domains"] = remaining
            auth._upsert_meta(_UC_SITE_CLAIMS_KEY, json.dumps(records))


def _release_uc_claim(server_id):
    with _jobs_lock:
        records = _remote_claims()
        if records.pop(server_id, None):
            auth._upsert_meta(_UC_SITE_CLAIMS_KEY, json.dumps(records))


def claim_domain(job, domain):
    """Atomically claim the site and any other sites affected by this account action."""
    primary = _dom_key(domain)
    if not primary:
        return None
    keys = job.get("claim_groups", {}).get(primary, (primary,))
    with _jobs_lock:
        try:
            remote = _remote_claims()
        except Exception:
            app.logger.exception("Could not verify Update Center site claims")
            return {"domain": str(domain), "user": "Site ownership verification", "tool": "Update Center",
                    "since": int(time.time()), "mine": False}
        for key in keys:
            holder = _site_conflict(key, job["owner"], remote)
            if holder:
                return {"domain": str(domain), "user": holder["user"], "tool": holder["tool"],
                        "since": holder["since"], "mine": False, "affected_domain": key}
        for key in keys:
            _DOM_CLAIMS.setdefault(key, {}).setdefault(
                job["id"], {"user": job["owner"], "tool": _JOB_LABEL.get(job["type"], job["type"]),
                            "since": int(time.time())})
    return None


def _site_completer(job, domains):
    groups = job.get("claim_groups", {})
    def affected(domain):
        key = _dom_key(domain)
        return groups.get(key, (key,))

    remaining = Counter(key for domain in domains for key in affected(domain))
    lock = threading.Lock()

    def complete(domain):
        with lock:
            for key in affected(domain):
                remaining[key] -= 1
                if not remaining[key]:
                    release_domain(job, key)
    return complete


def _drop_claim(job, key):
    claims = _DOM_CLAIMS.get(key)
    if claims is not None:
        claims.pop(job["id"], None)
        if not claims:
            del _DOM_CLAIMS[key]


def release_domain(job, domain):
    with _jobs_lock:
        _drop_claim(job, _dom_key(domain))


def _release_all(job):
    with _jobs_lock:
        for key in list(_DOM_CLAIMS):
            _drop_claim(job, key)


def _reserve_domains(job, domains):
    """Capture conflicts before the worker is dispatched, even for queued items."""
    job["domain_conflicts"] = {}
    for domain in domains:
        key = _dom_key(domain)
        if key not in job["domain_conflicts"]:
            busy = claim_domain(job, domain)
            if busy:
                job["domain_conflicts"][key] = busy


def _recheck_domains(job):
    """Try each deferred domain exactly once at the end of the batch."""
    conflicts = job["domain_conflicts"]
    if job["stop"]:
        return
    for key, original in list(conflicts.items()):
        busy = claim_domain(job, original["domain"])
        if busy:
            conflicts[key] = busy
        else:
            del conflicts[key]


def _admit_deferred_sites(job):
    deferred = dict(job["domain_conflicts"])
    _recheck_domains(job)
    if job["stop"]:
        return []
    for busy in job["domain_conflicts"].values():
        skip_domain(job, busy)
    return [item["domain"] for key, item in deferred.items() if key not in job["domain_conflicts"]]


def _busy_message(busy):
    affected = busy.get("affected_domain") or busy["domain"]
    return f"{affected}: {busy['user']} is already working on it ({busy['tool']})."


def _request_site_action(tool):
    action = {"id": uuid.uuid4().hex, "owner": current_user()["username"], "type": tool}
    g.site_action = action
    return action


@app.teardown_request
def _release_request_site_action(_error):
    action = g.pop("site_action", None)
    if action:
        _release_all(action)


def _cf_zone_domain(zone_id, account):
    """Resolve the zone from Cloudflare before allowing any mutation by ID."""
    if not re.fullmatch(r"[0-9a-fA-F]{32}", str(zone_id)):
        return None
    headers = cf_dns_manager_engine.get_auth_headers(account)
    if not headers:
        return None
    try:
        response = requests.get(f"{cf_dns_manager_engine.BASE_URL}/zones/{zone_id}",
                                headers=headers, timeout=15).json()
        if response.get("success"):
            return response["result"]["name"]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    return None


def _dns_action(zone_id, account, mutate, *args):
    domain = _cf_zone_domain(zone_id, account)
    if not domain:
        return False, "Could not verify the Cloudflare zone."
    busy = claim_domain(_request_site_action("dns_manager"), domain)
    if busy:
        return False, _busy_message(busy)
    return mutate(zone_id, account, *args)


def skip_domain(job, busy):
    """Another user is on this domain right now: leave it out of this run, say so in the log, the row and the popup."""
    msg = _busy_message(busy)
    job_log(job, msg, "WARN")
    job.setdefault("skipped", []).append({**busy, "reason": msg})
    key = _dom_key(busy["domain"])
    for r in job["rows"]:
        if _dom_key(r.get("domain")) == key:
            r.update(status="SKIPPED", detail=msg, message=msg, diag=msg)
    return {"status": "SKIPPED", "domain": busy["domain"], "error_reason": msg}

def _n_skipped(job):
    return len(job.get("skipped") or [])

def _skip_note(job):
    n = _n_skipped(job)
    return f", {n} skipped (another user was on it)" if n else ""

def _site_action_batch(action, items, domain_of, report_busy):
    """Yield claimed items, release each completed site's claim, then recheck deferred items."""
    items = list(items)
    action["stop"] = False
    _reserve_domains(action, (domain_of(item) for item in items))
    conflicts = action["domain_conflicts"]
    complete = _site_completer(action, (domain_of(item) for item in items))
    ready, deferred = [], []
    for item in items:
        (deferred if _dom_key(domain_of(item)) in conflicts else ready).append(item)
    for phase in (ready, deferred):
        if phase is deferred:
            _recheck_domains(action)
        reported = set()
        for item in phase:
            key = _dom_key(domain_of(item))
            if key in conflicts:
                if key not in reported:
                    report_busy(conflicts[key])
                    reported.add(key)
                continue
            try:
                yield item
            finally:
                complete(domain_of(item))


def new_job(job_type):
    job_id = uuid.uuid4().hex
    u = session.get("user") or {}
    with _jobs_lock:
        JOBS[job_id] = {
            "id": job_id,
            "type": job_type,
            "status": "running",
            "progress": {"cur": 0, "total": 0, "pct": 0, "current": ""},
            "work": work_progress.WorkTracker(job_type),
            "logs": [],
            "rows": [],
            "results": [],
            "summary": "",
            "stop": False,
            # the worker thread has no request/session, so the finish entry
            # in the activity log is written with these
            "owner": u.get("username", "-"),
            "owner_role": u.get("role", "-"),
            "started": time.time(),
        }
    return job_id

def get_job(job_id):
    with _jobs_lock:
        return JOBS.get(job_id)


def job_log(job, msg, level="INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    job["logs"].append({"ts": ts, "level": level, "msg": str(msg)})
    if job.get("work"):
        job["work"].activity(msg)

def finish_job(job, summary):
    job["progress"]["pct"] = 100
    job["summary"] = summary
    terminal = "finished" if job["status"] == "running" else job["status"]
    if job.get("work"):
        job["work"].finishing(terminal)
    _release_all(job)
    _audit_job_result(job)
    if job.get("work"):
        job["work"].finish(terminal)
    job["status"] = terminal

def _audit_job_result(job):
    """One activity-log row per run with its outcome, so the log shows what a
    run actually did and not only that it was started."""
    if job.get("audited"):
        return
    job["audited"] = True
    by_status = {}
    for r in job.get("rows") or []:
        st = str(r.get("status") or "-")
        name = str(r.get("domain") or r.get("user") or r.get("record") or "")
        if name and st not in ("SUCCESS", "-"):
            # why it did not succeed, so a failed run can still be explained later from the log
            why = next((str(r[k]) for k in ("error_reason", "reason", "detail", "details", "note", "error")
                        if r.get(k) and str(r[k]).strip() not in ("-", "")), "")
            if why:
                name += f" ({why.strip()[:150]})"
        by_status.setdefault(st, []).append(name)
    parts = [job.get("summary") or ""]
    for st in sorted(by_status):
        names = [n for n in by_status[st] if n]
        if st in ("SUCCESS", "-") or not names:
            continue
        parts.append(f"{st}: {', '.join(names[:40])}" + (f" (+{len(names) - 40} more)" if len(names) > 40 else ""))
    took = int(time.time() - job.get("started", time.time()))
    parts.append(f"took {took // 60}m {took % 60}s")
    action = "run " + ("stopped" if job.get("status") == "stopped" else
                       "failed" if job.get("status") == "failed" else "finished")
    auth.log_action(job.get("owner", "-"), job.get("owner_role", "-"),
                    _JOB_TOOL.get(job.get("type"), job.get("type")), action, " | ".join(p for p in parts if p))

def _spawn(target, job, *args):
    """Run a job's worker in the background. A worker that crashes still ends
    its job (instead of leaving it 'running' forever) and gets logged."""
    def run():
        try:
            with work_progress.bind(job.get("work")):
                target(job, *args)
        except Exception as e:
            job_log(job, f"Run crashed: {type(e).__name__}: {e}", "ERROR")
            job["status"] = "failed"
            finish_job(job, f"Run crashed: {type(e).__name__}: {e}")
    try:
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        _release_all(job)
        job["status"] = "failed"
        raise

def _stream_cbs(job):
    def row_cb(row):
        key_user = row.get("user")
        key_dom = row.get("domain")
        found = False
        new_rows = []
        for existing in job["rows"]:
            if (key_user and existing.get("user") == key_user) or (key_dom and existing.get("domain") == key_dom):
                r = dict(existing)
                r.update(row)
                new_rows.append(r)
                found = True
            else:
                new_rows.append(existing)
        if not found:
            row["num"] = len(new_rows) + 1
            row.setdefault("status", "-")
            new_rows.append(row)
        job["rows"] = new_rows
        job["results"] = new_rows
    def progress_cb(done, total, current=""):
        if current and job.get("work"):
            job["work"].activity(current)
        pct = int(done / total * 100) if total else 100
        cur_text = str(current or job.get("progress", {}).get("current", ""))
        job["progress"] = {"cur": done, "total": total, "pct": max(0, min(100, pct)), "current": cur_text}
    return row_cb, progress_cb

def _run_parallel(job, items, work_one, workers=5):
    total = len(items)
    tracker = job.get("work")
    kinds = getattr(work_one, "work_kinds", ("work",))
    if tracker:
        tracker.plan((str(i) for i in range(1, total + 1)), kinds)
    lock = threading.Lock()
    state = {"done": 0, "results": []}
    domains = [item[0] if isinstance(item, (tuple, list)) else item for item in items]
    remaining = Counter(map(_dom_key, domains))
    def wrap(idx, item):
        with tracker.scope(str(idx)) if tracker else work_progress.bind(None):
            return run_item(idx, item)
    def run_item(idx, item):
        if job["stop"]:
            return
        dom = domains[idx - 1]
        key = _dom_key(dom)
        busy = job["domain_conflicts"].get(key)
        try:
            if busy:
                res = skip_domain(job, busy)
            elif tracker and kinds == ("work",):
                with tracker.operation("work"):
                    res = work_one(idx, item)
            else:
                res = work_one(idx, item)
        finally:
            if not busy:
                with lock:
                    remaining[key] -= 1
                    if not remaining[key]:
                        release_domain(job, dom)
        with lock:
            if isinstance(res, list):
                state["results"].extend(res)
            elif res is not None:
                state["results"].append(res)
            state["done"] += 1
            done = state["done"]
        job["progress"] = {"cur": done, "total": total, "pct": int(done / total * 100) if total else 100, "current": ""}
    queued = list(enumerate(items, 1))
    initial_conflicts = job["domain_conflicts"]
    deferred = [(i, item) for i, item in queued if _dom_key(domains[i - 1]) in initial_conflicts]
    ready = [(i, item) for i, item in queued if _dom_key(domains[i - 1]) not in initial_conflicts]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for f in as_completed([ex.submit(wrap, i, item) for i, item in ready]):
            f.result()
        _recheck_domains(job)
        for f in as_completed([ex.submit(wrap, i, item) for i, item in deferred]):
            f.result()
    job["results"] = state["results"]
    if job["stop"] and job["status"] == "running":
        job["status"] = "stopped"
    return state["results"]

def _server_creds_by_id(sid):
    for s in _all_whm_servers():
        if s.get("id") == sid and s.get("host") and s.get("token"):
            return {"id": s.get("id"), "name": s.get("name", s.get("host")), "host": s.get("host", "").strip(),
                    "token": s.get("token", "").strip(), "port": server_router.server_port(s),
                    "ssh_enabled": bool(s.get("ssh_enabled")), "ssh_port": int(s.get("ssh_port", 22) or 22),
                    "ssh_key_name": (s.get("ssh_key_name") or "").strip(),
                    "ssh_pub_key": s.get("ssh_pub_key") or "", "ssh_priv_key": s.get("ssh_priv_key") or "",
                    "ssh_passphrase": s.get("ssh_passphrase") or ""}
    return None

def _norm_server(s):
    return {"id": s.get("id") or s.get("server_id"), "name": s.get("name") or s.get("server_name") or s.get("host"),
            "host": (s.get("host") or "").strip(), "token": (s.get("token") or "").strip(),
            "port": server_router.server_port(s)}

def _tagged_row_cb(job, server):
    name = server.get("name")
    sid = server.get("id")
    def row_cb(row):
        row["server"] = name
        row["server_id"] = sid
        row["num"] = len(job["rows"]) + 1
        row.setdefault("status", "-")
        job["rows"] = job["rows"] + [row]
        job["results"] = job["rows"]
    return row_cb

def _agg_progress_cb(job, base):
    tracker = {"total": 0}
    def pcb(done, total):
        tracker["total"] = total
        cur = base["done"] + done
        tot = base["done"] + total
        job["progress"] = {"cur": cur, "total": tot, "pct": int(cur / tot * 100) if tot else 100, "current": ""}
    return pcb, tracker

def _scan_note(job, summary):
    """The scan's summary plus the pasted sites it could not work on (and why) - without this a
    site found on two servers, or found nowhere, simply was not in the result."""
    note = job.get("scan_note") or ""
    return f"{summary} {note}".strip() if note else summary


def _picked_servers(d, servers):
    """Account Suspend / WordPress Manage: the server chosen in the tool ("" = every Working Server)."""
    sid = str((d or {}).get("server_id") or "").strip()
    if not sid:
        return servers
    return [s for s in servers if str(s.get("id")) == sid]


def _copies_plan(sites, servers, idx, cf_accs, job, include_suspended):
    """Every server a pasted site is on (a site can sit on several servers: the live one and old copies).
    Names that are not a domain on any server (e.g. cPanel usernames) go through the Cloudflare resolver."""
    plan, rest = {}, []
    by_id = {str(s.get("id") or s["host"]): s for s in servers}
    for dom in dict.fromkeys((x or "").strip().lower() for x in sites):
        if not dom:
            continue
        cands = idx.get(dom) or []
        if not cands:
            rest.append(dom)
            continue
        for c in cands:
            sid = str(c.get("server_id") or c.get("host"))
            entry = plan.setdefault(sid, {"server": by_id.get(sid) or c, "domains": []})
            entry["domains"].append({"domain": dom})
    if rest:
        res = server_router.resolve_domains(rest, servers, cf_accs, index=idx,
                                             log_cb=lambda m, l="INFO": job_log(job, m, l), match_users=include_suspended)
        left = [r for r in res["summary"] if r.get("status") in ("NOT_FOUND", "SKIPPED")]
        if left:
            parts = [f"{r['domain']} ({r['via']})" for r in left[:5]]
            job["scan_note"] = (f"Not scanned - {len(left)} pasted name(s): " + "; ".join(parts)
                                + (f"; and {len(left) - 5} more (see the log)." if len(left) > 5 else "."))
        for sid, entry in res["plan"].items():
            plan.setdefault(str(sid), {"server": entry["server"], "domains": []})["domains"] += entry["domains"]
    return plan


def _mark_copies(job, servers, cf_accs):
    """A site found on more than one server is a duplicate; Cloudflare's A record tells which copy is live.
    Each row gets dup (bool) and live (bool, only meaningful when dup)."""
    rows = [dict(r) for r in job["rows"]]
    by_dom = {}
    for r in rows:
        by_dom.setdefault((r.get("domain") or "").lower(), set()).add(str(r.get("server_id") or r.get("server")))
    dups = [d for d, sids in by_dom.items() if d and len(sids) > 1]
    def _ip(host):          # a server saved by hostname is compared by its address
        try:
            return socket.gethostbyname(host) if host else ""
        except OSError:
            return host
    host_of = {str(s.get("id")): (s.get("host") or "").strip() for s in servers}
    addr_of = {sid: {h, _ip(h)} for sid, h in host_of.items()}
    ips = {}
    if dups:
        job_log(job, f"{len(dups)} site(s) are on more than one server - checking Cloudflare for the live copy...", "INFO")
        with ThreadPoolExecutor(max_workers=8) as ex:
            for dom, ip in ex.map(lambda d: (d, server_router.cf_origin_ip(d, cf_accs)), dups):
                ips[dom] = ip
    for r in rows:
        dom = (r.get("domain") or "").lower()
        r["dup"] = dom in ips
        ip = ips.get(dom)
        r["live"] = bool(r["dup"] and ip and ip in addr_of.get(str(r.get("server_id")), ()))
    job["rows"] = rows
    job["results"] = rows
    return len(dups)


def _scoped_scan(job, servers, cf_accs, sites, run_one, include_suspended=False, all_copies=False):
    """include_suspended: Suspend / Unsuspend must also find suspended accounts among pasted sites;
    WordPress Manage and HTTPS Redirect have nothing to do on a suspended account and leave them out.
    all_copies: scan a pasted site on every server it is on (Account Suspend, WordPress Manage), instead of
    only the server Cloudflare points to.
    Pasted sites that could not be scanned are put in job["scan_note"] for the summary."""
    servers = [_norm_server(s) for s in servers if s.get("host") and s.get("token")]
    if not servers:
        job["scan_note"] = "No WHM server is configured."
        return
    base = {"done": 0}
    if sites and len(servers) > 1 and all_copies:
        job_log(job, "Finding every server each pasted site is on...", "INFO")
        idx = server_router.build_domain_index(servers, skip_suspended=not include_suspended)
        plan = _copies_plan(sites, servers, idx, cf_accs, job, include_suspended)
        if not plan:
            return
        job["work"].plan(plan.keys())
        for sid, entry in plan.items():
            srv = _norm_server(entry["server"])
            doms = [x["domain"] for x in entry["domains"]]
            rcb = _tagged_row_cb(job, srv)
            pcb, tr = _agg_progress_cb(job, base)
            with job["work"].scope(str(sid)), job["work"].operation("work"):
                r = run_one(srv, doms, rcb, pcb)
            if isinstance(r, dict) and r.get("error"):
                job_log(job, f"[{srv['name']}] {r['error']}", "WARN")
            base["done"] += tr["total"]
    elif sites and len(servers) > 1:
        job_log(job, "Resolving pasted sites to their servers via Cloudflare...", "INFO")
        idx = server_router.build_domain_index(servers, skip_suspended=not include_suspended)
        res = server_router.resolve_domains(sites, servers, cf_accs, index=idx,
                                             log_cb=lambda m, l="INFO": job_log(job, m, l),
                                             match_users=include_suspended)
        job["resolution"] = res["summary"]
        left = [r for r in res["summary"] if r.get("status") in ("NOT_FOUND", "SKIPPED")]
        if left:
            parts = [f"{r['domain']} ({r['via']}" + (f": {', '.join(r['servers'])}" if r.get("servers") else "") + ")"
                     for r in left[:5]]
            job["scan_note"] = (f"Not scanned - {len(left)} pasted name(s): " + "; ".join(parts)
                                + (f"; and {len(left) - 5} more (see the log)." if len(left) > 5 else "."))
        if not res["plan"]:
            return
        job["work"].plan(str(sid) for sid in res["plan"])
        for sid, entry in res["plan"].items():
            srv = _norm_server(entry["server"])
            doms = [x["domain"] for x in entry["domains"]]
            rcb = _tagged_row_cb(job, srv)
            pcb, tr = _agg_progress_cb(job, base)
            with job["work"].scope(str(sid)), job["work"].operation("work"):
                r = run_one(srv, doms, rcb, pcb)
            if isinstance(r, dict) and r.get("error"):
                job_log(job, f"[{srv['name']}] {r['error']}", "WARN")
            base["done"] += tr["total"]
    else:
        multi = len(servers) > 1
        job["work"].plan(str(srv.get("id") or srv["host"]) for srv in servers)
        for srv in servers:
            if multi:
                job_log(job, f"Scanning server: {srv['name']} ({srv['host']})...", "INFO")
            rcb = _tagged_row_cb(job, srv)
            pcb, tr = _agg_progress_cb(job, base)
            with job["work"].scope(str(srv.get("id") or srv["host"])), job["work"].operation("work"):
                r = run_one(srv, sites, rcb, pcb)
            if isinstance(r, dict) and r.get("error"):
                job_log(job, f"[{srv['name']}] {r['error']}", "WARN")
                if sites and not multi:
                    job["scan_note"] = r["error"]
            base["done"] += tr["total"]

def _scoped_apply(job, targets, active, run_one_apply):
    conflicts = job["domain_conflicts"]
    ready, deferred = [], []
    for target in targets:
        (deferred if _dom_key(target.get("domain")) in conflicts else ready).append(target)
    complete = _site_completer(job, (target.get("domain") for target in targets))
    base = {"done": 0}

    def site_done(target):
        complete(target.get("domain"))

    def run_phase(phase):
        groups = {}
        for target in phase:
            groups.setdefault(target.get("server_id") or "_active", []).append(target)
        for sid, group in groups.items():
            if job["stop"]:
                return
            srv = _server_creds_by_id(sid)
            if srv is None:
                srv = {"id": sid, "name": active[0], "host": active[0], "token": active[2], "port": active[1]}
            rcb = _tagged_row_cb(job, srv)
            mine = []
            for target in group:
                busy = conflicts.get(_dom_key(target.get("domain")))
                if busy:
                    result = skip_domain(job, busy)
                    rcb({"domain": target.get("domain"), "user": target.get("user") or "-",
                         "status": "SKIPPED", "detail": result["error_reason"]})
                else:
                    mine.append(target)
            if not mine:
                continue
            pcb, tr = _agg_progress_cb(job, base)
            with job["work"].scope(str(sid)), job["work"].operation("work"):
                run_one_apply(srv, mine, rcb, pcb, site_done)
            base["done"] += tr["total"]

    counts = Counter()
    for target in targets:
        counts[str(target.get("server_id") or "_active")] += len(target.get("ids") or [None])
    job["work"].plan(counts.items())
    run_phase(ready)
    _recheck_domains(job)
    run_phase(deferred)
    if job["stop"] and job["status"] == "running":
        job["status"] = "stopped"


def _text_lines(raw):
    """Lines of a pasted list. A list is taken as it is; anything else is empty (a 400, not a crash)."""
    if isinstance(raw, list):
        return [str(x) for x in raw]
    return raw.splitlines() if isinstance(raw, str) else []

def _names_of(targets, limit=40):
    """'a.com, b.com (+3 more)' for the activity log, so it says WHICH accounts an action touched."""
    names = [str(t.get("domain") or t.get("user") or "?") for t in targets]
    return ", ".join(names[:limit]) + (f" (+{len(names) - limit} more)" if len(names) > limit else "")

def _dict_list(raw):
    """The usable entries of a list of {...} targets sent by the page."""
    return [t for t in raw if isinstance(t, dict)] if isinstance(raw, list) else []

def _port(value, default):
    """A TCP port typed into a form; anything that is not a number from 1 to 65535 becomes the default."""
    try:
        p = int(value)
    except (TypeError, ValueError):
        return default
    return p if 1 <= p <= 65535 else default

def _sites_at_once(value, default):
    """'Sites at once' from the dropdown. 0 = Auto (the engine decides); a bad value becomes the default."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default

def _scan_sites(d):
    raw = d.get("sites")
    items = []
    if isinstance(raw, list):
        lines = raw
    elif isinstance(raw, str):
        lines = raw.splitlines()
    else:
        return None
    for line in lines:
        s = str(line or "").strip().lower()
        if "://" in s:
            s = s.split("://", 1)[1]
        s = s.split("/")[0].split(":")[0].strip()
        if s and not s.startswith("#") and s not in items:
            items.append(s)
    return items or None

def cf_accounts():
    return engine.config.get("cf_accounts", [])

def whm_config():
    return engine.config.get("whm_config", {})

def find_cf_account(name):
    return next((a for a in cf_accounts() if a.get("name") == name), None)

@app.context_processor
def _asset_version():
    def asset_v(relpath):
        try:
            return int(os.path.getmtime(os.path.join(app.static_folder, relpath)))
        except Exception:
            return 0
    return {"asset_v": asset_v}


# ---- pages ------------------------------------------------------------------------------------
# HostPilot has one dashboard (light + dark theme, chosen per user in the top bar and saved with prefs).
# `design` is passed to the templates because the control macros in templates/parts read it.
DESIGN = "hostpilot"

@app.route("/")
def index():
    return render_template("index.html", design=DESIGN)

@app.route("/login")
def login_page():
    # ?switched=1 is where a stale tab lands: show the login screen even though another account is signed in
    if session.get("user") and not request.args.get("switched"):
        return redirect("/")
    return render_template("login.html", design=DESIGN)

_FAILED_LOG_LAST = {"unknown": 0.0}

def _log_failed_login(name, why):
    """A failed sign-in goes into the activity log under the account it was tried on. A name that is not an
    account is never written down (it may be a password typed into the wrong box) - one anonymous line a minute."""
    known = auth.get_user(name)
    if known:
        who = known["username"]
        if known["role"] == "admin":                 # unlimited tries are allowed, so keep the log readable
            now = time.time()
            if now - _FAILED_LOG_LAST.get(who, 0.0) < 5:
                return
            _FAILED_LOG_LAST[who] = now
    else:
        now = time.time()
        if now - _FAILED_LOG_LAST["unknown"] < 60:
            return
        _FAILED_LOG_LAST["unknown"] = now
        who = "(unknown user)"
    auth.log_action(who, "-", "auth", "failed login", why)

@app.route("/api/login", methods=["POST"])
def api_login():
    d = request.get_json(force=True, silent=True)
    if not isinstance(d, dict):
        d = {}
    name = str(d.get("username") or "").strip()
    wait = auth.login_wait(name)
    if wait:
        return jsonify({"ok": False, "error": f"Too many wrong passwords. Try again in {wait} seconds."}), 429
    status, user = auth.verify(name, str(d.get("password") or ""))
    if status == "disabled":
        who = auth.get_user(name) or {}
        if auth.is_locked(who.get("username")):
            return jsonify({"ok": False, "error": f"Your account was locked after {auth.ACCOUNT_MAX_FAILS} wrong passwords. "
                                                   f"Ask the administrator to turn it back on."}), 403
        return jsonify({"ok": False, "error": "Your access has been disabled by the administrator."}), 403
    if status != "ok":
        acct = auth.get_user(name)
        if acct and acct["role"] == "admin":
            _log_failed_login(name, "Wrong password (the admin account is never locked)")
        elif acct:
            if acct["enabled"] and auth.account_failed(acct["username"]) >= auth.ACCOUNT_MAX_FAILS:
                auth.lock_account(acct["username"])
                auth.end_user_sessions(acct["username"])
                _log_failed_login(name, f"Wrong password - account locked after {auth.ACCOUNT_MAX_FAILS} tries, an admin must turn it back on")
            else:
                _log_failed_login(name, "Wrong password")
        else:                                           # not an account: slow it down by name, nothing to switch off
            auth.login_failed(name)
            _log_failed_login(name, "Wrong password")
        return jsonify({"ok": False, "error": "Invalid username or password."}), 401
    auth.login_ok(name)
    auth.account_ok(user["username"])
    session.permanent = True
    session["user"] = user
    session["login_at"] = time.time()
    session["sid"] = auth.new_session(user["username"])
    auth.log_action(user["username"], user["role"], "auth", "login", "Signed in")
    return jsonify({"ok": True, "user": user})

@app.route("/api/logout", methods=["POST"])
def api_logout():
    audit("auth", "logout", "Signed out")
    auth.end_session(session.get("sid"))        # the cookie is dead on the server too, not just cleared here
    session.clear()
    return jsonify({"ok": True})

@app.route("/api/logs")
@admin_required
def api_logs():
    logs = auth.query_logs(
        user=request.args.get("user") or None,
        tool=request.args.get("tool") or None,
        ts_from=request.args.get("from") or None,
        ts_to=request.args.get("to") or None,
        limit=1500)
    users, tools = auth.log_filter_values()
    return jsonify({"ok": True, "logs": logs, "users": users, "tools": tools,
                    "tool_labels": auth.TOOL_LABELS})

@app.route("/api/logs", methods=["DELETE"])
@admin_required
def api_logs_clear():
    ok, msg = auth.clear_logs()
    audit("logs", "clear logs", "All activity logs cleared")
    return jsonify({"ok": ok, "message": msg})

@app.route("/api/my/logs")
def api_my_logs():
    u = current_user()
    allowed = set(auth.ALL_TOOLS) if u.get("role") == "admin" else set(u.get("tools") or [])
    tool = request.args.get("tool") or None
    if tool and tool not in allowed:
        tool = None
    logs = auth.query_logs(
        user=u["username"],
        tool=tool,
        ts_from=request.args.get("from") or None,
        ts_to=request.args.get("to") or None,
        limit=1500)
    tools = [t for t in auth.ALL_TOOLS if t in allowed]
    return jsonify({"ok": True, "logs": logs, "tools": tools, "tool_labels": auth.TOOL_LABELS})

def _safe_storage_path(rel):
    full = os.path.abspath(os.path.join(STORAGE_ROOT, rel or ""))
    if os.path.commonpath([full, os.path.abspath(STORAGE_ROOT)]) != os.path.abspath(STORAGE_ROOT):
        return None
    return full

@app.route("/api/storage")
@admin_required
def api_storage_list():
    items = []
    if os.path.isdir(STORAGE_ROOT):
        for name in sorted(os.listdir(STORAGE_ROOT)):
            p = os.path.join(STORAGE_ROOT, name)
            if os.path.isdir(p):
                files, total = [], 0
                for f in sorted(os.listdir(p)):
                    fp = os.path.join(p, f)
                    if os.path.isfile(fp):
                        sz = os.path.getsize(fp); total += sz
                        files.append({"name": f, "size": sz})
                items.append({"name": name, "type": "dir", "files": files, "size": total, "count": len(files)})
            elif os.path.isfile(p):
                items.append({"name": name, "type": "file", "size": os.path.getsize(p), "count": 1, "files": []})
    return jsonify({"ok": True, "root": STORAGE_ROOT, "items": items, "count": len(items)})

@app.route("/api/storage/delete", methods=["POST"])
@admin_required
def api_storage_delete():
    import shutil
    d = request.get_json(force=True)
    full = _safe_storage_path(d.get("name", ""))
    if not full or full == os.path.abspath(STORAGE_ROOT) or not os.path.exists(full):
        return jsonify({"ok": False, "error": "Item not found."}), 404
    if os.path.isdir(full):
        shutil.rmtree(full, ignore_errors=True)
    else:
        try:
            os.remove(full)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500
    audit("storage", "delete item", d.get("name", ""))
    return jsonify({"ok": True})

@app.route("/api/storage/clear", methods=["POST"])
@admin_required
def api_storage_clear():
    import shutil
    if os.path.isdir(STORAGE_ROOT):
        for name in os.listdir(STORAGE_ROOT):
            p = os.path.join(STORAGE_ROOT, name)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except Exception:
                    pass
    audit("storage", "clear all", "Output storage emptied")
    return jsonify({"ok": True})

@app.route("/api/me")
def api_me():
    u = current_user()
    if not u:
        return jsonify({"ok": False, "auth": False}), 401
    return jsonify({"ok": True, "user": u, "all_tools": auth.ALL_TOOLS, "tool_labels": auth.TOOL_LABELS,
                    "prefs": auth.get_user_prefs(u["username"])})

@app.route("/api/profile/password", methods=["POST"])
def api_profile_password():
    u = current_user()
    d = request.get_json(force=True)
    ok, msg = auth.change_own_password(u["username"], d.get("current") or "", d.get("new") or "",
                                       keep_sid=session.get("sid"))
    if ok:
        audit("profile", "change own password", "")
    return (jsonify({"ok": True, "message": msg}) if ok else (jsonify({"ok": False, "error": msg}), 400))

@app.route("/api/profile/username", methods=["POST"])
def api_profile_username():
    u = current_user()
    if not is_admin():
        return jsonify({"ok": False, "error": "Only an administrator can change usernames."}), 403
    d = request.get_json(force=True)
    new = (d.get("username") or "").strip()
    ok, msg = auth.rename_user(u["username"], new)
    if ok:
        auth.log_action(u["username"], u["role"], "profile", "change own username", f"{u['username']} -> {new}")
        session["user"]["username"] = new
        session.modified = True
    return (jsonify({"ok": True, "message": msg}) if ok else (jsonify({"ok": False, "error": msg}), 400))

@app.route("/api/users")
@admin_required
def api_users():
    return jsonify({"ok": True, "users": auth.list_users(),
                    "all_tools": auth.ALL_TOOLS, "tool_labels": auth.TOOL_LABELS})

@app.route("/api/users", methods=["POST"])
@admin_required
def api_users_create():
    d = request.get_json(force=True)
    ok, msg = auth.create_user((d.get("username") or ""), (d.get("password") or ""),
                               d.get("tools") or [], d.get("role") or "user")
    if ok:
        audit("users", "create user", f"{d.get('username','')} (tools: {', '.join(d.get('tools') or [])})")
    return (jsonify({"ok": True, "message": msg}) if ok else (jsonify({"ok": False, "error": msg}), 400))

@app.route("/api/users/<username>/password", methods=["POST"])
@admin_required
def api_users_password(username):
    d = request.get_json(force=True)
    actor = (current_user() or {}).get("username", "admin")
    own = username.strip().lower() == actor.strip().lower()     # an admin resetting their own password stays signed in
    ok, msg = auth.set_password(username, d.get("password") or "", changed_by=actor, method="admin-reset",
                                keep_sid=session.get("sid") if own else None)
    if ok:
        audit("users", "reset password", username)
    return (jsonify({"ok": True, "message": msg}) if ok else (jsonify({"ok": False, "error": msg}), 400))

@app.route("/api/password_history")
@admin_required
def api_password_history():
    user = request.args.get("user") or None
    rows = auth.get_password_history(username=user, limit=1000)
    return jsonify({"ok": True, "history": rows})

@app.route("/api/users/<username>/username", methods=["PUT"])
@admin_required
def api_users_rename(username):
    d = request.get_json(force=True)
    new = (d.get("username") or "").strip()
    ok, msg = auth.rename_user(username, new)
    if ok:
        audit("users", "rename user", f"{username} -> {new}")
    return (jsonify({"ok": True, "message": msg}) if ok else (jsonify({"ok": False, "error": msg}), 400))

@app.route("/api/users/<username>/tools", methods=["PUT"])
@admin_required
def api_users_tools(username):
    d = request.get_json(force=True)
    ok, msg = auth.set_tools(username, d.get("tools") or [])
    if ok:
        audit("users", "update tool access", f"{username}: {', '.join(d.get('tools') or [])}")
    return (jsonify({"ok": True, "message": msg}) if ok else (jsonify({"ok": False, "error": msg}), 400))

@app.route("/api/users/<username>/enabled", methods=["POST"])
@admin_required
def api_users_enabled(username):
    d = request.get_json(force=True)
    enabled = bool(d.get("enabled"))
    ok, msg = auth.set_enabled(username, enabled)
    if ok:
        audit("users", "enable user" if enabled else "disable user", username)
    return (jsonify({"ok": True, "message": msg}) if ok else (jsonify({"ok": False, "error": msg}), 400))

@app.route("/api/users/<username>", methods=["DELETE"])
@admin_required
def api_users_delete(username):
    ok, msg = auth.delete_user(username)
    if ok:
        audit("users", "delete user", username)
    return (jsonify({"ok": True, "message": msg}) if ok else (jsonify({"ok": False, "error": msg}), 400))

def _mask_token(t):
    if not t:
        return ""
    return "••••" + (t[-4:] if len(t) > 4 else "")

@app.route("/api/config")
def api_config():
    with _engine_lock:
        engine.load_config()
        cfg = engine.config
        active_host = _active_whm_cfg().get("host") or "Not Set"
        admin = is_admin()
        u = current_user() or {}
        utools = set(u.get("tools") or [])
        can_cf = admin or ("cf" in utools)
        can_whm = admin or ("whm" in utools)

        if can_cf:
            cf_accts = cfg.get("cf_accounts", [])
        else:
            cf_accts = [{"name": a.get("name"), "email": a.get("email", ""),
                         "token": _mask_token(a.get("token")), "key": _mask_token(a.get("key"))}
                        for a in cfg.get("cf_accounts", [])]
        mine = set(_active_ids())
        if can_whm:
            whm_servers = [dict(s, active=s.get("id") in mine) for s in cfg.get("whm_servers", [])]
            whm_cfg = cfg.get("whm_config", {})
        else:
            whm_servers = [{"id": s.get("id"), "name": s.get("name"), "host": s.get("host"),
                            "port": s.get("port", 2087), "active": s.get("id") in mine,
                            "token": _mask_token(s.get("token")), "username": s.get("username", "root")}
                           for s in cfg.get("whm_servers", [])]
            wc = cfg.get("whm_config", {})
            whm_cfg = {"host": wc.get("host", ""), "port": wc.get("port", 2087),
                       "token": _mask_token(wc.get("token")), "username": wc.get("username", "root")}
        user_active = set(_active_ids())
        server_list = [{"id": s.get("id"), "name": s.get("name", s.get("host")), "host": s.get("host"),
                        "active": s.get("id") in user_active, "ssh_enabled": bool(s.get("ssh_enabled"))}
                       for s in cfg.get("whm_servers", []) if s.get("host")]
        active_ids = [s["id"] for s in server_list if s["active"]]
        total = len(server_list)
        if total and not active_ids:
            scope_label = "No server selected"
        elif len(active_ids) >= total and total:
            scope_label = f"All Servers ({total})"
        elif len(active_ids) == 1:
            picked = next((s for s in server_list if s["id"] == active_ids[0]), None)
            scope_label = (picked["name"] if picked else active_host)
        else:
            scope_label = f"{len(active_ids)} of {total} servers"
        return jsonify({
            "cf_accounts": cf_accts,
            "whm_servers": whm_servers,
            "whm_config": whm_cfg,
            "settings": cfg.get("settings", {}),
            "active_host": active_host,
            "servers": server_list,
            "active_ids": active_ids,
            "scope_label": scope_label,
            "is_admin": admin,
        })

STALE_LIST_MSG = "The list changed since this page was loaded, so nothing was changed. The list is being reloaded - please try again."

def _stale(expected, actual):
    """Edit / delete / activate address a row by its position. The page also sends who it thinks sits there
    (`expect`); if somebody changed the list meanwhile, refuse instead of touching a neighbour."""
    return bool(expected) and str(expected).strip() != str(actual or "").strip()

def _stale_reply():
    return jsonify({"ok": False, "stale": True, "error": STALE_LIST_MSG}), 409

@app.route("/api/cf_accounts", methods=["POST"])
@tool_required("cf")
def api_cf_add():
    d = request.get_json(force=True)
    name = (d.get("name") or "").strip()
    token = (d.get("token") or "").strip()
    key = (d.get("key") or "").strip()
    if not name or not (token or key):
        return jsonify({"ok": False, "error": "Account Label and at least Token or Key are required."}), 400
    with _engine_lock:
        engine.load_config()
        accts = engine.config.setdefault("cf_accounts", [])
        # a double click (or a second tab) sends the same account twice: the second one is refused, not added again
        for a in accts:
            if (a.get("name") or "").strip().lower() == name.lower():
                return jsonify({"ok": False, "error": f"A Cloudflare account named '{name}' already exists."}), 409
            if (a.get("token") or "") == token and (a.get("key") or "") == key:
                return jsonify({"ok": False, "error": f"This token / key is already saved as '{a.get('name')}'."}), 409
        accts.append({"name": name, "email": (d.get("email") or "").strip(), "token": token, "key": key})
        ok, err = _persist_config()
    if not ok:
        return jsonify({"ok": False, "error": f"Could not save the account: {err}"}), 500
    audit("cf", "add Cloudflare account", name)
    return jsonify({"ok": True})

@app.route("/api/cf_accounts/<int:idx>", methods=["PUT"])
@tool_required("cf")
def api_cf_edit(idx):
    d = request.get_json(force=True)
    name = (d.get("name") or "").strip()
    token = (d.get("token") or "").strip()
    key = (d.get("key") or "").strip()
    if not name or not (token or key):
        return jsonify({"ok": False, "error": "Account Label and at least Token or Key are required."}), 400
    with _engine_lock:
        engine.load_config()
        accs = engine.config.get("cf_accounts", [])
        if not (0 <= idx < len(accs)):
            return jsonify({"ok": False, "error": "Account not found."}), 404
        if _stale(d.get("expect"), accs[idx].get("name")):
            return _stale_reply()
        old_name = accs[idx].get("name", "")
        accs[idx] ={"name": name, "email": (d.get("email") or "").strip(), "token": token, "key": key}
        ok, err = _persist_config()
    if not ok:
        return jsonify({"ok": False, "error": f"Could not save the account: {err}"}), 500
    audit("cf", "edit Cloudflare account", name if name == old_name else f"{old_name} -> {name}")
    return jsonify({"ok": True})

@app.route("/api/cf_accounts/<int:idx>", methods=["DELETE"])
@tool_required("cf")
def api_cf_del(idx):
    with _engine_lock:
        engine.load_config()
        accs = engine.config.get("cf_accounts", [])
        if not (0 <= idx < len(accs)):
            return jsonify({"ok": False, "error": "Account not found."}), 404
        if _stale(request.args.get("expect"), accs[idx].get("name")):
            return _stale_reply()
        gone = accs[idx].get("name", "")
        del accs[idx]
        ok, err = _persist_config()
    if not ok:
        return jsonify({"ok": False, "error": f"Could not save changes: {err}"}), 500
    audit("cf", "delete Cloudflare account", gone)
    return jsonify({"ok": True})

@app.route("/api/whm_servers", methods=["POST"])
@tool_required("whm")
def api_whm_add():
    d = request.get_json(force=True)
    n = (d.get("name") or "").strip()
    h = (d.get("host") or "").strip()
    t = (d.get("token") or "").strip()
    try:
        p = int(d.get("port") or 2087)
    except Exception:
        p = 2087
    if not n or not h or not t:
        return jsonify({"ok": False, "error": "Server Name, Host IP, and Token are required."}), 400
    make_active = bool(d.get("active", True))
    with _engine_lock:
        engine.load_config()
        existing = engine.config.setdefault("whm_servers", [])
        # a double click (or a second tab) sends the same server twice: the second one is refused, not added again
        for s in existing:
            if (s.get("name") or "").strip().lower() == n.lower():
                return jsonify({"ok": False, "error": f"A WHM server named '{n}' already exists."}), 409
            if (s.get("host") or "").strip().lower() == h.lower() and server_router.server_port(s) == p:
                return jsonify({"ok": False, "error": f"{h}:{p} is already saved as '{s.get('name')}'."}), 409
        existing_ids = {s.get("id") for s in existing}
        n_id = len(existing) + 1
        new_id = f"whm_{n_id}"
        while new_id in existing_ids:
            n_id += 1
            new_id = f"whm_{n_id}"
        new_srv = {
            "id": new_id,
            "name": n, "host": h, "port": p, "token": t, "username": "root", "active": make_active,
            "ssh_enabled": bool(d.get("ssh_enabled", False)),
            "ssh_port": _port(d.get("ssh_port"), 22),
            "ssh_key_name": (d.get("ssh_key_name") or "").strip(),
            "ssh_pub_key": (d.get("ssh_pub_key") or "").strip(),
            "ssh_priv_key": (d.get("ssh_priv_key") or "").strip(),
            "ssh_passphrase": d.get("ssh_passphrase") or ""
        }
        mine_before = set(_active_ids())
        new_srv["active"] = False          # the shared flag no longer decides anybody's servers
        existing.append(new_srv)
        ok, err = _persist_config()
    if not ok:
        return jsonify({"ok": False, "error": f"Could not save the server: {err}"}), 500
    # "Set as Active Server" ticks it for whoever added it; everybody else ticks it themselves
    # (a user who works on "All Servers" gets it straight away)
    if make_active:
        _set_my_servers(mine_before | {new_id})
    audit("whm", "add WHM server", f"{n} ({h})")
    return jsonify({"ok": True})

@app.route("/api/whm_servers/<int:idx>", methods=["PUT"])
@tool_required("whm")
def api_whm_edit(idx):
    d = request.get_json(force=True)
    n = (d.get("name") or "").strip()
    h = (d.get("host") or "").strip()
    t = (d.get("token") or "").strip()
    try:
        p = int(d.get("port") or 2087)
    except Exception:
        p = 2087
    if not n or not h or not t:
        return jsonify({"ok": False, "error": "Server Name, Host IP, and Token are required."}), 400
    with _engine_lock:
        engine.load_config()
        servers = engine.config.get("whm_servers", [])
        if not (0 <= idx < len(servers)):
            return jsonify({"ok": False, "error": "Server not found."}), 404
        if _stale(d.get("expect"), servers[idx].get("id")):
            return _stale_reply()
        srv = servers[idx]
        priv_k =(d.get("ssh_priv_key") or "").strip()
        if not priv_k and srv.get("ssh_priv_key"):
            priv_k = srv.get("ssh_priv_key")
        pass_ph = d.get("ssh_passphrase") or ""
        if not pass_ph and srv.get("ssh_passphrase"):
            pass_ph = srv.get("ssh_passphrase")
        # a public key left empty keeps the saved one - wiping it made Transfer authorize some other key
        # of the server (and its cleanup then removed that key's own authorization). A new private key
        # without its public key does not keep the old one, which would no longer match.
        pub_k = (d.get("ssh_pub_key") or "").strip()
        if not pub_k and srv.get("ssh_pub_key") and priv_k == srv.get("ssh_priv_key"):
            pub_k = srv.get("ssh_pub_key")
        srv.update({
            "name": n, "host": h, "port": p, "token": t,
            "ssh_enabled": bool(d.get("ssh_enabled", False)),
            "ssh_port": _port(d.get("ssh_port"), 22),
            "ssh_key_name": (d.get("ssh_key_name") or "").strip(),
            "ssh_pub_key": pub_k,
            "ssh_priv_key": priv_k,
            "ssh_passphrase": pass_ph
        })
        ok, err = _persist_config()
    if not ok:
        return jsonify({"ok": False, "error": f"Could not save the server: {err}"}), 500
    if "active" in d:             # ticked for this user only
        mine = set(_active_ids())
        _set_my_servers(mine | {srv.get("id")} if bool(d.get("active")) else mine - {srv.get("id")})
    audit("whm", "edit WHM server", f"{n} ({h})")
    return jsonify({"ok": True})

@app.route("/api/whm_servers/<int:idx>", methods=["DELETE"])
@tool_required("whm")
def api_whm_del(idx):
    with _engine_lock:
        engine.load_config()
        servers = engine.config.get("whm_servers", [])
        if len(servers) <= 1:
            return jsonify({"ok": False, "error": "You must keep at least one WHM server configured."}), 400
        if not (0 <= idx < len(servers)):
            return jsonify({"ok": False, "error": "Server not found."}), 404
        if _stale(request.args.get("expect"), servers[idx].get("id")):
            return _stale_reply()
        was_active = servers[idx].get("active", False)
        gone = f"{servers[idx].get('name', '')} ({servers[idx].get('host', '')})"
        del servers[idx]
        if was_active and servers:
            for s in servers:
                s["active"] = False
            servers[0]["active"] = True
            engine.config["whm_config"] = {
                "host": servers[0].get("host", ""), "port": servers[0].get("port", 2087),
                "token": servers[0].get("token", ""), "username": servers[0].get("username", "root")}
        ok, err = _persist_config()
    if not ok:
        return jsonify({"ok": False, "error": f"Could not save changes: {err}"}), 500
    audit("whm", "delete WHM server", gone)
    return jsonify({"ok": True})

@app.route("/api/whm_servers/<int:idx>/activate", methods=["POST"])
@tool_required("whm")
def api_whm_activate(idx):
    d = request.get_json(force=True, silent=True)
    expect = d.get("expect") if isinstance(d, dict) else None
    with _engine_lock:
        engine.load_config()
        listed = engine.config.get("whm_servers", [])
        if 0 <= idx < len(listed) and _stale(expect, listed[idx].get("id")):
            return _stale_reply()
        if not (0 <= idx < len(listed)):
            return jsonify({"ok": False, "error": "Server not found."}), 404
        active_s = listed[idx]
    # the user's own Working Servers become this one server - other users keep theirs
    _set_my_servers([active_s.get("id")])
    audit("whm", "set own active server", active_s.get("name", "") or active_s.get("host", ""))
    return jsonify({"ok": True, "host": active_s.get("host", ""), "name": active_s.get("name", "")})

def _ssh_probe(srv):
    """One quick SSH login with the saved key (no retries): tells whether SSH really works, and why not when it does not."""
    if not srv.get("ssh_enabled"):
        return {"enabled": False, "ok": False, "message": "SSH is not turned on for this server."}
    import io as _io
    import socket as _socket
    import paramiko
    host, port, user = srv["host"], int(srv.get("ssh_port") or 22), srv.get("ssh_user") or "root"
    priv, phrase = (srv.get("ssh_priv_key") or "").strip(), srv.get("ssh_passphrase") or None
    if not priv:
        return {"enabled": True, "ok": False, "message": "SSH is on, but no private key is saved."}
    pkey, key_err = None, ""
    for cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
        try:
            pkey = cls.from_private_key(_io.StringIO(priv), password=phrase)
            break
        except paramiko.PasswordRequiredException:
            key_err = "the private key needs a passphrase (or the saved passphrase is wrong)"
        except Exception as e:      # noqa - another key type: try the next one
            key_err = key_err or "the private key could not be read (" + type(e).__name__ + ")"
    if not pkey:
        return {"enabled": True, "ok": False, "message": "SSH key problem: " + key_err + "."}
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(host, port=port, username=user, pkey=pkey, timeout=8, banner_timeout=10, auth_timeout=10,
                       allow_agent=False, look_for_keys=False)
        _in, out, _err = client.exec_command("echo ok; whoami", timeout=10)
        lines = out.read().decode(errors="replace").split()
        if lines[:1] != ["ok"]:
            return {"enabled": True, "ok": False, "message": "Logged in, but a test command did not run."}
        return {"enabled": True, "ok": True, "message": f"SSH connected as {lines[1] if len(lines) > 1 else user} (port {port})."}
    except paramiko.AuthenticationException:
        return {"enabled": True, "ok": False, "message": f"SSH login rejected for {user}@{host}:{port} - this key is not authorized on the server."}
    except (_socket.timeout, TimeoutError):
        return {"enabled": True, "ok": False, "message": f"SSH timed out ({host}:{port}) - server unreachable or port {port} blocked by a firewall."}
    except (ConnectionRefusedError, paramiko.ssh_exception.NoValidConnectionsError):
        return {"enabled": True, "ok": False, "message": f"SSH connection refused ({host}:{port}) - sshd is not listening on this port."}
    except Exception as e:
        return {"enabled": True, "ok": False, "message": f"SSH failed: {type(e).__name__}: {str(e)[:160]}"}
    finally:
        try:
            client.close()
        except Exception:      # noqa
            pass

@app.route("/api/whm/test", methods=["POST"])
@tool_required("whm")
def api_whm_test():
    import urllib.request
    import urllib.error
    import ssl as _ssl
    d = request.get_json(force=True)
    host = (d.get("host") or "").strip()
    token = (d.get("token") or "").strip()
    try:
        port = int(d.get("port") or 2087)
    except Exception:
        port = 2087
    if not host or not token:
        return jsonify({"ok": False, "error": "Server is missing Host or Token."}), 400
    # a test that waits on a dead host holds one of the app's few worker threads, so only a few run at once
    if not _WHM_TEST_SLOTS.acquire(blocking=False):
        return jsonify({"ok": False, "error": "Other connection tests are still running - try again in a few seconds."}), 429
    try:
        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
        req = urllib.request.Request(
            f"https://{host}:{port}/json-api/version?api.version=1",
            headers={"Authorization": f"whm root:{token}"})
        last_err = ""
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=8, context=ctx) as r:
                    res = json.loads(r.read().decode())
                if str(res.get("metadata", {}).get("result", 1)) == "0":
                    reason = res.get("metadata", {}).get("reason", "WHM rejected the API token.")
                    return jsonify({"ok": False, "error": reason})
                ver = res.get("data", {}).get("version", "Active")
                out = {"ok": True, "version": ver}
                saved = _server_creds_by_id(d.get("id")) if d.get("id") else None
                if saved:                     # the saved SSH settings of that server: the same click tells if SSH works too
                    out["ssh"] = _ssh_probe(saved)
                return jsonify(out)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    return jsonify({"ok": False, "error": f"Authentication failed ({e.code}) - the API token is invalid for root@{host}."})
                last_err = f"HTTP {e.code} from {host}:{port}."
            except Exception as e:
                last_err = str(e)
                if "timed out" in last_err.lower():
                    break                       # a host that does not answer will not answer 1.5 s later
            if attempt == 0:
                time.sleep(1.5)
    finally:
        _WHM_TEST_SLOTS.release()
    low = last_err.lower()
    hint = ""
    try:
        import ipaddress
        ip = ipaddress.ip_address(host)
        cgnat = ipaddress.ip_address("100.64.0.0") <= ip <= ipaddress.ip_address("100.127.255.255")
        if ip.is_private or cgnat:
            hint = (" Note: this is a private / Tailscale-range IP - it is only reachable from a machine on the same LAN / VPN / Tailscale network. "
                    "If this app runs on a remote VPS, set this server's Host to its PUBLIC IP, or put the app server on the same Tailscale network.")
    except Exception:
        pass
    if "timed out" in low or "timeout" in low:
        last_err = f"Connection timed out ({host}:{port}) - server unreachable, port {port} blocked by firewall, or IP incorrect." + hint
    elif "refused" in low:
        last_err = f"Connection refused ({host}:{port}) - WHM is not listening on this port." + hint
    elif "getaddrinfo" in low or "name or service" in low or "nodename" in low or "no address" in low:
        last_err = f"Host not found ({host}) - check the IP address or hostname."
    return jsonify({"ok": False, "error": last_err or "Connection failed."})

@app.route("/api/settings", methods=["POST"])
def api_settings():
    d = request.get_json(force=True)
    with _engine_lock:
        engine.load_config()
        settings = engine.config.setdefault("settings", {})

        changed = []
        if "output_dir" in d and is_admin():
            new_dir = (d.get("output_dir") or "").strip()
            if new_dir != settings.get("output_dir"):
                changed.append(f"output folder: {settings.get('output_dir')} -> {new_dir}")
            settings["output_dir"] = new_dir
        # the theme belongs to the user who changed it, never to everyone (it used to be one shared setting)
        u = current_user() or {}
        if "theme" in d and auth.get_user_prefs(u.get("username")).get("theme") != d.get("theme"):
            if auth.set_user_pref(u.get("username"), "theme", d.get("theme")):
                changed.append(f"own theme -> {d.get('theme')}")
        ok, err = _persist_config()
    if not ok:
        return jsonify({"ok": False, "error": f"Could not save settings: {err}"}), 500
    if changed:
        audit("settings", "change settings", "; ".join(changed))
    return jsonify({"ok": True})

def _own_job(job_id):
    """The job if the signed-in user may see it: the one who started it, or an admin. Anyone else gets the same
    'not found' as for a job that does not exist, so a job id never tells whose run it is."""
    job = get_job(job_id)
    u = current_user() or {}
    if job and (job.get("owner") == u.get("username") or u.get("role") == "admin"):
        return job
    return None

@app.route("/api/job/<job_id>")
def api_job(job_id):
    job = _own_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job not found."}), 404
    try:
        since = int(request.args.get("since", 0))
    except Exception:
        since = 0
    logs = job["logs"][since:]
    return jsonify({
        "ok": True,
        "status": job["status"],
        "progress": dict(job["progress"], **job["work"].snapshot(job["status"], job["summary"]))
                    if job.get("work") else job["progress"],
        "logs": logs,
        "log_cursor": len(job["logs"]),
        "rows": job["rows"],
        "results": job["results"],
        "summary": job["summary"],
        "skipped": job.get("skipped", []),
    })

@app.route("/api/job/<job_id>/stop", methods=["POST"])
def api_job_stop(job_id):
    job = _own_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job not found."}), 404
    if job["owner"] != current_user()["username"]:
        with _jobs_lock:
            has_sites = any(job_id in claims for claims in _DOM_CLAIMS.values())
        if has_sites:
            return jsonify({"ok": False, "error": "Only the owner can stop this site run."}), 403
    job["stop"] = True
    audit(_JOB_TOOL.get(job.get("type"), job.get("type")), "stop run", job_id)
    return jsonify({"ok": True})

# job type -> the page's tool id, for the page to join a run again after a reload
_JOB_PAGE_TOOL = {"wp_scan": "wp", "redirect_scan": "redirect", "suspend_scan": "suspend"}
_FORM_MAX = 2 * 1024 * 1024

@app.route("/api/job/<job_id>/form", methods=["POST"])
def api_job_form(job_id):
    """The page keeps what was filled in on the tool when its run started, so a reload (or another tab of the
    same account) gets the run AND its form back while the run is going. Secrets are never sent here."""
    job = get_job(job_id)
    u = current_user() or {}
    if not job or job.get("owner") != u.get("username"):
        return jsonify({"ok": False, "error": "Job not found."}), 404
    raw = request.get_data(cache=False) or b""
    if len(raw) > _FORM_MAX:
        return jsonify({"ok": False, "error": "Form too large."}), 413
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        return jsonify({"ok": False, "error": "Bad form data."}), 400
    job["form"] = d.get("form") if isinstance(d, dict) and isinstance(d.get("form"), dict) else None
    return jsonify({"ok": True})

@app.route("/api/my/running_jobs")
def api_my_running_jobs():
    """Runs of the signed-in account that are still going, one per tool (the newest), with the form they kept."""
    u = current_user() or {}
    out = {}
    with _jobs_lock:
        jobs = [j for j in JOBS.values() if j.get("owner") == u.get("username") and j.get("status") == "running"]
    for j in sorted(jobs, key=lambda j: j.get("started", 0)):
        t = j.get("type")
        out[_JOB_PAGE_TOOL.get(t, t)] = {"id": j["id"], "type": t, "kind": "scan" if str(t).endswith("_scan") else "apply",
                                         "started": int(j.get("started", 0)), "form": j.get("form")}
    return jsonify({"ok": True, "jobs": out})

def _whm_domains_with_state(host, token, port=2087, include_subdomains=False):
    if include_subdomains:
        accts = whm_domains.get_all_domains(host, token, port=port, skip_suspended=False)
    else:
        accts = suspend_engine.list_accounts(host, token, port=port)
    seen = set()
    items = []
    for a in accts:
        dom = (a.get("domain") or "").strip().lower()
        if not dom or dom in seen:
            continue
        seen.add(dom)
        items.append({"domain": dom, "suspended": bool(a.get("suspended"))})
    items.sort(key=lambda x: x["domain"])
    return items

def _scoped_whm_domains(servers, include_subdomains=False):
    seen = set()
    items = []
    def fetch(s):
        host, token, port = s.get("host", ""), s.get("token", ""), server_router.server_port(s)
        if not host or not token:
            return s, []
        try:
            return s, _whm_domains_with_state(host, token, port, include_subdomains=include_subdomains)
        except Exception:
            return s, []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for s, part in ex.map(fetch, servers):
            for it in part:
                if it["domain"] not in seen:
                    seen.add(it["domain"])
                    items.append({"domain": it["domain"], "suspended": it["suspended"], "server": s.get("name", s.get("host"))})
    items.sort(key=lambda x: x["domain"])
    return items

def _scope_host_label(servers):
    return servers[0].get("name", servers[0].get("host")) if len(servers) == 1 else f"{len(servers)} servers"


@app.route("/api/ssl/fetch_whm_domains", methods=["POST"])
@tool_required("ssl")
def api_ssl_fetch_whm():
    servers = _scoped_servers()
    if not servers:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400
    try:
        items = _scoped_whm_domains(servers)
        return jsonify({"ok": True, "items": items, "domains": [i["domain"] for i in items], "host": _scope_host_label(servers)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/ssl/start", methods=["POST"])
@tool_required("ssl")
def api_ssl_start():
    d = request.get_json(force=True)
    with _engine_lock:
        engine.load_config()
        raw = d.get("domains", "")
        domains = []
        for line in _text_lines(raw):
            dom = ssl_engine.normalize_domain(line)
            if dom and dom not in domains:
                domains.append(dom)
        if not domains:
            return jsonify({"ok": False, "error": "Please paste or import at least one domain name."}), 400
        # per-run options, so two runs started together cannot flip each other's switches
        opts = {"delete_old_cf_certs": bool(d.get("delete_old_cf_certs", True)),
                "clean_cpanel_certs_and_keys": bool(d.get("clean_cpanel", True)),
                "servers": _scoped_servers()}

    job_id = new_job("ssl")
    audit("ssl", "start SSL generation", f"{len(domains)} domain(s)")
    job = get_job(job_id)
    job["rows"] = [{"num": i + 1, "domain": dm, "status": "QUEUED",
                    "detail": "Waiting in queue...", "diag": "-", "user": "-"}
                   for i, dm in enumerate(domains)]
    _reserve_domains(job, domains)
    _spawn(_worker_ssl, job, domains, opts)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_ssl(job, domains, opts=None):
    job_log(job, f"Starting bulk execution queue for {len(domains)} domain(s)...", "INFO")

    def ssl_one(idx, domain):
        row = job["rows"][idx - 1]
        row.update(status="RUNNING", detail="Processing stages...")
        res = engine.process_single_domain(domain, log_cb=lambda m, l="INFO": job_log(job, m, l), options=opts)
        if res.get("status") == "SUCCESS":
            row.update(status="SUCCESS", detail=", ".join(res.get("installed_hosts", [])),
                       diag=f"Active on {res.get('server')} (CF: {res.get('cf_account')}, mode {res.get('cf_ssl_mode')})",
                       user=res.get("cpanel_user", "-"))
            job_log(job, f"Completed SSL for domain: {domain}", "SUCCESS")
        else:
            row.update(status="FAILED", detail=f"Failed at {res.get('failed_stage', 'Unknown')}",
                       diag=str(res.get("error_reason", "Failed")), user=res.get("cpanel_user", "-"))
            job_log(job, f"Failed {domain} at [{res.get('failed_stage')}]: {res.get('error_reason')}", "ERROR")
        return res

    ssl_one.work_kinds = engine.progress_plan(opts)
    results = _run_parallel(job, domains, ssl_one, workers=4)
    succ = sum(1 for r in results if r.get("status") == "SUCCESS")
    finish_job(job, f"Run Finished: {succ} Succeeded, {len(results) - succ - _n_skipped(job)} Failed{_skip_note(job)}.")

@app.route("/api/cf_setup/fetch_zones", methods=["POST"])
@tool_required("cf_setup")
def api_cf_setup_fetch_zones():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    if not acc:
        return jsonify({"ok": False, "error": "Please select a valid Cloudflare Account first."}), 400
    zones, err = cf_setup_engine.fetch_all_zones_detailed(acc)
    if err and not zones:
        return jsonify({"ok": False, "error": err}), 500
    return jsonify({"ok": True, "zones": zones})

@app.route("/api/cf_setup/delete_zones", methods=["POST"])
@tool_required("cf_setup")
def api_cf_setup_delete_zones():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    if not acc:
        return jsonify({"ok": False, "error": "Selected Cloudflare account not found."}), 400
    doms = d.get("domains", [])
    if not doms:
        return jsonify({"ok": False, "error": "No domains specified."}), 400
    succ = 0
    logs = []
    deleted = []
    action = _request_site_action("cf_setup")
    resolved = []
    for dm in doms:
        target = str(dm).strip()
        if re.fullmatch(r"[0-9a-fA-F]{32}", target):
            domain = _cf_zone_domain(target, acc)
        else:
            verified = cf_dns_manager_engine.find_domain_across_all_accounts(target, [acc])
            domain = verified.get("name") if verified.get("found") else None
            target = verified.get("zone_id") or target
        if not domain:
            logs.append({"level": "ERROR", "msg": f"{target}: could not verify the Cloudflare zone."})
            continue
        resolved.append((domain, target, dm))

    def report_busy(busy):
        logs.append({"level": "WARN", "msg": _busy_message(busy)})

    for domain, target, dm in _site_action_batch(action, resolved, lambda item: item[0], report_busy):
        ok, msg = cf_setup_engine.delete_cloudflare_zone(
            target, acc, log_cb=lambda m, l="INFO": logs.append({"level": l, "msg": m}))
        if ok:
            succ += 1
            deleted.append(str(dm))
    audit("cf_setup", "delete zones", f"{succ}/{len(doms)} deleted in {d.get('account_name', '')}: {', '.join(deleted)}")
    return jsonify({"ok": True, "deleted": succ, "total": len(doms), "logs": logs})

@app.route("/api/cf_setup/start", methods=["POST"])
@tool_required("cf_setup")
def api_cf_setup_start():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    if not acc:
        return jsonify({"ok": False, "error": "Please configure or select a valid Cloudflare Account first."}), 400
    raw = d.get("domains", "")
    default_ip = (d.get("default_ip") or "").strip()
    dns_template = d.get("dns_template") or None
    lines = [l.strip() for l in _text_lines(raw) if l.strip() and not l.strip().startswith("#")]
    if not lines:
        return jsonify({"ok": False, "error": "Please paste or import at least one domain to configure."}), 400
    tasks = []
    for line in lines:
        parts = line.split()
        dom = parts[0].strip()
        ip = parts[1].strip() if len(parts) > 1 else default_ip
        tasks.append((dom, ip))

    job_id = new_job("cf_setup")
    audit("cf_setup", "start domain setup", f"{len(tasks)} domain(s), account: {d.get('account_name','')}")
    job = get_job(job_id)
    job["rows"] = [{"num": i + 1, "domain": dm, "ip": ip, "status": "QUEUED", "ns1": "-", "ns2": "-"}
                   for i, (dm, ip) in enumerate(tasks)]
    _reserve_domains(job, (dm for dm, _ in tasks))
    _spawn(_worker_cf_setup, job, tasks, acc, dns_template)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_cf_setup(job, tasks, acc, dns_template):
    email = acc.get("email", "")
    token = acc.get("token", "")
    key = acc.get("key", "")

    def cf_one(idx, task):
        dom, ip = task
        row = job["rows"][idx - 1]
        row["status"] = "RUNNING"
        res = cf_setup_engine.setup_cloudflare_domain(
            dom, ip, email=email, token=token, key=key, dns_template=dns_template,
            log_cb=lambda m, l="INFO": job_log(job, m, l))
        row.update(ip=res.get("ip", ip), status=res.get("status"),
                   ns1=res.get("ns1", ""), ns2=res.get("ns2", ""))
        return res

    results = _run_parallel(job, tasks, cf_one, workers=5)
    succ = sum(1 for r in results if r.get("status") == "SUCCESS")
    finish_job(job, f"Cloudflare Setup Finished: {succ} Configured, {len(results) - succ - _n_skipped(job)} Failed{_skip_note(job)}.")

@app.route("/api/whm_db/start", methods=["POST"])
@tool_required("whm_db")
def api_whm_db_start():
    d = request.get_json(force=True)
    raw = d.get("domains", "")
    domains = []
    for line in _text_lines(raw):
        dom = whm_db_engine.clean_domain(line)
        if dom and not dom.startswith("#") and dom not in domains:
            domains.append(dom)
    if not domains:
        return jsonify({"ok": False, "error": "Please enter at least one domain."}), 400
    cfg = _active_whm_cfg()
    srv_ip = cfg.get("host", "").strip()
    token = cfg.get("token", "").strip()
    if not srv_ip or not token:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400
    cpass = (d.get("cpass") or "").strip()
    cemail_tmpl = (d.get("email_tmpl") or "").strip() or "admin@{domain}"
    plan = (d.get("plan") or "").strip()

    job_id = new_job("whm_db")
    audit("whm_db", "start DB provisioning", f"{len(domains)} domain(s) on {srv_ip}")
    job = get_job(job_id)
    job["rows"] = [{"num": i + 1, "domain": dm, "user": "-", "cpass": "-",
                    "dbname": "-", "dbpass": "-", "status": "QUEUED"}
                   for i, dm in enumerate(domains)]
    _reserve_domains(job, domains)
    _spawn(_worker_whm_db, job, domains, srv_ip, token, cpass, cemail_tmpl, plan)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_whm_db(job, domains, srv_ip, token, cpass, cemail_tmpl, plan):
    job_log(job, f"Fetching existing accounts on WHM server ({srv_ip})...", "INFO")
    accts_res = whm_db_engine.call_whm_api(srv_ip, token, "listaccts")
    existing_accts = {a["user"]: a for a in accts_res.get("data", {}).get("acct", [])}
    job_log(job, f"Found {len(existing_accts)} existing cPanel account(s).", "INFO")

    def db_one(idx, dom):
        row = job["rows"][idx - 1]
        row["status"] = "RUNNING"
        cemail = cemail_tmpl.replace("{domain}", dom)
        res = whm_db_engine.provision_single_site_db(
            dom, srv_ip, token, cpanel_pass=cpass, cpanel_email=cemail, plan=plan,
            existing_accts=existing_accts, log_cb=lambda m, l="INFO": job_log(job, m, l))
        row.update(user=res.get("cpanel_user", "-"),
                   # an account that was already there keeps its own password - the one typed here was not set
                   cpass=("(existing account - unchanged)" if res.get("account_existed") else res.get("cpanel_pass", "-")),
                   dbname=res.get("db_name", "-"), dbpass=res.get("db_pass", "-"),
                   status=res.get("status"))
        return res

    results = _run_parallel(job, domains, db_one, workers=4)
    ok = [r for r in results if r.get("status") == "SUCCESS"]
    reused = sum(1 for r in ok if r.get("db_existed"))
    finish_job(job, f"Provisioning Finished: {len(ok) - reused} Created"
                    + (f", {reused} already existed (database reused, its user's password reset)" if reused else "")
                    + f", {len(results) - len(ok) - _n_skipped(job)} Failed{_skip_note(job)}.")

_WP_LOGIN_RE = re.compile(r"^[A-Za-z0-9_.@-]{3,60}$")
@app.route("/api/site_builder/start", methods=["POST"])
@tool_required("site_builder")
def api_site_builder_start():
    d = request.get_json(force=True)
    mode = d.get("mode")
    if mode not in ("new", "sub"):
        return jsonify({"ok": False, "error": "Pick New Domain Add or Subdomain Add."}), 400
    # New Domain Add takes a list (one per line); Subdomain Add one parent domain
    raw_domains = d.get("domains") if mode == "new" and d.get("domains") else d.get("domain")
    if isinstance(raw_domains, str):
        raw_domains = raw_domains.replace(",", "\n").splitlines()
    domains = []
    for line in raw_domains or []:
        line = str(line or "").strip()
        if not line or line.startswith("#"):
            continue
        dom = wp_site_builder.clean_domain(line)
        if not wp_site_builder.valid_domain(dom):
            return jsonify({"ok": False, "error": f"'{line}' is not a valid domain name."}), 400
        if dom not in domains:
            domains.append(dom)
    if not domains:
        return jsonify({"ok": False, "error": "Enter the domain name."}), 400
    if mode == "sub" and len(domains) > 1:
        return jsonify({"ok": False, "error": "Subdomain Add works on one parent domain at a time."}), 400
    domain = domains[0]
    email = (d.get("email") or "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return jsonify({"ok": False, "error": "Enter a valid email address."}), 400
    # both modes always end in a WordPress site the operator can log into
    install_wp = True
    site_user = (d.get("site_user") or "").strip()
    site_pass = d.get("site_pass") or ""     # blank = a random one per site
    if install_wp:
        if not _WP_LOGIN_RE.match(site_user):
            return jsonify({"ok": False, "error": "Site username: 3-60 characters, letters, digits and _ . @ - only."}), 400
        if site_user.lower() == "admin":
            return jsonify({"ok": False, "error": "Site username 'admin' is what WP Toolkit flags as insecure - pick another."}), 400
        if site_pass and len(site_pass) < 8:
            return jsonify({"ok": False, "error": "Site password must be at least 8 characters (or leave it blank)."}), 400
    protocol = "http" if d.get("protocol") == "http" else "https"
    active = [c for c in (_server_creds_by_id(s.get("id")) for s in _active_server_list()) if c]
    if not active:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400
    server = next((c for c in active if c["id"] == d.get("server_id")), active[0])
    opts = {"mode": mode, "domain": domain, "email": email, "protocol": protocol,
            "site_user": site_user, "site_pass": site_pass, "install_wp": install_wp,
            "title": (d.get("title") or "").strip(), "server": server,
            "cloudflare": bool(d.get("cloudflare")), "secure": install_wp and bool(d.get("secure", True))}

    if mode == "new":
        cpass = d.get("cpanel_pass") or ""      # blank = a random one per domain
        if cpass and len(cpass) < 8:
            return jsonify({"ok": False, "error": "cPanel password must be at least 8 characters (or leave it blank)."}), 400
        opts.update(domains=domains, cpanel_pass=cpass, plan=(d.get("plan") or "default").strip() or "default",
                    ssh_server=server if server.get("ssh_enabled") and server.get("ssh_priv_key") else None)
        if opts["cloudflare"]:
            acc = find_cf_account(d.get("cf_account"))
            if not acc:
                return jsonify({"ok": False, "error": "Pick the Cloudflare account to add the domain to."}), 400
            opts["cf_account"] = acc
            opts["dns_template"] = d.get("dns_template") or None
        rows = [{"num": i + 1, "domain": dm, "server": server["name"], "kind": "New domain",
                 "status": "QUEUED", "step": "-", "cpanel_user": "-"} for i, dm in enumerate(domains)]
        detail = (f"{len(domains)} new domain(s) on {server['name']}: {', '.join(domains)}; "
                  f"Cloudflare: {'yes' if opts['cloudflare'] else 'no'}, "
                  f"security: {'yes' if opts['secure'] else 'no'}")
    else:
        labels = []
        for line in (d.get("subdomains") or "").replace(",", "\n").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            lb = wp_site_builder.subdomain_label(line, domain)
            if not wp_site_builder.valid_label(lb):
                return jsonify({"ok": False, "error": f"'{line}' is not a usable subdomain name for {domain}."}), 400
            if lb not in labels:
                labels.append(lb)
        if not labels:
            return jsonify({"ok": False, "error": "Enter at least one subdomain name (e.g. sample01)."}), 400
        opts.update(labels=labels, ssh_by_id={c["id"]: c for c in active
                                              if c.get("ssh_enabled") and c.get("ssh_priv_key")},
                    cf_accounts=cf_accounts())
        rows = [{"num": i + 1, "domain": f"{lb}.{domain}", "label": lb, "parent": domain, "kind": "Subdomain",
                 "status": "QUEUED", "step": "-", "cpanel_user": "-"} for i, lb in enumerate(labels)]
        detail = (f"{len(labels)} subdomain(s) of {domain} on {server['name']}, "
                  f"Cloudflare DNS: {'yes' if opts['cloudflare'] else 'no'}, "
                  f"scan & security: {'yes' if opts['secure'] else 'no'}")

    job_id = new_job("site_builder")
    audit("site_builder", f"start ({'new domain' if mode == 'new' else 'subdomain'})", detail)
    job = get_job(job_id)
    ready, deferred = _admit_builder_rows(job, rows)
    job["rows"] = rows
    job["results"] = rows
    _spawn(_worker_site_builder, job, opts, ready, deferred)
    return jsonify({"ok": True, "job_id": job_id})


def _admit_builder_rows(job, rows):
    ready, deferred = [], []
    for row in rows:
        parent = row.get("parent")
        busy = claim_domain(job, row["domain"])
        if not busy and parent:
            busy = claim_domain(job, parent)
            if busy:
                release_domain(job, row["domain"])
                busy["domain"] = row["domain"]
        if busy:
            deferred.append((row, busy))
        else:
            ready.append(row)
    return ready, deferred


def _worker_site_builder(job, opts, ready, deferred):
    job["work"].plan(str(row["domain"]) for row in job["rows"])
    rows_lock = threading.Lock()
    terminal = {"SUCCESS", "FAILED", "STOPPED", "SKIPPED"}

    def run_phase(phase):
        if not phase or job["stop"]:
            return
        remaining = Counter(_dom_key(row["domain"]) for row in phase)
        positions = [row["num"] for row in phase]
        if opts["mode"] == "new":
            options = dict(opts, domains=[row["domain"] for row in phase])
        else:
            options = dict(opts, labels=[row["label"] for row in phase])

        def row_cb(row):
            row = dict(row, num=positions[row["num"] - 1])
            with rows_lock:
                job["rows"][row["num"] - 1] = row
                if row.get("status") in terminal:
                    key = _dom_key(row["domain"])
                    remaining[key] -= 1
                    if not remaining[key]:
                        release_domain(job, key)
                done = sum(r.get("status") in terminal for r in job["rows"])
                total = len(job["rows"])
                job["progress"] = {"cur": done, "total": total, "pct": int(done / total * 100),
                                   "current": row["domain"]}
            if row.get("status") == "RUNNING":
                job["work"].activity(f"{row['domain']}: {row.get('step', '')}")

        builder = wp_site_builder.SiteBuilder(options, log_cb=lambda m, l="INFO": job_log(job, m, l),
                                              row_cb=row_cb, should_stop=lambda: job["stop"])
        try:
            if opts["mode"] == "new":
                builder.run_new_domains()
            else:
                builder.run_subdomains()
        finally:
            if phase[0].get("parent"):
                release_domain(job, phase[0]["parent"])

    run_phase(ready)
    if deferred and not job["stop"]:
        retry, locked = _admit_builder_rows(job, [row for row, _ in deferred])
        for row, busy in locked:
            skip_domain(job, busy)
        run_phase(retry)
    rows = job["rows"]
    succ = sum(r.get("status") == "SUCCESS" for r in rows)
    failed = sum(r.get("status") == "FAILED" for r in rows)
    if job["stop"] and job["status"] == "running":
        job["status"] = "stopped"
    finish_job(job, f"Site Builder Finished: {succ} Live, {failed} Failed{_skip_note(job)}.")

@app.route("/api/migrator/fetch_whm_domains", methods=["POST"])
@tool_required("migrator")
def api_migrator_fetch_whm():
    servers = _scoped_servers()
    if not servers:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400
    try:
        items = _scoped_whm_domains(servers)
        return jsonify({"ok": True, "items": items, "domains": [i["domain"] for i in items], "host": _scope_host_label(servers)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/migrator/start", methods=["POST"])
@tool_required("migrator")
def api_migrator_start():
    d = request.get_json(force=True)
    import ipaddress
    new_ip = (d.get("new_ip") or "").strip()
    if not new_ip:
        return jsonify({"ok": False, "error": "Please enter the Target Destination Server IP."}), 400
    try:
        ipaddress.IPv4Address(new_ip)                    # A records hold an IPv4 address only
    except ValueError:
        return jsonify({"ok": False, "error": f"Target Destination Server IP '{new_ip}' is not a valid IPv4 address."}), 400
    old_ip = str(d.get("old_ip") or "").strip()          # optional: only A records on this IP are replaced
    if old_ip:
        try:
            ipaddress.ip_address(old_ip)
        except ValueError:
            return jsonify({"ok": False, "error": "Old Server IP is not a valid IP address. Leave it empty to replace every A record."}), 400
    raw = d.get("domains", "")
    domains = []
    for line in _text_lines(raw):
        dom = line.strip().lower()
        if "://" in dom:
            dom = dom.split("://", 1)[1]
        dom = dom.split("/")[0].strip()
        if dom and not dom.startswith("#") and dom not in domains:
            domains.append(dom)
    if not domains:
        return jsonify({"ok": False, "error": "Please enter at least one domain to migrate."}), 400
    accts = cf_accounts()
    if not accts:
        return jsonify({"ok": False, "error": "No Cloudflare accounts configured. Please add Cloudflare accounts first."}), 400

    job_id = new_job("migrator")
    audit("migrator", "start IP replace", f"{len(domains)} domain(s) -> {new_ip}" + (f" (only records on {old_ip})" if old_ip else ""))
    job = get_job(job_id)
    _reserve_domains(job, domains)
    _spawn(_worker_migrator, job, domains, new_ip, accts, old_ip)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_migrator(job, domains, new_ip, accts, old_ip=""):
    job_log(job, f"Starting bulk IP replacement for {len(domains)} domain(s) -> Target IP: {new_ip}"
                 + (f" - only A records that point to {old_ip}" if old_ip else " - every A record of each zone"), "INFO")
    row_lock = threading.Lock()

    def mig_one(idx, dom):
        res = cf_ip_migrator_engine.replace_domain_a_records_ip(
            dom, new_ip, accts, log_cb=lambda m, l="INFO": job_log(job, m, l), old_ip=old_ip)
        cf_acc = res.get("cf_account", "-")
        records = res.get("records", [])
        new_rows = []
        if records:
            for rec in records:
                new_rows.append({"domain": dom, "record": rec.get("record", dom), "old_ip": rec.get("old_ip", "-"),
                                 "new_ip": rec.get("new_ip", "-"), "cf_account": cf_acc, "status": rec.get("status", res.get("status")),
                                 "note": rec.get("note", "")})
        else:
            new_rows.append({"domain": dom, "record": "-", "old_ip": "-", "new_ip": "-", "cf_account": cf_acc, "status": res.get("status"),
                             "note": res.get("reason", "")})
        with row_lock:
            base = len(job["rows"])
            for i, nr in enumerate(new_rows, 1):
                nr["num"] = base + i
            job["rows"] = job["rows"] + new_rows
        return res

    results = _run_parallel(job, domains, mig_one, workers=6)
    succ_recs = sum(r.get("updated_count", 0) for r in results)
    fail_sites = sum(1 for r in results if r.get("status") == "FAILED")
    finish_job(job, f"IP Replacement Finished: {succ_recs} records updated, {fail_sites} sites failed{_skip_note(job)}.")

@app.route("/api/purge/fetch_zones", methods=["POST"])
@tool_required("purge")
def api_purge_fetch_zones():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    if not acc:
        return jsonify({"ok": False, "error": "Selected account not found."}), 400
    try:
        zones, _ = cf_cache_purge_engine.fetch_all_zones_for_account(acc)
        return jsonify({"ok": True, "domains": [z["name"] for z in zones]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/purge/fetch_whm_domains", methods=["POST"])
@tool_required("purge")
def api_purge_fetch_whm():
    servers = _scoped_servers()
    if not servers:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400
    try:
        items = _scoped_whm_domains(servers, include_subdomains=True)
        return jsonify({"ok": True, "items": items, "domains": [i["domain"] for i in items], "host": _scope_host_label(servers)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/purge/start", methods=["POST"])
@tool_required("purge")
def api_purge_start():
    d = request.get_json(force=True)
    raw = d.get("domains", "")
    domains = []
    for line in _text_lines(raw):
        dom = line.strip().lower()
        if "://" in dom:
            dom = dom.split("://", 1)[1]
        dom = dom.split("/")[0].strip()
        if dom and not dom.startswith("#") and dom not in domains:
            domains.append(dom)
    if not domains:
        return jsonify({"ok": False, "error": "Please enter at least one domain or load zones to purge."}), 400
    accts = cf_accounts()
    if not accts:
        return jsonify({"ok": False, "error": "No Cloudflare accounts configured. Please add Cloudflare accounts first."}), 400
    deep_clean = bool(d.get("deep_clean", False))
    cfg = _active_whm_cfg()
    if deep_clean and not cfg:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400

    job_id = new_job("purge")
    audit("purge", "start cache purge", f"{len(domains)} domain(s)" + (" + deep clean" if deep_clean else ""))
    job = get_job(job_id)
    job["rows"] = [{"num": i + 1, "domain": dm, "zone_id": "-", "cf_account": "-",
                    "status": "QUEUED", "message": "Waiting..."}
                   for i, dm in enumerate(domains)]
    _reserve_domains(job, domains)
    _spawn(_worker_purge, job, domains, accts, deep_clean, cfg)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_purge(job, domains, accts, deep_clean, cfg):
    mode = "Cache Purge + WP & Server Deep Clean" if deep_clean else "Cloudflare Edge Cache Purge"
    job_log(job, f"Starting {mode} for {len(domains)} domain(s)...", "INFO")

    def purge_one(idx, dom):
        row = job["rows"][idx - 1]
        row.update(status="RUNNING", message="Purging...")
        res = cf_cache_purge_engine.purge_single_domain_cache(
            dom, accts, log_cb=lambda m, l="INFO": job_log(job, m, l))
        if deep_clean and cfg:
            ok_clean, clean_msg = cf_cache_purge_engine.deep_clean_site_and_server(
                dom, cfg, log_cb=lambda m, l="INFO": job_log(job, m, l))
            if not ok_clean:
                res["message"] = f"CF Purged ({clean_msg})"
            elif "not WordPress" in clean_msg:
                res["message"] = "CF Purged + cPanel cache cleaned (not WordPress)"
            else:
                res["message"] = "CF Purged + Server/WP Deep Cleaned"
        row.update(zone_id=res.get("zone_id", "-"), cf_account=res.get("cf_account", "-"),
                   status=res.get("status"), message=res.get("message", ""))
        return res

    results = _run_parallel(job, domains, purge_one, workers=(4 if deep_clean else 8))
    succ = sum(1 for r in results if r.get("status") == "SUCCESS")
    finish_job(job, f"Purge Finished: {succ} Purged Successfully, {len(results) - succ - _n_skipped(job)} Failed{_skip_note(job)}.")

@app.route("/api/dns/inspect", methods=["POST"])
@tool_required("dns_manager")
def api_dns_inspect():
    d = request.get_json(force=True)
    dom = (d.get("domain") or "").strip()
    if not dom:
        return jsonify({"ok": False, "error": "Please enter a domain name to inspect."}), 400
    accts = cf_accounts()
    if not accts:
        return jsonify({"ok": False, "error": "No Cloudflare accounts configured."}), 400
    res = cf_dns_manager_engine.find_domain_across_all_accounts(dom, accts)
    if not res.get("found"):
        return jsonify({"ok": False, "error": res.get("error", f"Domain '{dom}' not found.")}), 404
    others = [m for m in res.get("all_matches", []) if m["account_name"] != res["account_name"]]
    return jsonify({
        "ok": True,
        "domain": res.get("domain"),
        "status": res.get("status", "unknown"),
        "account_name": res.get("account_name"),
        "zone_id": res.get("zone_id"),
        "name_servers": res.get("name_servers", []),
        "other_accounts": f"{len(others)} older zone(s) in other accs" if others else "Unique zone in this account",
    })

@app.route("/api/dns/records", methods=["POST"])
@tool_required("dns_manager")
def api_dns_records():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    zid = d.get("zone_id")
    if not acc or not zid:
        return jsonify({"ok": False, "error": "Inspect a domain first."}), 400
    recs, rec_err = cf_dns_manager_engine.fetch_dns_records(zid, acc)
    certs, cert_err = cf_dns_manager_engine.fetch_origin_certificates(zid, acc)
    return jsonify({"ok": True, "records": recs or [], "certs": certs or [],
                    "rec_err": rec_err, "cert_err": cert_err})

@app.route("/api/dns/record/create", methods=["POST"])
@tool_required("dns_manager")
def api_dns_record_create():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    zid = d.get("zone_id")
    if not acc or not zid:
        return jsonify({"ok": False, "error": "Inspect a domain first."}), 400
    rec = d.get("record", {})
    if not rec.get("name") or not rec.get("content"):
        return jsonify({"ok": False, "error": "Record Name and Content are required."}), 400
    ok, res = _dns_action(zid, acc, cf_dns_manager_engine.create_dns_record, rec)
    audit("dns_manager", "create DNS record" + ("" if ok else " (failed)"),
          f"{rec.get('type', '')} {rec.get('name')} -> {rec.get('content')} [{d.get('account_name')}]")
    return jsonify({"ok": ok, "error": None if ok else res})

@app.route("/api/dns/record/update", methods=["POST"])
@tool_required("dns_manager")
def api_dns_record_update():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    zid = d.get("zone_id")
    rec_id = d.get("record_id")
    if not acc or not zid or not rec_id:
        return jsonify({"ok": False, "error": "Inspect a domain first."}), 400
    rec = d.get("record", {})
    if not rec.get("name") or not rec.get("content"):
        return jsonify({"ok": False, "error": "Record Name and Content are required."}), 400
    ok, res = _dns_action(zid, acc, cf_dns_manager_engine.update_dns_record, rec_id, rec)
    audit("dns_manager", "update DNS record" + ("" if ok else " (failed)"),
          f"{rec.get('type', '')} {rec.get('name')} -> {rec.get('content')} [{d.get('account_name')}]")
    return jsonify({"ok": ok, "error": None if ok else res})

@app.route("/api/dns/record/delete", methods=["POST"])
@tool_required("dns_manager")
def api_dns_record_delete():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    zid = d.get("zone_id")
    rec_id = d.get("record_id")
    if not acc or not zid or not rec_id:
        return jsonify({"ok": False, "error": "Inspect a domain first."}), 400
    ok, res = _dns_action(zid, acc, cf_dns_manager_engine.delete_dns_record, rec_id)
    audit("dns_manager", "delete DNS record" + ("" if ok else " (failed)"),
          f"{d.get('record_name') or rec_id} in zone {zid} [{d.get('account_name')}]")
    return jsonify({"ok": ok, "error": None if ok else res})

@app.route("/api/dns/cert/revoke", methods=["POST"])
@tool_required("dns_manager")
def api_dns_cert_revoke():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    cert_id = d.get("cert_id")
    if not acc or not cert_id:
        return jsonify({"ok": False, "error": "Inspect a domain first."}), 400
    def revoke(zone_id, account):
        certs, error = cf_dns_manager_engine.fetch_origin_certificates(zone_id, account)
        if error or not any(cert.get("id") == cert_id for cert in certs or []):
            return False, "Could not verify the certificate in this zone."
        return cf_dns_manager_engine.revoke_origin_certificate(cert_id, account)

    ok, res = _dns_action(zid, acc, revoke)
    audit("dns_manager", "revoke origin certificate" + ("" if ok else " (failed)"),
          f"{cert_id} [{d.get('account_name')}]")
    return jsonify({"ok": ok, "error": None if ok else res})

@app.route("/api/dns/zone/delete", methods=["POST"])
@tool_required("dns_manager")
def api_dns_zone_delete():
    d = request.get_json(force=True)
    acc = find_cf_account(d.get("account_name"))
    zid = d.get("zone_id")
    if not acc or not zid:
        return jsonify({"ok": False, "error": "Inspect a domain first."}), 400
    ok, msg = _dns_action(zid, acc, cf_setup_engine.delete_cloudflare_zone)
    audit("dns_manager", "delete zone" + ("" if ok else " (failed)"),
          f"{d.get('domain') or zid} [{d.get('account_name')}]")
    return jsonify({"ok": ok, "error": None if ok else msg})

def _all_whm_servers():
    return engine.config.get("whm_servers", [])

def _ssh_server_for_host(host):
    """The saved server at this WHM host when it can be reached over SSH (for whm_fallback), else None."""
    host = (host or "").strip().lower()
    for s in _all_whm_servers():
        if (s.get("host") or "").strip().lower() == host and s.get("ssh_enabled") and (s.get("ssh_priv_key") or "").strip():
            return s
    return None

# Every tool keeps listing sites and doing file work when a server's cPanel API is down (expired licence).
whm_fallback.install(_ssh_server_for_host)

def _scope_is_set():
    """False only for a config from before servers could be ticked (no server
    carries the flag at all) - then every server counts as selected."""
    return any("active" in s for s in _all_whm_servers())

def _active_ids():
    """Server IDs active for the current logged-in user (isolated per user). Read from the database on every
    request (kept for the rest of that request only), so a change in one browser counts in the others at once."""
    valid_ids = [s.get("id") for s in _all_whm_servers() if s.get("host")]
    u = current_user()
    if u and u.get("username"):
        if "user_scope" not in g:
            g.user_scope = auth.get_user_server_scope(u["username"])
        saved = g.user_scope
        if saved == auth.SCOPE_ALL:
            return valid_ids                     # "All Servers": a server added later is in it too
        if saved is not None:
            return [sid for sid in saved if sid in valid_ids]
    fallback = valid_ids if not _scope_is_set() else [s.get("id") for s in _all_whm_servers() if s.get("active")]
    if u and u.get("username") and valid_ids:
        # a user who never ticked servers starts from the old shared flags once; from then on the choice
        # is their own and nothing another user does changes it
        every = set(fallback) == set(valid_ids)
        auth.set_user_server_scope(u["username"], auth.SCOPE_ALL if every else fallback)
        g.user_scope = auth.SCOPE_ALL if every else fallback
    return fallback

def _active_server_list():
    """The servers ticked under Working Servers for the current user."""
    valid = server_router.valid_servers(_all_whm_servers())
    ids = set(_active_ids())
    return [s for s in valid if s.get("id") in ids]

def _scoped_servers():
    return _active_server_list()

NO_SERVER_MSG = "No server is selected. Tick at least one under Working Servers (bottom left)."

def _scoped_creds(sid):
    """Credentials of a server the user picked inside a tool, but only when
    that server is ticked under Working Servers for this user."""
    ids = set(_active_ids())
    if sid not in ids:
        return None
    return _server_creds_by_id(sid)

def _active_whm_cfg():
    """host/port/token of the first ticked server for this user, {} when none is ticked."""
    servers = _active_server_list()
    if not servers:
        return {}
    s = servers[0]
    return {"host": s.get("host", "").strip(), "port": server_router.server_port(s),
            "token": s.get("token", "").strip(), "username": s.get("username", "root")}

def _current_scope():
    servers = [s for s in _all_whm_servers() if s.get("host")]
    total = len(servers)
    ids = set(_active_ids())
    active = [s for s in servers if s.get("id") in ids]
    if total and not active:
        return "No server selected"
    if total and len(active) >= total:
        return f"All Servers ({total})"
    if len(active) == 1:
        picked = next((s for s in servers if s.get("id") in ids), None)
        return (picked.get("name") or picked.get("host") or "1 server") if picked else "1 server"
    return f"{len(active)} of {total} servers"

def _active_whm():
    servers = _active_server_list()
    if servers:
        s = servers[0]
        return s.get("host", "").strip(), server_router.server_port(s), s.get("token", "").strip()
    return "", 2087, ""

def _set_my_servers(ids):
    """Save which servers the signed-in user works on. Only this user's choice changes - the servers
    themselves (and everybody else's ticks) stay as they are. Every server ticked is kept as "all", so
    servers added later are worked on too."""
    valid_ids = {s.get("id") for s in _all_whm_servers() if s.get("host")}
    chosen = {i for i in ids if i in valid_ids}
    u = current_user()
    if not (u and u.get("username")):
        return sorted(chosen)
    every = bool(valid_ids) and chosen == valid_ids
    auth.set_user_server_scope(u["username"], auth.SCOPE_ALL if every else sorted(chosen))
    g.user_scope = auth.SCOPE_ALL if every else sorted(chosen)
    return sorted(chosen)


@app.route("/api/server_scope", methods=["POST"])
def api_server_scope():
    """Updates the active server scope for the current user without touching global config.json."""
    d = request.get_json(force=True)
    servers = _all_whm_servers()
    valid_ids = {s.get("id") for s in servers if s.get("host")}
    if bool(d.get("all")):
        chosen = set(valid_ids)
    else:
        chosen = {i for i in (d.get("ids") or []) if i in valid_ids}
    chosen_list = sorted(chosen)

    u = current_user()
    if u and u.get("username"):
        # every server ticked is kept as "all", so servers added later are worked on too
        every = bool(valid_ids) and chosen == valid_ids
        auth.set_user_server_scope(u["username"], auth.SCOPE_ALL if every else chosen_list)
        g.user_scope = auth.SCOPE_ALL if every else chosen_list
    else:
        with _engine_lock:
            engine.load_config()
            for s in engine.config.get("whm_servers", []):
                s["active"] = s.get("id") in chosen
            _persist_config()

    audit("whm", "set active servers", ", ".join(chosen_list) or "none")
    return jsonify({"ok": True, "active": chosen_list})

@app.route("/api/wp/scan", methods=["POST"])
@tool_required("wp")
def api_wp_scan():
    d = request.get_json(force=True)
    with _engine_lock:
        engine.load_config()
    sites = _scan_sites(d)
    servers = _picked_servers(d, _scoped_servers())
    if not servers:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400
    cf_accs = cf_accounts()
    audit("wp", "scan users", (f"{len(sites)} pasted site(s)" if sites else "all sites") + f"; scope: {_current_scope()}")
    job_id = new_job("wp_scan")
    job = get_job(job_id)
    _spawn(_worker_wp_scan, job, servers, cf_accs, sites)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_wp_scan(job, servers, cf_accs, sites):
    def run_one(srv, sites_arg, row_cb, progress_cb):
        return wp_engine.scan_users(srv["host"], srv["token"], sites=sites_arg, port=srv["port"],
                                    log_cb=lambda m, l="INFO": job_log(job, m, l),
                                    row_cb=row_cb, progress_cb=progress_cb)
    _scoped_scan(job, servers, cf_accs, sites, run_one, all_copies=True)
    _mark_copies(job, [_norm_server(s) for s in servers], cf_accs)
    rows = job["rows"]
    sites_n = len({(r.get("server"), r.get("domain")) for r in rows})
    accounts_n = len({(r.get("server"), r.get("cpanel_user")) for r in rows})
    finish_job(job, _scan_note(job, f"Found {len(rows)} user(s) across {sites_n} WordPress site(s) and {accounts_n} account(s)."))

_WP_ACTIONS = {"password", "username", "display", "email", "delete"}

@app.route("/api/wp/apply", methods=["POST"])
@tool_required("wp")
def api_wp_apply():
    d = request.get_json(force=True)
    with _engine_lock:
        engine.load_config()
    op = (d.get("op") or "").strip()
    value = (d.get("value") or "").strip()
    targets = _dict_list(d.get("targets"))
    if op not in _WP_ACTIONS:
        return jsonify({"ok": False, "error": "Unknown WordPress action."}), 400
    if op != "delete" and not value:
        return jsonify({"ok": False, "error": "Please enter the new value."}), 400
    if op == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s.]+", value):
        return jsonify({"ok": False, "error": f"'{value}' is not a valid email address."}), 400
    total_ids = sum(len(t["ids"]) for t in targets if isinstance(t.get("ids"), list))
    if total_ids == 0:
        return jsonify({"ok": False, "error": "Select at least one user to act on."}), 400
    active = _active_whm()

    if op == "delete":
        safe_val = "-"
    elif op in ("username", "display", "email"):
        safe_val = value
    else:
        safe_val = "********"
    audit("wp", f"{op} change" if op != "delete" else "delete users", f"{total_ids} user(s) on {len(targets)} site(s); value: {safe_val}")

    job_id = new_job("wp")
    job = get_job(job_id)
    _reserve_domains(job, (t.get("domain") for t in targets))
    _spawn(_worker_wp_apply, job, op, value, targets, active)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_wp_apply(job, op, value, targets, active):
    def run_one_apply(srv, group, row_cb, progress_cb, site_done):
        return wp_engine.apply_to_users(srv["host"], srv["token"], op, value, group, port=srv["port"],
                                        log_cb=lambda m, l="INFO": job_log(job, m, l),
                                        row_cb=row_cb, progress_cb=progress_cb, site_done=site_done)
    _scoped_apply(job, targets, active, run_one_apply)
    rows = job["rows"]
    ok = sum(1 for r in rows if r.get("status") == "SUCCESS")
    verb = "deleted" if op == "delete" else "updated"
    finish_job(job, f"WordPress {op}: {ok} {verb}, {len(rows) - ok} failed.")

@app.route("/api/redirect/scan", methods=["POST"])
@tool_required("redirect")
def api_redirect_scan():
    d = request.get_json(force=True)
    sites = _scan_sites(d)
    servers = _scoped_servers()
    if not servers:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400
    cf_accs = cf_accounts()
    audit("redirect", "scan redirects", (f"{len(sites)} pasted site(s)" if sites else "all sites") + f"; scope: {_current_scope()}")
    job_id = new_job("redirect_scan")
    job = get_job(job_id)
    _spawn(_worker_redirect_scan, job, servers, cf_accs, sites)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_redirect_scan(job, servers, cf_accs, sites):
    def run_one(srv, sites_arg, row_cb, progress_cb):
        return redirect_engine.scan_redirects(srv["host"], srv["token"], sites=sites_arg, port=srv["port"],
                                              log_cb=lambda m, l="INFO": job_log(job, m, l),
                                              row_cb=row_cb, progress_cb=progress_cb)
    _scoped_scan(job, servers, cf_accs, sites, run_one)
    rows = job["rows"]
    on = sum(1 for r in rows if r.get("state") == "ON")
    off = sum(1 for r in rows if r.get("state") == "OFF")
    nservers = len({r.get("server") for r in rows})
    finish_job(job, _scan_note(job, f"Scanned {len(rows)} site(s) across {nservers} server(s): {on} ON, {off} OFF."))

@app.route("/api/redirect/apply", methods=["POST"])
@tool_required("redirect")
def api_redirect_apply():
    d = request.get_json(force=True)
    state = bool(d.get("state"))
    targets = _dict_list(d.get("targets"))
    if not targets:
        return jsonify({"ok": False, "error": "Select at least one site."}), 400
    if any(not re.fullmatch(r"[a-zA-Z0-9.-]+", str(t.get("domain") or "")) for t in targets):
        return jsonify({"ok": False, "error": "Select one valid domain per redirect target."}), 400
    active = _active_whm()
    audit("redirect", "turn redirect " + ("ON" if state else "OFF"), f"{len(targets)} site(s)")
    job_id = new_job("redirect")
    job = get_job(job_id)
    _reserve_domains(job, (t.get("domain") for t in targets))
    _spawn(_worker_redirect_apply, job, state, targets, active)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_redirect_apply(job, state, targets, active):
    def run_one_apply(srv, group, row_cb, progress_cb, site_done):
        return redirect_engine.apply_redirects(srv["host"], srv["token"], state, group, port=srv["port"],
                                               log_cb=lambda m, l="INFO": job_log(job, m, l),
                                               row_cb=row_cb, progress_cb=progress_cb, site_done=site_done)
    _scoped_apply(job, targets, active, run_one_apply)
    rows = job["rows"]
    ok = sum(1 for r in rows if r.get("status") == "SUCCESS")
    finish_job(job, f"Redirect {'ON' if state else 'OFF'}: {ok} updated, {len(rows) - ok} failed.")

@app.route("/api/suspend/scan", methods=["POST"])
@tool_required("suspend")
def api_suspend_scan():
    d = request.get_json(force=True)
    sites = _scan_sites(d)
    servers = _picked_servers(d, _scoped_servers())
    if not servers:
        return jsonify({"ok": False, "error": NO_SERVER_MSG}), 400
    cf_accs = cf_accounts()
    audit("suspend", "scan accounts", (f"{len(sites)} pasted account(s)" if sites else "all accounts") + f"; scope: {_current_scope()}")
    job_id = new_job("suspend_scan")
    job = get_job(job_id)
    _spawn(_worker_suspend_scan, job, servers, cf_accs, sites)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_suspend_scan(job, servers, cf_accs, sites):
    def run_one(srv, sites_arg, row_cb, progress_cb):
        return suspend_engine.scan_accounts(srv["host"], srv["token"], sites=sites_arg, port=srv["port"],
                                            log_cb=lambda m, l="INFO": job_log(job, m, l),
                                            row_cb=row_cb, progress_cb=progress_cb)
    _scoped_scan(job, servers, cf_accs, sites, run_one, include_suspended=True, all_copies=True)
    _mark_copies(job, [_norm_server(s) for s in servers], cf_accs)
    rows = job["rows"]
    active = sum(1 for r in rows if r.get("state") == "ACTIVE")
    suspended = sum(1 for r in rows if r.get("state") == "SUSPENDED")
    nservers = len({r.get("server") for r in rows})
    finish_job(job, _scan_note(job, f"Scanned {len(rows)} account(s) across {nservers} server(s): {active} active, {suspended} suspended."))

def _whm_account_sites(host, port, token):
    """Authoritative inventory including parked, addon and subdomains."""
    response = whm_domains._whm_get(host, token, port, "get_domain_info")
    domains = response.get("data", {}).get("domains")
    if not isinstance(domains, list):
        raise ValueError("WHM did not return domain inventory")
    accounts = {}
    for entry in domains:
        domain = _dom_key(entry.get("domain"))
        if domain and entry.get("user"):
            accounts.setdefault(entry["user"], set()).add(domain)
    return accounts


def _account_claim_groups(targets):
    groups = {}
    for target in targets:
        domain = _dom_key(target["domain"])
        groups.setdefault(domain, {domain}).update(target["affected_sites"])
    return {domain: sorted(sites) for domain, sites in groups.items()}


def _verify_account_targets(targets, active):
    by_server = {}
    for target in targets:
        sid = target.get("server_id") or "_active"
        if sid not in by_server:
            srv = _server_creds_by_id(sid)
            host, port, token = (srv["host"], srv["port"], srv["token"]) if srv else active
            if not host or not token:
                return NO_SERVER_MSG
            try:
                primary = {a["user"]: _dom_key(a["domain"])
                           for a in suspend_engine.list_accounts(host, token, port=port)}
                by_server[sid] = primary, _whm_account_sites(host, port, token)
            except Exception:
                return "Could not verify the selected accounts on WHM."
        primary, sites = by_server[sid]
        username = target.get("user")
        domain = primary.get(username)
        if not domain or domain != _dom_key(target.get("domain")) or domain not in sites.get(username, ()):
            return "A selected account no longer matches its domain. Scan the accounts again."
        target["affected_sites"] = sites[username]
    return None


@app.route("/api/suspend/apply", methods=["POST"])
@tool_required("suspend")
def api_suspend_apply():
    d = request.get_json(force=True)
    suspend = bool(d.get("suspend"))
    reason = (d.get("reason") or "").strip()
    targets = _dict_list(d.get("targets"))
    if not targets:
        return jsonify({"ok": False, "error": "Select at least one account."}), 400
    active = _active_whm()
    error = _verify_account_targets(targets, active)
    if error:
        return jsonify({"ok": False, "error": error}), 400
    audit("suspend", "suspend accounts" if suspend else "unsuspend accounts",
          f"{len(targets)} account(s): {_names_of(targets)}" + (f"; reason: {reason}" if (suspend and reason) else ""))
    job_id = new_job("suspend")
    job = get_job(job_id)
    job["claim_groups"] = _account_claim_groups(targets)
    _reserve_domains(job, (t.get("domain") for t in targets))
    _spawn(_worker_suspend_apply, job, suspend, targets, reason, active)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_suspend_apply(job, suspend, targets, reason, active):
    def run_one_apply(srv, group, row_cb, progress_cb, site_done):
        return suspend_engine.apply_suspension(srv["host"], srv["token"], suspend, group, reason=reason, port=srv["port"],
                                               log_cb=lambda m, l="INFO": job_log(job, m, l),
                                               row_cb=row_cb, progress_cb=progress_cb, site_done=site_done)
    _scoped_apply(job, targets, active, run_one_apply)
    rows = job["rows"]
    ok = sum(1 for r in rows if r.get("status") == "SUCCESS")
    verb = "Suspend" if suspend else "Unsuspend"
    finish_job(job, f"{verb}: {ok} succeeded, {len(rows) - ok} failed.")

@app.route("/api/suspend/terminate", methods=["POST"])
@tool_required("suspend")
def api_suspend_terminate():
    """Delete cPanel accounts for good (WHM removeacct).  The page asks for the domain to be typed; it is checked here as well."""
    d = request.get_json(force=True)
    targets = _dict_list(d.get("targets"))[:200]
    if not targets:
        return jsonify({"ok": False, "error": "Select an account."}), 400
    typed = (d.get("confirm") or "").strip().lower()
    if any(not str(t.get("user") or "").strip() for t in targets):
        return jsonify({"ok": False, "error": "An account has no cPanel user."}), 400
    if len(targets) == 1:           # one account: its domain is typed; several: the word TERMINATE
        if (targets[0].get("domain") or "").strip().lower() != typed:
            return jsonify({"ok": False, "error": "Type the domain exactly to confirm the termination."}), 400
    elif typed != "terminate":
        return jsonify({"ok": False, "error": "Type TERMINATE to confirm terminating %d accounts." % len(targets)}), 400
    active = _active_whm()
    error = _verify_account_targets(targets, active)
    if error:
        return jsonify({"ok": False, "error": error}), 400
    audit("suspend", "TERMINATE accounts", ", ".join(f"{t.get('domain')} ({t.get('user')})" for t in targets)[:300])
    job_id = new_job("suspend")
    job = get_job(job_id)
    job["claim_groups"] = _account_claim_groups(targets)
    _reserve_domains(job, (t.get("domain") for t in targets))
    _spawn(_worker_suspend_terminate, job, targets, active)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_suspend_terminate(job, targets, active):
    def run_one_apply(srv, group, row_cb, progress_cb, site_done):
        return suspend_engine.terminate_accounts(srv["host"], srv["token"], group, port=srv["port"],
                                                 log_cb=lambda m, l="INFO": job_log(job, m, l),
                                                 row_cb=row_cb, progress_cb=progress_cb, site_done=site_done)
    _scoped_apply(job, targets, active, run_one_apply)
    rows = job["rows"]
    ok = sum(1 for r in rows if r.get("status") == "SUCCESS")
    finish_job(job, f"Terminate: {ok} succeeded, {len(rows) - ok} failed.")

@app.route("/api/transfer/fetch_accounts", methods=["POST"])
@tool_required("transfer")
def api_transfer_fetch_accounts():
    d = request.get_json(force=True)
    sid = d.get("server_id")
    srv = _scoped_creds(sid) if sid else None
    if not srv:
        return jsonify({"ok": False, "error": "Source server not found, or not ticked under Working Servers."}), 400
    skip_susp = bool(d.get("skip_suspended", False))
    try:
        accts = transfer_engine.fetch_source_accounts(srv["host"], srv["token"], port=srv["port"], skip_suspended=skip_susp)
        return jsonify({"ok": True, "accounts": accts, "total": len(accts), "server": srv["name"]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/transfer/test_connection", methods=["POST"])
@tool_required("transfer")
def api_transfer_test_connection():
    d = request.get_json(force=True)
    src_id = d.get("source_server_id")
    dest_id = d.get("dest_server_id")
    src = _scoped_creds(src_id) if src_id else None
    dest = _scoped_creds(dest_id) if dest_id else None
    if not src or not dest:
        return jsonify({"ok": False, "error": "Both Source and Destination servers must be selected."}), 400
    if src["id"] == dest["id"]:
        return jsonify({"ok": False, "error": "Source and Destination cannot be the same server."}), 400
    auth_type = d.get("auth_type", "key")
    password = d.get("password", "")
    ssh_port = _port(d.get("ssh_port"), 22)
    ok, msg = transfer_engine.test_transfer_connection(
        dest, src, auth_type=auth_type, password=password, ssh_port=ssh_port, holder=_holder()
    )
    audit("transfer", "connect servers" if ok else "connect servers failed", f"{src.get('name')} -> {dest.get('name')} ({auth_type})")
    return jsonify({"ok": ok, "message": msg if ok else None, "error": None if ok else msg})

@app.route("/api/transfer/cancel_connection", methods=["POST"])
@tool_required("transfer")
def api_transfer_cancel_connection():
    d = request.get_json(force=True)
    src_id = d.get("source_server_id")
    dest_id = d.get("dest_server_id")
    src = _scoped_creds(src_id) if src_id else None
    dest = _scoped_creds(dest_id) if dest_id else None
    if not src or not dest:
        return jsonify({"ok": False, "error": "Select Source and Destination servers."}), 400
    auth_type = (d.get("auth_type") or "key").lower()
    ok, msg = transfer_engine.disconnect_transfer_connection(dest, src, auth_type=auth_type, holder=_holder())
    audit("transfer", "disconnect servers", f"{src.get('name')} -> {dest.get('name')}")
    return jsonify({"ok": ok, "message": msg})

@app.route("/api/transfer/connection_status", methods=["POST"])
@tool_required("transfer")
def api_transfer_connection_status():
    d = request.get_json(force=True)
    src_id = d.get("source_server_id")
    dest_id = d.get("dest_server_id")
    src = _scoped_creds(src_id) if src_id else None
    dest = _scoped_creds(dest_id) if dest_id else None
    if not src or not dest:
        return jsonify({"connected": False})
    auth_type = (d.get("auth_type") or "key").lower()
    connected = transfer_engine.is_connection_active(dest, src, auth_type=auth_type, holder=_holder())
    return jsonify({"connected": connected})

@app.route("/api/transfer/start", methods=["POST"])
@tool_required("transfer")
def api_transfer_start():
    d = request.get_json(force=True)
    src_id = d.get("source_server_id")
    dest_id = d.get("dest_server_id")
    src = _scoped_creds(src_id) if src_id else None
    dest = _scoped_creds(dest_id) if dest_id else None
    if not src or not dest:
        return jsonify({"ok": False, "error": "Select valid Source and Destination servers."}), 400
    if src["id"] == dest["id"]:
        return jsonify({"ok": False, "error": "Source and Destination cannot be the same server."}), 400

    accounts = d.get("accounts") or []
    if isinstance(accounts, str):
        accounts = [a.strip() for a in accounts.splitlines() if a.strip() and not a.strip().startswith("#")]
    if not accounts:
        return jsonify({"ok": False, "error": "No accounts selected for transfer."}), 400

    mode = str(d.get("mode") or "").strip().lower()
    if mode not in ("custom", "live"):
        return jsonify({"ok": False, "error": "Transfer mode must be 'custom' or 'live' "
                                              "(there is no dry run - every mode really copies the account)."}), 400
    auth_type = (d.get("auth_type") or "key").lower()
    password = d.get("password") or ""
    ssh_port = _port(d.get("ssh_port"), 22)
    overwrite = bool(d.get("overwrite", False))
    cf_sync = bool(d.get("cf_sync", False))

    try:
        source_accounts = transfer_engine.fetch_source_accounts(src["host"], src["token"], port=src["port"])
    except Exception as e:
        return jsonify({"ok": False, "error": f"Could not verify the source accounts: {e}"}), 502
    wanted = {str(name).strip().lower() for name in accounts}
    selected = [a for a in source_accounts if a["domain"]
                and (a["user"].lower() in wanted or a["domain"].lower() in wanted)]
    if not selected:
        return jsonify({"ok": False, "error": "No matching accounts found on source server."}), 400
    try:
        source_sites = _whm_account_sites(src["host"], src["port"], src["token"])
        dest_sites = _whm_account_sites(dest["host"], dest["port"], dest["token"])
        for account in selected:
            username = account["user"]
            domains = source_sites.get(username, set())
            if _dom_key(account["domain"]) not in domains:
                raise ValueError("Selected source account has no matching domain inventory")
            account["affected_sites"] = domains | dest_sites.get(username, set())
    except Exception:
        why = "Could not verify the full account domain inventory on WHM."
        for role, srv in (("source", src), ("destination", dest)):
            state, reason = whm_fallback.whm_state(srv["host"], srv["token"], srv["port"])
            if state == "down" and not _ssh_server_for_host(srv["host"]):
                why = (f"The {role} server's cPanel is not answering ({reason}). Sites on it can still be read "
                       f"over SSH, but SSH is not turned on for {srv['name']} - turn it on in WHM Server Settings.")
                break
        return jsonify({"ok": False, "error": why}), 502
    domains = [account["domain"] for account in selected]
    audit("transfer", f"transfer ({mode})", f"{len(domains)} account(s) from {src['name']} to {dest['name']}")
    job_id = new_job("transfer")
    job = get_job(job_id)
    job["claim_groups"] = _account_claim_groups(selected)
    _reserve_domains(job, domains)
    _spawn(_worker_transfer_start, job, src, dest, domains, mode, auth_type, password, ssh_port, overwrite, cf_sync)
    return jsonify({"ok": True, "job_id": job_id})

def _worker_transfer_start(job, src, dest, accounts, mode, auth_type, password, ssh_port, overwrite, cf_sync):
    rcb, pcb = _stream_cbs(job)
    cf_accs = cf_accounts() if cf_sync else []
    conflicts = job["domain_conflicts"]
    ready = [domain for domain in accounts if _dom_key(domain) not in conflicts]
    results = []
    complete = _site_completer(job, accounts)
    completed = set()

    def site_done(domain):
        if domain not in completed:
            completed.add(domain)
            complete(domain)

    def run_phase(domains):
        if not domains or job["stop"]:
            return
        results.append(transfer_engine.run_transfer_job(
            src, dest, domains, mode=mode, auth_type=auth_type,
            password=password, ssh_port=ssh_port,
            overwrite=overwrite, cf_sync=cf_sync, cf_accounts=cf_accs,
            log_cb=lambda m, l="INFO": job_log(job, m, l),
            row_cb=rcb, progress_cb=pcb, holder=f"job:{job['id']}",
            site_done=site_done, should_stop=lambda: bool(job["stop"])
        ))
        for domain in domains:
            site_done(domain)

    run_phase(ready)
    run_phase(_admit_deferred_sites(job))
    if job["stop"]:
        job["status"] = "stopped"
    elif any(not result.get("ok") for result in results):
        job["status"] = "failed"
    summaries = [result.get("summary") or result.get("error") or "Transfer finished." for result in results]
    finish_job(job, (" ".join(summaries) or "Nothing started").rstrip(".") + _skip_note(job) + ".")


# ---------------------------------------------------------------------------
# WordPress Migration & Cleanup
# ---------------------------------------------------------------------------

WPMIG_ROOT = os.path.join(BASE_DIR, "Migration Data")
WPMIG_CORE_DIR = os.path.join(WPMIG_ROOT, "_wordpress")
os.makedirs(WPMIG_CORE_DIR, exist_ok=True)


def _wpmig_job_dir(name):
    name = os.path.basename(str(name or "").strip())
    if not name or name.startswith((".", "_")):     # "_wordpress" holds the packages, it is not a run
        return ""
    path = os.path.abspath(os.path.join(WPMIG_ROOT, name))
    if not path.startswith(os.path.abspath(WPMIG_ROOT) + os.sep):
        return ""
    return path if os.path.isdir(path) else ""


def _wpmig_row_cb(job):
    """One row per site; later updates replace the row in place."""
    def row_cb(row):
        key = row.get("domain") or row.get("key")
        if row.get("status") == "RUNNING" and job.get("work"):
            job["work"].activity(f"{key}: {row.get('step') or 'Processing…'}")
        rows = list(job["rows"])
        for i, r in enumerate(rows):
            if (r.get("domain") or r.get("key")) == key:
                merged = dict(r)
                merged.update(row)
                merged["num"] = r.get("num") or row.get("num")
                rows[i] = merged
                break
        else:
            row = dict(row)
            row["num"] = row.get("num") or (len(rows) + 1)
            rows.append(row)
        job["rows"] = rows
        job["results"] = rows
    return row_cb


def _wpmig_progress_cb(job):
    def pcb(done, total, current=""):
        prev = job.get("progress") or {}
        pct = int(done / total * 100) if total else prev.get("pct", 0)
        job["progress"] = {"cur": done or prev.get("cur", 0),
                           "total": total or prev.get("total", 0),
                           "pct": max(0, min(100, pct)),
                           "current": current if current is not None else prev.get("current", "")}
    return pcb


@app.route("/api/wpmig/sites", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_sites():
    d = request.get_json(force=True)
    srv = _scoped_creds(d.get("server_id"))
    if not srv:
        return jsonify({"ok": False, "error": "Select a server that is ticked under Working Servers."}), 400
    try:
        sites = wp_migrate_engine.list_wp_sites(srv)
        return jsonify({"ok": True, "sites": sites, "total": len(sites), "server": srv["name"]})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


def _wpmig_pair(d):
    """(src, dest, error) for the two servers a connection request names."""
    src = _scoped_creds(d.get("src_server_id")) if d.get("src_server_id") else None
    dest = _scoped_creds(d.get("dest_server_id")) if d.get("dest_server_id") else None
    if not src or not dest:
        return None, None, "Select both the old and the new server (both must be ticked under Working Servers)."
    if src["id"] == dest["id"]:
        return None, None, "The old and the new server cannot be the same."
    return src, dest, ""


@app.route("/api/wpmig/connect", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_connect():
    """Open the standing server-to-server link the migration runs over."""
    src, dest, err = _wpmig_pair(request.get_json(force=True))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    try:
        ok, msg = wp_server_migrate.open_session(src, dest, holder=_holder())
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500
    health = []
    if ok:
        audit("wp_migrate", "connect servers", f"{src['name']} -> {dest['name']}")
        health = _wpmig_health_report(src, dest)
    return jsonify({"ok": ok, "message": msg if ok else None, "error": None if ok else msg,
                    "health": health})


@app.route("/api/wpmig/health", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_health():
    """Load and disk of both servers on demand, read-only."""
    src, dest, err = _wpmig_pair(request.get_json(force=True))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    wp_server_migrate.touch_session(src, dest, _holder())      # work in the tool: the 5 idle minutes start again
    return jsonify({"ok": True, "health": _wpmig_health_report(src, dest)})


def _wpmig_health_report(src, dest):
    """Load, disk and memory of both servers as console lines, read-only.

    Shown the moment the servers connect, so the decision to start can be made
    with the numbers in front of you."""
    lines = []
    for label, creds, side in (("Old server", src, "old"), ("New server", dest, "new")):
        try:
            remote, _owned = _wpmig_live_conn(src, dest, side, label)
            h = wp_server_migrate.server_health(remote)
        except Exception as e:
            h = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        host = (creds or {}).get("host", "")
        for lvl, msg in wp_server_migrate.health_lines(f"{label} ({host})", h):
            lines.append({"level": lvl, "msg": msg})
        why = wp_server_migrate.health_blocker(h)
        if why:
            lines.append({"level": "ERROR",
                          "msg": f"{label}: a migration cannot start here - {why}. "
                                 f"Free some space first."})
    return lines


@app.route("/api/wpmig/disconnect", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_disconnect():
    """Close the link and wipe the temporary key from both servers."""
    src, dest, err = _wpmig_pair(request.get_json(force=True))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    try:
        ok, msg = wp_server_migrate.close_session(src, dest, holder=_holder())
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500
    audit("wp_migrate", "disconnect servers", f"{src['name']} -> {dest['name']}")
    return jsonify({"ok": ok, "message": msg})


@app.route("/api/wpmig/connection_status", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_connection_status():
    src, dest, err = _wpmig_pair(request.get_json(force=True))
    if err:
        return jsonify({"connected": False})
    return jsonify(wp_server_migrate.session_status(src, dest, holder=_holder()))


@app.route("/api/wpmig/queue", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_queue():
    """Hold a waiting site back, or put it in line again.

    A site that is already migrating is never interrupted - it finishes its
    steps. Pausing one that is still waiting makes the workers skip it and take
    the next site instead.
    """
    d = request.get_json(force=True)
    job = _own_job(d.get("job_id") or "")
    bulk = (job or {}).get("bulk")
    if not bulk:
        return jsonify({"ok": False, "error": "That run is not active any more."}), 404
    action = (d.get("action") or "").lower()
    if action == "state":
        return jsonify({"ok": True, **bulk.queue_state()})
    if job["owner"] != current_user()["username"]:
        return jsonify({"ok": False, "error": "Only the owner can change this site queue."}), 403
    domain = (d.get("domain") or "").strip()
    if not domain:
        return jsonify({"ok": False, "error": "Which site?"}), 400
    if action == "pause":
        ok, msg = bulk.pause_site(domain)
    elif action == "resume":
        ok, msg = bulk.resume_site(domain)
    else:
        return jsonify({"ok": False, "error": "action must be pause, resume or state."}), 400
    if ok:
        audit("wp_migrate", f"{action} site in queue", domain)
    return jsonify({"ok": ok, "message": msg if ok else None,
                    "error": None if ok else msg, **bulk.queue_state()})


@app.route("/api/wpmig/inspect", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_inspect():
    d = request.get_json(force=True)
    srv = _scoped_creds(d.get("server_id"))
    domain = (d.get("domain") or "").strip()
    if not srv or not domain:
        return jsonify({"ok": False, "error": "Select a server and a website."}), 400
    try:
        info = wp_migrate_engine.inspect_site(srv, domain)
        return jsonify({"ok": True, "info": info})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


def _user_can_access_job(job_dir, u):
    """WP Migration / WP Rebuild runs are private to the user who started them - admins included, so one
    user's work never shows on another user's dashboard."""
    if not job_dir or not os.path.isdir(job_dir):
        return False
    uname = (u.get("username") or "").strip().lower()
    sp = os.path.join(job_dir, "state.json")
    if os.path.isfile(sp):
        try:
            with open(sp, "r", encoding="utf-8", errors="ignore") as f:
                st = json.load(f)
            st_owner = str(st.get("owner") or "").lower()
            if st_owner:
                return st_owner == uname
        except Exception:
            pass
    base = os.path.basename(job_dir).lower()
    return base.startswith(f"{uname}-")


# Who uploaded each WordPress package. The file name starts with "<user>_", but that alone cannot tell
# "qa" from "qa_user" (both names start with "qa_"), so the upload records the owner here as well.
WPMIG_PKG_OWNERS = os.path.join(WPMIG_CORE_DIR, ".owners.json")
WPMIG_PKG_TOOLS = os.path.join(WPMIG_CORE_DIR, ".tools.json")     # package -> the tool it was uploaded in
_PKG_OWNERS_LOCK = threading.Lock()


def _pkg_clean_user(name):
    return re.sub(r"[^a-zA-Z0-9_-]", "", (name or "").strip().lower())


def _pkg_owners_read():
    try:
        with open(WPMIG_PKG_OWNERS, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _pkg_owners_set(fname, owner):
    """owner=None forgets the file."""
    with _PKG_OWNERS_LOCK:
        data = _pkg_owners_read()
        if owner is None:
            data.pop(fname, None)
        else:
            data[fname] = owner
        tmp = WPMIG_PKG_OWNERS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, WPMIG_PKG_OWNERS)


def _pkg_tools_read():
    try:
        with open(WPMIG_PKG_TOOLS, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _pkg_tool_set(fname, tool):
    """Remember which tool (wp_migrate / wp_rebuild) a package was uploaded in; tool=None forgets the file."""
    with _PKG_OWNERS_LOCK:
        data = _pkg_tools_read()
        if tool is None:
            data.pop(fname, None)
        else:
            data[fname] = tool
        tmp = WPMIG_PKG_TOOLS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, WPMIG_PKG_TOOLS)


def _pkg_in_tool(fname, tool, tools=None):
    """A package shows only in the tool it was uploaded in (one from before tools were recorded: in both)."""
    if not tool:
        return True
    recorded = (_pkg_tools_read() if tools is None else tools).get(fname)
    return not recorded or recorded == tool


def _pkg_owner(fname, owners=None):
    """The (cleaned, lower-case) user a package belongs to, or "" when unknown."""
    owners = _pkg_owners_read() if owners is None else owners
    if fname in owners:
        return _pkg_clean_user(owners[fname])
    # uploaded before the owner was recorded: "<user>_<6 digits>_<name>", the longest user name that fits
    best = ""
    for usr in auth.list_users(include_admin=True):
        cu = _pkg_clean_user(usr.get("username"))
        if cu and len(cu) > len(best) and re.match(re.escape(cu) + r"_\d{6}_", fname.lower()):
            best = cu
    return best


def _pkg_allowed(fname, u, owners=None, tool=None):
    """A WordPress package is only visible to (and usable by) the user who uploaded it - admins included -
    and, with tool given, only in the tool it was uploaded in."""
    me = _pkg_clean_user(u.get("username"))
    return bool(me) and _pkg_owner(fname, owners) == me and _pkg_in_tool(fname, tool)


def _pkg_user_zips(u, tool=None):
    """This user's own package names (of that tool, when given), oldest name first."""
    names = sorted(os.listdir(WPMIG_CORE_DIR)) if os.path.isdir(WPMIG_CORE_DIR) else []
    owners, tools = _pkg_owners_read(), _pkg_tools_read()
    return [f for f in names if os.path.isfile(os.path.join(WPMIG_CORE_DIR, f))
            and f.lower().endswith((".zip", ".tar.gz", ".tgz")) and _pkg_allowed(f, u, owners)
            and _pkg_in_tool(f, tool, tools)]


@app.route("/api/wpmig/wp_packages")
@tool_required("wp_migrate")
def api_wpmig_wp_packages(tool="wp_migrate"):
    items = []
    u = current_user() or {}
    for f in _pkg_user_zips(u, tool):
        full = os.path.join(WPMIG_CORE_DIR, f)
        items.append({"name": f, "size_h": wp_clean_engine.human(os.path.getsize(full))})
    return jsonify({"ok": True, "items": items, "folder": WPMIG_CORE_DIR})


@app.route("/api/wpmig/upload_wp", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_upload_wp(tool="wp_migrate"):
    """Receive the WordPress package straight from the browser (it then shows only in this tool)."""
    import zipfile
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "No file received."}), 400
    u = current_user() or {}
    uname = (u.get("username") or "user").strip().lower()
    clean_user = re.sub(r"[^a-zA-Z0-9_-]", "", uname)
    rand_str = f"{secrets.randbelow(900000) + 100000}"
    raw_name = os.path.basename(f.filename).strip().replace("\\", "_")
    base, ext = os.path.splitext(raw_name)
    clean_base = re.sub(r"[^a-zA-Z0-9._-]", "", base)
    if not ext.lower().endswith(".zip"):
        return jsonify({"ok": False, "error": "Please upload a .zip file."}), 400
    name = f"{clean_user}_{rand_str}_{clean_base}{ext}"
    os.makedirs(WPMIG_CORE_DIR, exist_ok=True)
    dest = os.path.join(WPMIG_CORE_DIR, name)
    tmp = dest + ".part"
    f.save(tmp)
    try:
        with zipfile.ZipFile(tmp) as zf:
            names = zf.namelist()
        # the same files the run itself looks for (at the top of the zip, or in one "wordpress/"
        # folder) - a zip that passes here must not be refused later when the run starts
        top = {n[len("wordpress/"):] if n.startswith("wordpress/") else n for n in names}
        if not any(n == "wp-settings.php" for n in top):
            os.remove(tmp)
            return jsonify({"ok": False, "error": "That zip does not contain WordPress "
                                                  "(wp-settings.php is missing at the top of the zip "
                                                  "or in its wordpress/ folder)."}), 400
        has_content = any("/wp-content/" in ("/" + n) for n in names)
        has_config = "wp-config.php" in top
        if not has_config:
            os.remove(tmp)
            return jsonify({"ok": False, "error": "That zip has no wp-config.php. The new site's "
                                                  "wp-config.php is taken from your package - put a "
                                                  "fresh one inside the zip and upload again."}), 400
        missing = [f for f in ("wp-load.php", "wp-login.php", "index.php") if f not in top]
        missing += [f"{d}/" for d in ("wp-admin", "wp-includes") if not any(n.startswith(d + "/") for n in top)]
        if missing:
            os.remove(tmp)
            return jsonify({"ok": False, "error": "That WordPress zip is incomplete - missing "
                                                  + ", ".join(missing) + ". Upload a full WordPress package."}), 400
    except zipfile.BadZipFile:
        os.remove(tmp)
        return jsonify({"ok": False, "error": "The file is not a readable zip."}), 400
    try:
        os.replace(tmp, dest)           # atomic overwrite
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return jsonify({"ok": False, "error": f"Could not save the package ({e.strerror or e}). "
                                              f"Remove the existing '{name}' first and try again."}), 500
    _pkg_owners_set(name, uname)
    _pkg_tool_set(name, tool)
    size = os.path.getsize(dest)
    audit(tool, "upload WordPress package", f"{name} ({wp_clean_engine.human(size)})")
    return jsonify({"ok": True, "name": name, "size_h": wp_clean_engine.human(size),
                    "has_wp_content": has_content, "has_wp_config": has_config,
                    "warning": ("This package still contains wp-content - it will be ignored "
                                "during the install." if has_content else "")})


@app.route("/api/wpmig/delete_wp", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_delete_wp(tool="wp_migrate"):
    d = request.get_json(force=True)
    name = os.path.basename((d.get("name") or "").strip())
    u = current_user() or {}
    if not name or name.startswith("."):
        return jsonify({"ok": False, "error": "Package not found."}), 404
    if not _pkg_allowed(name, u, tool=tool):
        return jsonify({"ok": False, "error": "You do not have permission to delete this package."}), 403
    path = os.path.join(WPMIG_CORE_DIR, name)
    if not os.path.isfile(path):
        return jsonify({"ok": False, "error": "Package not found."}), 404
    with _jobs_lock:
        in_use = any(j.get("status") == "running" and j.get("wp_zip") == name for j in JOBS.values())
    if in_use:
        return jsonify({"ok": False, "error": "A run that is still going uses this package - "
                                              "delete it after that run finishes."}), 409
    os.remove(path)
    _pkg_owners_set(name, None)
    _pkg_tool_set(name, None)
    audit(tool, "delete WordPress package", name)
    # A run that did not finish green keeps its copy on the server for a retry; once the package
    # is deleted here there is no retry, so that copy goes too (in the background - SSH is slow).
    threading.Thread(target=_pkg_drop_remote_copies, args=(name, u.get("username"), u.get("role")),
                     daemon=True).start()
    return jsonify({"ok": True})


def _pkg_drop_remote_copies(name, username="-", role="-"):
    removed, errors = [], []
    for s in _all_whm_servers():
        srv = _server_creds_by_id(s.get("id"))
        if not srv or not srv.get("ssh_enabled"):
            continue
        remote = f"{wp_server_migrate.tool_dir(srv)}/{name}"
        try:
            r = _wpmig_live_conn(srv, None, "old", srv["name"])[0]
            if not r:
                continue
            q = wp_migrate_engine.shq(remote)
            _rc, out, _e = r.run(f"test -e {q} && rm -f {q} && echo GONE", timeout=120)
            if "GONE" in out:
                removed.append(srv["name"])
        except Exception as e:
            errors.append(f"{srv['name']}: {type(e).__name__}: {e}")
    if removed or errors:
        auth.log_action(username or "-", role or "-", "wp_migrate", "delete WordPress package from servers",
                        f"{name}: removed on {', '.join(removed) or 'none'}"
                        + (f"; errors: {'; '.join(errors)}" if errors else ""))


@app.route("/api/wpmig/jobs")
@tool_required("wp_migrate")
def api_wpmig_jobs():
    try:
        jobs = wp_migrate_engine.list_jobs(WPMIG_ROOT)
        u = current_user() or {}
        uname = (u.get("username") or "").strip().lower()
        jobs = [j for j in jobs if str(j.get("owner", "")).lower() == uname
                or (not j.get("owner") and str(j.get("job", "")).lower().startswith(f"{uname}-"))]
        return jsonify({"ok": True, "jobs": jobs, "root": WPMIG_ROOT})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/wpmig/job_files", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_job_files():
    d = request.get_json(force=True)
    path = _wpmig_job_dir(d.get("job"))
    if not path:
        return jsonify({"ok": False, "error": "Job folder not found."}), 404
    if not _user_can_access_job(path, current_user() or {}):
        return jsonify({"ok": False, "error": "Access denied to this report."}), 403
    state = {}
    sp = os.path.join(path, "state.json")
    if os.path.isfile(sp):
        try:
            with open(sp, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = {}
    return jsonify({"ok": True, "files": wp_migrate_engine.job_files(path), "state": state, "dir": path})


@app.route("/api/wpmig/download")
@tool_required("wp_migrate")
def api_wpmig_download():
    from flask import send_file
    job = _wpmig_job_dir(request.args.get("job"))
    if not _user_can_access_job(job, current_user() or {}):
        return jsonify({"ok": False, "error": "Access denied to this artifact."}), 403
    name = (request.args.get("name") or "").replace("\\", "/").lstrip("/")
    if not job or not name or ".." in name.split("/"):
        return jsonify({"ok": False, "error": "File not found."}), 404
    full = os.path.abspath(os.path.join(job, name))
    if not full.startswith(job + os.sep) or not os.path.isfile(full):
        return jsonify({"ok": False, "error": "File not found."}), 404
    audit("wp_migrate", "download artifact", f"{os.path.basename(job)}/{name}")
    return send_file(full, as_attachment=True, download_name=os.path.basename(full))


def _wpmig_site_record(job_name, domain):
    """(state.json, that site's result, which servers it used)."""
    path = _wpmig_job_dir(job_name)
    if not path or not os.path.isfile(os.path.join(path, "state.json")):
        return None, None, None, None
    if not _user_can_access_job(path, current_user() or {}):
        return None, None, None, None
    state = wp_migrate_engine.read_json_stable(os.path.join(path, "state.json"))
    if state is None:
        return None, None, None, None
    domain = (domain or "").strip().lower()
    res = next((r for r in (state.get("results") or [])
                if (r.get("domain") or "").lower() == domain), None)
    servers = _all_whm_servers()
    by_name = lambda n: next((s for s in servers
                              if s.get("name") == n or s.get("host") == n), None)
    return state, res, by_name(state.get("source", "")), by_name(state.get("destination", ""))


def _wpmig_allowed_roots(res):
    """Only what this run created for this site may ever be listed or fetched."""
    old = (res.get("state") or {}).get("old", {}) or {}
    new = (res.get("state") or {}).get("new", {}) or {}
    return {
        "old": [p for p in (old.get("backup_tar"), old.get("backup_sql"),
                            old.get("extract_root")) if p],
        "new": [p for p in (new.get("landing"), new.get("docroot_backup")) if p],
    }


_WPMIG_STATE_LOCK = threading.Lock()


def _wpmig_save_junk(job_name, stamps):
    """Write what the servers actually held for one or more sites of a run.

    The reports table can only claim a site is clean if the tool went and
    looked, so every look - a report opened, a purge finished, a check run -
    leaves this stamp behind and the table reads it instead of guessing.
    """
    path = _wpmig_job_dir(job_name)
    sp = os.path.join(path, "state.json") if path else None
    if not sp or not os.path.isfile(sp):
        return False
    with _WPMIG_STATE_LOCK:
        try:
            state = wp_migrate_engine.read_json_stable(sp)
            if state is None:
                return False
            hit = False
            for res in state.get("results") or []:
                st = stamps.get((res.get("domain") or "").lower())
                if st is None:
                    continue
                res["junk"] = st
                hit = True
            if not hit:
                return False
            return wp_migrate_engine.atomic_write_json(sp, state)
        except Exception:
            return False


def _wpmig_junk_stamp(count, total_bytes, how, partial=False):
    return {"count": int(count), "bytes": int(total_bytes),
            "size_h": wp_clean_engine.human(int(total_bytes)),
            "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "how": how, "partial": bool(partial)}


def _wpmig_side_creds(src, dest):
    """The two servers of a run as credential records, ready to connect with."""
    return (_server_creds_by_id((src or {}).get("id")),
            _server_creds_by_id((dest or {}).get("id")))


# Connections kept warm for the reports panel. The handshake to these boxes
# costs 1.3-2.4s and the listing itself only ~1s, so reconnecting per click is
# most of the wait. The standing "Connect Servers" session covers this while it
# is open, but it dies whenever the app restarts - this cache does not depend
# on the user having pressed anything.
_WPMIG_CONNS = {}
_WPMIG_CONNS_LOCK = threading.Lock()
_WPMIG_CONN_IDLE = 600          # close a connection nobody has used for 10 min


def _wpmig_conn_alive(remote):
    try:
        tr = remote.client.get_transport() if remote and remote.client else None
        return bool(tr and tr.is_active())
    except Exception:
        return False


def _wpmig_reap_conns(now):
    """Drop connections that have gone idle or died, so none is left hanging."""
    for key, held in list(_WPMIG_CONNS.items()):
        if now - held["last"] > _WPMIG_CONN_IDLE or not _wpmig_conn_alive(held["remote"]):
            _WPMIG_CONNS.pop(key, None)
            try:
                held["remote"].close()
            except Exception:
                pass


def _wpmig_live_conn(src_creds, dest_creds, side, label):
    """A live SSH connection for one side, without paying for a handshake.

    Three places to find one, cheapest first: the standing "Connect Servers"
    session, then this panel's own warm cache, and only then a fresh connect -
    which is then kept for the next click. Nothing here is ever closed by the
    caller, so the returned flag is always False; the reaper above lets go of
    anything idle or dead.
    """
    creds = src_creds if side == "old" else dest_creds
    if not creds:
        return None, False

    sess = wp_server_migrate.get_session(src_creds, dest_creds)
    if sess:
        borrowed = sess.get("src" if side == "old" else "dest")
        # Only borrow a link that is provably still up. A dead one costs more
        # than a fresh connect, because the first command fails, sleeps and
        # then reconnects anyway.
        if _wpmig_conn_alive(borrowed):
            return borrowed, False

    key = str(creds.get("id") or creds.get("host"))
    now = time.time()
    with _WPMIG_CONNS_LOCK:
        _wpmig_reap_conns(now)
        held = _WPMIG_CONNS.get(key)
        if held and _wpmig_conn_alive(held["remote"]):
            held["last"] = now
            return held["remote"], False

    r = wp_migrate_engine.Remote(creds, lambda m, l="INFO": None, label)
    r.connect()
    with _WPMIG_CONNS_LOCK:
        old = _WPMIG_CONNS.get(key)
        if old and old["remote"] is not r:
            try:
                old["remote"].close()
            except Exception:
                pass
        _WPMIG_CONNS[key] = {"remote": r, "last": time.time()}
    return r, False


def _wpmig_drop(remote, owned):
    """Close a connection only when it was ours - never the session's."""
    if remote is not None and owned:
        try:
            remote.close()
        except Exception:
            pass


def _wpmig_inside(path, roots):
    path = (path or "").replace("\\", "/")
    if not path.startswith("/") or ".." in path.split("/"):
        return False
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def _wpmig_what_is(path, res):
    """Plain words for where a leftover came from.

    None of these is the live site: everything here was produced by the run,
    inside its own scratch folder or as a new file in the account's home.
    """
    old = (res.get("state") or {}).get("old", {}) or {}
    new = (res.get("state") or {}).get("new", {}) or {}
    user = old.get("cpanel_user", "")
    root = (old.get("extract_root") or "").rstrip("/")
    name = os.path.basename(path.rstrip("/"))
    if path == old.get("backup_tar"):
        return "the cPanel home backup this run made (step 2)"
    if path == old.get("backup_sql"):
        return "the database dump this run made (step 2)"
    if path == new.get("landing"):
        return "the copy of the cleaned dump sent to the new server (step 11)"
    if path == new.get("docroot_backup"):
        return "whatever was in the new public_html before the migration"
    if root and path.startswith(root):
        rest = path[len(root):].lstrip("/")
        if rest == user or rest.startswith(user + "/"):
            return ("unpacked FROM the backup archive - this is the working copy "
                    "that was cleaned, not the live site")
        if rest.startswith("removed"):
            return "moved out of wp-content during cleaning - nothing was deleted"
        if rest.startswith("quarantine"):
            return "files the malware scan pulled out of wp-content"
        if name == "wp-content.zip":
            return "the cleaned wp-content, packaged (step 7)"
        if name == "cleaned-site.sql":
            return "the database dump after cleaning (step 8)"
        if name.startswith("virus-scan"):
            return "a scan report (a copy is also kept inside the tool)"
        return "made by this run inside its own scratch folder"
    return "made by this run"


def _wpmig_listing_cmd(path):
    """One folder's contents: files with their own size, sub-folders with the
    size of the tree under them, so a 500 MB tree is one row and not
    thousands. Written once because the report and the browser both send it."""
    q = wp_migrate_engine.shq(path)
    return (f"if [ -f {q} ]; then "
            f"  stat -c 'f|%s|%n' {q}; "
            f"elif [ -d {q} ]; then "
            f"  find {q} -maxdepth 1 -mindepth 1 -type f -printf 'f|%s|%p\\n'; "
            f"  find {q} -maxdepth 1 -mindepth 1 -type d -exec du -sb {{}} + "
            f"    2>/dev/null | sed 's/^/d|/; s/\\t/|/'; "
            f"fi")


@app.route("/api/wpmig/site_files", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_site_files():
    """Everything this run left on the servers for one site, ready to fetch."""
    d = request.get_json(force=True)
    state, res, src, dest = _wpmig_site_record(d.get("job"), d.get("domain"))
    if not res:
        return jsonify({"ok": False, "error": "That site is not in this run."}), 404
    roots = _wpmig_allowed_roots(res)
    src_creds, dest_creds = _wpmig_side_creds(src, dest)
    items, errors = [], []

    def collect(server, label, side):
        if not server or not roots[side]:
            return
        if not (src_creds if side == "old" else dest_creds):
            errors.append(f"{label}: server is no longer configured")
            return
        r, owned = None, False
        try:
            r, owned = _wpmig_live_conn(src_creds, dest_creds, side, label)
            # Every root of this side in ONE command. The link to these boxes
            # costs about 0.75s per round trip whatever the command does, so
            # asking five separate times is five times the wait for one answer.
            cmd = "; ".join(_wpmig_listing_cmd(root) for root in roots[side])
            rc, out, _e = r.run(cmd, timeout=wp_server_migrate.LONG_OP)
            for line in out.splitlines():
                parts = line.strip().split("|", 2)
                if len(parts) != 3 or not parts[1].isdigit():
                    continue
                kind, size, p = parts[0], int(parts[1]), parts[2]
                items.append({"kind": "folder" if kind == "d" else "file",
                              "path": p, "name": os.path.basename(p.rstrip("/")),
                              "bytes": size,
                              "size_h": wp_clean_engine.human(size),
                              "server": label, "side": side,
                              "what": _wpmig_what_is(p, res)})
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}: {e}")
        finally:
            _wpmig_drop(r, owned)

    # two different boxes - no reason to wait for one before asking the other
    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(lambda a: collect(*a),
                    [(src, "old server", "old"), (dest, "new server", "new")]))
    items.sort(key=lambda i: (i["side"] != "old", -i["bytes"]))
    total = sum(i["bytes"] for i in items)
    # opening the report is itself a look at the servers, so the table learns
    # from it and stops having to say "open the report to find out"
    stamp = _wpmig_junk_stamp(len(items), total, "report", bool(errors))
    _wpmig_save_junk(d.get("job"), {(res.get("domain") or "").lower(): stamp})
    return jsonify({"ok": True, "domain": res.get("domain"), "job": d.get("job"),
                    "items": items, "total_bytes": total,
                    "total_h": wp_clean_engine.human(total),
                    "errors": errors, "site_ok": res.get("ok"), "junk": stamp,
                    "roots": roots["old"] + roots["new"],
                    "cleanup_mode": res.get("cleanup_mode", "")})


@app.route("/api/wpmig/browse", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_browse():
    """List one folder inside what a run left behind, so it can be opened up."""
    d = request.get_json(force=True)
    state, res, src, dest = _wpmig_site_record(d.get("job"), d.get("domain"))
    if not res:
        return jsonify({"ok": False, "error": "That site is not in this run."}), 404
    side = "new" if d.get("side") == "new" else "old"
    path = (d.get("path") or "").rstrip("/")
    roots = _wpmig_allowed_roots(res)
    if not _wpmig_inside(path, roots[side]):
        return jsonify({"ok": False, "error": "That path is not part of this run."}), 403
    src_creds, dest_creds = _wpmig_side_creds(src, dest)
    if not (dest_creds if side == "new" else src_creds):
        return jsonify({"ok": False, "error": "That server is no longer configured."}), 404

    label = "old server" if side == "old" else "new server"
    r, owned = None, False
    items = []
    try:
        r, owned = _wpmig_live_conn(src_creds, dest_creds, side, label)
        rc, out, _e = r.run(_wpmig_listing_cmd(path),
                            timeout=wp_server_migrate.LONG_OP)
        for line in out.splitlines():
            parts = line.strip().split("|", 2)
            if len(parts) != 3 or not parts[1].isdigit():
                continue
            kind, size, p = parts[0], int(parts[1]), parts[2]
            items.append({"kind": "folder" if kind == "d" else "file", "path": p,
                          "name": os.path.basename(p.rstrip("/")), "bytes": size,
                          "size_h": wp_clean_engine.human(size),
                          "server": label, "side": side})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500
    finally:
        _wpmig_drop(r, owned)
    items.sort(key=lambda i: (i["kind"] != "folder", i["name"].lower()))
    # can we go up, or is this already a root of the run?
    parent = os.path.dirname(path)
    return jsonify({"ok": True, "path": path, "items": items,
                    "parent": parent if _wpmig_inside(parent, roots[side]) else "",
                    "total_h": wp_clean_engine.human(sum(i["bytes"] for i in items))})


@app.route("/api/wpmig/fetch")
@tool_required("wp_migrate")
def api_wpmig_fetch():
    """Stream one file (or a folder, packed on the fly) off a server."""
    from flask import Response, stream_with_context
    state, res, src, dest = _wpmig_site_record(request.args.get("job"),
                                               request.args.get("domain"))
    if not res:
        return jsonify({"ok": False, "error": "That site is not in this run."}), 404
    side = "new" if request.args.get("side") == "new" else "old"
    path = (request.args.get("path") or "").strip()
    roots = _wpmig_allowed_roots(res)
    if not _wpmig_inside(path, roots[side]):
        return jsonify({"ok": False, "error": "That path is not part of this run."}), 403
    server = dest if side == "new" else src
    srv = _server_creds_by_id((server or {}).get("id"))
    if not srv:
        return jsonify({"ok": False, "error": "That server is no longer configured."}), 404

    remote = wp_migrate_engine.Remote(srv, lambda m, l="INFO": None, side)
    remote.connect()
    is_dir = request.args.get("kind") == "folder"
    name = os.path.basename(path.rstrip("/")) or "download"
    tmp = ""
    if is_dir:
        tmp = (f"{wp_server_migrate.ssh_home(srv)}/.wpmig-dl-{os.getpid()}"
               f"-{abs(hash(path)) % 10**8}.tar.gz")
        rc, out, err = remote.run(
            f"tar -czf {wp_migrate_engine.shq(tmp)} -C {wp_migrate_engine.shq(os.path.dirname(path))} "
            f"{wp_migrate_engine.shq(name)}", timeout=wp_server_migrate.LONG_OP)
        path, name = tmp, name + ".tar.gz"

    def pump():
        try:
            with remote.sftp.open(path, "rb") as fh:
                fh.prefetch()
                while True:
                    chunk = fh.read(512 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                if tmp:
                    remote.run(f"rm -f {wp_migrate_engine.shq(tmp)}", timeout=120)
            except Exception:
                pass
            remote.close()

    audit("wp_migrate", "download leftover", f"{res.get('domain')}: {name}")
    return Response(stream_with_context(pump()), mimetype="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.route("/api/wpmig/report", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_report():
    d = request.get_json(force=True)
    job = _wpmig_job_dir(d.get("job"))
    name = (d.get("name") or "state.json").replace("\\", "/").lstrip("/")
    if not job or not name or ".." in name.split("/"):
        return jsonify({"ok": False, "error": "Report not found."}), 404
    if not _user_can_access_job(job, current_user() or {}):
        return jsonify({"ok": False, "error": "Access denied to this report."}), 403
    full = os.path.abspath(os.path.join(job, name))
    if not full.startswith(job + os.sep) or not os.path.isfile(full):
        return jsonify({"ok": False, "error": "Report not found."}), 404
    data = wp_migrate_engine.read_json_stable(full)
    if data is None:
        return jsonify({"ok": False, "error": "That report could not be read."}), 500
    return jsonify({"ok": True, "data": data})


@app.route("/api/wpmig/clean_junk", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_clean_junk():
    """Delete everything a run left on the servers.

    It works off the same roots the report lists, so what you see in the popup
    is exactly what gets removed - nothing more. The scan reports are copied
    into the tool first, because they live inside the folder being deleted.
    """
    d = request.get_json(force=True)
    job_name = d.get("job")
    targets = d.get("domains") or []
    if isinstance(targets, str):
        targets = [x.strip().lower() for x in targets.replace(",", "\n").splitlines() if x.strip()]
    targets = {t.lower() for t in targets}

    job_dir = _wpmig_job_dir(job_name) if job_name else None
    if not job_dir or not os.path.isfile(os.path.join(job_dir, "state.json")):
        return jsonify({"ok": False, "error": "That run has no stored state."}), 404
    if not _user_can_access_job(job_dir, current_user() or {}):
        return jsonify({"ok": False, "error": "Access denied to this run."}), 403
    if os.path.basename(job_dir) in _wpmig_active_runs():
        return jsonify({"ok": False, "error": "That run is still going - purge it after it "
                                              "says finished."}), 409
    # logged up front: an entry only at the end made a purge that never finished
    # look exactly like a purge that was never pressed
    audit("wp_migrate", "purge junk started", f"{job_name}: {len(targets) or 'all'} site(s)")
    state = wp_migrate_engine.read_json_stable(os.path.join(job_dir, "state.json"))
    if state is None:
        return jsonify({"ok": False, "error": "That run's state could not be read."}), 500

    servers = _all_whm_servers()
    by_name = lambda n: next((s for s in servers
                              if s.get("name") == n or s.get("host") == n), None)
    src_srv = _server_creds_by_id((by_name(state.get("source", "")) or {}).get("id"))
    dest_srv = _server_creds_by_id((by_name(state.get("destination", "")) or {}).get("id"))

    removed, kept, errors = [], [], []
    freed = 0
    conns = {}
    # what each site still holds once its own purge has run, so the table can
    # drop the purge button for the ones that are genuinely empty
    stamps, seen = {}, {}

    def conn(label):
        # "source"/"destination" here are the run's own words for old/new
        side = "old" if label == "source" else "new"
        if label not in conns:
            conns[label] = _wpmig_live_conn(src_srv, dest_srv, side, label)
        return conns[label][0]

    action = _request_site_action("wp_migrate")
    try:
        selected = [res for res in state.get("results") or []
                    if not targets or (res.get("domain") or "").lower() in targets]
        for res in _site_action_batch(action, selected, lambda item: item.get("domain"),
                                      lambda busy: errors.append(_busy_message(busy))):
            dom = (res.get("domain") or "").lower()
            old = (res.get("state") or {}).get("old", {}) or {}
            new = (res.get("state") or {}).get("new", {}) or {}

            # the reports sit inside the folder we are about to remove
            for key in ("virus_report", "db_virus_report"):
                remote = old.get(key, "")
                if not remote or not src_srv:
                    continue
                local_dir = os.path.join(job_dir, "scan-reports")
                local = os.path.join(local_dir, os.path.basename(remote))
                if os.path.isfile(local):
                    continue
                try:
                    body = conn("source").read_file(remote, max_bytes=4 * 1024 * 1024)
                    os.makedirs(local_dir, exist_ok=True)
                    with open(local, "w", encoding="utf-8", errors="replace") as f:
                        f.write(body)
                    kept.append(f"{dom}: {os.path.basename(remote)} saved into the tool")
                except Exception:
                    pass

            roots = _wpmig_allowed_roots(res)
            left_n, left_b, partial = 0, 0, False
            for side, srv, label in (("old", src_srv, "source"), ("new", dest_srv, "destination")):
                if not srv:
                    partial = partial or bool(roots[side])
                    continue
                for path in roots[side]:
                    try:
                        r = conn(label)
                        rc, out, _e = r.run(f"du -sb {wp_migrate_engine.shq(path)} 2>/dev/null "
                                            f"| cut -f1", timeout=wp_server_migrate.LONG_OP)
                        size = int(out.strip()) if out.strip().isdigit() else 0
                        if not size:
                            continue            # already gone
                        rc, _o, err = r.run(f"rm -rf {wp_migrate_engine.shq(path)}",
                                            timeout=wp_server_migrate.LONG_OP)
                        if rc == 0:
                            freed += size
                            removed.append(f"{dom}: {path} ({wp_clean_engine.human(size)}) "
                                           f"from the {side} server")
                        else:
                            left_n += 1
                            left_b += size
                            errors.append(f"{dom}: could not remove {path}: {err.strip()[:120]}")
                    except Exception as e:
                        partial = True
                        errors.append(f"{dom}: {path}: {type(e).__name__}: {e}")
            seen[dom] = (left_n, left_b, partial)

            # what a live plugin wrote into the migrated site
            docroot = new.get("docroot", "")
            if docroot and dest_srv:
                try:
                    conn("destination").run(
                        f"rm -f {wp_migrate_engine.shq(docroot)}/error_log "
                        f"{wp_migrate_engine.shq(docroot)}/.htaccess.bk "
                        f"{wp_migrate_engine.shq(docroot)}/wp-content/debug.log; "
                        f"find {wp_migrate_engine.shq(docroot)}/wp-content/uploads -mindepth 1 "
                        f"-type d -empty -delete 2>/dev/null",
                        timeout=wp_server_migrate.LONG_OP)
                except Exception:
                    pass
    finally:
        for r, owned in conns.values():
            _wpmig_drop(r, owned)

    # local artefacts of the run, but never the scan reports
    try:
        local_files = os.listdir(job_dir)
    except OSError:
        local_files = []                       # the folder was removed while this ran
    for fname in local_files:
        if fname.lower().endswith((".sql", ".sql.gz", ".zip", ".tmp", ".log")) \
                and fname != "state.json":
            try:
                p = os.path.join(job_dir, fname)
                sz = os.path.getsize(p)
                os.remove(p)
                freed += sz
                removed.append(f"tool: {fname} ({wp_clean_engine.human(sz)})")
            except Exception:
                pass

    for dom, (left_n, left_b, partial) in seen.items():
        stamps[dom] = _wpmig_junk_stamp(left_n, left_b, "purge", partial)
    if stamps:
        _wpmig_save_junk(job_name, stamps)

    summary = (f"{len(removed)} item(s) removed, {wp_clean_engine.human(freed)} freed"
               if removed else "Nothing left to remove.")
    if errors:
        summary += f"; {len(errors)} could not be removed"
    audit("wp_migrate", "purge junk", f"{job_name or 'manual'}: {summary}")
    return jsonify({"ok": True, "summary": summary, "items": removed,
                    "kept": kept, "errors": errors, "sites": len(seen),
                    "clean": len([1 for v in seen.values() if not v[0] and not v[2]]),
                    "freed_bytes": freed, "freed_h": wp_clean_engine.human(freed)})


def _wpmig_active_runs():
    """Folder names of the runs that are still going."""
    names = set()
    with _jobs_lock:
        for j in JOBS.values():
            if j.get("type") == "wp_migrate" and j.get("status") == "running" and j.get("wpmig_job"):
                names.add(j["wpmig_job"])
    return names


def _wpmig_state_leftovers(state):
    """(sites, bytes) a run still holds on the servers, by what the tool last saw.

    Without the stored state the tool cannot purge a run any more, so this is
    what decides whether deleting the reports needs a second thought."""
    sites, total = 0, 0
    for res in (state or {}).get("results") or []:
        junk = res.get("junk") or {}
        if junk and not junk.get("partial"):
            n, b = int(junk.get("count") or 0), int(junk.get("bytes") or 0)
        elif res.get("cleanup_mode") == "auto":
            # what auto cleanup keeps on purpose (the new server's own earlier files)
            left = wp_migrate_engine.auto_kept(res)
            n, b = len(left), sum(int(i.get("bytes") or 0) for i in left)
        else:
            left = res.get("leftovers") or []
            n, b = len(left), sum(int(i.get("bytes") or 0) for i in left)
            if not n:
                st = res.get("state") or {}
                old, new = st.get("old", {}) or {}, st.get("new", {}) or {}
                made = (any(old.get(k) for k in ("backup_tar", "backup_sql", "extract_root"))
                        or new.get("landing"))
                if made:
                    n = 1                      # made files, never reached the cleanup
        if n:
            sites += 1
            total += b
    return sites, total


@app.route("/api/wpmig/delete_job", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_delete_job():
    import shutil as _shutil
    d = request.get_json(force=True)
    jobs = d.get("jobs") or ([d.get("job")] if d.get("job") else [])
    if not jobs:
        return jsonify({"ok": False, "error": "No run selected."}), 400

    u = current_user() or {}
    if any(_wpmig_job_dir(n) and not _user_can_access_job(_wpmig_job_dir(n), u) for n in jobs):
        return jsonify({"ok": False, "error": "Access denied to this run."}), 403

    # a run that is still finishing (WP Toolkit refresh, state saves) needs its folder
    active = _wpmig_active_runs()
    busy = [n for n in jobs if os.path.basename(str(n)) in active]
    if busy:
        return jsonify({"ok": False, "busy": busy,
                        "error": "That run is still going - its reports are written until it "
                                 "says finished. Delete them after the run ends."}), 409

    # once the folder is gone the tool cannot purge this run any more
    if not d.get("force"):
        n_sites, n_bytes = 0, 0
        for name in jobs:
            path = _wpmig_job_dir(name)
            sp = os.path.join(path, "state.json") if path else ""
            if sp and os.path.isfile(sp):
                st = wp_migrate_engine.read_json_stable(sp, default={}) or {}
                a, b = _wpmig_state_leftovers(st)
                n_sites += a
                n_bytes += b
        if n_sites:
            return jsonify({"ok": False, "needs_confirm": True, "leftover_sites": n_sites,
                            "leftover_h": wp_clean_engine.human(n_bytes),
                            "error": f"{n_sites} site(s) still have files on the servers"
                                     + (f" ({wp_clean_engine.human(n_bytes)})" if n_bytes else "")
                                     + ". Purge them first - after the reports are deleted the "
                                       "tool can no longer find them."})
    removed, failed = [], []
    for name in jobs:
        path = _wpmig_job_dir(name)
        if not path:
            failed.append(name)
            continue
        try:
            _shutil.rmtree(path, ignore_errors=True)
            removed.append(os.path.basename(path))
        except Exception:
            failed.append(name)
    audit("wp_migrate", "delete run data", ", ".join(removed)[:200])
    return jsonify({"ok": bool(removed), "removed": removed, "failed": failed,
                    "error": (f"Could not delete: {', '.join(failed)}" if failed and not removed else None)})


@app.route("/api/wpmig/start", methods=["POST"])
@tool_required("wp_migrate")
def api_wpmig_start():
    d = request.get_json(force=True)

    domains = d.get("domains") or d.get("domain") or []
    if isinstance(domains, str):
        domains = [x.strip() for x in domains.replace(",", "\n").splitlines() if x.strip()]
    domains = [x.strip().lower() for x in domains if x and not str(x).startswith("#")]
    seen, clean_domains = set(), []
    for x in domains:
        if x not in seen:
            seen.add(x)
            clean_domains.append(x)
    if not clean_domains:
        return jsonify({"ok": False, "error": "Select at least one website."}), 400

    src = _scoped_creds(d.get("src_server_id")) if d.get("src_server_id") else None
    dest = _scoped_creds(d.get("dest_server_id")) if d.get("dest_server_id") else None
    if not src:
        return jsonify({"ok": False, "error": "Select the old (source) server."}), 400
    if not dest:
        return jsonify({"ok": False, "error": "Select the new (destination) server."}), 400
    if src["id"] == dest["id"]:
        return jsonify({"ok": False, "error": "Source and destination cannot be the same server."}), 400
    if not wp_server_migrate.session_active(src, dest, holder=_holder()):
        return jsonify({"ok": False, "error": "The server-to-server session is closed. "
                                              "Press 'Connect Servers' before starting."}), 400

    u = current_user() or {}
    name = os.path.basename((d.get("wp_zip") or "").strip())
    if name and not name.startswith(".") and not _pkg_allowed(name, u, tool="wp_migrate"):
        return jsonify({"ok": False, "error": "That WordPress package belongs to another user or to the other tool."}), 403
    wp_zip_path = os.path.join(WPMIG_CORE_DIR, name) if name and not name.startswith(".") else ""
    if not wp_zip_path or not os.path.isfile(wp_zip_path):
        mine = [f for f in _pkg_user_zips(u, "wp_migrate") if f.lower().endswith(".zip")]
        own = _pkg_clean_user(u.get("username"))
        owners = _pkg_owners_read()
        # only this user's own packages (nobody sees another user's uploads)
        user_zips = [f for f in mine if _pkg_owner(f, owners) == own] or mine
        if not user_zips:
            return jsonify({"ok": False, "error": f"No WordPress package found. Drop your WordPress zip "
                                                  f"(without wp-content) in {WPMIG_CORE_DIR}."}), 400
        wp_zip_path = os.path.join(WPMIG_CORE_DIR, user_zips[-1])

    opts = {
        "domains": clean_domains,
        "src_server": src, "dest_server": dest,
        "owner": u.get("username", ""),
        "work_root": WPMIG_ROOT,
        "wp_zip_path": wp_zip_path,
        "workers": _sites_at_once(d.get("workers"), 3),  # "Sites at once" on the page; 0 = decide automatically
        "plan": (d.get("plan") or "default"),
        "cpanel_email": (d.get("cpanel_email") or "").strip(),
        "cpanel_pass": (d.get("cpanel_pass") or "").strip(),
        "create_account": bool(d.get("create_account", True)),
        "overwrite_dest": bool(d.get("overwrite_dest", False)),
        "uploads_keep_dirs": d.get("uploads_keep_dirs") or wp_clean_engine.DEFAULT_UPLOADS_KEEP,
        "drop_foreign_tables": bool(d.get("drop_foreign_tables", True)),
        "drop_unknown_tables": bool(d.get("drop_unknown_tables", False)),
        "deactivate_plugins": bool(d.get("deactivate_plugins", True)),
        # the four checkboxes on the form
        "register_toolkit": bool(d.get("register_toolkit", True)),
        "apply_security": bool(d.get("apply_security", True)),
        "remove_threats": bool(d.get("remove_threats", True)),
        "auto_cleanup": bool(d.get("auto_cleanup", True)),
        "prune_images": bool(d.get("prune_images", True)),
    }
    job_id = new_job("wp_migrate")
    audit("wp_migrate", "migrate", f"{len(clean_domains)} site(s) {src['name']} -> {dest['name']}")
    job = get_job(job_id)
    _reserve_domains(job, clean_domains)
    opts["domains"] = [domain for domain in clean_domains if _dom_key(domain) not in job["domain_conflicts"]]
    job["wp_zip"] = os.path.basename(opts.get("wp_zip_path") or "")
    # the run keeps the link open until it ends, whoever disconnects meanwhile
    if not wp_server_migrate.hold_session(src, dest, f"job:{job['id']}"):
        finish_job(job, "The server-to-server session closed just now - press 'Connect Servers' again.")
        return jsonify({"ok": False, "error": "The server-to-server session is closed. "
                                              "Press 'Connect Servers' before starting."}), 400
    opts["link_holder"] = (f"job:{job['id']}", "user:" + (u.get("username") or "-"))
    _spawn(_worker_wpmig, job, opts)
    return jsonify({"ok": True, "job_id": job_id, "sites": len(clean_domains)})


def _worker_wpmig(job, opts):
    bulk = None
    complete = _site_completer(job, [*opts["domains"],
                                     *(busy["domain"] for busy in job["domain_conflicts"].values())])
    opts["run_suffix"] = job["id"][:12]
    try:
        bulk = wp_server_migrate.BulkMigration(
            opts,
            log_cb=lambda m, l="INFO": job_log(job, m, l),
            row_cb=_wpmig_row_cb(job),
            progress_cb=_wpmig_progress_cb(job),
            deferred_sites=lambda: _admit_deferred_sites(job),
            site_done=complete,
            should_stop=lambda: job["stop"])
        job["wpmig_job"] = bulk.job_id
        # the queue endpoints reach the live run through this (never serialised)
        job["bulk"] = bulk
        job_log(job, f"Job folder (reports only): {bulk.dir}", "INFO")
        res = bulk.run()
        # the uploaded package leaves once the task ends, whatever its outcome (upload it again for a retry)
        if res.get("ok"):
            _wpmig_drop_package(job, opts, green=True)
            finish_job(job, res.get("summary", "Migration finished."))
        else:
            job["status"] = "failed"
            _wpmig_drop_package(job, opts)
            finish_job(job, res.get("summary", "Migration stopped."))
    except Exception as e:
        job_log(job, f"{type(e).__name__}: {e}", "ERROR")
        job["status"] = "failed"
        _wpmig_drop_package(job, opts)
        finish_job(job, f"Migration crashed: {e}")
    finally:
        run_h, user_h = opts.get("link_holder") or ("", "")
        if run_h:
            src, dest = opts.get("src_server"), opts.get("dest_server")
            wp_server_migrate.touch_session(src, dest, user_h)     # the user's hour starts again from here
            closed, _others = wp_server_migrate.release_session(src, dest, run_h)
            if closed:
                job_log(job, "Nobody uses the server-to-server link any more - the temporary key was removed "
                             "from both servers.", "INFO")


def _wpmig_drop_package(job, opts, green=False):
    """The task has ended: its uploaded WordPress package leaves the tool, unless another running task uses it.
    After a run that was not fully green the copy it left on the servers for a retry goes too."""
    path = opts.get("wp_zip_path") or ""
    if not path or not os.path.isfile(path):
        return
    name = os.path.basename(path)
    try:
        with _jobs_lock:
            job.pop("wp_zip", None)
            if any(other.get("status") == "running" and other.get("wp_zip") == name
                   for other in JOBS.values()):
                return
            os.remove(path)
        _pkg_owners_set(name, None)
        _pkg_tool_set(name, None)
        job_log(job, f"WordPress package removed from the tool ({name}) - upload it again for the next run.", "INFO")
    except OSError as e:
        job_log(job, f"Could not remove the uploaded package: {e}", "WARN")
        return
    if not green:
        threading.Thread(target=_pkg_drop_remote_copies, args=(name, opts.get("owner") or "-", "-"),
                         daemon=True).start()


# ---------------------------------------------------------------------------
# WP Rebuild & Clean (same server)
# ---------------------------------------------------------------------------

import wp_rebuild

REBUILD_ROOT = wp_rebuild.REBUILD_ROOT_DEFAULT
os.makedirs(REBUILD_ROOT, exist_ok=True)
_REBUILD_STATE_LOCK = threading.Lock()


def _wprebuild_job_dir(name):
    name = os.path.basename(str(name or "").strip())
    if not name or name.startswith((".", "_")):
        return ""
    path = os.path.abspath(os.path.join(REBUILD_ROOT, name))
    if not path.startswith(os.path.abspath(REBUILD_ROOT) + os.sep):
        return ""
    return path if os.path.isdir(path) else ""


def _wprebuild_active_runs():
    names = set()
    with _jobs_lock:
        for j in JOBS.values():
            if j.get("type") == "wp_rebuild" and j.get("status") == "running" and j.get("wprebuild_job"):
                names.add(j["wprebuild_job"])
    return names


def _wprebuild_server(sid):
    srv = _scoped_creds(sid)
    if not srv:
        return None, (jsonify({"ok": False, "error": "Select a server that is ticked under Working Servers."}), 400)
    return srv, None


@app.route("/api/wprebuild/meta")
@tool_required("wp_rebuild")
def api_wprebuild_meta():
    return jsonify({"ok": True, "steps": [{"key": k, "label": v} for k, v in wp_rebuild.REBUILD_STEPS],
                    "phases": [{"name": n, "steps": s} for n, s in wp_rebuild.PHASES]})


@app.route("/api/wprebuild/sites", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_sites():
    srv, err = _wprebuild_server((request.get_json(force=True) or {}).get("server_id"))
    if err:
        return err
    try:
        sites = wp_migrate_engine.list_wp_sites(srv)
        return jsonify({"ok": True, "sites": sites, "total": len(sites), "server": srv["name"]})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/wprebuild/wp_packages")
@tool_required("wp_rebuild")
def api_wprebuild_wp_packages():
    return api_wpmig_wp_packages.__wrapped__("wp_rebuild")


@app.route("/api/wprebuild/upload_wp", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_upload_wp():
    return api_wpmig_upload_wp.__wrapped__("wp_rebuild")


@app.route("/api/wprebuild/delete_wp", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_delete_wp():
    return api_wpmig_delete_wp.__wrapped__("wp_rebuild")


@app.route("/api/wprebuild/health", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_health():
    """Load, disk and memory of the server, read-only."""
    srv, err = _wprebuild_server((request.get_json(force=True) or {}).get("server_id"))
    if err:
        return err
    lines = []
    remote = wp_rebuild.RebuildRemote(srv)
    try:
        h = wp_server_migrate.server_health(remote)
    except Exception as e:
        h = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        remote.close()
    for lvl, msg in wp_server_migrate.health_lines(f"Server ({srv['host']})", h):
        lines.append({"level": lvl, "msg": msg})
    why = wp_server_migrate.health_blocker(h)
    if why:
        lines.append({"level": "ERROR", "msg": f"A rebuild cannot start here - {why}. Free some space first."})
    audit("wp_rebuild", "check server", srv["name"])
    return jsonify({"ok": True, "health": lines, "blocked": bool(why)})


@app.route("/api/wprebuild/inspect", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_inspect():
    """Before a run: which sites hold tables that do not belong to WordPress."""
    d = request.get_json(force=True) or {}
    srv, err = _wprebuild_server(d.get("server_id"))
    if err:
        return err
    domains = [x.strip().lower() for x in (d.get("domains") or []) if str(x).strip()]
    if not domains:
        return jsonify({"ok": False, "error": "Select at least one website."}), 400
    try:
        found = wp_rebuild.inspect_sites(srv, (srv["host"], srv["token"], srv["port"]), domains)
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500
    return jsonify({"ok": True, "sites": list(found.values()),
                    "foreign": [r for r in found.values() if r.get("foreign")],
                    "unknown": [r for r in found.values() if r.get("unknown")],
                    "unreadable": [r for r in found.values() if not r.get("ok")]})


@app.route("/api/wprebuild/start", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_start():
    d = request.get_json(force=True) or {}
    srv, err = _wprebuild_server(d.get("server_id"))
    if err:
        return err
    domains = d.get("domains") or []
    if isinstance(domains, str):
        domains = [x.strip() for x in domains.replace(",", "\n").splitlines() if x.strip()]
    seen, clean_domains = set(), []
    for x in (str(v).strip().lower() for v in domains):
        if x and not x.startswith("#") and x not in seen:
            seen.add(x)
            clean_domains.append(x)
    if not clean_domains:
        return jsonify({"ok": False, "error": "Select at least one website."}), 400

    u = current_user() or {}
    name = os.path.basename((d.get("wp_zip") or "").strip())
    if name and not name.startswith(".") and not _pkg_allowed(name, u, tool="wp_rebuild"):
        return jsonify({"ok": False, "error": "That WordPress package belongs to another user or to the other tool."}), 403
    wp_zip_path = os.path.join(WPMIG_CORE_DIR, name) if name and not name.startswith(".") else ""
    if not wp_zip_path or not os.path.isfile(wp_zip_path):
        mine = [f for f in _pkg_user_zips(u, "wp_rebuild") if f.lower().endswith(".zip")]
        own = _pkg_clean_user(u.get("username"))
        owners = _pkg_owners_read()
        # only this user's own packages (nobody sees another user's uploads)
        user_zips = [f for f in mine if _pkg_owner(f, owners) == own] or mine
        if not user_zips:
            return jsonify({"ok": False, "error": "No WordPress package found. Drop your WordPress zip "
                                                  "(with a fresh wp-config.php) into the form first."}), 400
        wp_zip_path = os.path.join(WPMIG_CORE_DIR, user_zips[-1])

    def flag(key, default):
        return bool(d.get(key, default))

    opts = {
        "domains": clean_domains, "server": srv, "work_root": REBUILD_ROOT,
        "owner": u.get("username", ""),
        "wp_zip_path": wp_zip_path, "workers": _sites_at_once(d.get("workers"), 3),
        "maintenance": flag("maintenance", True), "auto_rollback": flag("auto_rollback", True),
        "free_updates": flag("free_updates", True), "apply_security": flag("apply_security", True),
        "register_toolkit": True, "remove_threats": flag("remove_threats", True),
        "deactivate_plugins": flag("deactivate_plugins", True), "auto_cleanup": flag("auto_cleanup", False),
        "uploads_keep_dirs": d.get("uploads_keep_dirs") or wp_clean_engine.DEFAULT_UPLOADS_KEEP,
        "drop_foreign_tables": flag("drop_foreign_tables", True),
        "drop_unknown_tables": flag("drop_unknown_tables", False),
        "prune_images": flag("prune_images", True),
    }
    job_id = new_job("wp_rebuild")
    audit("wp_rebuild", "rebuild", f"{len(clean_domains)} site(s) on {srv['name']}")
    job = get_job(job_id)
    _reserve_domains(job, clean_domains)
    opts["domains"] = [domain for domain in clean_domains if _dom_key(domain) not in job["domain_conflicts"]]
    job["wp_zip"] = os.path.basename(opts.get("wp_zip_path") or "")
    _spawn(_worker_wprebuild, job, opts)
    return jsonify({"ok": True, "job_id": job_id, "sites": len(clean_domains)})


def _worker_wprebuild(job, opts):
    complete = _site_completer(job, [*opts["domains"],
                                     *(busy["domain"] for busy in job["domain_conflicts"].values())])
    opts["run_suffix"] = job["id"][:12]
    try:
        bulk = wp_rebuild.RebuildBulk(
            opts,
            log_cb=lambda m, l="INFO": job_log(job, m, l),
            row_cb=_wpmig_row_cb(job),
            progress_cb=_wpmig_progress_cb(job),
            deferred_sites=lambda: _admit_deferred_sites(job),
            site_done=complete,
            should_stop=lambda: job["stop"])
        job["wprebuild_job"] = bulk.job_id
        job["bulk"] = bulk
        job_log(job, f"Job folder (reports only): {bulk.dir}", "INFO")
        res = bulk.run()
        if res.get("ok"):
            _wpmig_drop_package(job, opts, green=True)
            finish_job(job, res.get("summary", "Rebuild finished."))
        else:
            job["status"] = "failed"
            _wpmig_drop_package(job, opts)
            finish_job(job, res.get("summary", "Rebuild stopped."))
    except Exception as e:
        job_log(job, f"{type(e).__name__}: {e}", "ERROR")
        job["status"] = "failed"
        _wpmig_drop_package(job, opts)
        finish_job(job, f"Rebuild crashed: {e}")


# ---- reports --------------------------------------------------------------

def _wprebuild_read_state(job_dir):
    return wp_migrate_engine.read_json_stable(os.path.join(job_dir, "state.json"), default={}) or {}


def _wprebuild_site_row(res):
    steps = (res.get("state") or {}).get("steps", {}) or {}
    done = sum(1 for v in steps.values() if v.get("status") == "SUCCESS")
    failed = next((k for k, v in steps.items() if v.get("status") == "FAILED"), "")
    rb = (res.get("state") or {}).get("rollback") or {}
    left = res.get("leftovers") or []
    scratch = [i for i in left if i.get("group") == "scratch"]
    old = (res.get("state") or {}).get("old", {}) or {}
    n_backup = sum(1 for p in (old.get("backup_tar"), old.get("backup_sql")) if p)
    scratch_b = sum(int(i.get("bytes") or 0) for i in scratch)
    return {
        "domain": res.get("domain", ""), "ok": bool(res.get("ok")),
        "restored": bool(rb.get("ok")), "rollback_failed": bool(rb) and not rb.get("ok"),
        "failed_step": wp_rebuild.REBUILD_LABELS.get(failed, failed),
        "steps_done": done, "steps_total": len(wp_rebuild.REBUILD_STEPS),
        "cleanup_mode": res.get("cleanup_mode", ""),
        "scratch_count": len(scratch), "scratch_bytes": scratch_b,
        "scratch_h": wp_clean_engine.human(scratch_b),
        "backup_count": n_backup,
        "backup_h": wp_clean_engine.human(int(old.get("backup_bytes") or 0)),
    }


@app.route("/api/wprebuild/jobs")
@tool_required("wp_rebuild")
def api_wprebuild_jobs():
    jobs = []
    u = current_user() or {}
    uname = (u.get("username") or "").strip().lower()
    is_adm = False      # runs and backups are private to their user, admins included
    names = sorted((n for n in os.listdir(REBUILD_ROOT)
                    if os.path.isdir(os.path.join(REBUILD_ROOT, n)) and not n.startswith(("_", "."))),
                   key=lambda n: os.path.getmtime(os.path.join(REBUILD_ROOT, n)), reverse=True)
    active = _wprebuild_active_runs()
    for name in names:
        st = _wprebuild_read_state(os.path.join(REBUILD_ROOT, name))
        st_owner = str(st.get("owner") or "").lower()
        if not is_adm:
            if st_owner and st_owner != uname:
                continue
            if not st_owner and not name.lower().startswith(f"{uname}-"):
                continue
        jobs.append({"job": name, "started": st.get("started", ""), "server": st.get("server", ""),
                     "owner": st.get("owner", ""), "running": name in active,
                     "sites": [_wprebuild_site_row(r) for r in (st.get("results") or [])]})
    backups = wp_rebuild.read_backups(REBUILD_ROOT)
    if not is_adm:
        backups = [b for b in backups if str(b.get("owner") or "").lower() == uname]
    return jsonify({"ok": True, "jobs": jobs, "backups": backups})


@app.route("/api/wprebuild/report", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_report():
    d = request.get_json(force=True) or {}
    job_dir = _wprebuild_job_dir(d.get("job"))
    if not job_dir:
        return jsonify({"ok": False, "error": "That run is not stored any more."}), 404
    if not _user_can_access_job(job_dir, current_user() or {}):
        return jsonify({"ok": False, "error": "Access denied to this report."}), 403
    dom = (d.get("domain") or "").lower()
    res = next((r for r in (_wprebuild_read_state(job_dir).get("results") or [])
                if (r.get("domain") or "").lower() == dom), None)
    if not res:
        return jsonify({"ok": False, "error": "That site is not in this run."}), 404
    st = res.get("state") or {}
    steps = [{"key": k, "label": wp_rebuild.REBUILD_LABELS.get(k, k),
              "status": (st.get("steps", {}).get(k) or {}).get("status", ""),
              "detail": (st.get("steps", {}).get(k) or {}).get("detail", ""),
              "seconds": (st.get("steps", {}).get(k) or {}).get("seconds", 0)}
             for k, _l in wp_rebuild.REBUILD_STEPS]
    new = st.get("new", {}) or {}
    old = st.get("old", {}) or {}
    scan_dir = os.path.join(job_dir, "scan-reports")
    return jsonify({"ok": True, "domain": dom, "ok_site": bool(res.get("ok")), "steps": steps,
                    "rollback": st.get("rollback") or {}, "leftovers": res.get("leftovers") or [],
                    "backups": [p for p in (old.get("backup_tar"), old.get("backup_sql")) if p],
                    "new_db": {"name": new.get("db_name", ""), "user": new.get("db_user", "")},
                    "updates": {"done": new.get("updates_done", []),
                                "undone": new.get("updates_kept_back", [])},
                    "scan_reports": sorted(os.listdir(scan_dir)) if os.path.isdir(scan_dir) else []})


def _wprebuild_conn(srv):
    return _wpmig_live_conn(srv, None, "old", "Server")[0]


def _wprebuild_purge(action, job_name, domains=None):
    """Delete the scratch (never the full backup) of a run's sites.
    Returns (removed items, errors, freed bytes)."""
    job_dir = _wprebuild_job_dir(job_name)
    sp = os.path.join(job_dir, "state.json") if job_dir else ""
    if not sp or not os.path.isfile(sp):
        raise ValueError("That run has no stored state.")
    state = wp_migrate_engine.read_json_stable(sp) or {}
    srv = _scoped_creds(state.get("server_id")) if state.get("server_id") else None
    wanted = {x.lower() for x in (domains or [])}
    removed, errors, freed = [], [], 0
    selected = [res for res in state.get("results") or []
                if not wanted or (res.get("domain") or "").lower() in wanted]
    for res in _site_action_batch(action, selected, lambda item: item.get("domain"),
                                  lambda busy: errors.append(_busy_message(busy))):
        dom = (res.get("domain") or "").lower()
        base = ((res.get("state") or {}).get("old", {}) or {}).get("rebuild_base", "")
        scratch = [i for i in (res.get("leftovers") or []) if i.get("group") == "scratch"]
        paths = [i["path"] for i in scratch]
        if (not scratch and base and res.get("cleanup_mode") != "auto"
                and not res.get("scratch_purged")):
            paths = [base]
        site_errors = 0
        for path in dict.fromkeys(paths):
            # only ever this tool's own scratch folder, never anything else
            if not (path.startswith("/home/") and "/.wprebuild-" in path):
                errors.append(f"{dom}: refusing to touch {path}")
                site_errors += 1
                continue
            if not srv:
                errors.append(f"{dom}: the server of this run is not ticked under Working Servers")
                site_errors += 1
                break
            try:
                r = _wprebuild_conn(srv)
                q = wp_migrate_engine.shq(path)
                # already gone (an earlier purge, or the run's own auto cleanup):
                # nothing to remove and nothing to report
                rc0, there, _e0 = r.run(f"test -e {q} && echo THERE", timeout=60)
                if "THERE" not in there:
                    continue
                rc, out, _e = r.run(f"du -sb {q} 2>/dev/null | cut -f1", timeout=600)
                size = int(out.strip()) if out.strip().isdigit() else 0
                r.run(f"rm -rf {q}", timeout=wp_server_migrate.LONG_OP)
                rc2, out2, _e2 = r.run(f"test -e {q} && echo STILL", timeout=60)
                if "STILL" in out2:
                    errors.append(f"{dom}: {path} could not be removed")
                    site_errors += 1
                    continue
                freed += size
                removed.append(f"{dom}: {path} ({wp_clean_engine.human(size)})")
            except Exception as e:
                errors.append(f"{dom}: {path}: {type(e).__name__}: {e}")
                site_errors += 1
        if not site_errors:
            res["leftovers"] = [i for i in (res.get("leftovers") or []) if i.get("group") != "scratch"]
            res["scratch_purged"] = True
    with _REBUILD_STATE_LOCK:
        wp_migrate_engine.atomic_write_json(sp, state)
    return removed, errors, freed


@app.route("/api/wprebuild/purge", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_purge():
    """Scratch only. The full backups have their own button and selection."""
    d = request.get_json(force=True) or {}
    job = d.get("job")
    job_dir = _wprebuild_job_dir(job)
    if job_dir and not _user_can_access_job(job_dir, current_user() or {}):
        return jsonify({"ok": False, "error": "Access denied to this run."}), 403
    if os.path.basename(str(job or "")) in _wprebuild_active_runs():
        return jsonify({"ok": False, "error": "That run is still going - purge it after it says finished."}), 409
    audit("wp_rebuild", "purge scratch started", f"{job}: {len(d.get('domains') or []) or 'all'} site(s)")
    try:
        action = _request_site_action("wp_rebuild")
        removed, errors, freed = _wprebuild_purge(action, job, d.get("domains") or [])
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    summary = (f"{len(removed)} item(s) removed, {wp_clean_engine.human(freed)} freed"
               if removed else "Nothing left to remove.")
    if errors:
        summary += f"; {len(errors)} could not be removed"
    audit("wp_rebuild", "purge scratch", f"{job}: {summary}")
    return jsonify({"ok": True, "summary": summary, "items": removed, "errors": errors,
                    "freed_h": wp_clean_engine.human(freed)})


@app.route("/api/wprebuild/delete_backups", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_delete_backups():
    """The only place a full backup is ever deleted - by a hand-picked selection."""
    d = request.get_json(force=True) or {}
    picked = d.get("items") or []
    ledger = wp_rebuild.read_backups(REBUILD_ROOT)
    u = current_user() or {}
    uname = (u.get("username") or "").strip().lower()
    removed, errors, forget = [], [], set()
    action = _request_site_action("wp_rebuild")
    selected = []
    for want in picked:
        key = (want.get("server_id"), want.get("tar"), want.get("sql"))
        entry = next((e for e in ledger if (e.get("server_id"), e.get("tar"), e.get("sql")) == key), None)
        # same rule as the list: a user only ever sees (and so may only delete) their own backups
        if entry and str(entry.get("owner") or "").lower() != uname:
            entry = None
        if not entry:
            errors.append(f"{want.get('tar') or want.get('sql')}: not in the list of backups")
            continue
        srv = _scoped_creds(entry.get("server_id"))
        if not srv:
            errors.append(f"{entry.get('domain')}: its server is not ticked under Working Servers")
            continue
        selected.append((key, entry, srv))
    for key, entry, srv in _site_action_batch(action, selected, lambda item: item[1].get("domain"),
                                              lambda busy: errors.append(_busy_message(busy))):
        user = entry.get("user") or ""
        files = [p for p in (entry.get("tar"), entry.get("sql")) if p]
        ok = True
        for p in files:
            # a backup file in that account's home folder and nothing else
            if not (user and p.startswith(f"/home/{user}/") and p.count("/") == 3
                    and (p.endswith(".tar.gz") or p.endswith(".sql"))):
                errors.append(f"{entry.get('domain')}: refusing to touch {p}")
                ok = False
                continue
            try:
                r = _wprebuild_conn(srv)
                q = wp_migrate_engine.shq(p)
                r.run(f"rm -f {q}", timeout=wp_server_migrate.LONG_OP)
                rc, out, _e = r.run(f"test -e {q} && echo STILL", timeout=60)
                if "STILL" in out:
                    errors.append(f"{entry.get('domain')}: {p} is still there")
                    ok = False
            except Exception as e:
                errors.append(f"{entry.get('domain')}: {type(e).__name__}: {e}")
                ok = False
        if ok:
            forget.add(key)
            removed.append(f"{entry.get('domain')}: {', '.join(os.path.basename(p) for p in files)}")
    if forget:
        wp_rebuild.remove_backups(REBUILD_ROOT, forget)
    audit("wp_rebuild", "delete backups", "; ".join(removed)[:300] or "nothing removed")
    return jsonify({"ok": True, "removed": removed, "errors": errors})


@app.route("/api/wprebuild/delete_job", methods=["POST"])
@tool_required("wp_rebuild")
def api_wprebuild_delete_job():
    """Delete stored reports. The scratch of those runs is purged first, and
    if that does not finish the reports stay. Full backups are never touched."""
    import shutil as _shutil
    d = request.get_json(force=True) or {}
    jobs = d.get("jobs") or ([d.get("job")] if d.get("job") else [])
    if not jobs:
        return jsonify({"ok": False, "error": "No run selected."}), 400
    u = current_user() or {}
    denied = [n for n in jobs if _wprebuild_job_dir(n) and not _user_can_access_job(_wprebuild_job_dir(n), u)]
    if denied:
        return jsonify({"ok": False, "error": "Access denied to this run."}), 403
    active = _wprebuild_active_runs()
    busy = [n for n in jobs if os.path.basename(str(n)) in active]
    if busy:
        return jsonify({"ok": False, "busy": busy,
                        "error": "That run is still going - delete its reports after it says finished."}), 409
    purged, failed = [], []
    action = _request_site_action("wp_rebuild")
    for name in jobs:
        try:
            removed, errors, _freed = _wprebuild_purge(action, name)
        except ValueError:
            removed, errors = [], []              # no state file: nothing to purge
        if errors:
            failed.append({"job": name, "errors": errors[:5]})
        else:
            purged.extend(removed)
    if failed:
        return jsonify({"ok": False, "purge_failed": failed,
                        "error": "The purge did not finish, so the reports were kept: "
                                 + "; ".join(e for f in failed for e in f["errors"][:2])}), 409
    removed_jobs = []
    for name in jobs:
        path = _wprebuild_job_dir(name)
        if path:
            _shutil.rmtree(path, ignore_errors=True)
            removed_jobs.append(os.path.basename(path))
    audit("wp_rebuild", "delete run data", ", ".join(removed_jobs)[:200])
    return jsonify({"ok": True, "removed": removed_jobs, "purged": purged})



# ------------------------------------------------------------------------------------------------
# Update Center - schedules that live on the servers (see update_center_engine.py)
# ------------------------------------------------------------------------------------------------
import update_center_engine as uce
import mail_relay


def _uc_user():
    u = current_user() or {}
    return {"username": u.get("username", ""), "role": u.get("role", "user")}

def _uc_pick_server(sid):
    """A server the user may start work on: ticked under Working Servers, with SSH set up."""
    srv = _scoped_creds(sid)
    if not srv:
        raise uce.UCError("That server is not ticked under Working Servers (sidebar), or it is not configured.")
    if not srv.get("ssh_enabled") or not srv.get("ssh_priv_key"):
        raise uce.UCError("SSH key login is not set up for %s (WHM Server Settings)." % srv.get("name"))
    return srv

def _uc_server_of(sched):
    """The server a schedule already lives on (it can be managed even when the server is no longer ticked)."""
    srv = _server_creds_by_id(sched["server_id"])
    if not srv or not srv.get("ssh_priv_key"):
        raise uce.UCError("The server of this schedule is no longer configured with SSH.")
    return srv

def _uc_guard(fn):
    @functools.wraps(fn)
    def wrap(*a, **k):
        try:
            return fn(*a, **k)
        except uce.UCError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        except Exception as e:      # noqa
            return jsonify({"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}), 500
    return wrap

# What an action is doing right now, for the page: the request that starts it (start / check / schedule) takes a while
# (SSH, copying files), so the page sends an op_id, asks /api/uc/op/<op_id> every second meanwhile and shows the steps.
_UC_OPS = {}
_UC_OPS_LOCK = threading.Lock()
_UC_OP_RE = re.compile(r"^[a-z0-9]{8,32}$")

def _uc_op_open(d, owner, total):
    op_id = d.get("op_id")
    if not isinstance(op_id, str) or not _UC_OP_RE.match(op_id):
        return None
    now = time.time()
    with _UC_OPS_LOCK:
        for k in [k for k, v in _UC_OPS.items() if now - v["t"] > 1800]:
            del _UC_OPS[k]
        _UC_OPS[op_id] = {"owner": owner, "lines": [], "pct": 0, "done": False, "t": now,
                          "total": max(1, total), "index": 0, "work": work_progress.WorkTracker("updates_request")}
        _UC_OPS[op_id]["work"].plan(str(i) for i in range(max(1, total)))
    return op_id

def _uc_op_on(op_id, name):
    """Hand the engine a callback for the current server (this thread only)."""
    if not op_id:
        return
    def cb(text, pct, level="INFO"):
        with _UC_OPS_LOCK:
            op = _UC_OPS.get(op_id)
            if not op:
                return
            if pct is not None:
                op["pct"] = max(op["pct"], int(round((op["index"] + pct / 100.0) / op["total"] * 100)))
            op["lines"].append({"t": time.time(), "level": level, "msg": "%s: %s" % (name, text)})
            op["work"].activity("%s: %s" % (name, text))
            op["t"] = time.time()
    with _UC_OPS_LOCK:
        op = _UC_OPS.get(op_id)
        cb.work = op["work"] if op else None
        if op and cb.work.overall:
            cb.work.overall.start((str(op["index"]), "work"))
    uce.set_progress(cb)

def _uc_op_next(op_id):
    if op_id:
        uce.set_progress(None)
        with _UC_OPS_LOCK:
            if op_id in _UC_OPS:
                op = _UC_OPS[op_id]
                op["work"].overall.end((str(op["index"]), "work"))
                _UC_OPS[op_id]["index"] += 1
                _UC_OPS[op_id]["pct"] = max(_UC_OPS[op_id]["pct"], int(round(_UC_OPS[op_id]["index"] / _UC_OPS[op_id]["total"] * 100)))

def _uc_op_close(op_id):
    if op_id:
        uce.set_progress(None)
        with _UC_OPS_LOCK:
            if op_id in _UC_OPS:
                _UC_OPS[op_id]["work"].finish("finished")
                _UC_OPS[op_id]["done"] = True
                _UC_OPS[op_id]["pct"] = 100

@app.route("/api/uc/op/<op_id>")
@tool_required("updates")
@_uc_guard
def api_uc_op(op_id):
    try:
        start = max(0, int(request.args.get("from") or 0))
    except ValueError:
        start = 0
    with _UC_OPS_LOCK:
        op = _UC_OPS.get(op_id)
        if not op or op["owner"] != _uc_user()["username"]:
            return jsonify({"ok": True, "known": False, "lines": [], "next": 0, "pct": 0, "done": True})
        return jsonify({"ok": True, "known": True, "lines": op["lines"][start:], "next": len(op["lines"]),
                        "pct": op["pct"], "done": op["done"], "progress": op["work"].snapshot()})

def _uc_sites_for(domains):
    """The page sends a list of picked domains for a server, or nothing (= every site on it)."""
    if isinstance(domains, list) and domains:
        return uce.clean_sites({"mode": "domains", "domains": domains})
    return {"mode": "all"}

def _uc_sites_text(sites):
    if sites and sites.get("mode") == "domains":
        d = sites["domains"]
        return " - %d site(s): %s%s" % (len(d), ", ".join(d[:5]), " ..." if len(d) > 5 else "")
    return " - all sites"

def _uc_ref(sid):
    """Tail added to an Update Center log line so the Activity Logs popup can open that schedule's run summary."""
    return " [ref uc:%s]" % sid

def _uc_public(row):
    """What the page needs of a schedule."""
    keep = ("id", "owner", "batch_id", "server_id", "server_name", "kind", "tz", "local_date", "local_time", "weekdays", "next_run",
            "status", "options", "created_at", "last_status", "last_run_id", "last_finished", "last_summary", "reboot_status",
            "summary_hidden")
    out = {k: row.get(k) for k in keep}
    out["sites"] = row.get("sites") or {}
    out["zips"] = [{k: z.get(k) for k in ("file", "type", "slug", "name", "version", "used")} for z in (row.get("zips") or [])]
    return out

def _uc_overview(user):
    srv = []
    ticked = set(_active_ids())
    for s in _all_whm_servers():
        if s.get("host"):
            srv.append({"id": s.get("id"), "name": s.get("name", s.get("host")), "host": s.get("host"),
                        "ssh_ok": bool(s.get("ssh_enabled") and s.get("ssh_priv_key")), "ticked": s.get("id") in ticked})
    return {"ok": True, "now": int(time.time()), "servers": srv,
            "schedules": [_uc_public(r) for r in uce.list_schedules(user)], "is_admin": user["role"] == "admin"}

@app.route("/api/uc/overview")
@tool_required("updates")
@_uc_guard
def api_uc_overview():
    return jsonify(_uc_overview(_uc_user()))

@app.route("/api/uc/upload", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_upload():
    u = _uc_user()
    out, errors = [], []
    for f in request.files.getlist("file"):
        try:
            m = uce.save_upload(u["username"], f.filename, f.read(), keep=request.form.get("keep") == "1")
            out.append({k: m.get(k) for k in ("id", "file", "type", "slug", "name", "version", "size", "hits", "blocked", "allowed")})
        except uce.UCError as e:
            errors.append(str(e))
    if out:
        audit("updates", "upload zip", ", ".join("%s %s" % (m["slug"], m["version"]) for m in out)[:300])
    return jsonify({"ok": bool(out) or not errors, "files": out, "errors": errors})

@app.route("/api/uc/uploads")
@tool_required("updates")
@_uc_guard
def api_uc_uploads():
    """The zips this user keeps in the Install dialog (they stay after an install until removed)."""
    return jsonify({"ok": True, "files": uce.list_uploads(_uc_user()["username"], request.args.get("kind"))})

@app.route("/api/uc/upload/<zid>/allow", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_upload_allow(zid):
    m = uce.allow_upload(_uc_user()["username"], zid)
    audit("updates", "allow flagged zip", "%s %s" % (m["slug"], m["version"]))
    return jsonify({"ok": True})

@app.route("/api/uc/upload/<zid>", methods=["DELETE"])
@tool_required("updates")
@_uc_guard
def api_uc_upload_drop(zid):
    u = _uc_user()
    meta = uce._upload_meta(zid, u["username"])
    cleaned, notes = uce.purge_from_servers(u, meta, _uc_server_of)       # the copies on the servers go too
    uce.drop_upload(u["username"], zid)
    if cleaned:
        audit("updates", "remove zip", "%s %s, deleted from %d server(s)" % (meta.get("slug"), meta.get("version"), cleaned))
    return jsonify({"ok": True, "servers_cleaned": cleaned, "notes": notes})

@app.route("/api/uc/schedule", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_schedule():
    """One schedule per server row. Several rows = a batch (different times, or the same time for all)."""
    d = request.get_json(force=True) or {}
    u = _uc_user()
    items = d.get("items") or []
    if not isinstance(items, list) or not items:
        raise uce.UCError("pick at least one server")
    zip_ids = [z for z in (d.get("zip_ids") or []) if isinstance(z, str)]
    batch = uuid.uuid4().hex[:12] if len(items) > 1 else ""
    results = []
    op = _uc_op_open(d, u["username"], len(items))
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            srv = _uc_pick_server(it.get("server_id"))
            _uc_op_on(op, srv["name"])
            spec = {"kind": it.get("kind"), "tz": it.get("tz") or "Asia/Karachi", "local_date": it.get("local_date") or "",
                    "local_time": it.get("local_time") or "", "weekdays": it.get("weekdays") or [], "recurring": bool(it.get("recurring", True))}
            sites = _uc_sites_for(it.get("domains"))
            sid = uce.create_schedule(u, srv, spec, d.get("options"), sites, zip_ids, batch, release=False)
            audit("updates", "create schedule", "%s: %s %s %s (%s)%s" % (srv["name"], spec["kind"], spec["local_date"] or ",".join(str(x) for x in spec["weekdays"]), spec["local_time"], spec["tz"],
                                                                         _uc_sites_text(sites)) + _uc_ref(sid))
            results.append({"server_id": it.get("server_id"), "ok": True, "id": sid})
        except uce.UCError as e:
            results.append({"server_id": it.get("server_id"), "ok": False, "error": str(e)})
        except Exception as e:      # noqa
            results.append({"server_id": it.get("server_id"), "ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:160])})
        finally:
            _uc_op_next(op)
    if results and all(r["ok"] for r in results):
        uce.release_uploads(zip_ids)
    _uc_op_close(op)
    return jsonify({"ok": any(r["ok"] for r in results), "results": results, "overview": _uc_overview(u)})

def _uc_owned(sid):
    s = uce.visible(_uc_user(), sid)
    if not s:
        raise uce.UCError("schedule not found")
    return s

@app.route("/api/uc/schedule/<sid>/reschedule", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_reschedule(sid):
    d = request.get_json(force=True) or {}
    s = _uc_owned(sid)
    spec = {k: d[k] for k in ("kind", "tz", "local_date", "local_time", "weekdays", "recurring") if k in d}
    add = [z for z in (d.get("add_zip_ids") or []) if isinstance(z, str)]
    nxt = uce.reschedule(_uc_user(), _uc_server_of(s), sid, spec or None, d.get("options"), uce.clean_sites(d.get("sites")), add)
    audit("updates", "reschedule", "%s: %s %s (%s) -> %s %s (%s)" % (
        s["server_name"], s["local_date"], s["local_time"], s["tz"],
        spec.get("local_date", s["local_date"]), spec.get("local_time", s["local_time"]), spec.get("tz", s["tz"])) + _uc_ref(sid))
    return jsonify({"ok": True, "next_run": nxt, "overview": _uc_overview(_uc_user())})

@app.route("/api/uc/schedule/<sid>/cancel", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_cancel(sid):
    s = _uc_owned(sid)
    uce.cancel(_uc_user(), _uc_server_of(s), sid)
    audit("updates", "cancel schedule", s["server_name"] + _uc_ref(sid))
    return jsonify({"ok": True, "overview": _uc_overview(_uc_user())})

@app.route("/api/uc/schedule/<sid>/run_now", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_run_now(sid):
    s = _uc_owned(sid)
    uce.run_now(_uc_user(), _uc_server_of(s), sid)
    audit("updates", "run now", s["server_name"] + _uc_ref(sid))
    return jsonify({"ok": True, "overview": _uc_overview(_uc_user())})

@app.route("/api/uc/schedule/<sid>/reboot", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_reboot(sid):
    """'Reboot Server & LiteSpeed' - graceful, in about a minute; every site on that server is down for a moment."""
    s = _uc_owned(sid)
    uce.reboot_now(_uc_user(), _uc_server_of(s), sid)
    audit("updates", "reboot server", s["server_name"] + _uc_ref(sid))
    return jsonify({"ok": True, "overview": _uc_overview(_uc_user())})

@app.route("/api/uc/schedule/<sid>/trash_zips", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_trash_zips(sid):
    s = _uc_owned(sid)
    uce.trash_zips(_uc_user(), _uc_server_of(s), sid)
    audit("updates", "trash zips", s["server_name"] + _uc_ref(sid))
    return jsonify({"ok": True, "overview": _uc_overview(_uc_user())})

@app.route("/api/uc/schedule/<sid>", methods=["DELETE"])
@tool_required("updates")
@_uc_guard
def api_uc_delete(sid):
    s = _uc_owned(sid)
    uce.delete(_uc_user(), _uc_server_of(s), sid)
    audit("updates", "delete schedule", s["server_name"] + _uc_ref(sid))
    return jsonify({"ok": True, "overview": _uc_overview(_uc_user())})

@app.route("/api/uc/instant", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_instant():
    """Run now on the chosen servers (dry=true only checks what is available)."""
    d = request.get_json(force=True) or {}
    u = _uc_user()
    ids = [x for x in (d.get("server_ids") or []) if isinstance(x, str)]
    if not ids:
        raise uce.UCError("pick at least one server")
    zip_ids = [z for z in (d.get("zip_ids") or []) if isinstance(z, str)]
    dry = bool(d.get("dry"))
    results = []
    op = _uc_op_open(d, u["username"], len(ids))
    for sid in ids:
        try:
            srv = _uc_pick_server(sid)
            _uc_op_on(op, srv["name"])
            sites = _uc_sites_for((d.get("site_domains") or {}).get(sid) if isinstance(d.get("site_domains"), dict) else None)
            rid = uce.start_instant(u, srv, d.get("options"), sites, zip_ids, dry, release=False)
            audit("updates", "check updates" if dry else "update now", srv["name"] + _uc_sites_text(sites) + _uc_ref(rid))
            results.append({"server_id": sid, "ok": True, "id": rid})
        except uce.UCError as e:
            results.append({"server_id": sid, "ok": False, "error": str(e)})
        except Exception as e:      # noqa
            results.append({"server_id": sid, "ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:160])})
        finally:
            _uc_op_next(op)
    uce.release_uploads(zip_ids)
    _uc_op_close(op)
    return jsonify({"ok": any(r["ok"] for r in results), "results": results, "overview": _uc_overview(u)})

@app.route("/api/uc/refresh", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_refresh():
    """Pull finished runs from the servers of the schedules this user may see, then answer with the fresh list."""
    u = _uc_user()
    mine = uce.list_schedules(u)
    by_server = {}
    for s in mine:
        by_server.setdefault(s["server_id"], []).append(s)
    got, errors = 0, []
    for sid, rows in by_server.items():
        try:
            got += uce.pull_results(_uc_server_of(rows[0]), {x["id"] for x in rows})
        except Exception as e:      # noqa
            errors.append("%s: %s" % (rows[0]["server_name"], str(e)[:120]))
    ov = _uc_overview(u)
    ov["new_runs"], ov["errors"] = got, errors
    return jsonify(ov)

@app.route("/api/uc/progress/<sid>")
@tool_required("updates")
@_uc_guard
def api_uc_progress(sid):
    s = _uc_owned(sid)
    return jsonify({"ok": True, "progress": uce.live_progress(_uc_server_of(s), sid)})

@app.route("/api/uc/log/<sid>")
@tool_required("updates")
@_uc_guard
def api_uc_log(sid):
    """New console lines of a run (the page asks every few seconds while it works)."""
    s = _uc_owned(sid)
    return jsonify(dict(uce.read_log(_uc_server_of(s), sid, request.args.get("offset") or 0, request.args.get("run") or ""), ok=True))

@app.route("/api/uc/clear", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_clear():
    """'Clear Summary': finished results leave this user's list; pending / running schedules stay."""
    u = _uc_user()
    n = uce.clear_finished(u)
    audit("updates", "clear summary", "%d finished result(s) cleared from the list" % n)
    return jsonify({"ok": True, "cleared": n, "overview": _uc_overview(u)})

@app.route("/api/uc/runs")
@tool_required("updates")
@_uc_guard
def api_uc_runs():
    return jsonify({"ok": True, "runs": uce.list_runs(_uc_user(), request.args.get("schedule") or None)})

@app.route("/api/uc/run/<path:run_id>")
@tool_required("updates")
@_uc_guard
def api_uc_run(run_id):
    r = uce.get_run(_uc_user(), run_id)
    if not r:
        return jsonify({"ok": False, "error": "Run not found."}), 404
    return jsonify({"ok": True, "run": r})

@app.route("/api/uc/wporg/search")
@tool_required("updates")
@_uc_guard
def api_uc_wporg_search():
    return jsonify(dict(uce.wporg_search(request.args.get("kind"), request.args.get("q"), request.args.get("page") or 1), ok=True))

@app.route("/api/uc/ops", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_ops():
    """Bulk install / activate / deactivate / uninstall of plugins or themes on the sites ticked in the Available updates list."""
    d = request.get_json(force=True) or {}
    u = _uc_user()
    srv = _uc_pick_server(d.get("server_id"))
    zip_ids = [z for z in (d.get("zip_ids") or []) if isinstance(z, str)]
    doms = [x for x in (d.get("domains") or []) if isinstance(x, str)][:500]
    ops = d.get("ops") or {}
    op = _uc_op_open(d, u["username"], 1)
    _uc_op_on(op, srv["name"])
    try:
        sid = uce.start_ops(u, srv, doms, ops, zip_ids, d.get("options"), release=False)
    finally:
        _uc_op_next(op)
        _uc_op_close(op)
    uce.release_uploads(zip_ids)
    audit("updates", "bulk %s %s" % (ops.get("action"), ops.get("kind")), "%s: %s on %d site(s): %s" % (
        srv["name"], ", ".join(str((i or {}).get("slug")) for i in (ops.get("items") or []))[:120], len(doms),
        ", ".join(doms[:8]) + (" +%d more" % (len(doms) - 8) if len(doms) > 8 else "")) + _uc_ref(sid))
    return jsonify({"ok": True, "id": sid, "overview": _uc_overview(u)})

@app.route("/api/uc/test_email", methods=["POST"])
@tool_required("updates")
@_uc_guard
def api_uc_test_email():
    d = request.get_json(force=True) or {}
    if mail_relay.is_configured() and not d.get("server_id"):       # the relay needs no server to send from
        srv = {"name": "Update Center"}
    else:
        srv = _uc_pick_server(d.get("server_id"))
    res = uce.email_test(srv, d.get("to"))
    audit("updates", "test email", "%s -> %s: %s" % (srv["name"], str(d.get("to"))[:80], res))
    return jsonify({"ok": res == "sent", "result": res})


@app.route("/api/uc/mail_relay")
@tool_required("updates")
def api_uc_mail_relay_get():
    data = mail_relay.public_settings()
    if not is_admin():
        data = {"configured": data["configured"]}
    return jsonify({"ok": True, "relay": data, "is_admin": is_admin()})


@app.route("/api/uc/mail_relay", methods=["POST"])
@admin_required
def api_uc_mail_relay_save():
    d = request.get_json(force=True) or {}
    try:
        data = mail_relay.save(d)
    except mail_relay.RelayError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    audit("updates", "email relay " + ("removed" if d.get("clear") else "saved"),
          "" if d.get("clear") else "%s:%s as %s" % (data.get("host"), data.get("port"), data.get("from_email")))
    return jsonify({"ok": True, "relay": data})


UC_MAIL_WATCH_SECONDS = 120


def _uc_mail_watch_once():
    """Read back the runs that have a result email waiting, so the email goes out when the run ends,
    not only when somebody presses Refresh on the page."""
    by_server = {}
    for s in uce.due_for_mail():
        by_server.setdefault(s["server_id"], []).append(s)
    for rows in by_server.values():
        try:
            uce.pull_results(_uc_server_of(rows[0]), {x["id"] for x in rows})
        except Exception as e:      # noqa - one unreachable server must not stop the others
            print("[uc-mail] %s: %s" % (rows[0].get("server_name"), str(e)[:200]), flush=True)


def _uc_mail_watcher():
    while True:
        time.sleep(UC_MAIL_WATCH_SECONDS)
        try:
            _uc_mail_watch_once()
        except Exception as e:      # noqa
            print("[uc-mail] watch failed: %s" % str(e)[:200], flush=True)


threading.Thread(target=_uc_mail_watcher, name="uc-mail-watch", daemon=True).start()


def _uc_claim_watcher():
    upgraded = set()

    def poll(sid):
        try:
            server = _uc_server_of({"server_id": sid})
            uce.poll_site_claim(server, _admit_uc_claim, _release_uc_claim, sid not in upgraded, release_sites=_release_uc_sites)
            return sid
        except Exception as exc:
            app.logger.warning("Update Center site claim poll failed for server %s: %s", sid, type(exc).__name__)
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        while True:
            try:
                with _jobs_lock:
                    server_ids = set(_remote_claims())
                server_ids.update(uce.pending_site_claim_servers())
                for sid in pool.map(poll, server_ids):
                    if sid and sid not in upgraded:
                        upgraded.add(sid)
                        print(f"[uc-site-claims] verified runner {uce.RUNNER_VERSION_LOCAL} on server {sid}", flush=True)
            except Exception:
                app.logger.exception("Update Center site claim watcher failed")
            time.sleep(5)


# License Manager (tool id "licences"): reseller licences, renewals, balance and invoices. Its data lives in
# "Licence Data/license_manager.sqlite", separate from the WHM server rows.
import rc_routes
import rc_licences
rc_routes.register(app, _all_whm_servers, current_user, tool_required, admin_required, audit)
if os.environ.get("LICENCE_MONITOR", "1") != "0":
    rc_licences.start(_all_whm_servers)


# Server Terminal (tool id "terminal"): a root shell on a saved server over its SSH key, in the browser. Every
# command and its output is kept in "Terminal Data/terminal.sqlite" and named in the Activity Logs.
import term_routes
import term_store
term_routes.register(app, _all_whm_servers, current_user, tool_required, audit, auth.log_action,
                     get_active_ids=_active_ids,   # only the user's Working Servers are offered
                     verify_login=lambda u, pw: auth.verify(u, pw)[0] == "ok")
try:
    term_store.close_all_open("Closed: the app was restarted.")
except Exception:      # noqa - a missing or locked log file must not stop the app
    app.logger.exception("Server Terminal log could not be opened")


def main():
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5005"))
    threading.Thread(target=_uc_claim_watcher, name="uc-site-claims", daemon=True).start()
    print("=" * 62)
    print("  HostPilot - Web Edition")
    print(f"  Open your browser at:  http://{host}:{port}")
    print("  Press CTRL+C to stop the server.")
    print("=" * 62)
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=WEB_THREADS)
    except ImportError:
        app.run(host=host, port=port, debug=False, threaded=True)

if __name__ == "__main__":
    main()
