import json
import ssl
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

def normalize_domain(d):
    d = (d or "").strip().lower()
    if "://" in d:
        d = d.split("://", 1)[1]
    return d.split("/")[0].split(":")[0].strip()

def list_accounts(host, token, port=2087):
    url = f"https://{host}:{port}/json-api/listaccts?api.version=1"
    req = urllib.request.Request(url, headers={"Authorization": f"whm root:{token.strip()}"})
    with urllib.request.urlopen(req, context=ctx, timeout=45) as resp:
        data = json.loads(resp.read().decode())
    out = []
    for a in data.get("data", {}).get("acct", []):
        user = a.get("user")
        if not user:
            continue
        dom = (a.get("domain") or "").strip().lower()
        suspended = str(a.get("suspended", "0")).lower() in ("1", "true", "yes")
        out.append({
            "user": user,
            "domain": dom,
            "suspended": suspended,
            "reason": (a.get("suspendreason") or "").strip(),
        })
    return out

def scan_accounts(host, token, sites=None, port=2087, log_cb=None, row_cb=None, progress_cb=None):
    def log(msg, level="INFO"):
        (log_cb or (lambda m, l="INFO": print(m)))(msg, level)

    if not host or not token:
        return {"rows": [], "error": "WHM server host/token not configured."}

    log("Fetching cPanel accounts from the active WHM server...", "INFO")
    try:
        accounts = list_accounts(host, token, port=port)
    except Exception as e:
        return {"rows": [], "error": f"Could not list accounts from WHM: {e}"}

    if sites:
        wanted = set(normalize_domain(s) for s in sites if s and s.strip())
        accounts = [a for a in accounts if a["domain"] in wanted or a["user"].lower() in wanted]
        if not accounts:
            return {"rows": [], "error": "None of the pasted accounts were found on this server."}

    accounts.sort(key=lambda a: (a["domain"] or a["user"]))
    total = len(accounts)
    if progress_cb:
        progress_cb(0, total)

    rows = []
    active = suspended = 0
    for i, a in enumerate(accounts, 1):
        is_susp = a["suspended"]
        if is_susp:
            suspended += 1
        else:
            active += 1
        row = {
            "domain": a["domain"] or a["user"],
            "user": a["user"],
            "state": "SUSPENDED" if is_susp else "ACTIVE",
            "reason": a["reason"],
        }
        rows.append(row)
        if row_cb:
            row_cb(row)
        if progress_cb:
            progress_cb(i, total)
    log(f"Scan complete: {active} active, {suspended} suspended ({len(rows)} total).", "INFO")
    return {"rows": rows, "active": active, "suspended": suspended, "total": len(rows)}

def set_suspension(host, port, token, user, suspend, reason=""):
    if suspend:
        func = "suspendacct"
        params = {"user": user, "reason": reason or "Suspended via HostPilot"}
    else:
        func = "unsuspendacct"
        params = {"user": user}
    url = f"https://{host}:{port}/json-api/{func}?api.version=1&{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Authorization": f"whm root:{token}"})
    try:
        with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
            res = json.loads(r.read().decode())
        meta = res.get("metadata", {}) if isinstance(res, dict) else {}
        if str(meta.get("result")) == "1":
            return True, meta.get("reason", "OK")
        return False, meta.get("reason", "WHM reported a failure.")
    except Exception as e:
        return False, str(e)

def apply_suspension(host, token, suspend, targets, reason="", port=2087, log_cb=None, row_cb=None, progress_cb=None, site_done=None):
    def log(msg, level="INFO"):
        (log_cb or (lambda m, l="INFO": print(m)))(msg, level)

    want = "SUSPENDED" if suspend else "ACTIVE"
    verb = "Suspending" if suspend else "Unsuspending"
    total = len(targets)
    log(f"{verb} {total} account(s)...", "INFO")
    if progress_cb:
        progress_cb(0, total)

    def apply_one(t):
        domain, user = t.get("domain"), t.get("user")
        ok, detail = set_suspension(host, port, token, user, suspend, reason)
        return {
            "domain": domain or user,
            "user": user,
            "status": "SUCCESS" if ok else "FAILED",
            "state": want if ok else "-",
            "detail": (f"Account {'suspended' if suspend else 'unsuspended'}." if ok else detail),
        }

    results = []
    done = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(apply_one, t): t for t in targets}
        for fut in as_completed(futs):
            r = fut.result()
            if site_done:
                site_done(futs[fut])
            results.append(r)
            if row_cb:
                row_cb(r)
            done += 1
            if progress_cb:
                progress_cb(done, total)
            log(f"[{r['domain']}] {'suspend' if suspend else 'unsuspend'}: {'OK' if r['status'] == 'SUCCESS' else 'FAILED - ' + r['detail']}",
                "SUCCESS" if r["status"] == "SUCCESS" else "ERROR")

    ok = sum(1 for r in results if r["status"] == "SUCCESS")
    fail = len(results) - ok
    log(f"Done. {ok} {want.lower()}, {fail} failed.", "INFO")
    return {"results": results, "ok": ok, "fail": fail, "total": len(results)}


PROTECTED_USERS = {"root", "nobody", "cpanel", "cpanelphpmyadmin", "cpanellogin", "cpanelroundcube", "cpses", "mailman", "dovecot", "mysql", "postgres", "named", "apache", "nginx", "lsadm", "wheel"}

def terminate_account(host, port, token, user):
    """WHM removeacct: deletes the account with its files, databases, mail and DNS zone.  Cannot be undone."""
    url = f"https://{host}:{port}/json-api/removeacct?api.version=1&{urllib.parse.urlencode({'user': user})}"
    req = urllib.request.Request(url, headers={"Authorization": f"whm root:{token}"})
    try:
        with urllib.request.urlopen(req, timeout=300, context=ctx) as r:
            res = json.loads(r.read().decode())
        meta = res.get("metadata", {}) if isinstance(res, dict) else {}
        if str(meta.get("result")) == "1":
            return True, "Account terminated."
        return False, meta.get("reason", "WHM reported a failure.")
    except Exception as e:
        return False, str(e)

def terminate_accounts(host, token, targets, port=2087, log_cb=None, row_cb=None, progress_cb=None, site_done=None):
    """Each target is {domain, user}.  The pair is checked against the server's own account list first, so a wrong or stale
    row can never remove another account."""
    def log(msg, level="INFO"):
        (log_cb or (lambda m, l="INFO": print(m)))(msg, level)

    total = len(targets)
    log(f"Terminating {total} account(s)...", "INFO")
    if progress_cb:
        progress_cb(0, total)
    try:
        known = {a["user"]: a for a in list_accounts(host, token, port=port)}
    except Exception as e:
        known, why = None, f"Could not list accounts from WHM: {e}"

    results = []
    for i, t in enumerate(targets, 1):
        domain, user = (t.get("domain") or "").strip().lower(), (t.get("user") or "").strip()
        if known is None:
            ok, detail = False, why
        elif user.lower() in PROTECTED_USERS:
            ok, detail = False, f"'{user}' is a system account and is never terminated."
        elif user not in known:
            ok, detail = False, "This account is not on the server (any more)."
        elif domain and known[user]["domain"] and known[user]["domain"] != domain:
            ok, detail = False, f"The account '{user}' belongs to {known[user]['domain']}, not {domain}. Scan again."
        else:
            ok, detail = terminate_account(host, port, token, user)
        r = {"domain": domain or user, "user": user, "status": "SUCCESS" if ok else "FAILED",
             "state": "TERMINATED" if ok else "-", "detail": detail}
        if site_done:
            site_done(t)
        results.append(r)
        if row_cb:
            row_cb(r)
        if progress_cb:
            progress_cb(i, total)
        log(f"[{r['domain']}] terminate: {'OK' if ok else 'FAILED - ' + detail}", "SUCCESS" if ok else "ERROR")
    ok_n = sum(1 for r in results if r["status"] == "SUCCESS")
    log(f"Done. {ok_n} terminated, {len(results) - ok_n} failed.", "INFO")
    return {"results": results, "ok": ok_n, "fail": len(results) - ok_n, "total": len(results)}
