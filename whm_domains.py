import ssl
import json
import urllib.request

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE


def _whm_get(host, token, port, func):
    url = f"https://{host}:{port}/json-api/{func}?api.version=1"
    req = urllib.request.Request(url, headers={"Authorization": f"whm root:{token.strip()}"})
    with urllib.request.urlopen(req, context=ctx, timeout=45) as resp:
        return json.loads(resp.read().decode())


def _suspended_map(host, token, port):
    out = {}
    try:
        data = _whm_get(host, token, port, "listaccts")
        for a in data.get("data", {}).get("acct", []):
            u = a.get("user")
            if u:
                out[u] = str(a.get("suspended", "0")) == "1"
    except Exception:
        pass
    return out


def _reldir(docroot, user):
    docroot = (docroot or "").strip()
    marker = f"/{user}/"
    if marker in docroot:
        rel = docroot.split(marker, 1)[1].strip("/")
        return rel or "public_html"
    return "public_html"


def get_all_domains(host, token, port=2087, skip_suspended=True, include_parked=False, include_docroot=False):
    if not host or not token:
        return []
    susp = _suspended_map(host, token, port)

    try:
        data = _whm_get(host, token, port, "get_domain_info")
        domains = data.get("data", {}).get("domains", []) or []
    except Exception:
        domains = []

    allowed = {"main", "addon", "sub"}
    if include_parked:
        allowed.add("parked")

    out = []
    seen = set()
    for d in domains:
        dom = (d.get("domain") or "").strip().lower()
        user = d.get("user")
        if not dom or not user or dom in seen:
            continue
        dtype = (d.get("domain_type") or "main").lower()
        if dtype not in allowed:
            continue
        is_susp = susp.get(user, False)
        if skip_suspended and is_susp:
            continue
        seen.add(dom)
        item = {"user": user, "domain": dom, "type": dtype, "suspended": is_susp}
        if include_docroot:
            item["reldir"] = _reldir(d.get("docroot", ""), user)
        out.append(item)

    if not out:
        try:
            data = _whm_get(host, token, port, "listaccts")
            for a in data.get("data", {}).get("acct", []):
                user = a.get("user")
                dom = (a.get("domain") or "").strip().lower()
                if not user or not dom or dom in seen:
                    continue
                is_susp = str(a.get("suspended", "0")) == "1"
                if skip_suspended and is_susp:
                    continue
                seen.add(dom)
                item = {"user": user, "domain": dom, "type": "main", "suspended": is_susp}
                if include_docroot:
                    item["reldir"] = "public_html"
                out.append(item)
        except Exception:
            pass

    out.sort(key=lambda x: x["domain"])
    return out
