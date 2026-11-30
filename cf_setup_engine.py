import requests
import json
import csv
import time
import re

BASE_URL = "https://api.cloudflare.com/client/v4"

DEFAULT_DNS_TEMPLATE = [
    {"type": "A", "name": "@", "content": "{IP}", "proxied": True, "priority": "-"},
    {"type": "A", "name": "mail", "content": "{IP}", "proxied": False, "priority": "-"},
    {"type": "CNAME", "name": "www", "content": "{domain}", "proxied": True, "priority": "-"},
    {"type": "MX", "name": "@", "content": "mail.{domain}", "proxied": False, "priority": 1}
]

def get_cf_headers(email="", key_or_token=""):
    key_or_token = key_or_token.strip()
    email = email.strip()
    if key_or_token.startswith("Bearer ") or (len(key_or_token) == 40 and not key_or_token.startswith("cfk_") and not email):
        token = key_or_token.replace("Bearer ", "").strip()
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    elif key_or_token.startswith("cfut_"):
        return {"Authorization": f"Bearer {key_or_token}", "Content-Type": "application/json"}
    else:
        return {"X-Auth-Key": key_or_token, "X-Auth-Email": email, "Content-Type": "application/json"}

def fetch_cf_account_id(headers):
    try:
        r = requests.get(f"{BASE_URL}/accounts", headers=headers, timeout=15)
        res = r.json()
        if res.get("success") and res.get("result"):
            return res["result"][0]["id"]
    except Exception:
        pass
    return None

def resolve_dns_record(template_item, domain_name, ip_address):
    rtype = template_item.get("type", "A").upper()
    rname = str(template_item.get("name", "@")).strip()
    rcontent = str(template_item.get("content", "")).strip()
    rproxied = bool(template_item.get("proxied", False))

    try:
        rpriority = int(template_item.get("priority", 1))
    except Exception:
        rpriority = 1

    if rname == "@" or rname == domain_name:
        resolved_name = domain_name
    elif rname.endswith(f".{domain_name}"):
        resolved_name = rname
    else:
        resolved_name = f"{rname}.{domain_name}"

    if rcontent in ["{IP}", "{SERVER_IP}"]:
        resolved_content = ip_address
    elif rcontent in ["{domain}", "@"]:
        resolved_content = domain_name
    else:
        resolved_content = rcontent.replace("{IP}", ip_address).replace("{SERVER_IP}", ip_address).replace("{domain}", domain_name)

    if rtype not in ["A", "AAAA", "CNAME"]:
        rproxied = False

    rec = {
        "type": rtype,
        "name": resolved_name,
        "content": resolved_content,
        "proxied": rproxied
    }
    if rtype == "MX":
        rec["priority"] = rpriority
    return rec

def _records_match(rec, t):
    """The zone already holds exactly this template record."""
    if rec.get("type") != t["type"] or str(rec.get("name", "")).rstrip('.') != t["name"].rstrip('.'):
        return False
    if t["type"] == "MX":
        return str(rec.get("content", "")).rstrip('.') == t["content"].rstrip('.') and rec.get("priority") == t.get("priority", 1)
    return str(rec.get("content", "")).strip() == t["content"].strip() and rec.get("proxied", False) == t.get("proxied", False)


def _all_dns_records(zone_id, headers):
    out, page = [], 1
    while True:
        res = requests.get(f"{BASE_URL}/zones/{zone_id}/dns_records?per_page=100&page={page}", headers=headers, timeout=20).json()
        out += res.get("result") or []
        if page >= int((res.get("result_info") or {}).get("total_pages") or 1):
            return out
        page += 1


def _update_conflicting_records(zone_id, headers, target_records, log):
    """For every template record that has the same name and type as a record already in the zone but a
    different value (or proxy setting), change that record in place - only for A, AAAA and CNAME, which are
    single-valued. Nothing is deleted. MX / TXT / other types are left for the add step to fill in."""
    existing = _all_dns_records(zone_id, headers)
    updated = 0
    for t in target_records:
        if t["type"] not in ("A", "AAAA", "CNAME"):
            continue
        slot = [c for c in existing if c.get("type") == t["type"] and str(c.get("name", "")).rstrip('.') == t["name"].rstrip('.')]
        if not slot or any(_records_match(c, t) for c in slot):
            continue
        rec = slot[0]
        payload = {"type": t["type"], "name": t["name"], "content": t["content"],
                   "proxied": t.get("proxied", False), "ttl": 1}
        try:
            res = requests.patch(f"{BASE_URL}/zones/{zone_id}/dns_records/{rec['id']}", headers=headers, json=payload, timeout=15).json()
        except Exception as e:
            res = {"success": False, "errors": [{"message": str(e)}]}
        if res.get("success"):
            updated += 1
            log(f"  [DNS] {t['type']} {t['name']}: {rec.get('content')} -> {t['content']} (updated in place)", "INFO")
            if len(slot) > 1:
                log(f"  [DNS] {t['name']} has {len(slot) - 1} more {t['type']} record(s) - left untouched.", "WARN")
        else:
            err = (res.get("errors") or [{}])[0].get("message", "update failed")
            log(f"  [DNS] Could not update {t['type']} {t['name']}: {err}", "WARN")
    kept = len(existing)
    log(f"  [DNS] {kept} record(s) already in the zone were kept; {updated} conflicting record(s) updated.", "INFO")


def setup_cloudflare_domain(domain_name, ip_address, email="", key_or_token="", token="", key="", dns_template=None, log_cb=None):
    def log(msg, level="INFO"):
        if log_cb:
            log_cb(msg, level)
        else:
            print(f"[{level}] {msg}")

    domain_name = domain_name.strip().lower()
    if "://" in domain_name:
        domain_name = domain_name.split("://", 1)[1]
    domain_name = domain_name.split("/")[0].strip()
    ip_address = ip_address.strip()

    if not ip_address:
        log(f"Missing IP address for {domain_name}. Skipping!", "ERROR")
        return {
            "domain": domain_name, "ip": "MISSING", "status": "FAILED",
            "ns1": "", "ns2": "", "nameservers": [], "error_reason": "No IP address specified"
        }

    auth_variants = []

    raw_key = key or (key_or_token if (key_or_token and not key_or_token.startswith("cfut_")) else "")
    if email and raw_key:
        auth_variants.append(("Global API Key", {"X-Auth-Key": raw_key.strip(), "X-Auth-Email": email.strip(), "Content-Type": "application/json"}))

    raw_token = token or (key_or_token if (key_or_token and key_or_token.startswith("cfut_")) else "")
    if raw_token:
        t_clean = raw_token.replace("Bearer ", "").strip()
        auth_variants.append(("API Token", {"Authorization": f"Bearer {t_clean}", "Content-Type": "application/json"}))

    if not auth_variants and key_or_token:
        h = get_cf_headers(email, key_or_token)
        auth_variants.append(("Default Auth", h))

    if not auth_variants:
        log(f"Could not connect to Cloudflare account ({email}). Missing Token/Key.", "ERROR")
        return {
            "domain": domain_name, "ip": ip_address, "status": "FAILED",
            "ns1": "", "ns2": "", "nameservers": [], "error_reason": "No valid Cloudflare Token or Key provided"
        }

    log(f"Processing Cloudflare domain: {domain_name} (Target IP: {ip_address})...", "INFO")

    zone_id = None
    nameservers = []
    active_headers = None
    account_id = None
    last_err = ""

    for auth_label, headers in auth_variants:
        acc_id = fetch_cf_account_id(headers)
        if not acc_id:
            continue

        try:

            r = requests.get(f"{BASE_URL}/zones?name={domain_name}", headers=headers, timeout=20)
            res = r.json()
            if res.get("success") and res.get("result"):
                zone_info = res["result"][0]
                zone_id = zone_info["id"]
                nameservers = zone_info.get("name_servers", [])
                active_headers = headers
                account_id = acc_id
                log(f"Found existing zone for {domain_name} via {auth_label} (ID: {zone_id})", "INFO")
                break
            else:

                payload = {
                    "name": domain_name,
                    "account": {"id": acc_id},
                    "jump_start": False,
                    "type": "full"
                }
                r = requests.post(f"{BASE_URL}/zones", headers=headers, json=payload, timeout=20)
                res = r.json()
                if res.get("success") and res.get("result"):
                    zone_info = res["result"]
                    zone_id = zone_info["id"]
                    nameservers = zone_info.get("name_servers", [])
                    active_headers = headers
                    account_id = acc_id
                    log(f"Successfully created new zone for {domain_name} via {auth_label} (ID: {zone_id})", "SUCCESS")
                    break
                else:
                    err = res.get("errors", [{}])[0].get("message", "Unknown zone creation error")
                    last_err = err
                    log(f"Zone creation via {auth_label} failed: {err}", "WARN" if len(auth_variants) > 1 else "ERROR")
        except Exception as e:
            last_err = str(e)
            continue

    if not zone_id or not active_headers:
        if "zone.create" in last_err.lower():
            friendly_err = f"{last_err}\nTip: In Cloudflare dashboard, edit this API Token to add 'Account > Zone > Create' permission, or enter your Global API Key in Cloudflare Accounts."
        else:
            friendly_err = last_err or "Could not create zone in Cloudflare"

        log(f"Failed to create zone for {domain_name}: {friendly_err}", "ERROR")
        return {
            "domain": domain_name, "ip": ip_address, "status": "FAILED",
            "ns1": "", "ns2": "", "nameservers": [], "error_reason": friendly_err
        }

    template = dns_template if dns_template is not None else DEFAULT_DNS_TEMPLATE
    target_records = [resolve_dns_record(item, domain_name, ip_address) for item in template]
    log(f"Configuring {len(target_records)} target DNS record(s) for {domain_name}...", "INFO")

    try:
        # Nothing already in the zone is deleted (mail MX, SPF / DKIM TXT, other subdomains stay). A template
        # record that clashes with a single-valued one (A / AAAA / CNAME) is updated in place instead.
        _update_conflicting_records(zone_id, headers, target_records, log)

        r = requests.get(f"{BASE_URL}/zones/{zone_id}/dns_records?per_page=100", headers=headers, timeout=20)
        current_records = r.json().get("result", [])

        for t in target_records:
            already_exists = False
            for c in current_records:
                if c["type"] == t["type"] and c["name"].rstrip('.') == t["name"].rstrip('.'):
                    if t["type"] == "MX":
                        if c["content"].rstrip('.') == t["content"].rstrip('.') and c.get("priority") == t.get("priority", 1):
                            already_exists = True
                    else:
                        if c["content"].strip() == t["content"].strip() and c.get("proxied") == t.get("proxied", False):
                            already_exists = True

            if not already_exists:
                payload = {
                    "type": t["type"], "name": t["name"], "content": t["content"],
                    "proxied": t.get("proxied", False), "ttl": 1
                }
                if t["type"] == "MX":
                    payload["priority"] = t.get("priority", 1)
                requests.post(f"{BASE_URL}/zones/{zone_id}/dns_records", headers=headers, json=payload, timeout=15)

        log(f"All {len(target_records)} DNS records configured successfully.", "INFO")
    except Exception as e:
        log(f"DNS configuration warning: {e}", "WARN")

    try:
        requests.patch(f"{BASE_URL}/zones/{zone_id}/settings/always_use_https", headers=headers, json={"value": "on"}, timeout=10)
        hsts_payload = {
            "value": {
                "strict_transport_security": {
                    "enabled": True, "max_age": 15768000,
                    "include_subdomains": True, "preload": True, "nosniff": False
                }
            }
        }
        requests.patch(f"{BASE_URL}/zones/{zone_id}/settings/security_header", headers=headers, json=hsts_payload, timeout=10)
        requests.patch(f"{BASE_URL}/zones/{zone_id}/settings/min_tls_version", headers=headers, json={"value": "1.3"}, timeout=10)
        log("Applied SSL/TLS: Always HTTPS, HSTS (6m+Subdomains+Preload), Min TLS 1.3.", "INFO")
    except Exception as e:
        log(f"SSL settings update warning: {e}", "WARN")

    if not nameservers:
        try:
            r = requests.get(f"{BASE_URL}/zones/{zone_id}", headers=headers, timeout=15)
            nameservers = r.json().get("result", {}).get("name_servers", [])
        except Exception:
            pass

    ns1 = nameservers[0] if len(nameservers) > 0 else ""
    ns2 = nameservers[1] if len(nameservers) > 1 else ""
    log(f"Assigned Nameservers: {ns1}, {ns2}", "SUCCESS")

    return {
        "domain": domain_name,
        "ip": ip_address,
        "status": "SUCCESS",
        "zone_id": zone_id,
        "nameservers": nameservers,
        "ns1": ns1,
        "ns2": ns2,
        "error_reason": ""
    }

def fetch_all_zones_detailed(acc):
    email = acc.get("email", "").strip()
    key = acc.get("key", "").strip()
    tok = acc.get("token", "").strip()

    headers = None
    if email and key:
        headers = {"X-Auth-Key": key, "X-Auth-Email": email, "Content-Type": "application/json"}
    elif tok:
        headers = {"Authorization": f"Bearer {tok.replace('Bearer ', '').strip()}", "Content-Type": "application/json"}

    if not headers:
        return [], "No valid credentials for account"

    zones = []
    page = 1
    while True:
        try:
            r = requests.get(f"{BASE_URL}/zones?per_page=50&page={page}", headers=headers, timeout=20)
            res = r.json()
            if not res.get("success"):
                err = res.get("errors", [{}])[0].get("message", "API Error")
                if not zones:
                    return [], err
                break

            result = res.get("result", [])
            if not result:
                break

            for z in result:
                zones.append({
                    "id": z["id"],
                    "name": z["name"],
                    "status": z.get("status", "unknown"),
                    "name_servers": z.get("name_servers", []),
                    "created_on": z.get("created_on", ""),
                    "paused": z.get("paused", False)
                })

            info = res.get("result_info", {})
            total_pages = info.get("total_pages", page)
            if page >= total_pages:
                break
            page += 1
        except Exception as e:
            if not zones:
                return [], str(e)
            break

    return zones, None

def delete_cloudflare_zone(zone_id_or_name, acc, log_cb=None):
    def log(msg, level="INFO"):
        if log_cb: log_cb(msg, level)
        else: print(f"[{level}] {msg}")

    email = acc.get("email", "").strip()
    key = acc.get("key", "").strip()
    tok = acc.get("token", "").strip()

    headers = None
    if email and key:
        headers = {"X-Auth-Key": key, "X-Auth-Email": email, "Content-Type": "application/json"}
    elif tok:
        headers = {"Authorization": f"Bearer {tok.replace('Bearer ', '').strip()}", "Content-Type": "application/json"}

    if not headers:
        log("No valid credentials for account to delete zone.", "ERROR")
        return False, "Missing credentials"

    target = zone_id_or_name.strip()
    if len(target) == 32 and all(c in "0123456789abcdefABCDEF" for c in target):
        zone_id = target
        domain_name = target
    else:
        domain_name = target.lower()
        if "://" in domain_name: domain_name = domain_name.split("://", 1)[1]
        domain_name = domain_name.split("/")[0].strip()

        try:
            r = requests.get(f"{BASE_URL}/zones?name={domain_name}", headers=headers, timeout=15)
            res = r.json()
            if res.get("success") and res.get("result"):
                zone_id = res["result"][0]["id"]
            else:
                log(f"Zone for '{domain_name}' not found in account '{acc.get('name')}'.", "ERROR")
                return False, "Zone not found"
        except Exception as e:
            log(f"Error looking up zone for deletion: {e}", "ERROR")
            return False, str(e)

    log(f"Deleting zone '{domain_name}' (ID: {zone_id}) from Cloudflare...", "INFO")
    try:
        r_del = requests.delete(f"{BASE_URL}/zones/{zone_id}", headers=headers, timeout=20)
        res_del = r_del.json()
        if res_del.get("success"):
            log(f"Successfully deleted zone '{domain_name}' from Cloudflare.", "SUCCESS")
            return True, "Zone deleted successfully"
        else:
            err = res_del.get("errors", [{}])[0].get("message", "Delete failed")
            log(f"Failed to delete zone '{domain_name}': {err}", "ERROR")
            return False, err
    except Exception as e:
        log(f"Network error deleting zone: {e}", "ERROR")
        return False, str(e)
