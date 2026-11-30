import requests
import json
import urllib.request
import urllib.parse
import ssl
import time

BASE_URL = "https://api.cloudflare.com/client/v4"

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

def fetch_domains_from_whm(server_ip, whm_token, skip_suspended=True):
    url = f"https://{server_ip}:2087/json-api/listaccts?api.version=1"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"whm root:{whm_token.strip()}")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
            data = json.loads(resp.read().decode())
            accts = data.get("data", {}).get("acct", [])
            domains = []
            for a in accts:
                if skip_suspended and str(a.get("suspended", "0")) == "1":
                    continue
                d = a.get("domain", "").strip().lower()
                if d and d not in domains:
                    domains.append(d)
            return domains
    except Exception as e:
        raise RuntimeError(f"Could not fetch domains from WHM server ({server_ip}): {e}")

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

def replace_domain_a_records_ip(domain, new_ip, cf_accounts, log_cb=None, old_ip=None):
    """old_ip given: only A records that point to exactly that IP are changed, every other A record
    (mail, FTP, another service) is left alone. old_ip empty: every A record of the zone is changed."""
    def log(msg, level="INFO"):
        if log_cb: log_cb(msg, level)
        else: print(f"[{level}] {msg}")

    domain = domain.strip().lower()
    if "://" in domain:
        domain = domain.split("://", 1)[1]
    domain = domain.split("/")[0].strip()
    new_ip = new_ip.strip()
    only_ip = (old_ip or "").strip()

    if not new_ip:
        log(f"No New IP provided for {domain}.", "ERROR")
        return {"domain": domain, "status": "FAILED", "reason": "No New IP specified", "records": []}

    log(f"Searching Cloudflare accounts for zone: {domain}...", "INFO")

    matched_account = None
    matched_zone_id = None
    matched_headers = None

    for acc in cf_accounts:
        tok = acc.get("token") or acc.get("key", "")
        email = acc.get("email", "")
        headers = get_cf_headers(email, tok)
        try:
            r = requests.get(f"{BASE_URL}/zones?name={domain}&status=active", headers=headers, timeout=12)
            res = r.json()
            if res.get("success") and res.get("result"):
                matched_zone_id = res["result"][0]["id"]
                matched_account = acc.get("name", email)
                matched_headers = headers
                log(f"Found active zone for {domain} in [{matched_account}] (Zone ID: {matched_zone_id})", "SUCCESS")
                break
        except Exception:
            continue

    if not matched_zone_id:
        for acc in cf_accounts:
            tok = acc.get("token") or acc.get("key", "")
            email = acc.get("email", "")
            headers = get_cf_headers(email, tok)
            try:
                r = requests.get(f"{BASE_URL}/zones?name={domain}", headers=headers, timeout=12)
                res = r.json()
                if res.get("success") and res.get("result"):
                    matched_zone_id = res["result"][0]["id"]
                    matched_account = acc.get("name", email)
                    matched_headers = headers
                    log(f"Found zone for {domain} in [{matched_account}] (Zone ID: {matched_zone_id})", "INFO")
                    break
            except Exception:
                continue

    if not matched_zone_id:
        log(f"No matching Cloudflare account found for {domain} across {len(cf_accounts)} accounts.", "ERROR")
        return {
            "domain": domain,
            "status": "FAILED",
            "reason": "Zone not found in any configured Cloudflare account",
            "cf_account": "-",
            "records": []
        }

    log(f"Fetching A records for {domain}...", "INFO")
    try:
        r = requests.get(f"{BASE_URL}/zones/{matched_zone_id}/dns_records?per_page=100&type=A", headers=matched_headers, timeout=15)
        dns_data = r.json()
    except Exception as e:
        log(f"Failed to fetch DNS records: {e}", "ERROR")
        return {
            "domain": domain,
            "status": "FAILED",
            "reason": f"DNS fetch error: {e}",
            "cf_account": matched_account,
            "records": []
        }

    if not dns_data.get("success"):
        err = dns_data.get("errors", [{}])[0].get("message", "API Error")
        log(f"Cloudflare error fetching records: {err}", "ERROR")
        return {
            "domain": domain,
            "status": "FAILED",
            "reason": err,
            "cf_account": matched_account,
            "records": []
        }

    records = dns_data.get("result", [])
    if not records:
        log(f"No A records found for {domain}.", "WARN")
        return {
            "domain": domain,
            "status": "SUCCESS",
            "reason": "No A records found",
            "cf_account": matched_account,
            "records": []
        }

    results_list = []
    has_error = False

    for rec in records:
        old_ip = rec.get("content", "")
        rec_name = rec.get("name", "")
        rec_id = rec.get("id")
        proxied = rec.get("proxied", False)
        ttl = rec.get("ttl", 1)

        if only_ip and old_ip != only_ip:
            log(f"Skipping {rec_name}: points to {old_ip}, not to the old IP {only_ip}", "INFO")
            results_list.append({
                "record": rec_name,
                "old_ip": old_ip,
                "new_ip": old_ip,
                "status": "SKIPPED",
                "note": f"Not on the old IP {only_ip} - left as it is"
            })
            continue

        if old_ip == new_ip:
            log(f"Skipping {rec_name}: already pointing to {new_ip}", "INFO")
            results_list.append({
                "record": rec_name,
                "old_ip": old_ip,
                "new_ip": new_ip,
                "status": "UNCHANGED",
                "note": "Already pointing to New IP"
            })
            continue

        log(f"Updating {rec_name} ({old_ip} -> {new_ip})...", "INFO")
        update_payload = {
            "type": "A",
            "name": rec_name,
            "content": new_ip,
            "ttl": ttl,
            "proxied": proxied
        }

        try:
            pr = requests.patch(f"{BASE_URL}/zones/{matched_zone_id}/dns_records/{rec_id}", headers=matched_headers, json=update_payload, timeout=15)
            pres = pr.json()
            if pres.get("success"):
                log(f"Updated {rec_name} to {new_ip} (Proxied: {proxied})", "SUCCESS")
                results_list.append({
                    "record": rec_name,
                    "old_ip": old_ip,
                    "new_ip": new_ip,
                    "status": "SUCCESS",
                    "note": f"Changed {old_ip} -> {new_ip}"
                })
            else:
                perr = pres.get("errors", [{}])[0].get("message", "Patch failed")
                log(f"Failed to update {rec_name}: {perr}", "ERROR")
                has_error = True
                results_list.append({
                    "record": rec_name,
                    "old_ip": old_ip,
                    "new_ip": new_ip,
                    "status": "FAILED",
                    "note": perr
                })
        except Exception as e:
            log(f"Network error updating {rec_name}: {e}", "ERROR")
            has_error = True
            results_list.append({
                "record": rec_name,
                "old_ip": old_ip,
                "new_ip": new_ip,
                "status": "FAILED",
                "note": str(e)
            })

    if only_ip and not any(r["status"] != "SKIPPED" for r in results_list):
        log(f"No A record of {domain} points to {only_ip} - nothing was changed.", "WARN")

    final_status = "FAILED" if (has_error and not any(r["status"] == "SUCCESS" for r in results_list)) else ("PARTIAL" if has_error else "SUCCESS")

    return {
        "domain": domain,
        "status": final_status,
        "cf_account": matched_account,
        "records": results_list,
        "total_records": len(records),
        "updated_count": len([r for r in results_list if r["status"] == "SUCCESS"])
    }
