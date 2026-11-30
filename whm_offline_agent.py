"""Answers WHM / cPanel API calls from cPanel's own data files - for a server whose cPanel API is down.

When a cPanel licence expires (or cpsrvd stops) the WHM API on port 2087 and the whmapi1 / uapi
command line tools stop answering, but the websites keep running and cPanel's data files stay on disk.
This script runs ON that server as root (sent over SSH by whm_fallback.py) and answers the read calls
HostPilot needs from those files:

    whm  listaccts, get_domain_info, getdomainowner, domainuserdata
    uapi DomainInfo list_domains / domains_data / single_domain_data, Fileman save_file_content
    api2 Fileman fileop (unlink), Fileman listfiles

Every other call is passed to the real whmapi1 / uapi / cpapi2 command; when cPanel refuses it too the
answer is an API-shaped error that says the action needs cPanel itself.  File work runs as the account
user (privileges dropped first), exactly like cPanel's own Fileman, so root never writes into a site.

Standard library only, Python 3.6+.  Request = JSON on stdin (or REQUEST when exec'd by the loader):
    {"kind": "whm"|"uapi"|"api2", "func": str, "module": str, "user": str, "params": [[k, v], ...]}
WHM_OFFLINE_ROOT (tests only) is a folder used in place of "/" and turns the privilege drop off.
"""
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = os.environ.get("WHM_OFFLINE_ROOT", "") if __name__ == "__main__" else ""   # tests only
CLI_TIMEOUT = 600
DOMAIN_TYPES = {"main": "main_domain", "addon": "addon_domain", "sub": "sub_domain", "parked": "parked_domain"}
NEEDS_CPANEL = ("cPanel is not answering on this server (licence expired or cPanel stopped), and this action "
                "needs cPanel itself. Sites are still listed and their files changed over SSH.")


class OfflineError(Exception):
    pass


# ----------------------------------------------------------------------------------------- data files
def _path(path):
    return ROOT + path


def _lines(path):
    try:
        with open(_path(path), encoding="utf-8", errors="replace") as handle:
            return handle.read().splitlines()
    except OSError:
        return []


def userdatadomains():
    """Every domain the server hosts: main, addon, sub and parked."""
    rows = []
    for line in _lines("/etc/userdatadomains"):
        name, sep, rest = line.partition(": ")
        if not sep or not name.strip():
            continue
        f = rest.split("==") + [""] * 10
        ip, _, port = f[5].rpartition(":")
        ssl_ip, _, ssl_port = f[6].rpartition(":")
        rows.append({"domain": name.strip().lower(), "user": f[0].strip(), "user_owner": f[1].strip(),
                     "domain_type": f[2].strip() or "main", "parent_domain": f[3].strip().lower(),
                     "docroot": f[4].strip(), "ipv4": ip, "port": port, "ipv4_ssl": ssl_ip, "port_ssl": ssl_port,
                     "modsecurity_enabled": 0 if f[8].strip() == "1" else 1, "php_version": f[9].strip()})
    return rows


def account_domains():
    """user -> main domain, from /etc/trueuserdomains (real cPanel accounts only)."""
    out = {}
    for line in _lines("/etc/trueuserdomains"):
        dom, sep, user = line.partition(":")
        if sep and user.strip() and dom.strip():
            out[user.strip()] = dom.strip().lower()
    return out


def homes():
    out = {}
    for line in _lines("/etc/passwd"):
        f = line.split(":")
        if len(f) >= 7 and f[2].isdigit() and f[3].isdigit():
            out[f[0]] = {"uid": int(f[2]), "gid": int(f[3]), "home": f[5]}
    return out


def user_file(user):
    out = {}
    for line in _lines("/var/cpanel/users/" + user):
        key, sep, val = line.partition("=")
        if sep and key and not key.startswith("#"):
            out[key.strip()] = val.strip()
    return out


def suspension(user):
    """(suspended, reason, unix time) from /var/cpanel/suspended/<user>."""
    path = _path("/var/cpanel/suspended/" + user)
    if not os.path.isfile(path):
        return False, "not suspended", 0
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            reason = handle.read().strip()
        return True, reason or "Unknown", int(os.path.getmtime(path))
    except OSError:
        return True, "Unknown", 0


def _scalar(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def _read_userdata(user, name):
    data = {}
    for line in _lines("/var/cpanel/userdata/%s/%s" % (user, name)):
        if line and not line[0].isspace() and ":" in line and not line.startswith(("---", "-")):
            key, _, val = line.partition(":")
            if val.strip():
                data[key.strip()] = _scalar(val)
    return data


def userdata(user, domain):
    """Top-level scalar keys of /var/cpanel/userdata/<user>/<file> for a domain (also found by alias)."""
    folder = _path("/var/cpanel/userdata/" + user)
    try:
        names = [domain] + sorted(n for n in os.listdir(folder)
                                  if "." in n and not n.endswith(("_SSL", ".cache", ".yaml", ".json")))
    except OSError:
        return {}
    for name in names:
        data = _read_userdata(user, name)
        aliases = data.get("serveralias", "").lower().split()
        if data and (name == domain or data.get("servername", "").lower() == domain or domain in aliases):
            return data
    return {}


def _match(value, search, method):
    if not search:
        return True
    if method == "exact":
        return value == search
    try:
        return re.search(search, value, re.I) is not None
    except re.error:
        return search.lower() in value.lower()


# ----------------------------------------------------------------------------------------- WHM calls
def _ok(data):
    return {"metadata": {"version": 1, "result": 1, "reason": "OK", "offline": 1}, "data": data}


def _account_row(user, domain, home):
    info = user_file(user)
    susp, reason, when = suspension(user)
    return {"user": user, "domain": domain, "suspended": 1 if susp else 0, "suspendreason": reason,
            "suspendtime": when, "ip": info.get("IP", ""), "owner": info.get("OWNER", "root"),
            "plan": info.get("PLAN", ""), "email": info.get("CONTACTEMAIL", ""),
            "unix_startdate": int(info.get("STARTDATE") or 0) if (info.get("STARTDATE") or "0").isdigit() else 0,
            "partition": home.strip("/").split("/")[0]}


def listaccts(p):
    accounts, passwd = account_domains(), homes()
    field = p.get("searchtype", "")
    out = []
    for user in sorted(accounts):
        row = _account_row(user, accounts[user], passwd.get(user, {}).get("home") or "/home/" + user)
        if field in ("user", "domain", "owner", "ip") and not _match(str(row[field]), p.get("search", ""),
                                                                    p.get("searchmethod", "")):
            continue
        out.append(row)
    return _ok({"acct": out})


def get_domain_info(_p):
    return _ok({"domains": userdatadomains()})


def _owner(domain):
    domain = (domain or "").strip().lower()
    return next((row for row in userdatadomains() if row["domain"] == domain), None)


def getdomainowner(p):
    row = _owner(p.get("domain"))
    if not row:
        raise OfflineError("No cPanel account owns the domain “%s”." % p.get("domain", ""))
    return _ok({"user": row["user"]})


def domainuserdata(p):
    row = _owner(p.get("domain"))
    data = userdata(row["user"], row["domain"]) if row else {}
    if not data:
        raise OfflineError("No userdata found for the domain “%s”." % p.get("domain", ""))
    return _ok({"userdata": data})


WHM = {"listaccts": listaccts, "get_domain_info": get_domain_info,
       "getdomainowner": getdomainowner, "domainuserdata": domainuserdata}


# ----------------------------------------------------------------------------------------- cPanel calls
def _uapi_ok(module, func, data):
    return {"apiversion": 3, "module": module, "func": func,
            "result": {"status": 1, "data": data, "errors": None, "warnings": None, "messages": None, "metadata": {}}}


def _api2_ok(module, func, data):
    return {"cpanelresult": {"apiversion": 2, "module": module, "func": func, "data": data, "event": {"result": 1}}}


def _domain_entry(user, row):
    data = dict(userdata(user, row["domain"]))
    data.update({"domain": row["domain"], "type": DOMAIN_TYPES.get(row["domain_type"], row["domain_type"]),
                 "documentroot": data.get("documentroot") or row["docroot"], "user": user})
    data.setdefault("ssl_redirect", "0")
    return data


def domain_info(user, func, p):
    rows = [r for r in userdatadomains() if r["user"] == user]
    if func == "list_domains":
        by = {t: [r["domain"] for r in rows if r["domain_type"] == t] for t in DOMAIN_TYPES}
        return {"main_domain": (by["main"] or [""])[0], "addon_domains": by["addon"],
                "sub_domains": by["sub"], "parked_domains": by["parked"]}
    if func == "single_domain_data":
        want = (p.get("domain") or "").strip().lower()
        row = next((r for r in rows if r["domain"] == want), None)
        if not row:
            raise OfflineError("The domain “%s” does not belong to %s." % (want, user))
        return _domain_entry(user, row)
    if func == "domains_data":
        entries = [_domain_entry(user, r) for r in rows]
        if p.get("format") == "list":
            return entries
        return {"main_domain": next((e for e in entries if e["type"] == "main_domain"), {}),
                "addon_domains": [e for e in entries if e["type"] == "addon_domain"],
                "sub_domains": [e for e in entries if e["type"] == "sub_domain"],
                "parked_domains": [e["domain"] for e in entries if e["type"] == "parked_domain"]}
    return None


def _become(user):
    """Drop root to the account user for the rest of this process (cPanel's Fileman runs as the user)."""
    info = homes().get(user)
    if not info or info["uid"] <= 0 or user not in account_domains():
        raise OfflineError("%s is not a cPanel account on this server." % user)
    if not ROOT:
        os.setgroups([])
        os.setgid(info["gid"])
        os.setuid(info["uid"])
    return _path(info["home"]).rstrip("/")


def _inside(home, rel):
    """Absolute path of rel (relative to the home folder, or absolute under it); refuses '..' escapes."""
    rel = (rel or "").strip()
    if rel.startswith("/"):
        full = ROOT + rel.rstrip("/")
        if full != home and not full.startswith(home + "/"):
            raise OfflineError("The path %s is outside the account's home folder." % rel)
        rel = full[len(home):]
    parts = [x for x in rel.split("/") if x not in ("", ".")]
    if ".." in parts:
        raise OfflineError("The path %s is outside the account's home folder." % rel)
    return os.path.join(home, *parts) if parts else home


def save_file_content(home, p):
    name = p.get("file", "")
    if not name or "/" in name or name in (".", ".."):
        raise OfflineError("A plain file name is required.")
    folder = _inside(home, p.get("dir", ""))
    if not os.path.isdir(folder):
        raise OfflineError("The folder %s does not exist." % p.get("dir", ""))
    target = os.path.join(folder, name)
    try:
        mode = os.stat(target).st_mode & 0o7777          # an existing file keeps its permissions (wp-config 600)
    except OSError:
        mode = 0o644
    temp = os.path.join(folder, ".%s.suite-%d" % (name, os.getpid()))
    try:                                                  # whole file or nothing: write aside, then swap in
        with open(temp, "w", encoding="utf-8", newline="") as handle:
            handle.write(p.get("content", ""))
        os.chmod(temp, mode)
        os.replace(temp, target)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return {"path": folder[len(ROOT):] if ROOT else folder, "filename": name}


def unlink(home, p):
    out = []
    for rel in [x.strip() for x in (p.get("sourcefiles") or "").split(",") if x.strip()]:
        path = _inside(home, rel)
        if path == home:
            raise OfflineError("Refusing to remove the home folder.")
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path)
        out.append({"result": 1, "sourcefile": rel})
    return out


def listfiles(home, p):
    folder = _inside(home, p.get("dir", ""))
    if not os.path.isdir(folder):
        raise OfflineError("The folder %s does not exist." % p.get("dir", ""))
    out = []
    for name in sorted(os.listdir(folder)):
        full = os.path.join(folder, name)
        kind = "dir" if os.path.isdir(full) and not os.path.islink(full) else "file"
        try:
            size = os.lstat(full).st_size
        except OSError:
            size = 0
        out.append({"file": name, "type": kind, "fullpath": full[len(ROOT):] if ROOT else full, "size": size})
    return out


# ----------------------------------------------------------------------------------------- dispatch
def _cli(req):
    pairs = ["%s=%s" % (k, v) for k, v in req.get("params", [])]
    if req["kind"] == "whm":
        argv = ["whmapi1", "--output=json", req["func"]] + pairs
    else:
        tool = "uapi" if req["kind"] == "uapi" else "cpapi2"
        argv = [tool, "--output=json", "--user=" + req.get("user", ""), req.get("module", ""), req["func"]] + pairs
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=CLI_TIMEOUT,
                              universal_newlines=True, errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OfflineError("%s (%s)" % (NEEDS_CPANEL, exc))
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        said = " ".join((proc.stdout + " " + proc.stderr).split())[:240]
        raise OfflineError("%s cPanel said: %s" % (NEEDS_CPANEL, said or "nothing"))
    if isinstance(data, dict) and isinstance(data.get("metadata"), dict):
        data["metadata"]["offline"] = 1
    return data


def error(req, message):
    if req["kind"] == "whm":
        return {"metadata": {"version": 1, "result": 0, "reason": message, "command": req["func"], "offline": 1}}
    if req["kind"] == "uapi":
        return {"apiversion": 3, "module": req.get("module"), "func": req["func"],
                "result": {"status": 0, "data": None, "errors": [message], "warnings": None, "messages": None}}
    return {"cpanelresult": {"apiversion": 2, "module": req.get("module"), "func": req["func"], "data": [],
                             "error": message, "event": {"result": 0, "reason": message}}}


def handle(req):
    params = {}
    for key, value in req.get("params", []):
        params[key] = value
    kind, func, module, user = req["kind"], req["func"], req.get("module", ""), req.get("user", "")
    if kind == "whm" and func in WHM:
        return WHM[func](params)
    if kind == "uapi" and module == "DomainInfo":
        data = domain_info(user, func, params)
        if data is not None:
            return _uapi_ok(module, func, data)
    if kind == "uapi" and module == "Fileman" and func == "save_file_content":
        return _uapi_ok(module, func, save_file_content(_become(user), params))
    if kind == "api2" and module == "Fileman" and func == "fileop" and params.get("op") == "unlink":
        return _api2_ok(module, func, unlink(_become(user), params))
    if kind == "api2" and module == "Fileman" and func == "listfiles":
        return _api2_ok(module, func, listfiles(_become(user), params))
    return _cli(req)


def main(req):
    try:
        out = handle(req)
    except OfflineError as exc:
        out = error(req, str(exc))
    except Exception as exc:          # noqa - always answer in the API's shape
        out = error(req, "%s: %s" % (type(exc).__name__, exc))
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()


if __name__ == "__agent__":
    main(REQUEST)                     # noqa: F821 - set by the loader in whm_fallback.py
elif __name__ == "__main__":
    main(json.loads(sys.stdin.read()))
