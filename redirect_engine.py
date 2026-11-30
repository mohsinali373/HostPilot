import json
import ssl
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import whm_domains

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

def list_accounts(host, token, skip_suspended=True):
    url = f"https://{host}:2087/json-api/listaccts?api.version=1"
    req = urllib.request.Request(url, headers={"Authorization": f"whm root:{token.strip()}"})
    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
        data = json.loads(resp.read().decode())
    out = []
    for a in data.get("data", {}).get("acct", []):
        if skip_suspended and str(a.get("suspended", "0")) == "1":
            continue
        dom = (a.get("domain") or "").strip().lower()
        if a.get("user") and dom:
            out.append({"user": a.get("user"), "domain": dom})
    return out

def _call_cpanel_uapi(host, port, token, user, module, func, params=None, timeout=15):
    query = ""
    if params:
        query = "&" + urllib.parse.urlencode(params)
    url = (f"https://{host}:{port}/json-api/cpanel?cpanel_jsonapi_user={urllib.parse.quote(user)}"
           f"&cpanel_jsonapi_apiversion=3&cpanel_jsonapi_module={urllib.parse.quote(module)}"
           f"&cpanel_jsonapi_func={urllib.parse.quote(func)}{query}")
    req = urllib.request.Request(url, headers={"Authorization": f"whm root:{token.strip()}"})
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
        return json.loads(resp.read().decode())

def _fetch_user_domains_info(host, port, token, user):
    """
    Queries cPanel DomainInfo::domains_data with return_https_redirects_status=1
    Returns dict: { domain: { 'ssl_redirect': bool, 'type': str, 'subdomain': str } }
    """
    try:
        res = _call_cpanel_uapi(host, port, token, user, "DomainInfo", "domains_data",
                                {"return_https_redirects_status": 1, "format": "list"}, timeout=15)
        domains_map = {}
        data = res.get("result", {}).get("data", []) or []
        for item in data:
            dom = (item.get("domain") or "").strip().lower()
            if not dom:
                continue
            raw_red = item.get("ssl_redirect")
            is_on = str(raw_red or "").strip().lower() in ("1", "true", "yes", "on")
            domains_map[dom] = {
                "domain": dom,
                "user": user,
                "ssl_redirect": is_on,
                "type": (item.get("type") or "main_domain").lower(),
                "subdomain": (item.get("subdomain") or "").strip().lower()
            }
        return domains_map
    except Exception as e:
        return {"_error": str(e)}

def _detect_state_fallback(host, domain, timeout=6):
    for target, headers in [(f"http://{host}/", {"Host": domain}), (f"http://{domain}/", {})]:
        try:
            r = requests.get(target, headers=headers, allow_redirects=False, timeout=timeout)
            loc = (r.headers.get("Location") or "").lower()
            if r.status_code in (301, 302, 307, 308) and loc.startswith("https://"):
                return "ON"
            if r.status_code < 400 or r.status_code in (403, 404):
                return "OFF"
        except Exception:
            continue
    return "UNKNOWN"

def scan_redirects(host, token, sites=None, port=2087, log_cb=None, row_cb=None, progress_cb=None):
    def log(msg, level="INFO"):
        (log_cb or (lambda m, l="INFO": print(m)))(msg, level)

    if not host or not token:
        return {"rows": [], "error": "WHM server host/token not configured."}
    try:
        accounts = whm_domains.get_all_domains(host, token, port=port, skip_suspended=True)
    except Exception as e:
        return {"rows": [], "error": f"Could not list accounts from WHM: {e}"}

    if sites:
        wanted = set(normalize_domain(s) for s in sites if s and s.strip())
        accounts = [a for a in accounts if a["domain"] in wanted]
        if not accounts:
            return {"rows": [], "error": "None of the pasted sites were found on this server."}

    total = len(accounts)
    log(f"Scanning server-side HTTPS redirect status for {total} site(s) via cPanel...", "INFO")
    if progress_cb:
        progress_cb(0, total)

    # Group domains by cPanel user to minimize API calls and maximize speed
    by_user = {}
    for a in accounts:
        by_user.setdefault(a["user"], []).append(a)

    user_data_cache = {}

    def fetch_user(u):
        return u, _fetch_user_domains_info(host, port, token, u)

    done = 0
    rows = []
    # Query all users in parallel
    workers = min(16, max(4, len(by_user)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch_user, u): u for u in by_user}
        for fut in as_completed(futs):
            u, dmap = fut.result()
            user_data_cache[u] = dmap
            # Process domains for this user
            user_accts = by_user[u]
            for acc in user_accts:
                dom = acc["domain"]
                if "_error" not in dmap and dom in dmap:
                    is_on = dmap[dom]["ssl_redirect"]
                    state = "ON" if is_on else "OFF"
                elif "_error" not in dmap:
                    state = "OFF"
                else:
                    state = _detect_state_fallback(host, dom)
                row = {"domain": dom, "user": acc["user"], "state": state}
                rows.append(row)
                if row_cb:
                    row_cb(row)
                done += 1
                if progress_cb:
                    progress_cb(done, total)
                log(f"[{dom}] cPanel Force HTTPS: {state}", "SUCCESS" if state == "ON" else ("INFO" if state == "OFF" else "WARN"))

    on = sum(1 for r in rows if r["state"] == "ON")
    off = sum(1 for r in rows if r["state"] == "OFF")
    unk = len(rows) - on - off
    log(f"Scan complete: {on} ON, {off} OFF, {unk} unknown.", "INFO")
    return {"rows": rows, "on": on, "off": off}

def set_redirect(host, port, token, user, domain, state):
    want_state = 1 if state else 0
    # Try direct toggle first
    try:
        res = _call_cpanel_uapi(host, port, token, user, "SSL", "toggle_ssl_redirect_for_domains",
                                {"domains": domain, "state": want_state}, timeout=30)
        result = res.get("result", {})
        if result.get("status") == 1:
            return True, ""
        errs = result.get("errors") or []
        err_msg = "; ".join(str(e) for e in errs)

        # Check if error is related to addon domain needing subdomain
        dmap = _fetch_user_domains_info(host, port, token, user)
        dinfo = dmap.get(domain) if isinstance(dmap, dict) else None
        if dinfo and dinfo.get("subdomain"):
            sub = dinfo["subdomain"]
            res2 = _call_cpanel_uapi(host, port, token, user, "SSL", "toggle_ssl_redirect_for_domains",
                                     {"domains": f"{domain},{sub}", "state": want_state}, timeout=30)
            result2 = res2.get("result", {})
            if result2.get("status") == 1:
                return True, ""
            errs2 = result2.get("errors") or []
            return False, "; ".join(str(e) for e in errs2) or err_msg

        return False, err_msg or "Toggle failed"
    except Exception as e:
        return False, str(e)

def apply_redirects(host, token, state, targets, port=2087, log_cb=None, row_cb=None, progress_cb=None, site_done=None):
    def log(msg, level="INFO"):
        (log_cb or (lambda m, l="INFO": print(m)))(msg, level)

    want = "ON" if state else "OFF"
    total = len(targets)
    log(f"Setting cPanel Force HTTPS redirect {want} for {total} site(s)...", "INFO")
    if progress_cb:
        progress_cb(0, total)

    def apply_one(t):
        domain, user = t.get("domain"), t.get("user")
        ok, err = set_redirect(host, port, token, user, domain, state)
        return {"domain": domain, "user": user,
                "status": "SUCCESS" if ok else "FAILED",
                "state": want if ok else "-",
                "detail": f"Server redirect set {want}" if ok else err}

    results = []
    done = 0
    workers = min(12, max(2, total))
    with ThreadPoolExecutor(max_workers=workers) as ex:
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
            log(f"[{r['domain']}] {want}: {'OK' if r['status'] == 'SUCCESS' else 'FAILED - ' + r['detail']}",
                "SUCCESS" if r["status"] == "SUCCESS" else "ERROR")

    ok = sum(1 for r in results if r["status"] == "SUCCESS")
    fail = len(results) - ok
    log(f"Done. {ok} updated, {fail} failed.", "INFO")
    return {"results": results, "ok": ok, "fail": fail, "total": len(results)}
