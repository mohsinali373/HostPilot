import requests
import json

BASE_URL = "https://api.cloudflare.com/client/v4"

def get_auth_headers(acc):
    email = acc.get("email", "").strip()
    key = acc.get("key", "").strip()
    tok = acc.get("token", "").strip()

    if email and key:
        return {"X-Auth-Key": key, "X-Auth-Email": email, "Content-Type": "application/json"}
    elif tok:
        clean_tok = tok.replace("Bearer ", "").strip()
        return {"Authorization": f"Bearer {clean_tok}", "Content-Type": "application/json"}
    return None

def normalize_domain(domain):
    d = str(domain).strip().lower()
    if "://" in d:
        d = d.split("://", 1)[1]
    return d.split("/")[0].split(":")[0].strip()

def find_domain_across_all_accounts(domain, cf_accounts):
    clean_dom = normalize_domain(domain)
    if not clean_dom:
        return {"found": False, "error": "Empty domain specified"}

    all_matches = []
    for acc in cf_accounts:
        headers = get_auth_headers(acc)
        if not headers:
            continue

        try:
            r = requests.get(f"{BASE_URL}/zones?name={clean_dom}", headers=headers, timeout=12)
            res = r.json()
            if res.get("success") and res.get("result"):
                for z in res["result"]:
                    all_matches.append({
                        "account": acc,
                        "account_name": acc.get("name", ""),
                        "account_email": acc.get("email", ""),
                        "zone_id": z["id"],
                        "name": z["name"],
                        "status": z.get("status", "unknown"),
                        "name_servers": z.get("name_servers", []),
                        "paused": z.get("paused", False),
                        "created_on": z.get("created_on", "")
                    })
        except Exception:
            continue

    if not all_matches:
        return {"found": False, "domain": clean_dom, "error": f"Domain '{clean_dom}' not found in any configured Cloudflare account."}

    active_match = next((m for m in all_matches if m["status"] == "active"), None)
    best_match = active_match if active_match else all_matches[0]

    return {
        "found": True,
        "domain": clean_dom,
        "account": best_match["account"],
        "account_name": best_match["account_name"],
        "account_email": best_match["account_email"],
        "zone_id": best_match["zone_id"],
        "status": best_match["status"],
        "name_servers": best_match["name_servers"],
        "paused": best_match["paused"],
        "created_on": best_match["created_on"],
        "all_matches": all_matches
    }

def fetch_dns_records(zone_id, acc):
    headers = get_auth_headers(acc)
    if not headers:
        return [], "Missing authentication headers"

    try:
        r = requests.get(f"{BASE_URL}/zones/{zone_id}/dns_records?per_page=100", headers=headers, timeout=15)
        res = r.json()
        if not res.get("success"):
            err = res.get("errors", [{}])[0].get("message", "Failed to fetch DNS records")
            return [], err

        records = []
        for d in res.get("result", []):
            records.append({
                "id": d["id"],
                "type": d.get("type", ""),
                "name": d.get("name", ""),
                "content": d.get("content", ""),
                "proxied": d.get("proxied", False),
                "ttl": d.get("ttl", 1),
                "priority": d.get("priority", "-")
            })
        return records, None
    except Exception as e:
        return [], str(e)

def _ttl(value):
    """TTL from the form; 1 is Cloudflare's "Auto", also used when the field is empty or not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 1

def create_dns_record(zone_id, acc, record_dict):
    headers = get_auth_headers(acc)
    if not headers:
        return False, "Missing credentials"

    payload = {
        "type": record_dict.get("type", "A").upper(),
        "name": record_dict.get("name", "").strip(),
        "content": record_dict.get("content", "").strip(),
        "proxied": bool(record_dict.get("proxied", False)),
        "ttl": _ttl(record_dict.get("ttl", 1))
    }
    if payload["type"] == "MX":
        try:
            payload["priority"] = int(record_dict.get("priority", 1))
        except Exception:
            payload["priority"] = 1

    try:
        r = requests.post(f"{BASE_URL}/zones/{zone_id}/dns_records", headers=headers, json=payload, timeout=15)
        res = r.json()
        if res.get("success"):
            return True, res.get("result")
        else:
            err = res.get("errors", [{}])[0].get("message", "Record creation failed")
            return False, err
    except Exception as e:
        return False, str(e)

def update_dns_record(zone_id, acc, record_id, record_dict):
    headers = get_auth_headers(acc)
    if not headers:
        return False, "Missing credentials"

    payload = {
        "type": record_dict.get("type", "A").upper(),
        "name": record_dict.get("name", "").strip(),
        "content": record_dict.get("content", "").strip(),
        "proxied": bool(record_dict.get("proxied", False)),
        "ttl": _ttl(record_dict.get("ttl", 1))
    }
    if payload["type"] == "MX":
        try:
            payload["priority"] = int(record_dict.get("priority", 1))
        except Exception:
            payload["priority"] = 1

    try:
        r = requests.put(f"{BASE_URL}/zones/{zone_id}/dns_records/{record_id}", headers=headers, json=payload, timeout=15)
        res = r.json()
        if res.get("success"):
            return True, res.get("result")
        else:
            err = res.get("errors", [{}])[0].get("message", "Record update failed")
            return False, err
    except Exception as e:
        return False, str(e)

def delete_dns_record(zone_id, acc, record_id):
    headers = get_auth_headers(acc)
    if not headers:
        return False, "Missing credentials"

    try:
        r = requests.delete(f"{BASE_URL}/zones/{zone_id}/dns_records/{record_id}", headers=headers, timeout=15)
        res = r.json()
        if res.get("success"):
            return True, "Record deleted successfully"
        else:
            err = res.get("errors", [{}])[0].get("message", "Record deletion failed")
            return False, err
    except Exception as e:
        return False, str(e)

def fetch_origin_certificates(zone_id, acc):
    headers = get_auth_headers(acc)
    if not headers:
        return [], "Missing credentials"

    try:
        r = requests.get(f"{BASE_URL}/certificates?zone_id={zone_id}", headers=headers, timeout=15)
        res = r.json()
        if not res.get("success"):
            err = res.get("errors", [{}])[0].get("message", "Failed to fetch certificates")
            return [], err

        certs = []
        for c in res.get("result", []):
            certs.append({
                "id": c.get("id"),
                "hostnames": c.get("hostnames", []),
                "expires_on": c.get("expires_on", ""),
                "request_type": c.get("request_type", ""),
                "status": "Revoked" if c.get("revoked_at") else "Active"
            })
        return certs, None
    except Exception as e:
        return [], str(e)

def revoke_origin_certificate(certificate_id, acc):
    headers = get_auth_headers(acc)
    if not headers:
        return False, "Missing credentials"

    try:
        r = requests.delete(f"{BASE_URL}/certificates/{certificate_id}", headers=headers, timeout=15)
        res = r.json()
        if res.get("success"):
            return True, "Certificate revoked successfully"
        else:
            err = res.get("errors", [{}])[0].get("message", "Revocation failed")
            return False, err
    except Exception as e:
        return False, str(e)
