import os
import work_progress
import sys
import json
import ssl
import re
import time
import shutil
import socket
import threading
import urllib.request
import urllib.parse
from datetime import datetime

import secret_store

_cpanel_ssl_lock = threading.Lock()

# one run per domain at a time: a second run for the same domain would revoke
# the certificate the first one is still installing
_domain_locks = {}
_domain_locks_guard = threading.Lock()

def _domain_lock(domain):
    with _domain_locks_guard:
        return _domain_locks.setdefault(domain, threading.Lock())

import cryptography
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization, hashes
from cryptography import x509
from cryptography.x509.oid import NameOID

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

STAGE_VALIDATION    = "Stage 1: Domain Validation & Parsing"
STAGE_CF_SEARCH     = "Stage 2: Cloudflare Zone Lookup"
STAGE_WHM_USER      = "Stage 3: Server & cPanel Account Discovery"
STAGE_KEY_GEN       = "Stage 4: RSA Key & CSR Generation"
STAGE_CF_ISSUE      = "Stage 5: Cloudflare Origin Cert Issuance"
STAGE_CPANEL_INSTALL= "Stage 6: cPanel SSL Certificate Installation"
STAGE_VERIFY        = "Stage 7: Origin & Live HTTPS Verification"
STAGE_CF_CLEAN      = "Stage 8: Old Cloudflare Origin Certs Revocation"
STAGE_CPANEL_CLEAN  = "Stage 9: Old cPanel Certs & Keys Cleanup"

CF_ORIGIN_CA_ROOT_URL = "https://developers.cloudflare.com/ssl/static/origin_ca_rsa_root.pem"
# last known-good copy of the root, refreshed whenever a download validates
CF_ORIGIN_CA_ROOT_FILE = os.path.join(BASE_DIR, "cloudflare_origin_ca_rsa_root.pem")
CF_ORIGIN_CA_SUBJECT_OU = "CloudFlare Origin SSL Certificate Authority"

ssl_unverified = ssl.create_default_context()
ssl_unverified.check_hostname = False
ssl_unverified.verify_mode = ssl.CERT_NONE

ssl_verified = ssl.create_default_context()

def normalize_domain(raw):
    d = str(raw).strip()
    d = re.sub(r"^https?://", "", d, flags=re.IGNORECASE)
    d = d.split("/")[0].split(":")[0].strip()
    return d.lower()

def zone_candidates(domain):
    """'a.b.example.co.uk' -> itself, then every shorter suffix down to two
    labels. Asking Cloudflare for each finds the zone whatever the TLD looks
    like - the old last-two-labels guess missed .co.uk, .com.pk and friends."""
    parts = domain.split(".")
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]

def _is_cf_origin_root(pem):
    try:
        cert = x509.load_pem_x509_certificate(pem.encode())
        ou = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
        ca = cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        return bool(ca and ou and ou[0].value == CF_ORIGIN_CA_SUBJECT_OU)
    except Exception:
        return False

@work_progress.operation("root_certificate")
def fetch_cf_root_ca():
    """Cloudflare's Origin CA root: downloaded when possible, otherwise the
    stored copy. Whatever is returned has been parsed and checked to be that
    root - a broken bundle is never handed to cPanel."""
    try:
        req = urllib.request.Request(CF_ORIGIN_CA_ROOT_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15, context=ssl_verified) as resp:
            pem = resp.read().decode("utf-8").strip() + "\n"
        if _is_cf_origin_root(pem):
            try:
                with open(CF_ORIGIN_CA_ROOT_FILE, "r", encoding="utf-8") as f:
                    same = f.read().strip() == pem.strip()
            except Exception:
                same = False
            if not same:
                try:
                    with open(CF_ORIGIN_CA_ROOT_FILE, "w", encoding="utf-8", newline="\n") as f:
                        f.write(pem)
                except Exception:
                    pass
            return pem
    except Exception:
        pass
    try:
        with open(CF_ORIGIN_CA_ROOT_FILE, "r", encoding="utf-8") as f:
            pem = f.read().strip() + "\n"
        if _is_cf_origin_root(pem):
            return pem
    except Exception:
        pass
    raise Exception("Could not get a valid Cloudflare Origin CA root certificate (download failed "
                    f"and {os.path.basename(CF_ORIGIN_CA_ROOT_FILE)} is missing or damaged).")

def covered_by(host, domain):
    """True when a certificate for domain + *.domain is valid for host."""
    host = host.lower().rstrip(".")
    if host == domain:
        return True
    return host.endswith("." + domain) and "." not in host[: -(len(domain) + 1)]

def served_certificate(ip, domain, port=443, timeout=10):
    """The certificate the server at ip hands out for domain (SNI)."""
    with socket.create_connection((ip, port), timeout=timeout) as sock:
        with ssl_unverified.wrap_socket(sock, server_hostname=domain) as tls:
            return x509.load_der_x509_certificate(tls.getpeercert(True))


class SSLEngine:
    def progress_plan(self, options=None):
        settings = dict(self.config.get("settings", {}))
        settings.update(options or {})
        functions = [self.find_cf_zone, self.cf_ssl_mode, self.zone_a_record_ips,
                     self.find_hosting, self.install_hosts_for, self.generate_rsa_key_and_csr,
                     fetch_cf_root_ca, self.create_cf_origin_cert, self.install_cpanel,
                     self.verify_origin, self.verify_live, self._remove_local_certs]
        if settings.get("delete_old_cf_certs", True):
            functions.append(self.delete_old_cf_certs)
        if settings.get("clean_cpanel_certs_and_keys", True):
            functions.append(self.clean_old_cpanel_ssl)
        return tuple(fn.work_kind for fn in functions)

    def __init__(self, config_file="config.json"):
        self.config_file = config_file
        self.load_config()

    def load_config(self):
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, "r", encoding="utf-8-sig") as f:
                    raw = json.load(f)
            except Exception:
                raw = None
            # stored secrets are encrypted on disk (secret_store); a wrong key is an error, not "no config"
            self.config = secret_store.config_in(raw) if raw is not None else self.default_config()
        else:
            self.config = self.default_config()

        # an old single-server config (whm_config) becomes the first server; a fresh install starts with none
        curr_whm = self.config.get("whm_config", {}) or {}
        if not self.config.get("whm_servers") and not (curr_whm.get("host") or "").strip():
            self.config["whm_servers"] = []
        elif not self.config.get("whm_servers"):
            self.config["whm_servers"] = [{
                "id": "whm_1",
                "name": f"Server 01 ({curr_whm.get('host', 'Default')})",
                "host": curr_whm.get("host", ""),
                "port": curr_whm.get("port", 2087),
                "token": curr_whm.get("token", ""),
                "username": curr_whm.get("username", "root"),
                "active": True
            }]

    def default_config(self):
        return {
            "cf_accounts": [],
            "whm_servers": [],
            "whm_config": {"host": "", "port": 2087, "token": "", "username": "root"},
            "settings": {"output_dir": BASE_DIR, "validity_days": 5475, "rsa_key_size": 2048}
        }

    def save_config(self):
        data = secret_store.config_out(self.config)
        with open(self.config_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    def set_active_whm_server(self, idx):
        servers = self.config.get("whm_servers", [])
        if 0 <= idx < len(servers):
            for i, s in enumerate(servers):
                s["active"] = (i == idx)
            active_s = servers[idx]
            self.config["whm_config"] = {
                "host": active_s.get("host", ""),
                "port": active_s.get("port", 2087),
                "token": active_s.get("token", ""),
                "username": active_s.get("username", "root")
            }
            self.save_config()
            return True, active_s
        return False, None

    # -- Cloudflare --------------------------------------------------------

    def cf_request(self, endpoint, headers, method="GET", data=None, retries=2):
        url = f"https://api.cloudflare.com/client/v4{endpoint}"
        body = json.dumps(data).encode("utf-8") if data else None

        last_error = None
        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(url, data=body, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=25, context=ssl_verified) as resp:
                    raw = resp.read().decode("utf-8")
                    try:
                        return json.loads(raw)
                    except Exception:
                        return {"success": True, "raw_response": raw}
            except urllib.error.HTTPError as e:
                last_error = e

                if e.code in [429, 500, 502, 503, 504] and attempt < retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                try:
                    err_json = json.loads(e.read().decode("utf-8"))
                    return err_json
                except Exception:
                    return {"success": False, "code": e.code, "errors": [{"message": str(e)}]}
            except Exception as e:
                last_error = e
                if attempt < retries:
                    time.sleep(1.5)
                    continue
                return {"success": False, "errors": [{"message": str(e)}]}
        return {"success": False, "errors": [{"message": str(last_error)}]}

    @staticmethod
    def cf_errors(res):
        errs = res.get("errors") or res.get("messages") or res.get("error") or []
        if isinstance(errs, list):
            return "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in errs) or "no reason given"
        return str(errs)

    @staticmethod
    def cf_auth_variants(acc):
        """Every way this account can authenticate. A token is tried first;
        the Global API Key is the fallback when the token lacks a permission
        (Origin CA certificates need 'SSL and Certificates: Edit')."""
        variants = []
        if acc.get("token"):
            variants.append(("API Token", {"Authorization": f"Bearer {acc['token'].replace('Bearer ', '').strip()}",
                                           "Content-Type": "application/json"}))
        if acc.get("key") and acc.get("email"):
            variants.append(("Global API Key", {"X-Auth-Key": acc["key"].strip(), "X-Auth-Email": acc["email"].strip(),
                                                "Content-Type": "application/json"}))
        if acc.get("key") and not acc.get("email"):
            variants.append(("Origin CA Key", {"X-Auth-User-Service-Key": acc["key"].strip(),
                                               "Content-Type": "application/json"}))
        return variants

    @work_progress.operation("find_zone")
    def find_cf_zone(self, domain, log_cb=None):
        """The zone holding domain, in whichever account has it. An active
        zone wins over a pending one."""
        checked_accounts = []
        fallback = None
        for acc in self.config.get("cf_accounts", []):
            acc_name = acc.get("name", "Unknown Account")
            checked_accounts.append(acc_name)
            for auth_label, headers in self.cf_auth_variants(acc):
                hit = None
                for name in zone_candidates(domain):
                    res = self.cf_request(f"/zones?name={urllib.parse.quote(name)}", headers)
                    zones = res.get("result") or []
                    if res.get("success") and zones:
                        hit = zones[0]
                        break
                    if not res.get("success"):
                        break        # this auth cannot list zones - try the next one
                if not hit:
                    continue
                match = {"account_name": acc_name, "account": acc, "zone_id": hit["id"],
                         "zone_name": hit["name"], "headers": headers, "auth_label": auth_label,
                         "status": hit.get("status")}
                if hit.get("status") == "active":
                    if log_cb:
                        log_cb(f"  [Cloudflare] Zone '{hit['name']}' found in '{acc_name}' via {auth_label} "
                               f"(ID: {hit['id']}, Status: active)", "SUCCESS")
                    return match
                fallback = fallback or match
                break
        if fallback:
            if log_cb:
                log_cb(f"  [Cloudflare] Zone '{fallback['zone_name']}' found in '{fallback['account_name']}' "
                       f"but its status is '{fallback['status']}' - nameservers may not point to Cloudflare yet.",
                       "WARN")
            return fallback
        return {"checked_accounts": checked_accounts}

    @work_progress.operation("read_tls_mode")
    def cf_ssl_mode(self, zone_id, headers):
        res = self.cf_request(f"/zones/{zone_id}/settings/ssl", headers)
        return (res.get("result") or {}).get("value") if res.get("success") else None

    @work_progress.operation("read_dns")
    def zone_a_record_ips(self, zone_id, headers, domain):
        res = self.cf_request(f"/zones/{zone_id}/dns_records?type=A&name={urllib.parse.quote(domain)}", headers)
        return [r.get("content") for r in (res.get("result") or []) if r.get("content")]

    def list_origin_certs(self, zone_id, headers):
        res = self.cf_request(f"/certificates?zone_id={zone_id}", headers)
        return res.get("result") or [] if res.get("success") else []

    def revoke_origin_cert(self, cert_id, headers):
        res = self.cf_request(f"/certificates/{cert_id}", headers, method="DELETE")
        return bool(res.get("success")), self.cf_errors(res)

    @work_progress.operation("clean_cf_certificates")
    def delete_old_cf_certs(self, zone_id, headers, domain, keep_id, log_cb=None):
        """Revoke the zone's older origin certificates for this domain only -
        never the one just installed, and never certificates issued for other
        hostnames in the zone (those may be serving another server)."""
        revoked = 0
        for c in self.list_origin_certs(zone_id, headers):
            cid = str(c.get("id") or "")
            hosts = [h.lower() for h in c.get("hostnames") or []]
            if not cid or cid == str(keep_id) or c.get("revoked_at"):
                continue
            if not hosts or not all(h == domain or h == f"*.{domain}" for h in hosts):
                if log_cb:
                    log_cb(f"  [Cloudflare] Kept origin cert {cid} - it covers other hostnames "
                           f"({', '.join(hosts)}).", "INFO")
                continue
            ok, err = self.revoke_origin_cert(cid, headers)
            if ok:
                revoked += 1
                if log_cb:
                    log_cb(f"  [Cloudflare] Revoked old origin cert {cid}.", "SUCCESS")
            elif log_cb:
                log_cb(f"  [Cloudflare] Could not revoke {cid}: {err}", "WARN")
        if log_cb and not revoked:
            log_cb("  [Cloudflare] No older origin certificates to revoke.", "INFO")
        return revoked

    @work_progress.operation("generate_key")
    def generate_rsa_key_and_csr(self, domain, target_dir, log_cb=None, save=True):
        key_size = int(self.config.get("settings", {}).get("rsa_key_size", 2048))
        if log_cb:
            log_cb(f"  [Crypto] Generating {key_size}-bit RSA Private Key...", "INFO")

        key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
        key_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption()
        ).decode('utf-8')

        csr_builder = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, domain),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, domain),
            x509.NameAttribute(NameOID.COUNTRY_NAME, "US")
        ])).add_extension(
            x509.SubjectAlternativeName([x509.DNSName(domain), x509.DNSName(f"*.{domain}")]),
            critical=False
        )
        csr = csr_builder.sign(key, hashes.SHA256())
        csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode('utf-8')

        if save:
            self.save_files(target_dir, {f"{domain}.key": key_pem, f"{domain}.csr": csr_pem})

        if log_cb:
            log_cb(f"  [Crypto] Key & CSR generated.", "SUCCESS")
        return key_pem, csr_pem

    @staticmethod
    def save_files(target_dir, files):
        os.makedirs(target_dir, exist_ok=True)
        for name, text in files.items():
            with open(os.path.join(target_dir, name), "w", encoding="utf-8") as f:
                f.write(text)

    @work_progress.operation("issue_certificate")
    def create_cf_origin_cert(self, domain, csr_pem, cf_match, validity_days=5475, log_cb=None):
        """Issue the origin certificate, trying each of the account's auth
        methods until one is allowed to. Returns (cert dict, headers used)."""
        payload = {
            "hostnames": [domain, f"*.{domain}"],
            "requested_validity": validity_days,
            "request_type": "origin-rsa",
            "csr": csr_pem
        }
        if log_cb:
            span = f"{validity_days // 365}-year" if validity_days >= 365 else f"{validity_days}-day"
            log_cb(f"  [Cloudflare] Requesting {span} Origin CA certificate...", "INFO")
        tried = [(cf_match["auth_label"], cf_match["headers"])]
        tried += [v for v in self.cf_auth_variants(cf_match.get("account") or {}) if v[0] != cf_match["auth_label"]]
        reasons = []
        for label, headers in tried:
            res = self.cf_request("/certificates", headers, method="POST", data=payload)
            cert_data = res.get("result")
            if res.get("success") and isinstance(cert_data, dict) and cert_data.get("certificate"):
                if log_cb:
                    log_cb(f"  [Cloudflare] Certificate issued via {label} (ID: {cert_data.get('id')}).", "SUCCESS")
                return cert_data, headers
            reasons.append(f"{label}: {self.cf_errors(res)}")
            if log_cb and len(tried) > 1:
                log_cb(f"  [Cloudflare] {label} could not issue it ({self.cf_errors(res)}) - trying the next "
                       f"credential...", "WARN")
        raise Exception("Cloudflare Certificate Generation Failed: " + " | ".join(reasons))

    # -- WHM / cPanel ------------------------------------------------------

    @staticmethod
    def _server_port(server):
        try:
            return int(server.get("port", 2087) or 2087)
        except Exception:
            return 2087

    def whm_api(self, server, func, params=None, timeout=30):
        query = {"api.version": "1"}
        query.update(params or {})
        url = f"https://{server['host']}:{self._server_port(server)}/json-api/{func}"
        req = urllib.request.Request(url, data=urllib.parse.urlencode(query).encode("utf-8"),
                                     headers={"Authorization": f"whm root:{server['token']}",
                                              "Content-Type": "application/x-www-form-urlencoded"},
                                     method="POST")
        last = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=ssl_unverified) as resp:
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise Exception(f"WHM Server Authentication Failed on {server.get('name')} (HTTP {e.code}). "
                                    f"Please verify its WHM API Token.")
                last = e
            except Exception as e:
                last = e
            time.sleep(1.5 * (attempt + 1))
        raise Exception(f"Failed to connect to WHM Server {server.get('name')} ({server['host']}) -> {last}")

    def call_whm_cpanel(self, cpanel_user, module, function, params=None, server=None):
        server = server or self._legacy_server()
        post_data = {
            "cpanel_jsonapi_user": cpanel_user,
            "cpanel_jsonapi_apiversion": "3",
            "cpanel_jsonapi_module": module,
            "cpanel_jsonapi_func": function
        }
        if params:
            post_data.update(params)
        try:
            return self.whm_api(server, "cpanel", post_data)
        except Exception as e:
            return {"result": {"status": 0, "errors": [str(e)]}}

    def _legacy_server(self):
        c = self.config.get("whm_config", {})
        return {"name": c.get("host", ""), "host": c.get("host", ""), "port": c.get("port", 2087),
                "token": c.get("token", "")}

    def fallback_whm_install_cert(self, server, domain, cert_pem, key_pem, root_pem):
        try:
            return self.whm_api(server, "installssl", {"domain": domain, "crt": cert_pem, "key": key_pem,
                                                       "cab": root_pem}, timeout=60)
        except Exception as e:
            return {"metadata": {"result": 0, "reason": str(e)}}

    def _owner_on(self, server, domain):
        res = self.whm_api(server, "getdomainowner", {"domain": domain})
        return ((res.get("data") or {}).get("user") or "").strip()

    @work_progress.operation("find_hosting")
    def find_hosting(self, domain, cf_ips=None, log_cb=None, scoped_servers=None):
        """Which active server and cPanel account serve this domain. SSL is
        only ever installed on the active server(s) picked under "Working
        Servers" - when the domain lives on another server, the run stops
        here, before anything is issued or changed, and says where it is.
        When more than one active server has it (an old copy left after a
        migration), the one the Cloudflare A record points at wins."""
        configured = [s for s in self.config.get("whm_servers", []) if s.get("host") and s.get("token")]
        if not configured:
            raise Exception("No WHM server is configured. Add one in 'WHM Server Settings'.")
        # only the ticked servers - none ticked means none, not "all of them"
        if scoped_servers is not None:
            scoped_ids = {x.get("id") for x in scoped_servers if isinstance(x, dict)}
            servers = [s for s in configured if s.get("id") in scoped_ids]
        else:
            scope_set = any("active" in s for s in self.config.get("whm_servers", []))
            servers = [s for s in configured if s.get("active")] if scope_set else configured
        if not servers:
            raise Exception("No server is selected. Tick at least one under Working Servers "
                            "(bottom left). Nothing was changed.")
        if log_cb:
            log_cb(f"  [WHM] Active server(s): {', '.join(s.get('name', s['host']) for s in servers)}", "INFO")
        found, errors = [], []
        for s in servers:
            try:
                user = self._owner_on(s, domain)
            except Exception as e:
                errors.append(str(e))
                continue
            if not user:
                continue
            acct = {}
            try:
                lr = self.whm_api(s, "listaccts", {"searchtype": "user", "search": f"^{re.escape(user)}$",
                                                   "want": "user,domain,ip,suspended,suspendreason"})
                acct = next((a for a in (lr.get("data") or {}).get("acct") or [] if a.get("user") == user), {})
            except Exception:
                pass
            found.append({"server": s, "user": user, "ip": acct.get("ip") or s["host"],
                          "suspended": str(acct.get("suspended", "0")) == "1",
                          "suspendreason": acct.get("suspendreason", "")})
            if log_cb:
                log_cb(f"  [WHM] '{domain}' is on {s.get('name')} (cPanel user '{user}', IP {found[-1]['ip']})", "INFO")
        if not found:
            names = ", ".join(s.get("name", s["host"]) for s in servers)
            extra = f"\nServer errors: {'; '.join(errors)}" if errors else ""
            # look (read-only) at the other servers only to say where it is
            elsewhere = []
            for s in configured:
                if s in servers:
                    continue
                try:
                    if self._owner_on(s, domain):
                        elsewhere.append(s.get("name", s["host"]))
                except Exception:
                    pass
            hint = (f"\nIt is on: {', '.join(elsewhere)} - make that server active under 'Working Servers' "
                    f"and run again." if elsewhere else
                    "\nAction: Verify this domain exists as a cPanel account, addon, parked or subdomain "
                    "on the active server.")
            raise Exception(f"Domain '{domain}' is not hosted on the active server(s) ({names}). "
                            f"Nothing was changed.{hint}{extra}")
        pick = None
        if len(found) > 1 and cf_ips:
            pick = next((f for f in found if f["ip"] in cf_ips or f["server"]["host"] in cf_ips), None)
            if pick and log_cb:
                log_cb(f"  [WHM] Found on {len(found)} servers - using {pick['server'].get('name')}, the one "
                       f"Cloudflare points to ({', '.join(cf_ips)}).", "INFO")
        if not pick:
            pick = found[0]
            if len(found) > 1 and log_cb:
                log_cb(f"  [WHM] Found on {len(found)} servers and Cloudflare points to none of them - "
                       f"using {pick['server'].get('name')}.", "WARN")
        if pick["suspended"]:
            raise Exception(f"Account '{pick['user']}' for domain '{domain}' is SUSPENDED on "
                            f"{pick['server'].get('name')} (Reason: {pick['suspendreason'] or 'Unknown'}). "
                            f"Cannot install SSL on suspended account.")
        if log_cb:
            log_cb(f"  [WHM] Installing on {pick['server'].get('name')} for cPanel user '{pick['user']}'.", "SUCCESS")
        return pick

    @work_progress.operation("read_virtual_hosts")
    def install_hosts_for(self, server, cpanel_user, domain):
        """The domain plus those of the account's subdomains the new
        certificate is valid for (sub.domain). Subdomains belonging to other
        domains on the same account are left alone."""
        hosts = [domain]
        res = self.call_whm_cpanel(cpanel_user, "DomainInfo", "list_domains", server=server)
        data = (res.get("result") or {}).get("data") or {}
        for s in data.get("sub_domains") or []:
            s = str(s).lower()
            if s != domain and covered_by(s, domain) and s not in hosts:
                hosts.append(s)
        return hosts

    @work_progress.operation("install_certificate")
    def install_cpanel(self, server, cpanel_user, hosts, cert_pem, key_pem, root_pem, target_dir, log_cb=None):
        """Install on every host. cPanel replaces whatever certificate a host
        had, so nothing is deleted beforehand - a failed install leaves the
        old certificate serving instead of none at all."""
        backup_dir = os.path.join(target_dir, "backup_old_certs")
        os.makedirs(backup_dir, exist_ok=True)
        try:
            backup = {"timestamp": datetime.now().isoformat(), "server": server.get("name"), "user": cpanel_user}
            for fn in ("installed_hosts", "list_certs", "list_keys"):
                backup[fn] = (self.call_whm_cpanel(cpanel_user, "SSL", fn, server=server).get("result") or {}).get("data")
            with open(os.path.join(backup_dir, "cpanel_existing_ssl_backup.json"), "w", encoding="utf-8") as f:
                json.dump(backup, f, indent=2)
        except Exception:
            pass

        installed = []
        for host in hosts:
            if log_cb:
                log_cb(f"  [cPanel] Installing SSL on: {host}...", "INFO")
            res = {}
            for attempt in range(2):
                res = self.call_whm_cpanel(cpanel_user, "SSL", "install_ssl",
                                           {"domain": host, "cert": cert_pem, "key": key_pem, "cabundle": root_pem},
                                           server=server)
                if (res.get("result") or {}).get("status") == 1:
                    break
                time.sleep(2)
            ok = (res.get("result") or {}).get("status") == 1
            if not ok:
                fb = self.fallback_whm_install_cert(server, host, cert_pem, key_pem, root_pem)
                ok = (fb.get("metadata") or {}).get("result") == 1
                if ok and log_cb:
                    log_cb(f"  [cPanel] (Fallback) Installed on {host} via WHM installssl.", "SUCCESS")
            if ok:
                installed.append(host)
                if log_cb:
                    log_cb(f"  [cPanel] Installed on {host}.", "SUCCESS")
            elif log_cb:
                errs = (res.get("result") or {}).get("errors") or "rejected by UAPI and WHM"
                log_cb(f"  [cPanel] Failed to install on {host}: {errs}", "ERROR")
        return installed

    @work_progress.operation("clean_cpanel_certificates")
    def clean_old_cpanel_ssl(self, server, cpanel_user, domain, log_cb=None):
        """Remove stored certificates for this domain that no host uses any
        more, and their keys. Stored items of the account's other domains,
        and anything still installed somewhere, are kept."""
        installed = (self.call_whm_cpanel(cpanel_user, "SSL", "installed_hosts", server=server)
                     .get("result") or {}).get("data") or []
        in_use = {str((h.get("certificate") or {}).get("id") or "") for h in installed}
        in_use_mod = {str((h.get("certificate") or {}).get("modulus") or "") for h in installed}
        certs = (self.call_whm_cpanel(cpanel_user, "SSL", "list_certs", server=server).get("result") or {}).get("data") or []
        dropped_mod, n_certs = set(), 0
        for c in certs:
            cid = str(c.get("id") or "")
            # cPanel lists the subject CN among "domains" too ("CloudFlare Origin
            # Certificate" for every origin cert) - only real hostnames count
            names = [str(d).lower() for d in c.get("domains") or []
                     if "." in str(d) and " " not in str(d).strip()]
            if not cid or cid in in_use or not names or not all(covered_by(n[2:] if n.startswith("*.") else n, domain)
                                                               for n in names):
                continue
            r = self.call_whm_cpanel(cpanel_user, "SSL", "delete_cert", {"id": cid}, server=server)
            if (r.get("result") or {}).get("status") == 1:
                n_certs += 1
                dropped_mod.add(str(c.get("modulus") or ""))
        keys = (self.call_whm_cpanel(cpanel_user, "SSL", "list_keys", server=server).get("result") or {}).get("data") or []
        n_keys = 0
        for k in keys:
            mod = str(k.get("modulus") or "")
            if k.get("id") and mod and mod in dropped_mod and mod not in in_use_mod:
                r = self.call_whm_cpanel(cpanel_user, "SSL", "delete_key", {"id": k["id"]}, server=server)
                if (r.get("result") or {}).get("status") == 1:
                    n_keys += 1
        if log_cb:
            log_cb(f"  [cPanel] Cleaned {n_certs} unused old cert(s) and {n_keys} key(s) for {domain}.",
                   "SUCCESS" if (n_certs or n_keys) else "INFO")

    @work_progress.operation("verify_origin")
    def verify_origin(self, ip, hosts, new_serial, log_cb=None, wait=45):
        """Ask the server itself which certificate it serves for each host.
        Apache reloads after an install, so this waits a little for it."""
        pending = list(hosts)
        deadline = time.time() + wait
        last = {}
        while pending and time.time() < deadline:
            for h in list(pending):
                try:
                    cert = served_certificate(ip, h)
                    last[h] = f"serial {cert.serial_number:x}"[:30]
                    if cert.serial_number == new_serial:
                        pending.remove(h)
                        if log_cb:
                            log_cb(f"  [Verify] {h}: the server now serves the new origin certificate.", "SUCCESS")
                except Exception as e:
                    last[h] = f"{type(e).__name__}: {e}"[:120]
            if pending:
                time.sleep(3)
        return pending, last

    @work_progress.operation("verify_live_https")
    def verify_live(self, domain, log_cb=None):
        """Through Cloudflare: 525/526 mean the edge cannot use the origin
        certificate - that is a failed install, not a note."""
        status, note = None, ""
        for attempt in range(3):
            try:
                req = urllib.request.Request(f"https://{domain}/", headers={"User-Agent": "Mozilla/5.0 SSL-Verify"})
                with urllib.request.urlopen(req, timeout=20, context=ssl_verified) as resp:
                    status = resp.status
            except urllib.error.HTTPError as e:
                status = e.code
            except Exception as e:
                note = f"{type(e).__name__}: {e}"[:160]
            if status and status not in (525, 526):
                break
            time.sleep(4)
        if status in (525, 526):
            raise Exception(f"Cloudflare answers HTTP {status} for https://{domain} - it cannot use the origin "
                            f"certificate (SSL handshake / invalid certificate).")
        if log_cb:
            if status:
                log_cb(f"  [Verify] Live https://{domain} through Cloudflare -> HTTP {status}", "SUCCESS")
            else:
                log_cb(f"  [Verify] Live https://{domain} could not be fetched from here ({note}) - the origin "
                       f"check above already passed.", "WARN")
        return status

    # -- the run -------------------------------------------------------------

    def process_single_domain(self, raw_domain, log_cb=None, options=None):
        domain = normalize_domain(raw_domain)
        lock = _domain_lock(domain)
        if not lock.acquire(blocking=False):
            if log_cb:
                log_cb(f"  [{domain}] Another SSL run for this domain is in progress - waiting for it...", "WARN")
            lock.acquire()
        try:
            result = self._process_single_domain(raw_domain, log_cb, options)
            self._remove_local_certs(result, options, log_cb)
            return result
        finally:
            lock.release()

    @work_progress.operation("local_cleanup")
    def _remove_local_certs(self, result, options=None, log_cb=None):
        """The run is over, so the key / certificate files saved under "Sites SSL Data/<domain>" are
        deleted - the server already holds the installed copy. A finished (SUCCESS) domain loses its
        whole folder; after a failure only the key / certificate files go, and the backup of the
        server's previous certificates stays for a manual rollback.
        Turn off with settings.delete_local_certs = false."""
        try:
            settings = dict(self.config.get("settings", {}))
            settings.update(options or {})
            if not settings.get("delete_local_certs", True):
                return
            domain = str(result.get("domain") or "")
            output_root = settings.get("output_dir") or BASE_DIR
            if not os.path.exists(output_root):
                output_root = BASE_DIR
            root = os.path.realpath(os.path.join(output_root, "Sites SSL Data"))
            target = os.path.realpath(os.path.join(root, domain))
            # only ever the folder of this one domain, directly inside "Sites SSL Data"
            if not domain or os.path.dirname(target) != root or not os.path.isdir(target):
                return
            removed = 0
            if result.get("status") == "SUCCESS":
                removed = sum(len(files) for _d, _s, files in os.walk(target))
                shutil.rmtree(target)
                result["target_dir"] = ""
            else:
                for name in os.listdir(target):
                    path = os.path.join(target, name)
                    if os.path.isfile(path) and name.lower().endswith((".key", ".csr", ".crt", ".pem")):
                        os.remove(path)
                        removed += 1
                try:
                    os.rmdir(target)            # only when nothing else is in it
                except OSError:
                    pass
            if removed and log_cb:
                log_cb(f"  [Cleanup] {removed} local key / certificate file(s) for {domain} deleted - "
                       f"the installed copy lives on the server.", "SUCCESS")
        except Exception as e:
            if log_cb:
                log_cb(f"  [Cleanup] Could not delete the local certificate files: {e}", "WARN")

    def _process_single_domain(self, raw_domain, log_cb=None, options=None):
        """Issue a Cloudflare Origin certificate and install it, in an order
        that can never leave a site worse off than before:

          find the zone and the server first (nothing is touched yet),
          issue the new certificate, install it, prove the server serves it,
          and only then revoke the old certificates and clean old copies.

        If anything fails after the new certificate was issued, that new
        certificate is revoked again and the old one keeps serving.
        """
        settings = dict(self.config.get("settings", {}))
        settings.update(options or {})
        current_stage = STAGE_VALIDATION
        domain = ""
        issued = None          # (cert id, headers) while the new cert is not yet proven
        try:
            domain = normalize_domain(raw_domain)
            if not domain or "." not in domain:
                raise ValueError(f"Invalid domain format: '{raw_domain}'. Expected format: 'example.com'")

            output_root = settings.get("output_dir") or BASE_DIR
            if not os.path.exists(output_root):
                output_root = BASE_DIR
            target_dir = os.path.join(output_root, "Sites SSL Data", domain)
            os.makedirs(target_dir, exist_ok=True)

            if log_cb:
                log_cb("--------------------------------------------------", "INFO")
                log_cb(f"Processing Domain: {domain}", "INFO")
                log_cb(f"Output Storage: {target_dir}", "INFO")
                log_cb("--------------------------------------------------", "INFO")

            current_stage = STAGE_CF_SEARCH
            cf_match = self.find_cf_zone(domain, log_cb)
            if not isinstance(cf_match, dict) or "zone_id" not in cf_match:
                checked = cf_match.get("checked_accounts", []) if isinstance(cf_match, dict) else []
                raise Exception(
                    f"Domain '{domain}' was not found in any Cloudflare account!\n"
                    f"Checked Accounts: [{', '.join(checked) or 'None configured'}]\n"
                    f"Action: Verify domain is added to one of your Cloudflare accounts and nameservers are pointing to Cloudflare."
                )
            zone_id, account_name = cf_match["zone_id"], cf_match["account_name"]
            mode = self.cf_ssl_mode(zone_id, cf_match["headers"])
            if mode not in ("full", "strict"):
                work_progress.skip("verify_live_https")
            if log_cb:
                log_cb(f"  [Cloudflare] SSL/TLS mode: {mode or 'unknown'}", "INFO")
            cf_ips = self.zone_a_record_ips(zone_id, cf_match["headers"], domain)

            current_stage = STAGE_WHM_USER
            hosting = self.find_hosting(domain, cf_ips, log_cb, scoped_servers=settings.get("servers"))
            server, cpanel_user, ip = hosting["server"], hosting["user"], hosting["ip"]
            hosts = self.install_hosts_for(server, cpanel_user, domain)
            if log_cb:
                log_cb(f"  [cPanel] Hosts to install on: {', '.join(hosts)}", "INFO")

            current_stage = STAGE_KEY_GEN
            key_pem, csr_pem = self.generate_rsa_key_and_csr(domain, target_dir, log_cb, save=False)
            cf_root_pem = fetch_cf_root_ca()

            current_stage = STAGE_CF_ISSUE
            val_days = int(settings.get("validity_days", 5475))
            cert_info, cf_headers = self.create_cf_origin_cert(domain, csr_pem, cf_match, val_days, log_cb)
            issued = (cert_info.get("id"), cf_headers)
            new_cert_pem = cert_info["certificate"]
            new_cert = x509.load_pem_x509_certificate(new_cert_pem.encode())

            current_stage = STAGE_CPANEL_INSTALL
            with _cpanel_ssl_lock:
                installed_hosts = self.install_cpanel(server, cpanel_user, hosts, new_cert_pem, key_pem,
                                                      cf_root_pem, target_dir, log_cb)
            if domain not in installed_hosts:
                raise Exception(f"cPanel on {server.get('name')} rejected the certificate for '{domain}'.\n"
                                f"Action: Check WHM SSL/TLS status or verify the domain's virtualhost is active.")

            current_stage = STAGE_VERIFY
            pending, seen = self.verify_origin(ip, installed_hosts, new_cert.serial_number, log_cb)
            if domain in pending:
                raise Exception(f"The server ({ip}) still does not serve the new certificate for '{domain}' "
                                f"({seen.get(domain, 'no answer')}).")
            for h in pending:
                if log_cb:
                    log_cb(f"  [Verify] {h}: new certificate not seen yet ({seen.get(h)}).", "WARN")
            if mode in ("full", "strict"):
                self.verify_live(domain, log_cb)
            elif log_cb:
                log_cb(f"  [Cloudflare] SSL/TLS mode is '{mode}', so Cloudflare does not use the origin "
                       f"certificate yet. Set it to Full (strict) in Cloudflare when the site is ready.", "WARN")
            issued = None      # proven - from here on it stays
            # the folder only ever holds the key + certificate the server really uses
            self.save_files(target_dir, {
                f"{domain}.key": key_pem, f"{domain}.csr": csr_pem, f"{domain}.crt": new_cert_pem,
                "cloudflare_origin_ca_root.crt": cf_root_pem,
                f"{domain}.fullchain.crt": new_cert_pem.strip() + "\n" + cf_root_pem.strip() + "\n"})

            current_stage = STAGE_CF_CLEAN
            if settings.get("delete_old_cf_certs", True):
                self.delete_old_cf_certs(zone_id, cf_headers, domain, cert_info.get("id"), log_cb)

            current_stage = STAGE_CPANEL_CLEAN
            if settings.get("clean_cpanel_certs_and_keys", True):
                with _cpanel_ssl_lock:
                    self.clean_old_cpanel_ssl(server, cpanel_user, domain, log_cb)

            return {
                "domain": domain,
                "status": "SUCCESS",
                "cpanel_user": cpanel_user,
                "server": server.get("name"),
                "cf_account": account_name,
                "cf_ssl_mode": mode,
                "installed_hosts": installed_hosts,
                "target_dir": target_dir,
                "failed_stage": None,
                "error_reason": None
            }

        except Exception as e:
            err_str = str(e)
            if issued and issued[0]:
                ok, why = self.revoke_origin_cert(issued[0], issued[1])
                if log_cb:
                    log_cb(f"  [Rollback] New origin cert {issued[0]} "
                           f"{'revoked - the previous certificate keeps serving' if ok else 'could not be revoked: ' + why}.",
                           "WARN")

            suggestion = "Please review the execution log above."
            if "not found in any Cloudflare account" in err_str:
                suggestion = "1. Confirm which Cloudflare account holds this domain.\n2. Ensure the API token in settings has Zone.Zone:Read and SSL/TLS Origin CA permissions."
            elif "not hosted on the active server" in err_str:
                suggestion = "Select the server that hosts this domain under 'Working Servers' (sidebar), then run again."
            elif "Authentication Failed" in err_str:
                suggestion = "1. Go to 'WHM Server Settings' tab in GUI.\n2. Click 'Test WHM Connection' and generate a new API token if needed."
            elif "Cloudflare Certificate Generation Failed" in err_str:
                suggestion = "Cloudflare rejected the certificate. Give the API token 'SSL and Certificates: Edit', or add the Global API Key to this Cloudflare account."
            elif "HTTP 525" in err_str or "HTTP 526" in err_str or "does not serve the new certificate" in err_str:
                suggestion = "The certificate did not take effect on the server. Check the domain's SSL vhost in WHM (SSL/TLS > Manage SSL Hosts)."

            return {
                "domain": domain or raw_domain,
                "status": "FAILED",
                "failed_stage": current_stage,
                "error_reason": err_str,
                "suggestion": suggestion,
                "cpanel_user": "-",
                "cf_account": "-",
                "installed_hosts": [],
                "target_dir": ""
            }
