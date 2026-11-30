"""WP Site Builder: put a brand-new WordPress site live on a WHM server.

Two jobs, both ending with the site scanned and fully secured in WP Toolkit:

  new domain   create the cPanel account (username picked from the domain and
               checked against the server), optionally add the domain to
               Cloudflare exactly like "Cloudflare Domain Setup" does, then
               install WordPress through WP Toolkit - the same installer the
               "Install WordPress" card on a fresh cPanel account runs, which
               also creates and wires the database.

  subdomain    find the account that owns the parent domain on the active
               servers, add each subdomain to it, create a database + user the
               way "WHM Database Creator" does, unpack a full WordPress into
               the subdomain's folder, turn wp-config-sample.php into
               wp-config.php with those credentials, prove the database
               answers, and point a proxied A record at the server in
               whichever Cloudflare account holds the parent domain.

Security goes through WP Toolkit's own REST API (/cgi/wpt/index.php/v1 on
WHM), so WP Toolkit applies every measure itself and its Security tab shows
them green - nothing is faked in its database.
"""

import re
import json
import time
import secrets
import string
import threading
import work_progress
from concurrent.futures import ThreadPoolExecutor

import requests

import whm_db_engine
import cf_setup_engine
import cf_dns_manager_engine
from wp_migrate_engine import Remote, RemoteError, shq, strip_php_headers

try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

WP_DOWNLOAD_URL = "https://wordpress.org/latest.tar.gz"
WP_CACHE_DIR = "/root/.wpsite"
WP_CACHE_HOURS = 12

# cPanel caps MySQL user names at 32 characters including the "<user>_" prefix
DB_NAME_MAX = 32

# new domains built side by side in one run; WP Toolkit's installer is the slow
# part and more than this mostly queues up on the server anyway
NEW_DOMAIN_WORKERS = 3


class BuildError(Exception):
    def __init__(self, message, step=""):
        super().__init__(message)
        self.step = step


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def clean_domain(raw):
    d = whm_db_engine.clean_domain(raw or "").strip(".")
    # "www.example.com" is the site example.com, not an account named "www"
    return d[4:] if d.startswith("www.") and d.count(".") >= 2 else d


def valid_domain(d):
    return bool(re.fullmatch(r"(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", d or ""))


def subdomain_label(raw, parent):
    """'sample', 'sample01.domain.com' or 'https://a.b.domain.com/' -> the
    part in front of the parent domain."""
    s = clean_domain(raw)
    if s == parent:
        return ""
    if s.endswith("." + parent):
        s = s[: -(len(parent) + 1)]
    return s


def valid_label(label):
    return bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*",
                             label or ""))


def random_prefix():
    """A table prefix that is not wp_ - WP Toolkit's 'Change default
    database table prefix' is then green from the start."""
    return "wp" + "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(5)) + "_"


def random_salt(n=64):
    # no quote or backslash, so it sits safely inside a PHP single-quoted string
    alphabet = string.ascii_letters + string.digits + "!#$%&()*+,-./:;<=>?@[]^_{|}~"
    return "".join(secrets.choice(alphabet) for _ in range(n))


def generate_password(n=16):
    return whm_db_engine.generate_strong_db_password(n)


# --------------------------------------------------------------------------
# WHM
# --------------------------------------------------------------------------

def whm(server, func, params=None):
    return whm_db_engine.call_whm_api(server["host"], server["token"], func, params or {})


def whm_ok(res):
    return (res or {}).get("metadata", {}).get("result") == 1


def whm_reason(res):
    return str((res or {}).get("metadata", {}).get("reason") or "no answer from WHM")


def domain_owner(server, domain):
    res = whm(server, "getdomainowner", {"domain": domain})
    if not whm_ok(res):
        raise BuildError(f"{server['name']}: could not look up {domain} - {whm_reason(res)}")
    return ((res.get("data") or {}).get("user") or "").strip()


def account_info(server, user):
    res = whm(server, "listaccts", {"searchtype": "user", "search": f"^{re.escape(user)}$",
                                    "want": "user,domain,ip,email"})
    for a in (res.get("data") or {}).get("acct") or []:
        if a.get("user") == user:
            return a
    return {}


def username_free(server, user):
    res = whm(server, "verify_new_username", {"user": user})
    return whm_ok(res), whm_reason(res)


def pick_username(server, domain, log):
    """The username make_username() would give, moved along until WHM says it
    is free - WHM also rejects reserved names and database-prefix clashes,
    which a listaccts lookup alone would miss."""
    res = whm(server, "listaccts", {"want": "user"})
    used = {a.get("user") for a in (res.get("data") or {}).get("acct") or []}
    base = whm_db_engine.make_username(domain, set(used))
    candidates = [base]
    stem = base[:14]
    candidates += [f"{stem}{i}" for i in range(1, 10)]
    candidates += [f"{base[:13]}{i}" for i in range(10, 100)]
    for cand in candidates:
        if cand in used:
            log(f"  username '{cand}' is already taken on this server", "INFO")
            continue
        ok, why = username_free(server, cand)
        if ok:
            return cand
        log(f"  username '{cand}' not available: {why.split(': ', 1)[-1][:120]}", "INFO")
    raise BuildError(f"No free cPanel username found for {domain}.", "account")


def uapi(server, user, module, func, args=None):
    res = whm_db_engine.call_cpanel_uapi(server["host"], server["token"], user, module, func, args or {})
    result = (res or {}).get("result") or {}
    errors = result.get("errors") or []
    if not isinstance(errors, list):
        errors = [errors]
    return result.get("status") == 1, result.get("data"), "; ".join(str(e) for e in errors if e)


# --------------------------------------------------------------------------
# WP Toolkit REST API (served by WHM, authorised by the WHM API token)
# --------------------------------------------------------------------------

class WPToolkit:
    def __init__(self, server, log):
        self.base = f"https://{server['host']}:{int(server.get('port') or 2087)}/cgi/wpt/index.php"
        self.headers = {"Authorization": f"whm root:{server['token']}", "Content-Type": "application/json"}
        self.log = log

    def call(self, method, path, body=None, params=None, timeout=120):
        last = None
        for attempt in range(3):
            try:
                r = requests.request(method, self.base + path, headers=self.headers, json=body,
                                     params=params, verify=False, timeout=timeout)
                try:
                    data = r.json()
                except ValueError:
                    data = {"raw": r.text[:500]}
                return r.status_code, data
            except requests.RequestException as e:
                last = e
                time.sleep(2 * (attempt + 1))
        raise BuildError(f"WP Toolkit API unreachable: {last}")

    @staticmethod
    def error_text(data):
        if isinstance(data, dict):
            fe = data.get("formErrors")
            if fe:
                return json.dumps(fe)[:400]
            meta = data.get("meta") or {}
            if meta.get("message"):
                return str(meta["message"])[:400]
            if data.get("errors"):
                return "; ".join(str(e) for e in data["errors"])[:400]
            if data.get("raw"):
                return data["raw"][:300]
        return str(data)[:300]

    def start_task(self, path, body, what):
        code, data = self.call("POST", path, body)
        if code not in (200, 201) or not isinstance(data, dict) or not data.get("task"):
            raise BuildError(f"WP Toolkit refused to {what}: HTTP {code} {self.error_text(data)}")
        return data["task"]

    def wait(self, task, what, timeout=1800, should_stop=None):
        """Follow a WP Toolkit background task until it ends."""
        code, tid = task.get("code"), task.get("id")
        deadline = time.time() + timeout
        last_note = ""
        while True:
            status = task.get("status")
            if status == "done":
                return task
            if status in ("error", "canceled"):
                errs = "; ".join(str(e) for e in task.get("errors") or []) or status
                raise BuildError(f"WP Toolkit could not {what}: {errs}")
            if time.time() > deadline:
                raise BuildError(f"WP Toolkit is still busy trying to {what} after {timeout // 60} min.")
            if should_stop and should_stop():
                raise BuildError("Stopped by the operator.")
            steps = [s for s in task.get("steps") or [] if s.get("status") == "running"]
            note = steps[0].get("title") if steps else ""
            if note and note != last_note:
                self.log(f"    WP Toolkit: {note}", "INFO")
                last_note = note
            time.sleep(3)
            c, data = self.call("GET", f"/v1/background-tasks/{code}/{tid}")
            if c == 200 and isinstance(data, dict) and data.get("status"):
                task = data
            elif c == 404:
                # finished tasks are dropped from the list after a while
                return task

    def installations(self):
        code, data = self.call("GET", "/v1/installations", timeout=300)
        if code != 200 or not isinstance(data, list):
            raise BuildError(f"Could not list WP Toolkit installations: {self.error_text(data)}")
        return data

    def find(self, docroot):
        want = docroot.rstrip("/")
        for inst in self.installations():
            if str(inst.get("path") or "").rstrip("/") == want:
                return inst
        return None

    def installation(self, iid):
        code, data = self.call("GET", f"/v1/installations/{iid}")
        return data if code == 200 and isinstance(data, dict) else {}

    def security_measure_ids(self):
        code, data = self.call("GET", "/v1/security-measures")
        if code != 200 or not isinstance(data, list):
            raise BuildError(f"Could not read WP Toolkit's security measures: {self.error_text(data)}")
        return [m["id"] for m in data if m.get("id")], {m["id"]: m.get("title", m["id"]) for m in data}

    def security_status(self, iid):
        code, data = self.call("GET", "/v1/security-measures/checker",
                               params={"installationsIds[]": iid})
        if code != 200 or not isinstance(data, list) or not data:
            raise BuildError(f"Could not read the security status: {self.error_text(data)}")
        return data[0]


# --------------------------------------------------------------------------
# the run
# --------------------------------------------------------------------------

class SiteBuilder:
    """One run of the tool. ``servers`` are server dicts carrying host,
    token, port, name and the SSH fields (as web_app._server_creds_by_id
    returns them)."""

    def __init__(self, opts, log_cb=None, row_cb=None, should_stop=None):
        self.work_tracker = work_progress.current()
        self.o = opts
        self._log = log_cb or (lambda m, l="INFO": print(f"[{l}] {m}"))
        self._row = row_cb or (lambda r: None)
        self.should_stop = should_stop or (lambda: False)
        # picking a free username and creating the account must not interleave
        # between two domains of one run, or both could pick the same name
        self._account_lock = threading.Lock()

    def log(self, msg, level="INFO"):
        self._log(msg, level)

    def row(self, row, **kw):
        row.update(kw)
        self._row(row)

    # -- shared finishing steps --------------------------------------------

    def scan_and_secure(self, wpt, row, domain, docroot, scan=True):
        """WP Toolkit scan, then every security measure WP Toolkit offers,
        then read back what WP Toolkit itself now reports. ``scan=False``
        when WP Toolkit installed the site itself and already knows it."""
        if scan:
            self.row(row, step="WP Toolkit scan")
            self.log(f"[{domain}] WP Toolkit: scanning {domain}...", "INFO")
            task = wpt.start_task("/v1/scanner", {"domains": [domain]}, "scan the domain")
            wpt.wait(task, "scan the domain", timeout=900, should_stop=self.should_stop)
        inst = wpt.find(docroot)
        if not inst:
            raise BuildError(f"WP Toolkit's scan did not pick up the site in {docroot}.", "scan")
        iid = inst["id"]
        row["wpt_id"] = iid
        if inst.get("errorMessage"):
            raise BuildError(f"WP Toolkit reports a problem with the site: "
                             f"{str(inst['errorMessage']).strip()[:250]}", "scan")
        self.log(f"[{domain}] WP Toolkit sees the site (installation #{iid}).", "SUCCESS")

        self.row(row, step="Security measures")
        ids, titles = wpt.security_measure_ids()
        status = wpt.security_status(iid)
        wanted = [m["id"] for m in status.get("securityMeasures") or []
                  if m.get("available") and not m.get("status") and m["id"] in ids]
        if wanted:
            self.log(f"[{domain}] WP Toolkit: applying {len(wanted)} security measure(s)...", "INFO")
            task = wpt.start_task("/v1/security-measures/resolver",
                                  {"installationsIds": [iid], "securityMeasures": wanted,
                                   "skipBrokenInstallations": False},
                                  "apply the security measures")
            wpt.wait(task, "apply the security measures", timeout=1800, should_stop=self.should_stop)
            # have WP Toolkit re-check against the server before believing it
            task = wpt.start_task("/v1/security-measures/checker", {"installationsIds": [iid]},
                                  "re-check security")
            wpt.wait(task, "re-check security", timeout=900, should_stop=self.should_stop)
            status = wpt.security_status(iid)

        measures = [m for m in status.get("securityMeasures") or [] if m.get("available")]
        green = [m["id"] for m in measures if m.get("status")]
        red = [m["id"] for m in measures if not m.get("status")]
        for mid in green:
            self.log(f"    ✓ {titles.get(mid, mid)}", "SUCCESS")
        for mid in red:
            self.log(f"    ✗ {titles.get(mid, mid)}", "ERROR")
        row["security"] = f"{len(green)}/{len(measures)}"
        row["security_status"] = status.get("securityStatus", "")
        if red:
            raise BuildError("WP Toolkit still lists as not applied: "
                             + ", ".join(titles.get(m, m) for m in red), "security")
        self.log(f"[{domain}] All {len(green)} WP Toolkit security measures are green.", "SUCCESS")
        return iid

    def http_check(self, remote, domain, ip, path="/wp-login.php"):
        """Ask the server itself for the page, bypassing DNS - the domain may
        not point here yet."""
        rc, out, _e = remote.run(
            f"for s in https http; do curl -sk -o /dev/null -w \"$s:%{{http_code}}\\n\" "
            f"--max-time 30 --resolve {shq(domain)}:443:{shq(ip)} --resolve {shq(domain)}:80:{shq(ip)} "
            f"\"$s://{domain}{path}\"; done", timeout=120)
        codes = dict(line.split(":", 1) for line in out.split() if ":" in line)
        return codes

    # -- option 1: new domain ----------------------------------------------

    def run_new_domains(self):
        """Every domain of the run gets its own account and site. A blank
        password in the form means a different random one per domain."""
        o = self.o
        server = o["server"]
        domains = [clean_domain(d) for d in (o.get("domains") or [o["domain"]])]
        rows = [{"num": i + 1, "domain": d, "server": server["name"], "kind": "New domain",
                 "status": "QUEUED", "step": "-", "cpanel_user": "-"} for i, d in enumerate(domains)]
        for r in rows:
            self.row(r)

        def build(row):
            domain = row["domain"]
            if self.should_stop():
                self.row(row, status="STOPPED")
                return
            creds = {"cpanel_pass": o.get("cpanel_pass") or generate_password(),
                     "site_pass": o.get("site_pass") or generate_password()}
            self.row(row, status="RUNNING", step="Checks")
            try:
                self._new_domain(row, server, domain, creds)
                self.row(row, status="SUCCESS", step="Done")
            except BuildError as e:
                self.log(f"[{domain}] {e}", "ERROR")
                self.row(row, status="FAILED", error_reason=str(e))
            except RemoteError as e:
                self.log(f"[{domain}] SSH: {e}", "ERROR")
                self.row(row, status="FAILED", error_reason=f"SSH: {e}")
            except Exception as e:  # pragma: no cover - surfaced to the UI
                self.log(f"[{domain}] {type(e).__name__}: {e}", "ERROR")
                self.row(row, status="FAILED", error_reason=f"{type(e).__name__}: {e}")

        if len(rows) > 1:
            self.log(f"Building {len(rows)} new domains on {server['name']}, "
                     f"{min(NEW_DOMAIN_WORKERS, len(rows))} at a time.", "INFO")
        with ThreadPoolExecutor(max_workers=min(NEW_DOMAIN_WORKERS, len(rows))) as ex:
            list(ex.map(build, rows))
        return rows

    def _new_domain(self, row, server, domain, creds):
        if self.work_tracker:
            with self.work_tracker.scope(domain), self.work_tracker.operation("work"):
                return self._build_new_domain(row, server, domain, creds)
        return self._build_new_domain(row, server, domain, creds)

    def _build_new_domain(self, row, server, domain, creds):
        o = self.o
        log = self.log
        site_user, site_pass = o["site_user"], creds["site_pass"]
        protocol = o.get("protocol") or "https"

        log(f"[{domain}] Checking that {domain} is not already on {server['name']}...", "INFO")
        owner = domain_owner(server, domain)
        if owner:
            raise BuildError(f"{domain} already exists on {server['name']} (cPanel user '{owner}').", "checks")

        with self._account_lock:
            self.row(row, step="cPanel username")
            user = pick_username(server, domain, log)
            log(f"[{domain}] cPanel username: {user}", "SUCCESS")
            self.row(row, cpanel_user=user)

            self.row(row, step="Create cPanel account")
            log(f"[{domain}] Creating the cPanel account on {server['name']}...", "INFO")
            # once only, with room for a busy server: a retry after a timeout
            # would collide with the account the first call already made
            res = whm_db_engine.call_whm_api(
                server["host"], server["token"], "createacct",
                {"username": user, "domain": domain, "password": creds["cpanel_pass"],
                 "contactemail": o["email"], "plan": o.get("plan") or "default"},
                timeout=300, attempts=1)
            if not whm_ok(res):
                try:
                    made_anyway = domain_owner(server, domain) == user
                except BuildError:
                    made_anyway = False
                if not made_anyway:
                    raise BuildError(f"WHM refused to create the account: {whm_reason(res)}", "account")
                log(f"[{domain}] WHM answered late, but the account is there.", "INFO")
        acct = account_info(server, user)
        ip = acct.get("ip") or server["host"]
        row.update(cpanel_pass=creds["cpanel_pass"], ip=ip,
                   cpanel_url=f"https://{server['host']}:2083")
        log(f"[{domain}] cPanel account '{user}' created (IP {ip}).", "SUCCESS")

        if o.get("cloudflare"):
            self.row(row, step="Cloudflare")
            acc = o["cf_account"]
            log(f"[{domain}] Adding {domain} to Cloudflare ({acc.get('name')})...", "INFO")
            cf = cf_setup_engine.setup_cloudflare_domain(
                domain, ip, email=acc.get("email", ""), token=acc.get("token", ""),
                key=acc.get("key", ""), dns_template=o.get("dns_template"), log_cb=log)
            row.update(cf=cf.get("status"), ns1=cf.get("ns1", ""), ns2=cf.get("ns2", ""),
                       cf_account=acc.get("name", ""))
            if cf.get("status") != "SUCCESS":
                # the account and site are still worth finishing; say so loudly
                log(f"[{domain}] Cloudflare setup failed: {cf.get('error_reason')}", "ERROR")
                row["cf_error"] = cf.get("error_reason", "")
            else:
                log(f"[{domain}] Cloudflare ready - nameservers {cf.get('ns1')} / {cf.get('ns2')}", "SUCCESS")
        else:
            row["cf"] = "SKIPPED"
            log(f"[{domain}] Cloudflare: skipped (not requested).", "INFO")

        self.row(row, step="Install WordPress")
        wpt = WPToolkit(server, log)
        prefix = random_prefix()
        log(f"[{domain}] Installing WordPress through WP Toolkit (database is created by "
            f"WP Toolkit, table prefix {prefix})...", "INFO")
        body = {"domain": domain, "installationPath": "", "protocol": protocol,
                "title": o.get("title") or domain,
                "admin": {"login": site_user, "password": site_pass, "email": o["email"]},
                "database": {"tablePrefix": prefix}}
        if o.get("language"):
            body["language"] = o["language"]
        task = wpt.start_task("/v1/installations", body, "install WordPress")
        task = wpt.wait(task, "install WordPress", timeout=1800, should_stop=self.should_stop)
        docroot = f"/home/{user}/public_html"
        inst = wpt.find(docroot)
        if not inst:
            raise BuildError("WP Toolkit finished but the installation is not listed.", "install")
        iid = inst["id"]
        url = (inst.get("url") or f"{protocol}://{domain}").rstrip("/")
        row.update(wpt_id=iid, url=url, login_url=url + "/wp-login.php",
                   site_user=site_user, site_pass=site_pass, docroot=docroot, table_prefix=prefix)
        log(f"[{domain}] WordPress {inst.get('version', '')} installed (WP Toolkit #{iid}).", "SUCCESS")

        self.row(row, step="Verify")
        remote = Remote(o["ssh_server"], log, server["name"]) if o.get("ssh_server") else None
        if remote:
            try:
                self._verify_site(remote, row, domain, ip, user, docroot)
            finally:
                remote.close()

        if o.get("secure", True):
            self.scan_and_secure(wpt, row, domain, docroot, scan=False)
        else:
            row["security"] = ""
            log(f"[{domain}] WP Toolkit security: skipped (not requested). The site is already in "
                f"WP Toolkit - its installer registered it.", "INFO")

    def _verify_site(self, remote, row, domain, ip, user, docroot):
        rc, out, _e = remote.wp(user, docroot, "core is-installed && echo WP_INSTALLED", timeout=300,
                                domain=domain)
        if "WP_INSTALLED" not in out:
            raise BuildError(f"WP-CLI says WordPress is not installed: {out.strip()[:200]}", "verify")
        rc, out, _e = remote.wp(user, docroot, "db check --quiet && echo DB_OK", timeout=300, domain=domain)
        if "DB_OK" not in out:
            raise BuildError(f"The database does not answer with the wp-config.php credentials: "
                             f"{out.strip()[:200]}", "verify")
        codes = self.http_check(remote, domain, ip)
        row["http"] = ", ".join(f"{k} {v}" for k, v in codes.items())
        good = [k for k, v in codes.items() if v in ("200", "301", "302")]
        lvl = "SUCCESS" if good else "WARN"
        self.log(f"[{domain}] Database connected; wp-login.php answers on the server: {row['http']}", lvl)

    # -- option 2: subdomains ----------------------------------------------

    def run_subdomains(self):
        o = self.o
        parent = clean_domain(o["domain"])
        labels = o["labels"]
        rows = [{"num": i + 1, "domain": f"{lb}.{parent}", "label": lb, "parent": parent,
                 "kind": "Subdomain", "status": "QUEUED", "step": "-", "cpanel_user": "-"}
                for i, lb in enumerate(labels)]
        for r in rows:
            self.row(r)

        try:
            server, user, acct = self._find_parent(parent)
        except BuildError as e:
            self.log(f"[{parent}] {e}", "ERROR")
            for r in rows:
                self.row(r, status="FAILED", step="Checks", error_reason=str(e))
            return rows

        ip = acct.get("ip") or server["host"]
        zone = self._find_zone(parent) if o.get("cloudflare", True) else None

        remote = None
        if o.get("install_wp", True):
            ssh = o["ssh_by_id"].get(server["id"])
            if not ssh:
                msg = f"{server['name']} has no SSH key configured - needed to unpack WordPress."
                self.log(msg, "ERROR")
                for r in rows:
                    self.row(r, status="FAILED", error_reason=msg)
                return rows
            remote = Remote(ssh, self.log, server["name"], should_stop=self.should_stop)
        try:
            for r in rows:
                if self.should_stop():
                    self.row(r, status="STOPPED")
                    continue
                r.update(server=server["name"], cpanel_user=user, ip=ip)
                self.row(r, status="RUNNING")
                try:
                    self._subdomain(r, server, user, parent, ip, zone, remote)
                    self.row(r, status="SUCCESS", step="Done")
                except BuildError as e:
                    self.log(f"[{r['domain']}] {e}", "ERROR")
                    self.row(r, status="FAILED", error_reason=str(e))
                except RemoteError as e:
                    self.log(f"[{r['domain']}] SSH: {e}", "ERROR")
                    self.row(r, status="FAILED", error_reason=f"SSH: {e}")
                except Exception as e:  # pragma: no cover
                    self.log(f"[{r['domain']}] {type(e).__name__}: {e}", "ERROR")
                    self.row(r, status="FAILED", error_reason=f"{type(e).__name__}: {e}")
        finally:
            if remote:
                remote.close()
        return rows

    def _find_parent(self, parent):
        """The account owning the parent domain on the server picked in the
        form - and only there."""
        server = self.o["server"]
        self.log(f"[{parent}] Looking for the account that owns {parent} on {server['name']}...", "INFO")
        user = domain_owner(server, parent)
        if not user:
            raise BuildError(f"{parent} has no cPanel account on {server['name']} - nothing was "
                             f"changed. Pick the server it is on, or create it first (New Domain Add).",
                             "checks")
        acct = account_info(server, user)
        self.log(f"[{parent}] Found on {server['name']}: cPanel user '{user}' "
                 f"(main domain {acct.get('domain', '?')}, IP {acct.get('ip', '?')}).", "SUCCESS")
        return server, user, acct

    def _find_zone(self, parent):
        self.log(f"[{parent}] Searching {len(self.o['cf_accounts'])} Cloudflare account(s) "
                 f"for {parent}...", "INFO")
        found = cf_dns_manager_engine.find_domain_across_all_accounts(parent, self.o["cf_accounts"])
        if not found.get("found"):
            self.log(f"[{parent}] Not in any Cloudflare account - the DNS record is skipped.", "WARN")
            return None
        self.log(f"[{parent}] Cloudflare zone found in '{found['account_name']}' "
                 f"(status: {found['status']}).", "SUCCESS")
        return found

    def _subdomain(self, row, server, user, parent, ip, zone, remote):
        if self.work_tracker:
            with self.work_tracker.scope(row["domain"]), self.work_tracker.operation("work"):
                return self._build_subdomain(row, server, user, parent, ip, zone, remote)
        return self._build_subdomain(row, server, user, parent, ip, zone, remote)

    def _build_subdomain(self, row, server, user, parent, ip, zone, remote):
        o = self.o
        log = self.log
        fqdn, label = row["domain"], row["label"]
        docroot_rel = f"public_html/{fqdn}"
        docroot = f"/home/{user}/{docroot_rel}"

        # 1. the subdomain
        self.row(row, step="Create subdomain")
        owner = domain_owner(server, fqdn)
        if owner and owner != user:
            raise BuildError(f"{fqdn} already belongs to another account ('{owner}').", "subdomain")
        if owner:
            ok, data, _err = uapi(server, user, "DomainInfo", "single_domain_data", {"domain": fqdn})
            docroot = ((data or {}).get("documentroot") or docroot).rstrip("/")
            log(f"[{fqdn}] Subdomain already exists (document root {docroot}) - reusing it.", "INFO")
        else:
            ok, _data, err = uapi(server, user, "SubDomain", "addsubdomain",
                                  {"domain": label, "rootdomain": parent, "dir": docroot_rel})
            if not ok:
                raise BuildError(f"cPanel refused to create the subdomain: {err}", "subdomain")
            log(f"[{fqdn}] Subdomain created in {docroot}.", "SUCCESS")
        row["docroot"] = docroot
        if o.get("install_wp", True):
            self._ensure_empty(remote, docroot)

        # 2. database, the WHM Database Creator way
        self.row(row, step="Database")
        db = self._create_database(server, user, label, fqdn)
        row.update(db_name=db["name"], db_user=db["user"], db_pass=db["password"])

        if not o.get("install_wp", True):
            self._cf_step(row, zone, fqdn, ip)
            return

        # 3. WordPress files + wp-config.php
        self.row(row, step="Unpack WordPress")
        prefix = random_prefix()
        self._unpack_wordpress(remote, row, user, docroot)
        self.row(row, step="wp-config.php")
        self._write_config(remote, user, docroot, db, prefix, fqdn)
        row["table_prefix"] = prefix

        # 4. prove the credentials open the database
        self.row(row, step="Verify database")
        # root's ~/.my.cnf would override MYSQL_PWD, so the check gets an
        # option file of its own that holds only the new credentials
        cnf = f"/root/.wpsite-dbcheck-{secrets.token_hex(6)}.cnf"
        remote.write_file(cnf, f"[client]\nuser={db['user']}\npassword=\"{db['password']}\"\n"
                               f"host=localhost\n", mode=0o600)
        rc, out, err = remote.run(
            f"mysql --defaults-file={shq(cnf)} -N -e 'SELECT 1' {shq(db['name'])} 2>&1; "
            f"rm -f {shq(cnf)}", timeout=120)
        if out.strip() != "1":
            raise BuildError(f"The new credentials do not open the database: {(out or err).strip()[:200]}",
                             "verify")
        rc, out, _e = remote.wp(user, docroot, "db check --quiet && echo DB_OK", timeout=300)
        if "DB_OK" not in out:
            raise BuildError(f"WordPress cannot reach the database with wp-config.php: "
                             f"{out.strip()[:200]}", "verify")
        log(f"[{fqdn}] wp-config.php connects to {db['name']} - verified.", "SUCCESS")

        # 5. finish the WordPress install so it can be logged into and secured
        self.row(row, step="WordPress install")
        protocol = o.get("protocol") or "https"
        site_user, site_pass = o["site_user"], o.get("site_pass") or generate_password()
        url = f"{protocol}://{fqdn}"
        rc, out, _e = remote.wp(
            user, docroot,
            f"core install --url={shq(url)} --title={shq(o.get('title') or fqdn)} "
            f"--admin_user={shq(site_user)} --admin_password={shq(site_pass)} "
            f"--admin_email={shq(o['email'])} --skip-email", timeout=600)
        if "success" not in out.lower() and "already installed" not in out.lower():
            raise BuildError(f"wp core install failed: {out.strip()[:250]}", "install")
        row.update(url=url, login_url=url + "/wp-login.php", site_user=site_user, site_pass=site_pass)
        log(f"[{fqdn}] WordPress installed - admin user '{site_user}'.", "SUCCESS")

        # 6. Cloudflare A record
        self._cf_step(row, zone, fqdn, ip)

        codes = self.http_check(remote, fqdn, ip)
        row["http"] = ", ".join(f"{k} {v}" for k, v in codes.items())
        log(f"[{fqdn}] wp-login.php answers on the server: {row['http']}", "INFO")

        # 7. WP Toolkit scan + security
        if o.get("secure", True):
            self.scan_and_secure(WPToolkit(server, log), row, fqdn, docroot)
        else:
            log(f"[{fqdn}] WP Toolkit scan & security: skipped (not requested).", "INFO")

    def _cf_step(self, row, zone, fqdn, ip):
        if not self.o.get("cloudflare", True):
            row["cf"] = "SKIPPED"
            self.log(f"[{fqdn}] Cloudflare DNS: skipped (not requested).", "INFO")
            return
        self.row(row, step="Cloudflare DNS")
        if zone:
            self._cf_record(row, zone, fqdn, ip)
        else:
            row["cf"] = "NOT FOUND"

    def _create_database(self, server, user, label, fqdn):
        """<cpuser>_<label>, made unique against the account's databases,
        with a strong password and ALL PRIVILEGES - WHM Database Creator's
        recipe, named after the subdomain instead of the account."""
        ok, data, _err = uapi(server, user, "Mysql", "list_databases")
        have = {d.get("database") for d in (data or []) if isinstance(d, dict)}
        ok, data, _err = uapi(server, user, "Mysql", "list_users")
        have_users = {d.get("user") for d in (data or []) if isinstance(d, dict)}
        stem = re.sub(r"[^a-z0-9]", "", label.lower()) or "wp"
        prefix = f"{user}_"
        name = (prefix + stem)[:DB_NAME_MAX]
        password = whm_db_engine.generate_strong_db_password()
        # A re-run for the same subdomain. Its document root was just found
        # empty, so no site uses this database: reuse it with a new password
        # (what WHM Database Creator does) instead of piling up a second one.
        reuse = name in have and name in have_users
        n = 1
        while not reuse and (name in have or name in have_users):
            n += 1
            tail = str(n)
            name = (prefix + stem)[:DB_NAME_MAX - len(tail)] + tail

        if reuse:
            ok, _d, err = uapi(server, user, "Mysql", "set_password", {"user": name, "password": password})
            if not ok:
                raise BuildError(f"Could not reset the password of '{name}': {err}", "database")
            self.log(f"[{fqdn}] Database '{name}' is left from an earlier run - reusing it with a "
                     f"new password.", "INFO")
        else:
            ok, _d, err = uapi(server, user, "Mysql", "create_database", {"name": name})
            if not ok:
                raise BuildError(f"Database creation failed: {err}", "database")
            ok, _d, err = uapi(server, user, "Mysql", "create_user", {"name": name, "password": password})
            if not ok:
                raise BuildError(f"Database user creation failed: {err}", "database")
        ok, _d, err = uapi(server, user, "Mysql", "set_privileges_on_database",
                           {"user": name, "database": name, "privileges": "ALL PRIVILEGES"})
        if not ok:
            raise BuildError(f"Granting privileges failed: {err}", "database")
        self.log(f"[{fqdn}] Database '{name}' + user '{name}' ready, ALL PRIVILEGES granted.", "SUCCESS")
        return {"name": name, "user": name, "password": password}

    # what cPanel itself puts in a fresh document root
    DOCROOT_STOCK = ("cgi-bin", ".well-known", ".htaccess", "php.ini", ".user.ini", "error_log")

    def _ensure_empty(self, remote, docroot):
        """Never unpack WordPress over somebody's files."""
        keep = "|".join(re.escape(x) for x in self.DOCROOT_STOCK)
        rc, out, _e = remote.run(
            f"cd {shq(docroot)} 2>/dev/null && ls -A | grep -vxE {shq(keep)} | head -5", timeout=60)
        if out.strip():
            raise BuildError(f"{docroot} already has files in it ({', '.join(out.split()[:5])}) - "
                             f"refusing to put WordPress over them.", "checks")

    def _wp_tarball(self, remote):
        """A current WordPress, downloaded on the server itself (the operator's
        link to these boxes is slow) and reused for a few hours."""
        path = f"{WP_CACHE_DIR}/wordpress-latest.tar.gz"
        rc, out, _e = remote.run(
            f"mkdir -p {WP_CACHE_DIR} && f={shq(path)}; "
            f"if [ -s \"$f\" ] && [ $(( $(date +%s) - $(stat -c %Y \"$f\") )) -lt {WP_CACHE_HOURS * 3600} ] "
            f"&& tar -tzf \"$f\" wordpress/wp-config-sample.php >/dev/null 2>&1; then echo CACHED; "
            f"else curl -fsSL --max-time 300 -o \"$f.part\" {shq(WP_DOWNLOAD_URL)} "
            f"&& tar -tzf \"$f.part\" wordpress/wp-config-sample.php >/dev/null "
            f"&& mv -f \"$f.part\" \"$f\" && echo FETCHED; fi", timeout=600)
        if "CACHED" not in out and "FETCHED" not in out:
            raise BuildError(f"Could not download WordPress on the server: {out.strip()[-200:]}", "unpack")
        self.log(f"  WordPress package {'reused from cache' if 'CACHED' in out else 'downloaded from wordpress.org'}"
                 f" on the server.", "INFO")
        return path

    def _unpack_wordpress(self, remote, row, user, docroot):
        fqdn = row["domain"]
        tarball = self._wp_tarball(remote)
        remote.run(f"mkdir -p {shq(docroot)} && tar -xzf {shq(tarball)} -C {shq(docroot)} "
                   f"--strip-components=1 && chown -R {shq(user)}:{shq(user)} {shq(docroot)} && "
                   f"find {shq(docroot)} -type d -exec chmod 755 {{}} + && "
                   f"find {shq(docroot)} -type f -exec chmod 644 {{}} +",
                   timeout=900, check=True)
        rc, out, _e = remote.run(f"test -f {shq(docroot)}/wp-config-sample.php && "
                                 f"test -f {shq(docroot)}/wp-includes/version.php && "
                                 f"grep -oP \"wp_version = '\\K[^']+\" {shq(docroot)}/wp-includes/version.php",
                                 timeout=60)
        if rc != 0:
            raise BuildError("WordPress did not unpack completely.", "unpack")
        row["wp_version"] = out.strip()
        self.log(f"[{fqdn}] WordPress {out.strip()} unpacked into {docroot}.", "SUCCESS")

    def _write_config(self, remote, user, docroot, db, prefix, fqdn):
        sample = f"{docroot}/wp-config-sample.php"
        cfg = f"{docroot}/wp-config.php"
        remote.run(f"mv -f {shq(sample)} {shq(cfg)}", timeout=60, check=True)
        text = remote.read_file(cfg)
        for placeholder, value in (("database_name_here", db["name"]), ("username_here", db["user"]),
                                   ("password_here", db["password"])):
            if placeholder not in text:
                raise BuildError(f"wp-config-sample.php has no '{placeholder}' placeholder.", "config")
            text = text.replace(f"'{placeholder}'", f"'{value}'", 1)
        while "put your unique phrase here" in text:
            text = text.replace("put your unique phrase here", random_salt(), 1)
        text, n = re.subn(r"^\$table_prefix\s*=\s*'[^']*';", f"$table_prefix = '{prefix}';", text,
                          count=1, flags=re.M)
        if not n:
            raise BuildError("Could not set $table_prefix in wp-config.php.", "config")
        remote.write_file(cfg, text, mode=0o600, owner=f"{user}:{user}")
        php = remote.php_bin()
        rc, out, _e = remote.run(f"{php} -l {shq(cfg)}", timeout=120)
        if rc != 0:
            raise BuildError(f"wp-config.php does not parse: {strip_php_headers(out).strip()[:200]}", "config")
        self.log(f"[{fqdn}] wp-config-sample.php renamed to wp-config.php and filled in "
                 f"(DB {db['name']}, 8 fresh keys/salts, prefix {prefix}).", "SUCCESS")

    def _cf_record(self, row, zone, fqdn, ip):
        acc, zid = zone["account"], zone["zone_id"]
        recs, err = cf_dns_manager_engine.fetch_dns_records(zid, acc)
        if err:
            row["cf"] = "FAILED"
            self.log(f"[{fqdn}] Could not read the Cloudflare records: {err}", "ERROR")
            return
        same = [r for r in recs if r["name"].rstrip(".") == fqdn]
        rec = {"type": "A", "name": fqdn, "content": ip, "proxied": True, "ttl": 1}
        blocking = [r for r in same if r["type"] == "CNAME"]
        if blocking:
            row["cf"] = "CONFLICT"
            self.log(f"[{fqdn}] Cloudflare already has a CNAME for {fqdn} -> {blocking[0]['content']}; "
                     f"left untouched.", "WARN")
            return
        existing = next((r for r in same if r["type"] == "A"), None)
        if existing and existing["content"] == ip and existing["proxied"]:
            ok, res = True, None
            self.log(f"[{fqdn}] Cloudflare A record already points to {ip} (proxied).", "SUCCESS")
        elif existing:
            ok, res = cf_dns_manager_engine.update_dns_record(zid, acc, existing["id"], rec)
            if ok:
                self.log(f"[{fqdn}] Cloudflare A record updated: {existing['content']} -> {ip} (proxied).",
                         "SUCCESS")
        else:
            ok, res = cf_dns_manager_engine.create_dns_record(zid, acc, rec)
            if ok:
                self.log(f"[{fqdn}] Cloudflare A record added in '{zone['account_name']}': "
                         f"{fqdn} -> {ip}, proxied.", "SUCCESS")
        row["cf"] = "SUCCESS" if ok else "FAILED"
        row["cf_account"] = zone["account_name"]
        if not ok:
            self.log(f"[{fqdn}] Cloudflare refused the A record: {res}", "ERROR")
