import urllib.request
import urllib.parse
import ssl
import base64
import json
import time
import secrets
import string
import re
import threading

_acct_lock = threading.Lock()

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

def get_auth_header(token="", user="root", password=""):
    if token and token.strip():
        return f"whm root:{token.strip()}"
    else:
        auth_str = base64.b64encode(f"{user}:{password}".encode("ascii")).decode("ascii")
        return f"Basic {auth_str}"

def call_whm_api(server_ip, token, api_func, params={}, user="root", password="", timeout=45, attempts=4):
    """``attempts=1`` for calls that must not run twice (createacct): a retry
    after a timeout would hit the account the first call already made."""
    base_url = f"https://{server_ip}:2087"
    query = urllib.parse.urlencode(params)
    url = f"{base_url}/json-api/{api_func}?api.version=1"
    if query:
        url += f"&{query}"
    req = urllib.request.Request(url)
    req.add_header("Authorization", get_auth_header(token, user, password))
    last = ""
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            if attempt < attempts - 1:
                time.sleep(1.5 * (attempt + 1))
    return {"metadata": {"result": 0, "reason": f"Failed after {attempts} attempt(s): {last}"}}

def call_cpanel_uapi(server_ip, token, cpanel_user, module, func, args={}, whm_user="root", password=""):
    base_url = f"https://{server_ip}:2087"
    url = f"{base_url}/json-api/cpanel?api.version=1&cpanel_jsonapi_user={cpanel_user}&cpanel_jsonapi_module={module}&cpanel_jsonapi_func={func}&cpanel_jsonapi_apiversion=3"
    for k, v in args.items():
        url += f"&{k}={urllib.parse.quote(str(v))}"
    req = urllib.request.Request(url)
    req.add_header("Authorization", get_auth_header(token, whm_user, password))
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=45) as resp:
                return json.loads(resp.read().decode())
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return {"result": {"status": 0, "errors": ["Failed after retries"]}}

def generate_strong_db_password(length=18):
    alphabet = string.ascii_letters + string.digits + "!#%*+-_="
    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in password) and
            any(c.isupper() for c in password) and
            any(c.isdigit() for c in password) and
            any(c in "!#%*+-_=" for c in password)):
            return password

def clean_domain(raw_url):
    parsed = urllib.parse.urlparse(raw_url.strip().strip('"').strip("'"))
    domain = parsed.netloc if parsed.netloc else parsed.path.split("/")[0]
    return domain.lower().strip()

def make_username(domain, used_usernames):
    parts = domain.split(".")
    main = parts[0]
    tld = parts[1] if len(parts) > 1 else ""
    main_clean = re.sub(r"[^a-z0-9]", "", main.lower())
    # cPanel usernames must start with a letter (e.g. 3sixtydigital.eu -> sixtydigital)
    if main_clean and main_clean[0].isdigit():
        stripped = main_clean.lstrip("0123456789")
        main_clean = stripped or ("s" + main_clean)

    if len(main_clean) <= 16 and main_clean not in used_usernames:
        uname = main_clean
    else:
        tld_short = tld[:3]
        uname = (main_clean[:16-len(tld_short)] + tld_short)[:16]
        if uname in used_usernames:
            counter = 1
            while f"{uname[:14]}{counter}" in used_usernames:
                counter += 1
            uname = f"{uname[:14]}{counter}"

    used_usernames.add(uname)
    return uname

def provision_single_site_db(domain, server_ip, whm_token, cpanel_pass=None,
                             cpanel_email=None, plan="default", existing_accts=None,
                             log_cb=None):
    def log(msg, level="INFO"):
        if log_cb:
            log_cb(msg, level)
        else:
            print(f"[{level}] {msg}")

    domain = clean_domain(domain)
    if not cpanel_pass or str(cpanel_pass).strip() == "":
        cpanel_pass = generate_strong_db_password(16)
    if not cpanel_email or str(cpanel_email).strip() == "":
        cpanel_email = f"admin@{domain}"

    log(f"Starting provisioning for: {domain}...", "INFO")

    if existing_accts is None:
        existing_accts = {}

    with _acct_lock:
        assigned_user = None
        for u, acct in existing_accts.items():
            if acct.get("domain", "").lower() == domain:
                assigned_user = u
                break

        needs_account_creation = False
        if not assigned_user:
            used = set(existing_accts.keys())
            assigned_user = make_username(domain, used)
            existing_accts[assigned_user] = {"domain": domain, "user": assigned_user, "created_now": True}
            needs_account_creation = True

    db_name = f"{assigned_user}_{assigned_user}"
    db_user = f"{assigned_user}_{assigned_user}"
    db_pass = generate_strong_db_password()

    res = {
        "domain": domain,
        "cpanel_user": assigned_user,
        "cpanel_pass": cpanel_pass,
        "cpanel_email": cpanel_email,
        "db_name": db_name,
        "db_user": db_user,
        "db_pass": db_pass,
        "status": "PENDING",
        "error_reason": ""
    }

    if needs_account_creation or assigned_user not in existing_accts or existing_accts[assigned_user].get("created_now"):
        log(f"Creating new cPanel account for user '{assigned_user}' ({domain})...", "INFO")
        create_res = call_whm_api(server_ip, whm_token, "createacct", {
            "username": assigned_user,
            "domain": domain,
            "password": cpanel_pass,
            "contactemail": cpanel_email,
            "plan": plan
        }, timeout=300, attempts=1)
        if create_res.get("metadata", {}).get("result") != 1:
            # a slow createacct can time out here and still finish on the server
            owner = call_whm_api(server_ip, whm_token, "getdomainowner", {"domain": domain})
            if ((owner.get("data") or {}).get("user") or "") == assigned_user:
                create_res = {"metadata": {"result": 1}}
        if create_res.get("metadata", {}).get("result") != 1:
            err = create_res.get("metadata", {}).get("reason", "Account creation failed")
            log(f"Failed to create cPanel account for {domain}: {err}", "ERROR")
            res["status"] = "FAILED"
            res["error_reason"] = f"cPanel account creation failed: {err}"
            return res
        log(f"cPanel account created: User '{assigned_user}'", "SUCCESS")
    else:
        res["account_existed"] = True
        log(f"cPanel account '{assigned_user}' already exists.", "INFO")

    def _uapi_state(resp):
        result = resp.get("result", {}) if isinstance(resp, dict) else {}
        status = result.get("status")
        errors = result.get("errors") or []
        if not isinstance(errors, list):
            errors = [errors]
        err_text = "; ".join(str(e) for e in errors if e)
        already = "already exist" in err_text.lower() or "already have" in err_text.lower()
        return status, err_text, already

    log(f"Creating database '{db_name}'...", "INFO")
    db_res = call_cpanel_uapi(server_ip, whm_token, assigned_user, "Mysql", "create_database", {"name": db_name})
    db_status, db_err, db_already = _uapi_state(db_res)
    if db_status != 1 and not db_already:
        reason = db_err or "cPanel returned no confirmation for database creation (check MySQL service / disk quota on server)."
        log(f"Failed to create database '{db_name}': {reason}", "ERROR")
        res["status"] = "FAILED"
        res["error_reason"] = f"Database creation failed: {reason}"
        return res
    if db_already:
        res["db_existed"] = True
        log(f"Database '{db_name}' already exists. Reusing it.", "INFO")
    else:
        log(f"Database '{db_name}' created.", "SUCCESS")

    log(f"Creating database user '{db_user}'...", "INFO")
    usr_res = call_cpanel_uapi(server_ip, whm_token, assigned_user, "Mysql", "create_user", {"name": db_user, "password": db_pass})
    usr_status, usr_err, usr_already = _uapi_state(usr_res)
    if usr_status != 1:
        set_pw = call_cpanel_uapi(server_ip, whm_token, assigned_user, "Mysql", "set_password", {"user": db_user, "password": db_pass})
        sp_status, sp_err, _ = _uapi_state(set_pw)
        if usr_already or sp_status == 1:
            log(f"Database user '{db_user}' already existed. Password has been reset.", "INFO")
        else:
            reason = usr_err or sp_err or "Could not create or update the database user."
            log(f"Failed to create database user '{db_user}': {reason}", "ERROR")
            res["status"] = "FAILED"
            res["error_reason"] = f"Database user creation failed: {reason}"
            return res
    else:
        log(f"Database user '{db_user}' created.", "SUCCESS")

    log(f"Granting ALL PRIVILEGES on '{db_name}' to '{db_user}'...", "INFO")
    grant_res = call_cpanel_uapi(server_ip, whm_token, assigned_user, "Mysql", "set_privileges_on_database", {
        "user": db_user,
        "database": db_name,
        "privileges": "ALL PRIVILEGES"
    })
    grant_status, grant_err, _ = _uapi_state(grant_res)

    priv_check = call_cpanel_uapi(server_ip, whm_token, assigned_user, "Mysql", "get_privileges_on_database", {
        "user": db_user,
        "database": db_name
    })
    privs = priv_check.get("result", {}).get("data", []) or []

    if grant_status == 1 or "ALL PRIVILEGES" in privs or len(privs) > 0:
        res["status"] = "SUCCESS"
        log(f"Database & privileges verified for {domain}!", "SUCCESS")
    else:
        reason = grant_err or "Database and user created, but privilege assignment could not be confirmed."
        res["status"] = "WARNING_UNVERIFIED"
        res["error_reason"] = reason
        log(f"Warning: {reason} ({domain})", "WARN")

    return res
