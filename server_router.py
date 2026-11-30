import ssl
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests
import whm_domains

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

CF_BASE = "https://api.cloudflare.com/client/v4"

try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass


def server_port(s):
    try:
        return int(s.get("port", 2087))
    except Exception:
        return 2087


def valid_servers(servers):
    return [s for s in (servers or []) if s.get("host") and s.get("token")]


def build_domain_index(servers, skip_suspended=True, include_docroot=True):
    servers = valid_servers(servers)
    index = {}

    def scan(s):
        try:
            doms = whm_domains.get_all_domains(s["host"], s["token"], port=server_port(s),
                                               skip_suspended=skip_suspended, include_docroot=include_docroot)
        except Exception:
            doms = []
        return s, doms

    results = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for out in ex.map(scan, servers):
            results.append(out)
    for s, doms in results:
        for d in doms:
            index.setdefault(d["domain"], []).append({
                "server_id": s.get("id"),
                "server_name": s.get("name", s.get("host")),
                "host": s.get("host"),
                "port": server_port(s),
                "token": s.get("token"),
                "user": d.get("user"),
                "reldir": d.get("reldir", "public_html"),
                "suspended": bool(d.get("suspended")),
            })
    return index


def _cf_headers(acc):
    key_or_token = (acc.get("token") or acc.get("key", "")).strip()
    email = (acc.get("email") or "").strip()
    if key_or_token.startswith("cfut_") or (len(key_or_token) == 40 and not email):
        return {"Authorization": f"Bearer {key_or_token}", "Content-Type": "application/json"}
    if key_or_token.startswith("cfk_") or email:
        return {"X-Auth-Key": key_or_token, "X-Auth-Email": email, "Content-Type": "application/json"}
    return {"Authorization": f"Bearer {key_or_token}", "Content-Type": "application/json"}


def _candidate_zone_names(domain):
    parts = [p for p in domain.split(".") if p]
    names = []
    for i in range(len(parts) - 1):
        names.append(".".join(parts[i:]))
    return names or [domain]


def cf_origin_ip(domain, cf_accounts):
    domain = (domain or "").strip().lower()
    if not domain:
        return None
    for acc in (cf_accounts or []):
        headers = _cf_headers(acc)
        try:
            for name in _candidate_zone_names(domain):
                zr = requests.get(f"{CF_BASE}/zones?name={urllib.parse.quote(name)}", headers=headers, timeout=12)
                zones = zr.json().get("result") or []
                if not zones:
                    continue
                zid = zones[0]["id"]
                rr = requests.get(f"{CF_BASE}/zones/{zid}/dns_records?type=A&name={urllib.parse.quote(domain)}",
                                  headers=headers, timeout=12)
                recs = rr.json().get("result") or []
                if recs:
                    return recs[0].get("content")
                return None
        except Exception:
            continue
    return None


def resolve_domains(domains, servers, cf_accounts, index=None, log_cb=None, match_users=False):
    """match_users: a pasted name that is no domain but a cPanel username (Account Suspend accepts
    both) is found by its username; it is handed on as typed, the engine matches the username."""
    def log(msg, level="INFO"):
        (log_cb or (lambda m, l="INFO": None))(msg, level)

    servers = valid_servers(servers)
    if index is None:
        index = build_domain_index(servers)

    doms = []
    seen = set()
    for dom in domains:
        dom = (dom or "").strip().lower()
        if dom and dom not in seen:
            seen.add(dom)
            doms.append(dom)

    cand_map = {dom: index.get(dom, []) for dom in doms}
    by_user = set()
    if match_users:
        for dom in doms:
            if cand_map[dom]:
                continue
            per_server = {}
            for entries in index.values():
                for c in entries:
                    if str(c.get("user") or "").lower() == dom:
                        per_server.setdefault(c["server_id"] or c["host"], c)
            if per_server:
                cand_map[dom] = list(per_server.values())
                by_user.add(dom)
    need_cf = [dom for dom in doms if cand_map[dom] and dom not in by_user]
    ip_map = {}
    if need_cf:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for dom, ip in ex.map(lambda d: (d, cf_origin_ip(d, cf_accounts)), need_cf):
                ip_map[dom] = ip

    plan = {}
    summary = []
    for dom in doms:
        cands = cand_map[dom]
        if not cands:
            summary.append({"domain": dom, "status": "NOT_FOUND", "servers": [], "chosen": "-", "via": "not on any active server"})
            log(f"[{dom}] not on any active server - skipped.", "WARN")
            continue
        ip = ip_map.get(dom)
        match = [c for c in cands if c["host"] == ip]
        if match:
            target = match[0]
            via = f"Cloudflare IP {ip}"
        elif ip is None and len(cands) == 1:
            target = cands[0]
            via = "only active server (not on Cloudflare)"
        elif dom in by_user and len(cands) == 1:
            target = cands[0]
            via = "cPanel username"
        else:
            reason = ("the same cPanel username is on several servers" if dom in by_user else
                      f"Cloudflare IP {ip} is not an active server" if ip else
                      "no Cloudflare A record; on multiple active servers")
            summary.append({"domain": dom, "status": "SKIPPED", "servers": [c["server_name"] for c in cands], "chosen": "-", "via": reason})
            log(f"[{dom}] on {', '.join(c['server_name'] for c in cands)} but {reason} - skipped (no action).", "WARN")
            continue
        summary.append({
            "domain": dom,
            "status": "MULTI" if len(cands) > 1 else "SINGLE",
            "servers": [c["server_name"] for c in cands],
            "chosen": target["server_name"],
            "via": via,
        })
        sid = target["server_id"] or target["host"]
        entry = plan.setdefault(sid, {"server": target, "domains": []})
        entry["domains"].append({"domain": dom, "user": target["user"], "reldir": target["reldir"]})
        if len(cands) > 1:
            log(f"[{dom}] on {len(cands)} servers ({', '.join(c['server_name'] for c in cands)}) -> {target['server_name']} via {via}.", "INFO")
    return {"plan": plan, "summary": summary}
