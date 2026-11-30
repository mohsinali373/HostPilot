#!/usr/bin/env python3
"""Update Center runner - runs ON the cPanel server (from cron, or detached for an instant run).

Standard library only (the servers have Python 3.9).  The HostPilot uploads this file to
/root/.wpsched/runner.py together with one job file per schedule; after that the server does the work by
itself, whether the laptop, the browser or the tool is open or not.

    python3 runner.py run --job <id> [--now] [--dry-run]
    python3 runner.py email-test --to a@b.c
    python3 runner.py version

A run never touches anything outside what the job asks for:
  * one run at a time per server (flock); a second one is recorded as SKIPPED_CONFLICT, its zips are kept
  * a site that is already broken before the update is left alone (it could not be told apart from our change)
  * every plugin / theme is copied aside before it is updated and put back if the site stops working
  * nothing is backed up beyond that single folder; database migrations (WooCommerce, core) cannot be undone
"""
import argparse
import concurrent.futures
import glob
import html
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from overall_progress import OverallEstimate, History
import zipfile
import uuid
import ipaddress
import tempfile

RUNNER_VERSION = "2.17"
HOME = os.environ.get("WPSCHED_HOME", "/root/.wpsched")
JOBS, RUNS, ZIPS, RB = (os.path.join(HOME, d) for d in ("jobs", "runs", "zips", "rb"))
LOCK_FILE = os.path.join(HOME, "run.lock")
WP_BIN = os.environ.get("WPSCHED_WP", "/usr/local/bin/wp")
CRON_D = os.environ.get("WPSCHED_CRON", "/etc/cron.d")
NICE = "nice -n 10 ionice -c2 -n7 "
# WP-CLI runs on the command-line PHP, whose memory_limit is 128M on some builds (ea-php85) while the site itself runs with
# more under PHP-FPM; a site that needs ~200 MB to boot then looked "broken" to the health check.  Only the CLI is raised.
PHP_ARGS = "-d memory_limit=512M"

UPDATED, UPTODATE, SKIPPED, FAILED = "UPDATED", "ALREADY_UP_TO_DATE", "SKIPPED", "FAILED"
BAD_BODY = ("There has been a critical error", "Fatal error", "Parse error", "Error establishing a database connection")
MISSED_AFTER = 15 * 60          # a one-time job that starts later than this after its time is MISSED

_log_lock = threading.Lock()
_LOG = {"fh": None, "progress": None}


def log(msg, level="INFO"):
    line = "%s [%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), level, msg)
    with _log_lock:
        if _LOG["fh"]:
            _LOG["fh"].write(line + "\n")
            _LOG["fh"].flush()
        else:
            print(line)
    callback = _LOG.get("progress")
    if callback:
        try:
            callback(str(msg))
        except Exception:
            pass  # progress reporting must not break an update


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------- versions
_PRE = {"dev": -4, "alpha": -3, "a": -3, "beta": -2, "b": -2, "rc": -1}


def _tokens(v):
    out = []
    for t in re.findall(r"\d+|[a-zA-Z]+", str(v or "").lower()):
        out.append((0, int(t)) if t.isdigit() else (-1, _PRE.get(t, 0)))
    return out


def vercmp(a, b):
    """-1 / 0 / 1.  Numbers compare as numbers ('2.10' > '2.9'); alpha / beta / rc rank below the release."""
    ta, tb = _tokens(a), _tokens(b)
    n = max(len(ta), len(tb))
    ta += [(0, 0)] * (n - len(ta))
    tb += [(0, 0)] * (n - len(tb))
    for x, y in zip(ta, tb):
        if x != y:
            return -1 if x < y else 1
    return 0


# ---------------------------------------------------------------------------------------------- shell
def sh(cmd, timeout=300):
    """(rc, stdout+stderr) of a shell command; never raises."""
    try:
        p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, universal_newlines=True, errors="replace")
        return p.returncode, p.stdout or ""
    except subprocess.TimeoutExpired:
        return 124, "timed out after %ss" % timeout
    except Exception as e:      # noqa
        return 1, "%s: %s" % (type(e).__name__, e)


def stream_update(command, timeout):
    """Stream server update output to the run log and keep a tail for errors."""
    from collections import deque

    tail = deque(maxlen=40)
    try:
        with subprocess.Popen(["timeout", "--kill-after=30", str(timeout), "stdbuf", "-oL", "-eL",
                               "/bin/sh", "-c", command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace") as process:
            for line in process.stdout:
                line = line.strip()
                if line:
                    log("[server] " + line)
                    tail.append(line)
            return process.wait(), "\n".join(tail)
    except OSError as exc:
        return 1, str(exc)


_php_cache = {}
_php_lock = threading.RLock()
_php_switch_lock = threading.Lock()


def whm_php(function, **params):
    command = "whmapi1 " + function + " --output=json " + " ".join(
        shlex.quote(str(key) + "=" + str(value)) for key, value in params.items())
    rc, out = sh(command, 120)
    try:
        data = json.loads(out)
        if rc or not data.get("metadata", {}).get("result"):
            raise ValueError(data.get("metadata", {}).get("reason", out))
        return data.get("data", {})
    except (ValueError, TypeError) as exc:
        offline = whm_offline(function, params)
        if offline is not None:
            return offline
        raise RuntimeError("WHM PHP request failed: %s" % exc)


def _userdatadomains(path="/etc/userdatadomains"):
    """[(domain, user, docroot, php tag)] from cPanel's domain map; readable when cPanel itself is down."""
    rows = []
    try:
        for line in open(path, errors="replace"):
            name, sep, rest = line.partition(": ")
            f = rest.strip().split("==") + [""] * 10
            if sep and name.strip():
                rows.append((name.strip().lower(), f[0].strip(), f[4].strip(), f[9].strip()))
    except OSError:
        pass
    return rows


def _userdata_file(user, domain, folder="/var/cpanel/userdata"):
    data = {}
    try:
        for line in open(os.path.join(folder, user, domain), errors="replace"):
            if line[:1].strip() and ":" in line and not line.startswith(("---", "-")):
                key, _, val = line.partition(":")
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                    val = val[1:-1]
                if val:
                    data[key.strip()] = val
    except OSError:
        pass
    return data


def whm_offline(function, params):
    """The read-only whmapi1 answers the runner needs, from cPanel's data files, for a server whose cPanel
    licence expired (whmapi1 then refuses every call); None when the function cannot be answered that way."""
    rows = _userdatadomains()
    if function == "php_get_vhost_versions":
        return {"versions": [{"vhost": d, "account": u, "documentroot": r, "version": php}
                             for d, u, r, php in rows if php]} if rows else None
    if function == "php_get_installed_versions":
        tags = sorted(p.split("/")[3] for p in glob.glob("/opt/cpanel/ea-php*/root/usr/bin/php"))
        return {"versions": tags} if tags else None
    if function == "domainuserdata":
        domain = str(params.get("domain", "")).lower()
        user = next((u for d, u, _r, _p in rows if d == domain), "")
        data = _userdata_file(user, domain) if user else {}
        return {"userdata": data} if data else None
    return None


def php_vhosts():
    return {str(row.get("vhost", "")).lower(): row
            for row in whm_php("php_get_vhost_versions").get("versions", [])}


def php_binary(tag):
    if re.fullmatch(r"ea-php[0-9]+", tag):
        return "/opt/cpanel/%s/root/usr/bin/php" % tag
    if re.fullmatch(r"alt-php[0-9]+", tag):
        return "/opt/alt/php%s/usr/bin/php" % tag.split("php", 1)[1]
    return ""


def installed_php():
    """Only runtimes that WHM offers and that can run WordPress."""
    with _php_lock:
        if "_installed" not in _php_cache:
            versions = []
            for tag in whm_php("php_get_installed_versions").get("versions", []):
                binary = php_binary(tag)
                if not binary or not os.path.isfile(binary):
                    continue
                rc, out = sh("%s -r %s" % (shlex.quote(binary), shlex.quote(
                    'if (extension_loaded("mysqli")) { echo PHP_VERSION; }')), 30)
                if rc == 0 and re.fullmatch(r"\d+(?:\.\d+)+", out.strip()):
                    versions.append({"tag": tag, "binary": binary, "version": out.strip()})
            _php_cache["_installed"] = sorted(versions, key=lambda v: tuple(
                int(n) for n in v["version"].split(".")), reverse=True)
        return list(_php_cache["_installed"])


def php_for_site(domain):
    with _php_lock:
        try:
            if "_vhosts" not in _php_cache:
                _php_cache["_vhosts"] = php_vhosts()
            tag = _php_cache["_vhosts"].get(str(domain).lower(), {}).get("version", "")
            binary = php_binary(tag)
            if binary and os.path.isfile(binary):
                return binary
            versions = installed_php()
            if versions:
                return versions[0]["binary"]
        except RuntimeError:
            pass
        return shutil.which("php") or "php"


def zip_php_requirement(job_id, entry):
    """Read the package's own headers, including vendor-uploaded ZIPs."""
    required = ""
    with zipfile.ZipFile(os.path.join(ZIPS, job_id, entry["file"])) as package:
        for name in package.namelist():
            if len(name.strip("/").split("/")) != 2 or not name.endswith((".php", "style.css", "readme.txt")):
                continue
            with package.open(name) as header:
                text = header.read(16384).decode("utf-8", "replace")
            match = re.search(r"(?im)^[ \t/*#]*Requires PHP:\s*([0-9.]+)", text)
            if match and vercmp(match.group(1), required) > 0:
                required = match.group(1)
    return required


def required_php(snapshot, job, job_id):
    """Highest declared minimum of selected updates and currently active components."""
    required, sources = "", []
    for kind, flag in (("plugin", "wp_plugins"), ("theme", "wp_themes")):
        only = (job.get("options", {}).get("only") or {}).get(kind)
        zips = {z["slug"]: z for z in job.get("zips", []) if z.get("type") == kind}
        for row in snapshot.get(kind + "s", []):
            selected = job.get("options", {}).get(flag) and (only is None or row["name"] in only)
            requirement = row.get("requires_php", "") if row.get("status") in ("active", "active-network", "parent") else ""
            if selected and ((row.get("update") and row.get("package") is not False) or row["name"] in zips):
                target = zip_php_requirement(job_id, zips[row["name"]]) if row["name"] in zips else row.get("update_requires_php", "")
                if vercmp(target, requirement) > 0:
                    requirement = target
            if requirement and vercmp(requirement, required) > 0:
                required = requirement
                sources = [row["name"]]
            elif requirement and vercmp(requirement, required) == 0:
                sources.append(row["name"])
    if job.get("options", {}).get("wp_core") and snapshot.get("core_php"):
        if vercmp(snapshot["core_php"], required) > 0:
            required, sources = snapshot["core_php"], ["WordPress core"]
    return required, sources


def prepare_site_php(site, snapshot, job, job_id, dry):
    """Choose once, verify the real web runtime, then allow any file updates."""
    try:
        required, sources = required_php(snapshot, job, job_id)
        if not required:
            return None
        rc, current = sh("%s -r 'echo PHP_VERSION;'" % shlex.quote(site.php), 30)
        current = current.strip()
        if rc or not re.fullmatch(r"\d+(?:\.\d+)+", current):
            raise RuntimeError("could not identify the site's PHP runtime")
        if vercmp(current, required) >= 0:
            return None
        candidates = [v for v in installed_php() if vercmp(v["version"], required) >= 0]
        detail = "requires PHP %s (%s)" % (required, ", ".join(sources))
        if not candidates:
            return item("php", "runtime", "Site PHP", current, "", FAILED,
                        detail + "; no compatible installed PHP runtime is available")
        if dry:
            return item("php", "runtime", "Site PHP", current, candidates[0]["version"], SKIPPED,
                        detail + "; installed candidate will be health-checked during update", available=True)
        with _php_switch_lock:
            original = php_vhosts().get(site.domain.lower())
            if not original or not original.get("version"):
                raise RuntimeError("domain PHP configuration is unavailable")
            if os.path.realpath(original.get("documentroot", "")) != os.path.realpath(site.docroot):
                raise RuntimeError("PHP is shared with another document root; cannot switch this install independently")
            old_binary = site.php
            previous = original["version"]
            # Preserve an explicitly inherited version when restoring.
            source = original.get("phpversion_source", {})
            if source and source.get("domain") != site.domain:
                previous = "inherit"
            settings = {"vhost-0": site.domain}
            if "php_fpm" in original:
                settings["php_fpm"] = int(original["php_fpm"])
            restore_settings = dict(settings)
            if previous == "inherit":
                restore_settings.pop("php_fpm", None)
            last = ""
            for candidate in candidates:
                log("[%s] PHP preflight: %s -> %s; %s" % (site.domain, current, candidate["version"], detail))
                try:
                    whm_php("php_set_vhost_versions", version=candidate["tag"], **settings)
                    actual = php_vhosts().get(site.domain.lower(), {})
                    if actual.get("version") != candidate["tag"]:
                        raise RuntimeError("WHM did not apply the selected PHP version")
                    site.php = candidate["binary"]
                    # WHM returns before PHP-FPM and Apache finish reloading their pools.
                    for attempt in range(5):
                        ok, why = site.healthy()
                        if ok:
                            ok, why = site.verify_web_php(candidate["version"])
                        if ok:
                            break
                        if attempt < 4:
                            time.sleep(2)
                    if ok:
                        with _php_lock:
                            _php_cache["_vhosts"] = php_vhosts()
                        return item("php", "runtime", "Site PHP", current, candidate["version"], UPDATED,
                                    detail + "; CLI, WordPress boot and web PHP verified")
                    last = why
                except (RuntimeError, OSError) as exc:
                    last = str(exc)
                whm_php("php_set_vhost_versions", version=previous, **restore_settings)
                site.php = old_binary
                ok, why = site.healthy()
                if not ok:
                    raise RuntimeError("PHP restoration health check failed: " + why)
                log("[%s] PHP candidate rejected, original restored: %s" % (site.domain, last), "WARN")
            return item("php", "runtime", "Site PHP", current, "", FAILED,
                        detail + "; installed candidates failed health checks: " + last)
    except (RuntimeError, OSError, ValueError, zipfile.BadZipFile) as exc:
        return item("php", "runtime", "Site PHP", status=FAILED, detail=str(exc))


class Site(object):
    """One WordPress install and the way to talk to it."""

    def __init__(self, domain, user, docroot):
        self.domain, self.user, self.docroot = domain, user, docroot
        self.php = php_for_site(domain)

    def wp(self, args, timeout=300, as_root=False):
        if as_root:
            cmd = "cd %s && %s%s %s %s %s --allow-root --path=%s 2>&1" % (
                shlex.quote(self.docroot), NICE, self.php, PHP_ARGS, WP_BIN, args, shlex.quote(self.docroot))
        else:
            cmd = "cd %s && %ssudo -u %s %s %s %s %s --path=%s 2>&1" % (
                shlex.quote(self.docroot), NICE, shlex.quote(self.user), self.php, PHP_ARGS, WP_BIN, args,
                shlex.quote(self.docroot))
        return sh(cmd, timeout)

    def wp_json(self, args, timeout=300):
        rc, out = self.wp(args + " --format=json", timeout)
        m = re.search(r"(\[.*\]|\{.*\})\s*$", out, re.S)
        if rc != 0 or not m:
            return None, out
        try:
            return json.loads(m.group(1)), out
        except ValueError:
            return None, out

    # -- health ---------------------------------------------------------------------------------
    def http_ok(self, path=None, expected=None):
        """The origin answers for this domain: not 5xx, no WordPress fatal-error page.  Talks to the vhost's configured origin IP
        with the domain as SNI / Host, so a Cloudflare or LiteSpeed cache cannot answer for a broken site."""
        try:
            if not hasattr(self, "origin_ip"):
                origin = whm_php("domainuserdata", domain=self.domain).get("userdata", {})
                if os.path.realpath(origin.get("documentroot", "")) != os.path.realpath(self.docroot):
                    return False, "origin document root does not match the WordPress install"
                self.origin_ip = str(ipaddress.ip_address(origin.get("ip", "")))
        except (RuntimeError, ValueError) as exc:
            return False, "could not identify the site's origin: " + str(exc)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        last = "no answer"
        for port, use_ssl in ((443, True), (80, False)):
            try:
                raw = socket.create_connection((self.origin_ip, port), timeout=15)
                s = ctx.wrap_socket(raw, server_hostname=self.domain) if use_ssl else raw
                s.settimeout(25)
                s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: wpsched-health\r\n"
                           "Connection: close\r\n\r\n" % (path or "/?wpsched=%d" % int(time.time()), self.domain)).encode())
                data = b""
                while len(data) < 300000:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                s.close()
                head = data.split(b"\r\n", 1)[0].decode("latin1", "replace")
                m = re.match(r"HTTP/\S+\s+(\d{3})", head)
                if not m:
                    last = "bad answer on port %d" % port
                    continue
                code = int(m.group(1))
                body = data.decode("utf-8", "replace")
                if code >= 500:
                    return False, "HTTP %d" % code
                for bad in BAD_BODY:
                    if bad in body:
                        return False, "page shows: %s" % bad
                if expected and expected not in body:
                    last = "web PHP verification did not match the selected runtime"
                    continue
                return True, "HTTP %d" % code
            except Exception as e:      # noqa
                last = "%s on port %d" % (type(e).__name__, port)
        return False, last

    def verify_web_php(self, version):
        token = uuid.uuid4().hex
        name = "wpsched-php-%s.php" % token
        path = os.path.join(self.docroot, name)
        try:
            with open(path, "x") as probe:
                probe.write('<?php header("Cache-Control: no-store"); echo "%s:" . PHP_VERSION;' % token)
            owner = os.stat(self.docroot)
            os.chown(path, owner.st_uid, owner.st_gid)
            os.chmod(path, 0o644)
            return self.http_ok("/" + name, token + ":" + version)
        finally:
            if os.path.exists(path):
                os.remove(path)

    def healthy(self):
        """WordPress boots with every plugin on (a plugin fatal error shows here) AND the site answers."""
        rc, out = self.wp("eval 'echo \"WPSCHED_OK\";'", 90)
        if rc != 0 or "WPSCHED_OK" not in out:
            return False, "WordPress does not boot: %s" % re.sub(r"\s+", " ", out)[:160]
        return self.http_ok()


# ---------------------------------------------------------------------------------------------- items
def item(kind, slug, name="", frm="", to="", status=SKIPPED, detail="", source="", rolled_back=False, available=False):
    it = {"type": kind, "slug": slug, "name": name or slug, "from": frm, "to": to, "status": status,
          "detail": detail, "source": source, "rolled_back": rolled_back}
    if available:               # a check (dry run) found an update for it
        it["available"] = True
    if source in ("vendor updater", "zip", "premium"):
        it["pro"] = True        # a pro plugin / theme (not from wordpress.org): every word the reports use for it ends in (PRO)
    return it


def item_line(it):
    """'plugin litespeed-cache 7.9.1 -> 7.9.2: UPDATED' - one console line for one item."""
    ver = (" %s -> %s" % (it["from"], it["to"])) if it.get("to") else ((" %s" % it["from"]) if it.get("from") else "")
    st = "update available" if (it.get("available") or it.get("outdated")) else it["status"].replace("_", " ").lower()
    if it.get("pro"):
        st += " (pro)"
    det = it.get("detail") or ""
    if det.startswith("update available"):
        det = det.split(":", 1)[1].strip() if ":" in det else ""
    return "%s %s%s: %s%s%s" % (it["type"], it.get("name") if it["type"] in ("os", "ea", "plugins", "other", "cpanel", "litespeed") else it["slug"],
                                ver, st, " (rolled back)" if it.get("rolled_back") else "", (" - " + det[:150]) if det else "")


def is_suspended(user):
    """cPanel keeps a file per suspended account; such a site cannot reach its database, so it is skipped."""
    return bool(user) and os.path.exists("/var/cpanel/suspended/%s" % user)


_wporg_cache = {}
_wporg_lock = threading.Lock()


def on_wordpress_org(kind, slug):
    """True / False / None (unknown): is this slug in the public wordpress.org directory?"""
    key = (kind, slug)
    with _wporg_lock:
        if key in _wporg_cache:
            return _wporg_cache[key]
    ans = None
    try:
        if kind == "plugin":
            url = "https://api.wordpress.org/plugins/info/1.0/%s.json" % slug
        else:
            url = "https://api.wordpress.org/themes/info/1.2/?action=theme_information&request[slug]=%s" % slug
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "wpsched"}), timeout=12) as r:
            body = r.read(4000).decode("utf-8", "replace")
            ans = not (body.strip() in ("null", "") or '"error"' in body[:200])
    except urllib.error.HTTPError as e:
        ans = False if e.code == 404 else None
    except Exception:       # noqa
        ans = None
    with _wporg_lock:
        _wporg_cache[key] = ans
    return ans


def stage_zip(job_id, z, site):
    """Copy a zip to a place the site's user can read; returns the path."""
    src = os.path.join(ZIPS, job_id, z["file"])
    dst_dir = "/home/%s/.wpsched-tmp" % site.user
    sh("mkdir -p %s && chown %s:%s %s && chmod 700 %s" % ((shlex.quote(dst_dir),) + (shlex.quote(site.user),) * 2 +
                                                           (shlex.quote(dst_dir),) * 2), 30)
    dst = "%s/%s" % (dst_dir, z["file"])
    rc, out = sh("install -o %s -g %s -m 600 %s %s" % (shlex.quote(site.user), shlex.quote(site.user),
                                                       shlex.quote(src), shlex.quote(dst)), 120)
    return dst if rc == 0 else None


def vendor_probe(url):
    """During a CHECK only: does the vendor hand out the file for this site?  One ranged request for a single byte.
    '' = yes, or cannot tell (then the real update decides); otherwise the reason (HTTP 403 Forbidden ...).
    A real run never probes: some vendors' links work once, and the run fetches the file itself."""
    if not url or not url.lower().startswith(("http://", "https://")):
        return ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "WordPress; wpsched-check", "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            if "html" in ctype or "json" in ctype:      # an error / login page instead of the zip
                return "the vendor answered with a %s page instead of the file" % ("web" if "html" in ctype else "JSON")
            return ""
    except urllib.error.HTTPError as e:
        return ("HTTP %d %s" % (e.code, e.reason)).strip() if e.code in (401, 402, 403, 404, 410) else ""
    except Exception:       # noqa - network trouble: not a licence answer
        return ""


def outdated(it):
    it["outdated"] = True       # an update exists, this site just cannot get it: the item stays on its old version
    return it


def vendor_site(uri, uuri):
    """Host of the vendor's own site from a plugin / theme header (Update URI first, then Plugin / Theme URI).  '' = the
    header names no vendor (or only wordpress.org), which is what a custom plugin looks like."""
    for u in (uuri, uri):
        m = re.match(r"^https?://([^/\s?#]+)", (u or "").strip(), re.I)
        if m and "wordpress.org" not in m.group(1).lower() and not m.group(1).lower().endswith("w.org"):
            return m.group(1).lower()
    return ""


def item_state(it):
    """The one phrase the reports use for an item.  An update that exists but cannot be applied (a pro plugin without a
    licence) is simply 'update available'; a pro plugin / theme always carries '(PRO)'; a custom one is 'skipped'."""
    if it["status"] == SKIPPED and it.get("source") == "custom":
        return "SKIPPED (CUSTOM)"
    base = "UPDATE AVAILABLE" if (it.get("available") or it.get("outdated")) else it["status"].replace("_", " ")
    return base + (" (PRO)" if it.get("pro") else "")


def vendor_refused(out, source):
    """A pro plugin / theme whose vendor gives no file for this site (licence not active here): WP-CLI says
    'package not available', or the vendor's server answers the download with Forbidden / Unauthorized.
    Nothing was changed then - that is not a failure of the site.  Returns the reason, or ''."""
    low = (out or "").lower()
    if "package not available" in low:
        return "the vendor gives no download for this site (licence not active here?) - nothing was changed; upload its zip to update it"
    if source != "wordpress.org":
        m = re.search(r'download failed\.?\s*"?([^"\n]{0,80})', out or "", re.I)
        if m:
            return ("the vendor refused the download (%s) - licence not active for this site? nothing was changed; upload its zip to update it"
                    % (m.group(1).strip() or "no reason given"))
    return ""


def update_one(site, kind, slug, frm, to, do_update, rb_root, source, detail_ok=""):
    """The safe update of ONE plugin / theme: copy aside, update, health check, put back on failure."""
    _rc, base = site.wp("%s path --dir" % kind, 60)
    base = base.strip().splitlines()[-1].strip() if base.strip() else ""
    folder = os.path.join(base, slug) if os.path.isabs(base) else ""
    keep = os.path.join(rb_root, slug)
    copied = False
    if folder and os.path.isdir(folder):
        sh("rm -rf %s && mkdir -p %s && cp -a %s %s" % (shlex.quote(keep), shlex.quote(rb_root), shlex.quote(folder),
                                                        shlex.quote(keep)), 600)
        copied = os.path.isdir(keep)
    rc, out = do_update()
    refused = vendor_refused(out, source) if rc != 0 else ""
    if refused:
        # the vendor announced an update but gives no file for this site: nothing changed
        sh("rm -rf %s" % shlex.quote(keep), 120)
        return outdated(item(kind, slug, frm=frm, to=to, status=SKIPPED, source=source, detail=refused))
    ok, why = (True, "") if rc == 0 else (False, "update command failed: " + re.sub(r"\s+", " ", out)[-200:])
    if ok:
        ok, why = site.healthy()
    if ok:
        sh("rm -rf %s" % shlex.quote(keep), 120)
        new_ver = ""
        info, _ = site.wp_json("%s get %s --fields=version" % (kind, shlex.quote(slug)), 60)
        if isinstance(info, dict):
            new_ver = info.get("version", "")
        return item(kind, slug, frm=frm, to=new_ver or to, status=UPDATED, detail=detail_ok, source=source)
    # --- put the old files back
    back = False
    if copied and folder:
        sh("rm -rf %s && cp -a %s %s" % (shlex.quote(folder), shlex.quote(keep), shlex.quote(folder)), 600)
        back = True
        ok2, why2 = site.healthy()
        why += " | after putting %s back: %s" % (frm or "the old files", "site works" if ok2 else why2)
        sh("rm -rf %s" % shlex.quote(keep), 120)
    return item(kind, slug, frm=frm, to=to, status=FAILED, detail=why, source=source, rolled_back=back)


# Everything a check needs, read inside ONE WordPress boot.  The old way made about 11 WP-CLI calls per site and asked
# wordpress.org once per plugin whether it is listed there (19 s for one site); this takes about 2 s.  "wporg" comes
# from WordPress' own update answer: listed plugins are either in "response" (update) or in "no_update".
SNAPSHOT_PHP = r"""
if (!function_exists("get_plugins")) { require_once ABSPATH . "wp-admin/includes/plugin.php"; }
require_once ABSPATH . "wp-admin/includes/update.php";
if (%(fresh)s) { wp_clean_plugins_cache(true); wp_clean_themes_cache(true); wp_update_plugins(); wp_update_themes(); wp_version_check(); }
$up = get_site_transient("update_plugins"); $upok = $up && (isset($up->response) || isset($up->no_update)); $p = array();
foreach (get_plugins() as $f => $d) {
  $s = dirname($f); if ($s === ".") { $s = basename($f, ".php"); }
  $r = ($up && isset($up->response[$f])) ? $up->response[$f] : null;
  $n = ($up && isset($up->no_update[$f])) ? $up->no_update[$f] : null;
  $e = $r ? $r : $n;              /* vendors put their own entries in here too: only a w.org id means wordpress.org */
  $org = $e && isset($e->id) && strpos((string) $e->id, "w.org/") === 0;
  $p[] = array("name" => $s, "title" => (string) $d["Name"], "version" => (string) $d["Version"], "update" => $r ? (string) $r->new_version : "",
    "requires_php" => isset($d["RequiresPHP"]) ? (string) $d["RequiresPHP"] : "",
    "update_requires_php" => ($r && isset($r->requires_php)) ? (string) $r->requires_php : "",
    "package" => $r ? !empty($r->package) : null, "wporg" => $upok ? (bool) $org : null, "vendor" => (bool) ($e && !$org),
    "uri" => substr((string) $d["PluginURI"], 0, 120), "uuri" => isset($d["UpdateURI"]) ? substr((string) $d["UpdateURI"], 0, 120) : "",
    "url" => ($r && !$org && !empty($r->package)) ? (string) $r->package : "",
    "status" => is_plugin_active_for_network($f) ? "active-network" : (is_plugin_active($f) ? "active" : "inactive"));
}
$ut = get_site_transient("update_themes"); $utok = $ut && (isset($ut->response) || isset($ut->no_update)); $t = array();
foreach (wp_get_themes() as $ss => $th) {
  $r = ($ut && isset($ut->response[$ss])) ? (array) $ut->response[$ss] : null;
  $n = ($ut && isset($ut->no_update[$ss])) ? (array) $ut->no_update[$ss] : null;
  $e = $r ? $r : $n;
  $org = $e && isset($e["url"]) && strpos((string) $e["url"], "wordpress.org/themes") !== false;
  $t[] = array("name" => $ss, "title" => (string) $th->get("Name"), "version" => (string) $th->get("Version"), "update" => $r ? (string) $r["new_version"] : "",
    "requires_php" => (string) $th->get("RequiresPHP"),
    "update_requires_php" => ($r && isset($r["requires_php"])) ? (string) $r["requires_php"] : "",
    "package" => $r ? !empty($r["package"]) : null, "wporg" => $utok ? (bool) $org : null, "vendor" => (bool) ($e && !$org),
    "uri" => substr((string) $th->get("ThemeURI"), 0, 120), "uuri" => substr((string) $th->get("UpdateURI"), 0, 120),
    "url" => ($r && !$org && !empty($r["package"])) ? (string) $r["package"] : "",
    "status" => get_stylesheet() === $ss ? "active" : (get_template() === $ss ? "parent" : "inactive"));
}
$core = ""; $core_php = ""; foreach ((array) get_core_updates() as $u) { if (isset($u->response) && $u->response === "upgrade") { $core = (string) $u->current; $core_php = isset($u->php_version) ? (string) $u->php_version : ""; break; } }
$wc = (class_exists("WC_Install") && method_exists("WC_Install", "needs_db_update")) ? (WC_Install::needs_db_update() ? "needs" : "ok") : "none";
echo "WPSCHED_JSON" . json_encode(array("wp" => (string) get_bloginfo("version"), "plugins" => $p, "themes" => $t, "core" => $core, "core_php" => $core_php, "wc" => $wc));
"""


def site_state(site, fresh=True):
    """{wp, core, wc, plugins: [...], themes: [...]} of one site in one WP-CLI call, or None (the caller then
    falls back to the older way of several calls)."""
    try:
        rc, out = site.wp("eval %s" % shlex.quote(SNAPSHOT_PHP % {"fresh": "true" if fresh else "false"}), 300)
    except Exception:       # noqa
        return None
    if "WPSCHED_JSON" not in (out or ""):
        return None
    try:
        data = json.JSONDecoder().raw_decode(out.split("WPSCHED_JSON", 1)[1].strip())[0]
    except ValueError:
        return None
    return data if isinstance(data, dict) and "plugins" in data else None


# (slug, label, constant with the plugin's version, option with the version its database was migrated to).
# Elementor's own upgrade manager (DB_Upgrades_Manager::should_upgrade) compares exactly these two; an empty
# option is a new install, which needs no migration.
ELEMENTOR_DB = (("elementor", "Elementor database", "ELEMENTOR_VERSION", "elementor_version"),
                ("elementor-pro", "Elementor Pro database", "ELEMENTOR_PRO_VERSION", "elementor_pro_version"))
ELEMENTOR_CHECK_PHP = ('if (!defined("%(c)s")) { echo "ELNONE"; } else { $db = (string) get_option("%(o)s", ""); '
                       'echo ($db !== "" && version_compare(%(c)s, $db, ">")) ? "ELNEEDS" : "ELOK"; }')


def elementor_databases(site, dry):
    """Like the WooCommerce database step: ask each active Elementor component whether its database needs an
    update (on every WordPress run, not only after the plugin itself was updated) and run its vendor updater
    only then; otherwise "no database update required". A component that is not active says nothing."""
    results = []
    for slug, label, const, option in ELEMENTOR_DB:
        _rc, out = site.wp("eval %s" % shlex.quote(ELEMENTOR_CHECK_PHP % {"c": const, "o": option}), 120)
        out = out or ""
        if "ELNONE" in out:
            continue
        if "ELOK" in out:
            results.append(item("elementor_db", slug, label, status=UPTODATE, detail="no database update required", source=slug))
            continue
        needed = "ELNEEDS" in out
        if dry:
            detail = ("database update needed (dry run)" if needed
                      else "could not check the database: " + re.sub(r"\s+", " ", out)[-160:])
            results.append(item("elementor_db", slug, label, status=SKIPPED, detail=detail, source=slug, available=needed))
            continue
        # needed, or the check gave no answer: the vendor updater itself says when there is nothing to do
        results.append(run_elementor_db_update(site, slug, label))
    return results


def run_elementor_db_update(site, slug, label):
    """One Elementor component's synchronous, vendor-provided DB updater (`wp <slug> update db`)."""
    log("[%s] updating %s ..." % (site.domain, label))
    rc, out = site.wp(slug + " update db", 900)
    out = out or ""
    detail = re.sub(r"\s+", " ", out)[-400:]
    if rc != 0:
        status = FAILED
    elif "process is already running" in out.lower():
        status = SKIPPED
        detail = "database update is already running; completion not yet verified"
    elif "the db is already updated" in out.lower():
        status = UPTODATE
        detail = "no database update required"
    elif re.search(r"Success:.*updates?\(s\) has been applied", out):
        status = UPDATED
        detail = "database update completed; " + detail
    else:
        status = FAILED
        detail = "database completion could not be verified: " + detail
    return item("elementor_db", slug, label, status=status, detail=detail, source=slug)


def update_many(site, kind, cands, rb_root):
    """All waiting updates of one kind in ONE WP-CLI call (as fast as doing it by hand), then one health check.
    Every folder is copied aside first; if the site broke, all of them go back and the updates are done again
    one at a time, so only the one that breaks the site stays undone.  cands = [(slug, from, to, source)]."""
    q = shlex.quote
    if len(cands) == 1:
        slug, cur, to, src = cands[0]
        return [update_one(site, kind, slug, cur, to, lambda: site.wp("%s update %s" % (kind, q(slug)), 900), rb_root, src)]
    _rc, base = site.wp("%s path --dir" % kind, 60)
    base = base.strip().splitlines()[-1].strip() if base.strip() else ""
    saved = {}
    for slug, _c, _t, _s in cands:
        folder = os.path.join(base, slug) if os.path.isabs(base) else ""
        keep = os.path.join(rb_root, slug)
        if folder and os.path.isdir(folder):
            sh("rm -rf %s && mkdir -p %s && cp -a %s %s" % (q(keep), q(rb_root), q(folder), q(keep)), 600)
            if os.path.isdir(keep):
                saved[slug] = (folder, keep)
    log("[%s] updating %d %ss together: %s" % (site.domain, len(cands), kind, ", ".join(c[0] for c in cands)))
    rc, out = site.wp("%s update %s" % (kind, " ".join(q(c[0]) for c in cands)), 900 + 300 * len(cands))
    ok, why = site.healthy()
    if not ok:
        for folder, keep in saved.values():
            sh("rm -rf %s && cp -a %s %s" % (q(folder), q(keep), q(folder)), 600)
        ok2, why2 = site.healthy()
        log("[%s] %d %ss updated together broke the site (%s) - all put back (%s); now one at a time"
            % (site.domain, len(cands), kind, why, "site works" if ok2 else why2), "WARN")
        for _f, keep in saved.values():
            sh("rm -rf %s" % q(keep), 120)
        return [update_one(site, kind, slug, cur, to, lambda s=slug: site.wp("%s update %s" % (kind, q(s)), 900), rb_root, src,
                           "updated on its own (all at once had broken the site)") for slug, cur, to, src in cands]
    list_cmd = "%s list --fields=name,version --skip-plugins --skip-themes" % kind
    now, verify_out = site.wp_json(list_cmd, 120)
    if not isinstance(now, list):
        now, verify_out = site.wp_json(list_cmd, 120)
    verified = isinstance(now, list)
    ver = {d["name"]: d.get("version", "") for d in now} if verified else {}
    if not verified:
        log("[%s] could not verify %s versions: %s"
            % (site.domain, kind, re.sub(r"\s+", " ", verify_out or "")[-200:]), "WARN")
    tail = re.sub(r"\s+", " ", out or "")[-200:]
    res = []
    for slug, cur, to, src in cands:
        new = ver.get(slug, "")
        folder, keep = saved.get(slug, ("", ""))
        if new and vercmp(new, cur) > 0:
            res.append(item(kind, slug, frm=cur, to=new, status=UPDATED, source=src))
        elif keep and not os.path.lexists(folder):
            # The backup proves this directory existed before the update.
            sh("rm -rf %s && cp -a %s %s" % (q(folder), q(keep), q(folder)), 600)
            res.append(item(kind, slug, frm=cur, to=to, status=FAILED, source=src, rolled_back=True,
                            detail="the update failed and the %s was gone - the old files were put back: %s" % (kind, tail)))
        elif not verified or (not new and keep):
            res.append(item(kind, slug, frm=cur, to=to, status=FAILED, source=src,
                            detail="installed version could not be verified after update: " + tail))
        elif vendor_refused(out, src):
            res.append(outdated(item(kind, slug, frm=cur, to=to, status=SKIPPED, source=src, detail=vendor_refused(out, src))))
        else:
            res.append(item(kind, slug, frm=cur, to=to, status=FAILED, source=src, detail="the update did not apply, nothing was changed: " + tail))
        if keep:
            sh("rm -rf %s" % q(keep), 120)
    return res


def process_site(job, job_id, site, run_dir, dry):
    """Every update step for one site.  Returns {"domain", "items": [...], "note": str}."""
    opt = job.get("options", {})
    res = {"domain": site.domain, "user": site.user, "items": [], "note": "", "suspended": False}
    items = res["items"]
    if is_suspended(site.user):         # first: a suspended account cannot even reach its database
        res["note"], res["suspended"] = "account is suspended - skipped", True
        return res
    rc, out = site.wp("core is-installed", 90)
    if rc != 0:
        res["note"] = "not a working WordPress install (%s)" % re.sub(r"\s+", " ", out)[:120]
        return res
    if not dry:                         # a check only reads, so it does not need the (slow) health checks
        ok, why = site.healthy()
        if not ok:
            res["note"] = "site was already broken before the update, left untouched (%s)" % why
            return res
    rb_root = os.path.join(RB, job_id, site.domain)
    snap = site_state(site)            # one call; None -> the older calls below
    res["wp"] = (snap or {}).get("wp", "")
    if snap and any(opt.get(flag) for flag in ("wp_plugins", "wp_themes", "wp_core")):
        php_result = prepare_site_php(site, snap, job, job_id, dry)
        if php_result:
            items.append(php_result)
            log("[%s] %s" % (site.domain, item_line(php_result)),
                "WARN" if php_result["status"] == FAILED else "INFO")
            if php_result["status"] == FAILED:
                res["note"] = "updates stopped before changes because PHP preflight failed"
                return res
            if not dry:
                snap = site_state(site)
                if snap is None:
                    res["note"] = "could not refresh update metadata after PHP switch"
                    return res
    metas = {}                          # (kind, slug) -> (display name, active) for the lists of the page

    # ---- core
    if opt.get("wp_core"):
        if snap is not None:
            cur, raw = snap.get("wp", ""), ""
            info = [{"version": snap["core"]}] if snap.get("core") else []
        else:
            info, raw = site.wp_json("core check-update", 120)
            cur_rc, cur = site.wp("core version", 60)
            cur = cur.strip().splitlines()[-1].strip() if cur.strip() else ""
        if info:
            target = info[0].get("version", "")
            if dry:
                items.append(item("core", "wordpress", "WordPress", cur, target, SKIPPED, "update available (dry run)", "wordpress.org", available=True))
            else:
                rc, out = site.wp("core update", 900)
                if rc == 0:
                    site.wp("core update-db", 600)
                ok, why = (site.healthy() if rc == 0 else (False, "core update failed: " + re.sub(r"\s+", " ", out)[-200:]))
                if ok:
                    items.append(item("core", "wordpress", "WordPress", cur, target, UPDATED,
                                      "database upgrade cannot be undone", "wordpress.org"))
                else:
                    site.wp("core download --version=%s --force --skip-content" % shlex.quote(cur), 900)
                    ok2, why2 = site.healthy()
                    items.append(item("core", "wordpress", "WordPress", cur, target, FAILED,
                                      "%s | back on %s: %s" % (why, cur, "site works" if ok2 else why2),
                                      "wordpress.org", True))
        elif info is None and "Error" in raw:
            items.append(item("core", "wordpress", "WordPress", cur, "", SKIPPED, "could not check: " + raw[-120:]))
        else:
            items.append(item("core", "wordpress", "WordPress", cur, "", UPTODATE, "no newer WordPress"))

    # ---- plugins / themes (zips from this job win over the automatic updater)
    for kind, flag in (("plugin", "wp_plugins"), ("theme", "wp_themes")):
        if not opt.get(flag):
            continue
        if snap is not None:
            rows = snap.get(kind + "s") or []
            installed = [{"name": r["name"], "version": r.get("version", ""), "status": r.get("status", "")} for r in rows]
            avail_by = {r["name"]: {"update_version": r["update"], "package": r.get("package"), "url": r.get("url", "")} for r in rows if r.get("update")}
            org = {r["name"]: r.get("wporg") for r in rows}
            vendor = {r["name"] for r in rows if r.get("vendor")}
            heads = {r["name"]: (r.get("uri") or "", r.get("uuri") or "") for r in rows}
            for r in rows:
                metas[(kind, r["name"])] = (r.get("title") or "", r.get("status", "") in ("active", "active-network") if kind == "plugin" else r.get("status", "") == "active")
        else:
            site.wp("eval 'wp_clean_%ss_cache(true); wp_update_%ss();'" % (kind, kind), 180)
            avail, raw = site.wp_json("%s list --update=available --fields=name,version,update_version,status" % kind, 180)
            installed, _ = site.wp_json("%s list --fields=name,version,status" % kind, 180)
            if installed is None:
                items.append(item(kind, "*", kind + "s", "", "", SKIPPED, "could not list %ss: %s" % (kind, raw[-120:])))
                continue
            avail_by = {a["name"]: a for a in (avail or [])}
            org, vendor, heads = None, set(), None      # old call path: no header information
        cands = []
        only = (opt.get("only") or {}).get(kind)       # "update only these": everything else on the site is left alone
        zips = {z["slug"]: z for z in job.get("zips", []) if z.get("type") == kind}
        for row in sorted(installed, key=lambda r: r["name"]):
            slug, cur = row["name"], row.get("version", "")
            if only is not None and slug not in only:
                continue
            z = zips.get(slug)
            if z:
                c = vercmp(z.get("version", ""), cur)
                if c == 0:
                    items.append(item(kind, slug, z.get("name", slug), cur, z.get("version", ""), UPTODATE,
                                      "uploaded zip has the same version", "zip"))
                    continue
                if dry:
                    items.append(item(kind, slug, z.get("name", slug), cur, z["version"], SKIPPED, "update from zip (dry run)", "zip", available=True))
                    continue
                staged = stage_zip(job_id, z, site)
                if not staged:
                    items.append(item(kind, slug, z.get("name", slug), cur, z["version"], FAILED, "could not stage the zip", "zip"))
                    continue
                it = update_one(site, kind, slug, cur, z["version"],
                                lambda s=staged: site.wp("%s install %s --force" % (kind, shlex.quote(s)), 600),
                                os.path.join(rb_root, kind), "zip", "" if c > 0 else "downgraded: the zip is older than the installed version")
                sh("rm -f %s" % shlex.quote(staged), 60)
                z["used"] = True
                items.append(it)
                continue
            a = avail_by.get(slug)
            known = org.get(slug) if org is not None else None
            if a:
                if org is None:
                    known = on_wordpress_org(kind, slug)
                src = "wordpress.org" if known else "vendor updater"
                refused = ""
                if a.get("package") is False:      # announced, but no download (a pro plugin / theme whose licence is not active here)
                    refused = "the vendor gives no download for this site"
                elif dry and src != "wordpress.org" and a.get("url"):
                    why = vendor_probe(a["url"])     # a check asks the vendor once; a real run just tries
                    if why:
                        refused = "the vendor refuses the download for this site (%s)" % why
                if refused:
                    it = outdated(item(kind, slug, slug, cur, a["update_version"], SKIPPED,
                                       "update %s is announced, but %s - licence not active here? Upload its zip to update it"
                                       % (a["update_version"], refused), src))
                    it["no_package"] = True
                    items.append(it)
                    continue
                if dry:
                    items.append(item(kind, slug, slug, cur, a["update_version"], SKIPPED, "update available (dry run)", src, available=True))
                    continue
                cands.append((slug, cur, a["update_version"], src))
            else:
                if org is None:
                    known = on_wordpress_org(kind, slug)
                if slug in vendor:          # its own updater answered: nothing newer
                    items.append(item(kind, slug, slug, cur, "", UPTODATE, "no newer version (its own updater)", "vendor updater"))
                    continue
                if known is False:
                    # nobody (neither wordpress.org nor a vendor updater) says anything about this one.  Its header tells a
                    # pro plugin (it names a vendor site) from a custom one (it does not).
                    host = vendor_site(*heads.get(slug, ("", ""))) if heads is not None else None
                    if host is None:
                        items.append(item(kind, slug, slug, cur, "", SKIPPED,
                                          "not on wordpress.org (premium or custom): no update is offered to this site - "
                                          "either it is current, or its license / updater is off; upload its zip to update it",
                                          "premium"))
                    elif host:
                        # pro plugin, no update announced: shown like a free plugin without an update - up to date.  The detail keeps
                        # the fact that this rests on the vendor saying nothing (a licence / updater that is off says nothing too).
                        items.append(item(kind, slug, slug, cur, "", UPTODATE,
                                          "pro (vendor: %s): no update announced (its vendor sends no update information)" % host, "premium"))
                    else:
                        items.append(item(kind, slug, slug, cur, "", SKIPPED,
                                          "custom %s (no vendor site, no update source) - skipped" % kind, "custom"))
                else:
                    items.append(item(kind, slug, slug, cur, "", UPTODATE, "no newer version", "wordpress.org" if known else ""))
        if cands:
            items.extend(update_many(site, kind, cands, os.path.join(rb_root, kind)))

    for it in items:                    # name and active flag, so the page can list plugins / themes like WP Toolkit does
        m = metas.get((it["type"], it["slug"]))
        if m:
            it["title"], it["active"] = m[0], m[1]

    # ---- Elementor / Elementor Pro database: checked on every WordPress run, after all file updates
    if any(opt.get(k) for k in ("wp_plugins", "wp_themes", "wp_core", "wc_db")):
        items.extend(elementor_databases(site, dry))

    # ---- WooCommerce database
    if opt.get("wc_db"):
        if snap is not None:
            rc = 0 if snap.get("wc") in ("ok", "needs") else 1
        else:
            rc, _o = site.wp("plugin is-active woocommerce", 60)
        if rc != 0:
            items.append(item("wc_db", "woocommerce", "WooCommerce database", "", "", SKIPPED, "WooCommerce is not installed / active on this site"))
        elif dry:
            if snap is not None:
                out = "WCNEEDS" if snap.get("wc") == "needs" else "WCOK"
            else:
                rc, out = site.wp("eval 'echo (class_exists(\"WC_Install\") && WC_Install::needs_db_update()) ? \"WCNEEDS\" : \"WCOK\";'", 120)
            if "WCNEEDS" in out:
                items.append(item("wc_db", "woocommerce", "WooCommerce database", "", "", SKIPPED, "database update needed (dry run)", "woocommerce", available=True))
            else:
                items.append(item("wc_db", "woocommerce", "WooCommerce database", "", "", UPTODATE, "no database update required"))
        else:
            rc, out = site.wp("wc update", 900)
            ran_as = site.user
            if rc != 0 and "no updates required" not in out.lower() and opt.get("allow_root_fallback", True):
                rc, out = site.wp("wc update", 900, as_root=True)
                ran_as = "root (the site user failed)"
                sh("find %s -xdev -user root -exec chown %s:%s {} + 2>/dev/null" % (
                    shlex.quote(os.path.join(site.docroot, "wp-content")), shlex.quote(site.user), shlex.quote(site.user)), 900)
            low = out.lower()
            if "no updates required" in low or "up to date" in low:
                items.append(item("wc_db", "woocommerce", "WooCommerce database", "", "", UPTODATE, "no database update required (ran as %s)" % ran_as))
            elif rc == 0:
                items.append(item("wc_db", "woocommerce", "WooCommerce database", "", "", UPDATED,
                                  "database updated, cannot be undone (ran as %s)" % ran_as, "woocommerce"))
            else:
                items.append(item("wc_db", "woocommerce", "WooCommerce database", "", "", FAILED,
                                  re.sub(r"\s+", " ", out)[-200:] + " (ran as %s)" % ran_as))
    if not dry:
        ok, why = site.healthy()
        if not ok:
            res["note"] = "site does not answer after the run: %s" % why
    return res


# ---------------------------------------------------------------------------------------------- run
# ---------------------------------------------------------------------------------------------- server level (Phase 2)
POSTBOOT = os.path.join(HOME, "postboot")
OS_REPO_RE = re.compile(r"^(baseos|appstream|crb|extras|powertools|highavailability|resilientstorage|nfv|rt|sap|saphana|devel|plus|updates|base|epel.*|almalinux.*|rocky.*|cloudlinux-(?!imunify).*)$", re.I)
EA_REPO_RE = re.compile(r"^EA4", re.I)
PLUGIN_REPO_RE = re.compile(r"^(imunify.*|cloudlinux-imunify.*|wp-toolkit.*|cpanel-plugins|jetbackup.*|comet.*|csf.*|litespeed.*|lsws.*)$", re.I)
GROUP_LABEL = {"os": "OS packages", "ea": "EasyApache (PHP / Apache)", "plugins": "Server plugins (repositories)", "other": "Other software"}
SERVICE_WARN = re.compile(r"(maria|mysql|percona|docker|containerd|netdata|tailscale|nginx|redis|memcached)", re.I)


def classify_repo(repo):
    if EA_REPO_RE.match(repo):
        return "ea"
    if PLUGIN_REPO_RE.match(repo):
        return "plugins"
    if OS_REPO_RE.match(repo):
        return "os"
    return "other"


def enabled_repos():
    rc, out = sh("dnf -q repolist --enabled 2>/dev/null | awk 'NR>1 {print $1}'", 120)
    return [r.strip() for r in out.splitlines() if r.strip() and " " not in r.strip()]


def command_error(label, rc, output):
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    relevant = [line for line in lines if re.search(
        r"problem|conflict|requires|nothing provides|cannot install|error|failed|not registered", line, re.I)]
    return "%s (exit %s): %s" % (label, rc, " | ".join(relevant or lines)[-1800:] or "no output")


def preview_packages(command, planned=None, *, allow_skips=False, removed=None):
    """Dry run of a DNF transaction.  removed=None: anything that removes, replaces or downgrades is refused.
    removed=set() (an --allowerasing command): removing / replacing is accepted and the removed names are added
    to the set for the caller to vet; a downgrade is still refused."""
    rc, output = sh(command + " --assumeno", 900)
    if removed is None and re.search(
            r"(?im)^\s*(?:Removing|Downgrading|Replacing|Obsoleting)\b|^\s*(?:Remove|Downgrade)\s+\d+", output):
        return False, "DNF preview would remove, replace or downgrade packages: " + command_error("preview", rc, output)
    if removed is not None and re.search(r"(?im)^\s*Downgrading\b|^\s*Downgrade\s+\d+", output):
        return False, "DNF preview would downgrade packages: " + command_error("preview", rc, output)
    if re.search(r"(?im)^\s*Error:", output) or (
            not allow_skips and re.search(r"(?im)^\s*(?:Skipping packages with|Problem(?: \d+)?:|Skip\s+\d+)", output)):
        return False, command_error("DNF preview has unresolved packages", rc, output)
    # DNF4 returns 1 when --assumeno declines a resolved transaction.
    if re.search(r"(?m)^Transaction Summary\s*$", output) and re.search(r"(?m)^Operation aborted\.\s*$", output):
        section = ""
        for line in output.splitlines():
            if re.match(r"^[^\s].*:$", line):
                section = line
                continue
            match = re.match(r"^\s+(\S+)\s+(\S+)\s+\S+", line)
            if not match or match.group(1) == "replacing":
                continue
            if planned is not None and section.startswith("Upgrading:"):
                planned.add("%s.%s" % match.groups())
            if removed is not None and section.startswith("Removing"):
                removed.add(match.group(1))
        return True, ""
    return False, command_error("DNF preview could not resolve the update", rc, output)


def retry_compatible_packages(command, detail, targets):
    """Let DNF select compatible candidates and report which requested packages fit."""
    if not detail.startswith("DNF preview has unresolved packages"):
        return command, None
    if re.search(r"\blibavif", detail, re.I):
        log("[server] Refreshing repository metadata for the libavif dependency check ...")
        rc, output = sh("LC_ALL=C dnf --refresh makecache", 900)
        if rc:
            log("[server] " + command_error("Repository refresh failed", rc, output), "WARN")
        else:
            # Installed consumers may belong to a different update group than the selected packages.
            recovery_targets = set(targets)
            for capability in ("libavif.so.15()(64bit)", "libSvtAv1Enc.so.0()(64bit)"):
                rc, output = sh("LC_ALL=C rpm -q --whatrequires --qf '%{NAME}.%{ARCH}\\n' " +
                                shlex.quote(capability), 30)
                if rc == 0:
                    recovery_targets.update(name for name in output.splitlines()
                                            if re.fullmatch(r"[A-Za-z0-9_+.-]+", name))
                elif rc != 1 or not output.strip().startswith("no package requires"):
                    log("[server] " + command_error("Installed dependency lookup failed", rc, output), "WARN")
                    break
            else:
                recovery_targets.update(("libavif", "svt-av1-libs"))
                strict = "LC_ALL=C dnf --setopt=installonly_limit=0 --best --color=never upgrade " + " ".join(
                    shlex.quote(name) for name in sorted(recovery_targets))
                planned = set()
                ok, reason = preview_packages(strict, planned)
                if ok and targets <= planned:
                    log("[server] Refreshed vendor transaction passed the strict libavif preview")
                    return strict, set(targets)
                log("[server] Refreshed vendor transaction blocked: " +
                    (reason or "still missing requested packages: " + ", ".join(sorted(targets - planned))), "WARN")
    candidate = command + " --nobest --color=never"
    planned = set()
    ok, _ = preview_packages(candidate, planned, allow_skips=True)
    planned.intersection_update(targets)
    if ok and planned:
        log("[server] Compatible fallback: %d of %d requested packages can upgrade" % (len(planned), len(targets)))
        return candidate, planned
    return command, None


def pending_packages(repos=None):
    """[(name, version, repo)] that dnf would update (read-only).  repos limits the check to those repositories."""
    flt = "--disablerepo='*' --enablerepo='%s'" % ",".join(repos) if repos else ""
    rc, out = sh("LC_ALL=C timeout 900 dnf -q check-update %s" % flt, 1000)
    if rc not in (0, 100):
        raise RuntimeError(command_error("DNF check", rc, out))
    rows = []
    for line in out.splitlines():
        if line.strip().lower().startswith("obsoleting"):
            break
        p = line.split()
        if len(p) == 3 and "." in p[0] and re.match(r"^[A-Za-z0-9]", p[1]):
            rows.append((p[0], p[1], p[2]))
    return rows


def server_status():
    """What is waiting on this server (read-only) - shown by 'Check' and stored with every run."""
    repos = enabled_repos()
    groups = {}
    for r in repos:
        groups.setdefault(classify_repo(r), []).append(r)
    check_error = ""
    try:
        pend = pending_packages()
    except RuntimeError as exc:
        pend = []
        check_error = str(exc)
    counts = {}
    for name, ver, repo in pend:
        g = classify_repo(repo)
        counts.setdefault(g, {}).setdefault(repo, 0)
        counts[g][repo] += 1
    rc, ver = sh("cat /usr/local/cpanel/version 2>/dev/null", 30)
    rc, conf = sh("grep -E '^CPANEL=' /etc/cpupdate.conf 2>/dev/null", 30)
    target = conf.strip().split("=", 1)[1] if "=" in conf else ""
    rc, nr = sh("needs-restarting -r 2>&1 | head -3", 120)
    ls_inst, ls_stable, pl_inst, pl_latest = litespeed_versions()
    return {"repos": groups, "package_check_error": check_error, "pending": {g: {"total": sum(v.values()), "by_repo": v} for g, v in counts.items()},
            "os_repos_enabled": bool(groups.get("os")), "cpanel": {"installed": ver.strip(), "target": target},
            "litespeed": {"installed": ls_inst, "stable": ls_stable, "plugin_installed": pl_inst, "plugin_latest": pl_latest},
            "reboot_needed": "reboot is required" in nr.lower(), "uptime": sh("uptime -p", 30)[1].strip()}


# Packages an --allowerasing update may never remove: the system, cPanel, the database server, the web server
# and PHP. A transaction that would remove one of them is left for the admin.
PROTECTED_PKG = re.compile(r"^(?:kernel|glibc|systemd|openssh|openssl-libs|dnf|rpm|yum|python3|bash|coreutils|sudo|"
                           r"shadow-utils|cpanel|whm|mariadb|mysql|percona|ea-apache24|ea-php|alt-php|lsws|"
                           r"openlitespeed|cloudlinux|cagefs|lve|imunify)", re.I)


def allow_erasing(command):
    """Last fallback for an update DNF blocks (what an admin does by hand): the same command with --allowerasing.
    Returns (command, removed names) when its preview passes and removes nothing protected, else (None, why)."""
    candidate = command + " --allowerasing"
    removed = set()
    ok, detail = preview_packages(candidate, removed=removed)
    if not ok:
        return None, "with --allowerasing: " + detail
    blocked = sorted(name for name in removed if PROTECTED_PKG.match(name))
    if blocked:
        return None, "--allowerasing would remove protected package(s): %s - left for the admin" % ", ".join(blocked)
    log("[server] Update needs --allowerasing%s" % (" (removes: %s)" % ", ".join(sorted(removed)) if removed else ""))
    return candidate, removed


def erasing_note(removed):
    return "with --allowerasing" + (" (removed: %s)" % ", ".join(sorted(removed)) if removed else "")


def pkg_item(group, dry, repos, label):
    """Update every package of the repositories in one group."""
    kind = group
    if not repos:
        return item(kind, "packages", label, status=SKIPPED,
                    detail="no repository of this kind is enabled on this server" + (
                        " (the CloudLinux Network is not registered, so the OS repositories are off)" if group == "os" else ""))
    try:
        pend = pending_packages(repos)
    except RuntimeError as exc:
        return item(kind, "packages", label, status=FAILED, detail=str(exc))
    if not pend:
        return item(kind, "packages", label, status=UPTODATE, detail="no pending packages in: %s" % ", ".join(repos[:6]))
    names = ", ".join(sorted({p[0].rsplit(".", 1)[0] for p in pend})[:8])
    if group == "os" and not [r for r in repos if not r.lower().startswith("epel")]:
        names += " (only EPEL: the base OS repositories are off on this server)"
    warn = " | restarts services: " + ", ".join(sorted({m.group(1).lower() for p in pend for m in [SERVICE_WARN.search(p[0])] if m})) if any(SERVICE_WARN.search(p[0]) for p in pend) else ""
    before = "%d pending" % len(pend)
    target_names = {p[0] for p in pend}
    planned = None
    scoped = "LC_ALL=C dnf --setopt=installonly_limit=0 update --disablerepo='*' --enablerepo=%s" % shlex.quote(",".join(repos))
    command = scoped
    erased = None                       # set of removed names when the update needs --allowerasing
    ok, detail = preview_packages(command)
    if not ok:
        # Keep the requested package list. Enabled repos may supply their dependencies.
        targets = " ".join(shlex.quote(name) for name in sorted(target_names))
        candidate = "LC_ALL=C dnf --setopt=installonly_limit=0 update " + targets
        if detail.startswith("DNF preview has unresolved packages"):
            ok, fallback_detail = preview_packages(candidate)
            if ok:
                command = candidate
            else:
                detail = fallback_detail
        if not ok:
            erasing, why = allow_erasing(candidate)
            if erasing:
                command, erased, ok = erasing, why, True
            else:
                command, planned = retry_compatible_packages(candidate, detail, target_names)
                ok = planned is not None
                detail += " | " + why
    if not ok:
        return item(kind, "packages", label, before, before, FAILED, detail)
    if dry:
        if planned is not None:
            return item(kind, "packages", label, before, "", SKIPPED,
                        "Compatible upgrades: %d. Still blocked: %s" %
                        (len(planned), ", ".join(sorted(target_names - planned)) or "none"), available=True)
        how = " (needs %s)" % erasing_note(erased).replace("removed:", "removes:") if erased is not None else ""
        return item(kind, "packages", label, before, "", SKIPPED, "DNF preview passed%s: %s%s" % (how, names, warn), available=True)
    rc, out = stream_update(command + " -y", 10800)
    if rc:
        return item(kind, "packages", label, before, "", FAILED, command_error("DNF update", rc, out))
    try:
        left = pending_packages(repos)
    except RuntimeError as exc:
        return item(kind, "packages", label, before, "", FAILED, "Update finished, verification failed: " + str(exc))
    if len(left) >= len(pend):
        return item(kind, "packages", label, "%d pending" % len(pend), "%d pending" % len(left), FAILED,
                    "nothing was updated: %s" % re.sub(r"\s+", " ", out)[-220:])
    return item(kind, "packages", label, "%d pending" % len(pend), "%d pending" % len(left), UPDATED,
                "%d package(s): %s%s%s%s" % (len(pend) - len(left), names, warn,
                 " | " + erasing_note(erased) if erased is not None else "",
                 ". Still pending: " + ", ".join(sorted({name for name, _, _ in left})) if left else ""))


def cpanel_release_target():
    """Resolve the vendor's current RELEASE build instead of pinning a build number."""
    request = urllib.request.Request("https://httpupdate.cpanel.net/cpanelsync/TIERS",
                                     headers={"User-Agent": "wpsched"})
    with urllib.request.urlopen(request, timeout=30) as response:
        tiers = response.read(65536).decode("utf-8")
    match = re.search(r"(?m)^release[:\s]+(\d+(?:\.\d+)+)\s*$", tiers)
    if not match:
        raise ValueError("official RELEASE build is missing or invalid")
    return match.group(1)


def configure_cpanel_release(path="/etc/cpupdate.conf"):
    """Change just the tier, preserving the server's update scheduling preferences."""
    with open(path) as config:
        original = config.read()
    if re.search(r"(?m)^CPANEL=release\s*$", original):
        return
    updated, count = re.subn(r"(?m)^CPANEL=.*$", "CPANEL=release", original)
    if count > 1:
        raise ValueError("multiple CPANEL settings found")
    if not count:
        updated = original.rstrip() + "\nCPANEL=release\n"
    shutil.copy2(path, path + ".before-release-" + uuid.uuid4().hex)
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".cpupdate-")
    try:
        with os.fdopen(fd, "w") as config:
            config.write(updated)
        shutil.copystat(path, temporary)
        owner = os.stat(path)
        if hasattr(os, "chown"):
            os.chown(temporary, owner.st_uid, owner.st_gid)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    with open(path) as config:
        if not re.search(r"(?m)^CPANEL=release\s*$", config.read()):
            raise RuntimeError("could not verify RELEASE preference")


def update_cpanel(dry):
    rc, inst = sh("cat /usr/local/cpanel/version 2>/dev/null", 30)
    inst = inst.strip()
    if not inst:
        return item("cpanel", "cpanel", "cPanel & WHM", status=SKIPPED, detail="cPanel is not installed on this server")
    rc, running = sh("pgrep -f '/scripts/(upcp|updatenow)' | wc -l", 30)
    if running.strip() not in ("", "0"):
        return item("cpanel", "cpanel", "cPanel & WHM", inst, "", SKIPPED, "a cPanel update is already running on this server")
    try:
        target = cpanel_release_target()
        if not dry:
            configure_cpanel_release()
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        return item("cpanel", "cpanel", "cPanel & WHM", inst, "", FAILED,
                    "could not prepare official RELEASE update: " + str(exc), "cpanel")
    log("[server] cPanel installed %s; official RELEASE target %s" % (inst, target))
    if vercmp(target, inst) <= 0:
        return item("cpanel", "cpanel", "cPanel & WHM", inst, inst, UPTODATE,
                    "official RELEASE offers %s; installed %s (no downgrade)" % (target, inst), "cpanel")
    if dry:
        return item("cpanel", "cpanel", "cPanel & WHM", inst, target, SKIPPED,
                    "official RELEASE update available (dry run)", "cpanel", available=True)
    rc, out = stream_update("CPANEL_IS_CRON=0 /usr/local/cpanel/scripts/upcp manual", 10800)
    try:
        # Update hooks may rewrite the preference to the build that was just installed.
        configure_cpanel_release()
    except (OSError, ValueError, RuntimeError) as exc:
        return item("cpanel", "cpanel", "cPanel & WHM", inst, target, FAILED,
                    "update ended but RELEASE preference could not be restored: " + str(exc), "cpanel")
    _, diagnostics = sh("grep -E ' E |FATAL|BLOCKER|blocker|cannot update|Cannot update|target version' "
                        "/var/cpanel/updatelogs/last 2>/dev/null | tail -12", 30)
    evidence = command_error("cPanel update", rc, diagnostics or out)
    rc2, now = sh("cat /usr/local/cpanel/version 2>/dev/null", 30)
    now = now.strip()
    if rc == 0 and rc2 == 0 and now and vercmp(now, target) >= 0:
        return item("cpanel", "cpanel", "cPanel & WHM", inst, now, UPDATED,
                    "official RELEASE target %s reached; cPanel services restarted" % target, "cpanel")
    return item("cpanel", "cpanel", "cPanel & WHM", inst, now or inst, FAILED,
                "installed %s, official RELEASE target %s. %s. Full log: /var/cpanel/updatelogs/last"
                % (now or inst, target, evidence), "cpanel")


def litespeed_versions():
    rc, inst = sh("cat /usr/local/lsws/VERSION 2>/dev/null", 30)
    rc, latest = sh("timeout 25 curl -s https://update.litespeedtech.com/ws/latest.php", 40)
    m = re.search(r"LSWS_STABLE=([0-9.]+)", latest)
    rc, pi = sh("cat /usr/local/cpanel/whostmgr/docroot/cgi/lsws/VERSION 2>/dev/null", 30)
    rc, pl = sh("timeout 25 curl -s https://www.litespeedtech.com/packages/cpanel/WHM_LATEST_VER", 40)
    pl = pl.strip() if re.match(r"^\d+(\.\d+)+$", pl.strip()) else ""
    return inst.strip(), (m.group(1) if m else ""), pi.strip(), pl


def update_litespeed(dry):
    """The same two upgrades the LiteSpeed WHM plugin offers: the web server and the plugin itself. Upward only."""
    out_items = []
    ls_inst, ls_stable, pl_inst, pl_latest = litespeed_versions()
    if not ls_inst:
        return [item("litespeed", "litespeed", "LiteSpeed", status=SKIPPED, detail="LiteSpeed is not installed on this server")]
    if ls_stable and vercmp(ls_stable, ls_inst) > 0:
        if dry:
            out_items.append(item("litespeed", "web-server", "LiteSpeed Web Server", ls_inst, ls_stable, SKIPPED, "update available (dry run)", available=True))
        else:
            rc, out = stream_update("/usr/local/lsws/admin/misc/lsup.sh -f -v %s" % shlex.quote(ls_stable), 3600)
            rc, now = sh("cat /usr/local/lsws/VERSION", 30)
            ok = now.strip() == ls_stable
            out_items.append(item("litespeed", "web-server", "LiteSpeed Web Server", ls_inst, now.strip() or ls_stable, UPDATED if ok else FAILED,
                                  "" if ok else "version is still %s: %s" % (now.strip(), re.sub(r"\s+", " ", out)[-180:]), "litespeed"))
    else:
        out_items.append(item("litespeed", "web-server", "LiteSpeed Web Server", ls_inst, ls_stable, UPTODATE,
                              "installed %s, newest offered %s (never downgraded)" % (ls_inst, ls_stable or "unknown")))
    if pl_inst and pl_latest and vercmp(pl_latest, pl_inst) > 0:
        if dry:
            out_items.append(item("litespeed", "whm-plugin", "LiteSpeed WHM plugin", pl_inst, pl_latest, SKIPPED, "update available (dry run)", available=True))
        else:
            rc, out = stream_update("cd /usr/src && rm -f lsws_whm_plugin_install.sh && curl -fsSL -o lsws_whm_plugin_install.sh "
                         "https://www.litespeedtech.com/packages/cpanel/lsws_whm_plugin_install.sh && chmod +x lsws_whm_plugin_install.sh && "
                         "./lsws_whm_plugin_install.sh", 1800)
            rc, now = sh("cat /usr/local/cpanel/whostmgr/docroot/cgi/lsws/VERSION", 30)
            ok = vercmp(now.strip(), pl_inst) > 0
            current = bool(now.strip()) and bool(re.search(r"already up[- ]to[- ]date", out, re.I))
            status = UPDATED if ok else UPTODATE if current else FAILED
            out_items.append(item("litespeed", "whm-plugin", "LiteSpeed WHM plugin", pl_inst, now.strip() or pl_latest, status,
                                  "vendor installer reports already up to date" if current else
                                  "" if ok else re.sub(r"\s+", " ", out)[-180:], "litespeed"))
    elif pl_inst:
        out_items.append(item("litespeed", "whm-plugin", "LiteSpeed WHM plugin", pl_inst, pl_latest, UPTODATE, "installed %s, newest %s" % (pl_inst, pl_latest or "unknown")))
    return out_items


def combined_package_items(groups, dry):
    """Resolve selected groups together when their upgrades depend on each other."""
    pending = {}
    for group, repos in groups.items():
        try:
            rows = pending_packages(repos)
        except RuntimeError as exc:
            log("[server] Combined package check unavailable: " + str(exc), "WARN")
            return {}
        if rows:
            pending[group] = rows
    if len(pending) < 2:
        return {}
    targets = sorted({name for rows in pending.values() for name, _, _ in rows})
    command = "LC_ALL=C dnf --setopt=installonly_limit=0 update " + " ".join(shlex.quote(name) for name in targets)
    ok, detail = preview_packages(command)
    planned, erased = None, None
    if not ok:
        erasing, why = allow_erasing(command)
        if erasing:
            command, erased, ok = erasing, why, True
        else:
            command, planned = retry_compatible_packages(command, detail, set(targets))
            ok = planned is not None
            detail += " | " + why
    if not ok:
        log("[server] Combined package preview blocked: " + detail, "WARN")
        return {}
    if not dry:
        log("[server] Installing compatible packages in the combined DNF transaction ...")
    rc, output = (0, "") if dry else stream_update(command + " -y", 10800)
    results = {}
    for group, rows in pending.items():
        before = "%d pending" % len(rows)
        label = GROUP_LABEL[group]
        if dry:
            blocked = {name for name, _, _ in rows} - planned if planned is not None else set()
            available = len(rows) - len(blocked)
            detail = ("Compatible upgrades: %d. Still blocked: %s" %
                      (available, ", ".join(sorted(blocked)) or "none")) if planned is not None else "Combined dependency preview passed" + (" (needs %s)" % erasing_note(erased) if erased is not None else "")
            result = item(group, "packages", label, before, "", SKIPPED if available else FAILED,
                          detail, available=bool(available))
        elif rc:
            result = item(group, "packages", label, before, "", FAILED,
                          command_error("Combined DNF update", rc, output))
        else:
            try:
                left = pending_packages(groups[group])
                remaining = {name for name, _, _ in left}
                updated = sum(name not in remaining for name, _, _ in rows)
                result = item(group, "packages", label, before, "%d pending" % len(left),
                              UPDATED if updated else FAILED,
                              "Combined update: %d of %d requested packages cleared%s%s" %
                              (updated, len(rows), " | " + erasing_note(erased) if erased is not None else "",
                               ". Still pending: " + ", ".join(sorted(remaining)) if remaining else ""))
            except RuntimeError as exc:
                result = item(group, "packages", label, before, "", FAILED,
                              "Combined update verification failed: " + str(exc))
        results[group] = result
    return results


def run_server_steps(opt, dry, progress):
    """OS -> cPanel -> EasyApache -> server plugins -> other software.  Returns the list of items."""
    items = []
    repos = {}
    if any(opt.get(k) for k in ("srv_os", "srv_ea", "srv_plugins", "srv_other")):
        for r in enabled_repos():
            repos.setdefault(classify_repo(r), []).append(r)
    verb = "checking" if dry else "updating"
    selected = {group: repos[group] for group in GROUP_LABEL
                if opt.get("srv_" + group) and repos.get(group)}
    has_combined = len(selected) > 1
    total = sum(bool(opt.get("srv_" + key)) for key in (*GROUP_LABEL, "cpanel"))
    total += bool(opt.get("srv_plugins")) + has_combined + 1
    completed = 0

    def step(label, fn):
        nonlocal completed
        progress(completed, total, label)
        log("[server] %s %s ..." % (verb, label))
        got = fn()
        for it in (got if isinstance(got, list) else [got]):
            items.append(it)
            log("[server] %s" % item_line(it), "WARN" if it["status"] == FAILED else "INFO")
        completed += 1

    combined = {}
    if has_combined:
        progress(completed, total, "Combined package transaction")
        log("[server] Checking combined package dependencies ...")
        combined = combined_package_items(selected, dry)
        completed += 1

    def package_step(group):
        label = GROUP_LABEL[group]
        step(label, lambda: combined.get(group) or pkg_item(group, dry, repos.get(group), label))

    if opt.get("srv_os"):
        package_step("os")
    if opt.get("srv_cpanel"):
        step("cPanel & WHM", lambda: update_cpanel(dry))
    if opt.get("srv_ea"):
        package_step("ea")
    if opt.get("srv_plugins"):
        package_step("plugins")
        step("LiteSpeed", lambda: update_litespeed(dry))
    if opt.get("srv_other"):
        package_step("other")
    progress(completed, total, "Verifying server status")
    return items


# -- reboot + LiteSpeed restart -------------------------------------------------------------------
def request_reboot(job, run_id, reason):
    """Graceful reboot in one minute (the run has written its result and sent its email first).  A marker tells the
    @reboot step what to finish after the server is back."""
    os.makedirs(POSTBOOT, exist_ok=True)
    marker = {"job_id": job["id"], "run_id": run_id, "owner": job.get("owner"), "server_name": job.get("server_name"),
              "emails": job.get("options", {}).get("emails") or [], "reason": reason, "asked": int(time.time())}
    path = os.path.join(POSTBOOT, "%s-%s.json" % (job["id"], run_id))
    write_json(path, marker)
    rc, out = sh("shutdown -r +1 'Update Center: graceful reboot' 2>&1", 60)
    log("reboot requested (%s): %s" % (reason, out.strip()[:120]))
    if rc:
        os.unlink(path)
    else:
        reboot_progress(marker, "rebooting", "Reboot scheduled. Waiting for the server to come back.")
    return rc == 0


def reboot_progress(marker, phase, message):
    run_dir = os.path.join(RUNS, marker["job_id"])
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, marker["run_id"] + ".log"), "a") as output:
        output.write("%s [INFO] [server] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    write_json(os.path.join(run_dir, "live.json"),
               {"run_id": marker["run_id"], "phase": phase, "last": message})


def postboot():
    """Runs from @reboot: wait until the services are up, restart LiteSpeed, record + email that the server is back."""
    if not os.path.isdir(POSTBOOT):
        return "nothing to do"
    markers = sorted(glob.glob(os.path.join(POSTBOOT, "*.json")))
    if not markers:
        return "nothing to do"
    jobs = []
    for path in markers:
        try:
            with open(path) as source:
                marker = json.load(source)
        except (OSError, ValueError):
            continue
        jobs.append((path, marker))
        reboot_progress(marker, "postboot", "Server is back. Waiting for services before restarting LiteSpeed.")
    if not jobs:
        return "nothing to do"
    deadline = time.time() + 600
    time.sleep(45)
    while time.time() < deadline:
        rc, out = sh("systemctl is-active lsws httpd mariadb mysqld 2>/dev/null | grep -c '^active'", 30)
        if out.strip().isdigit() and int(out.strip()) >= 2:
            break
        time.sleep(15)
    installed = os.path.exists("/usr/local/lsws/bin/lswsctrl")
    if installed:
        for _, marker in jobs:
            reboot_progress(marker, "postboot", "Restarting LiteSpeed.")
        rc, out = sh("/usr/local/lsws/bin/lswsctrl restart", 120)
        for _, marker in jobs:
            reboot_progress(marker, "postboot", "Checking LiteSpeed status.")
        rc2, status = sh("/usr/local/lsws/bin/lswsctrl status", 60)
        ok = rc == 0 and rc2 == 0 and bool(re.search(r"\bis running\b", status, re.I))
        detail = "LiteSpeed restarted and is running." if ok else "LiteSpeed restart could not be verified. Restart exit %s, status exit %s. %s %s" % (rc, rc2, out.strip()[-180:], status.strip()[-120:])
    else:
        ok, detail = True, "LiteSpeed is not installed. Restart skipped."
    for m, marker in jobs:
        run_dir = os.path.join(RUNS, marker["job_id"])
        now = int(time.time())
        reboot_progress(marker, "finished", detail)
        res = {"run_id": "%s-reboot" % marker["run_id"], "job_id": marker["job_id"], "owner": marker.get("owner"), "status": "REBOOTED" if ok else "REBOOT_FAILED",
               "started": marker["asked"], "finished": now, "started_text": time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(marker["asked"])),
               "note": detail,
               "sites": [], "summary": {"totals": {"items": 1, UPDATED: int(ok), UPTODATE: 0, SKIPPED: 0, FAILED: int(not ok), "sites": 0},
                                         "by_type": {"reboot": {UPDATED: int(ok), UPTODATE: 0, SKIPPED: 0, FAILED: int(not ok)}}},
               "server_items": [item("reboot", "server", "Server reboot", status=UPDATED if ok else FAILED, detail=detail)]}
        write_json(os.path.join(run_dir, res["run_id"] + ".json"), res)
        if marker.get("emails"):
            send_email(marker["emails"], "[Update Center] %s: server rebooted and back online" % marker.get("server_name", socket.gethostname()),
                       res["note"], "<p>%s</p>" % html.escape(res["note"]))
        os.remove(m)
    return "done"


# ---------------------------------------------------------------------------------------------- WP Sites (Phase 3)
CACHE = os.path.join(HOME, "cache")
SITES_CACHE = os.path.join(CACHE, "sites.json")


def docroot_for(domain, path="/etc/userdatadomains"):
    """(user, docroot) of a domain this cPanel server hosts (main, addon or sub domain), or None."""
    domain = (domain or "").strip().lower()
    try:
        for line in open(path, errors="replace"):
            name, _, rest = line.partition(":")
            if name.strip().lower() == domain:
                f = [x.strip() for x in rest.strip().split("==")]
                if len(f) >= 5 and f[4].startswith("/home/"):
                    return f[0], f[4].rstrip("/")
    except OSError:
        pass
    return None


def list_wp_sites():
    """Every WordPress install WP Toolkit knows (fast: one command), as [{domain, user, docroot}]."""
    rc, out = sh("wp-toolkit --list -format json 2>/dev/null", 180)
    sites, seen = [], set()
    try:
        for row in json.loads(out):
            path = (row.get("fullPath") or "").rstrip("/")
            if not path.startswith("/home/") or path in seen:
                continue
            seen.add(path)
            dom = re.sub(r"^https?://", "", row.get("siteUrl") or "").split("/")[0]
            sites.append({"domain": dom or path, "user": path.split("/")[2], "docroot": path})
    except ValueError:
        pass
    return sites


def scan_site(entry, fresh=True):
    """What one site has and what is waiting (WP-CLI, read-only apart from refreshing WordPress' own update check)."""
    site = Site(entry["domain"], entry["user"], entry["docroot"])
    row = {"domain": entry["domain"], "user": entry["user"], "docroot": entry["docroot"], "wp_version": "", "core_update": "", "plugins": [], "themes": [],
           "wc": False, "wc_db_update": False, "error": "", "checked": int(time.time()), "manual": bool(entry.get("manual")),
           "suspended": is_suspended(entry["user"])}
    if row["suspended"]:
        row["error"] = "account is suspended"
        return row
    rc, out = site.wp("core is-installed", 90)
    if rc != 0:
        row["error"] = "not a working WordPress install"
        return row
    snap = site_state(site, fresh)
    if snap is not None:
        row["wp_version"], row["core_update"] = snap.get("wp", ""), snap.get("core", "")
        for kind in ("plugin", "theme"):
            row[kind + "s"] = [{"slug": r["name"], "version": r.get("version", ""), "status": r.get("status", ""), "update": r.get("update", "")}
                               for r in snap.get(kind + "s") or []]
        row["wc"] = snap.get("wc") in ("ok", "needs")
        row["wc_db_update"] = snap.get("wc") == "needs"
        return row
    rc, v = site.wp("core version", 60)
    row["wp_version"] = v.strip().splitlines()[-1].strip() if v.strip() else ""
    info, _ = site.wp_json("core check-update", 120)
    if info:
        row["core_update"] = info[0].get("version", "")
    for kind in ("plugin", "theme"):
        if fresh:
            site.wp("eval 'wp_clean_%ss_cache(true); wp_update_%ss();'" % (kind, kind), 180)
        data, _ = site.wp_json("%s list --fields=name,version,status,update,update_version" % kind, 180)
        for d in data or []:
            row[kind + "s"].append({"slug": d.get("name"), "version": d.get("version", ""), "status": d.get("status", ""),
                                    "update": d.get("update_version", "") if str(d.get("update", "")).lower() == "available" else ""})
    wc = [p for p in row["plugins"] if p["slug"] == "woocommerce"]
    row["wc"] = bool(wc and wc[0]["status"] in ("active", "active-network"))
    if row["wc"]:
        rc, out = site.wp("eval 'echo (class_exists(\"WC_Install\") && WC_Install::needs_db_update()) ? \"WCNEEDS\" : \"WCOK\";'", 120)
        row["wc_db_update"] = "WCNEEDS" in out
    return row


def scan_sites(domains=None, fresh=True, parallel=8):
    """Scan all sites (or the named domains) and keep the answer in cache/sites.json for the tool to read."""
    os.makedirs(CACHE, exist_ok=True)
    known = list_wp_sites()
    old = {}
    try:
        old = {s["domain"]: s for s in json.load(open(SITES_CACHE)).get("sites", [])}
    except (OSError, ValueError):
        pass
    if domains:
        entries = []
        for d in domains:
            hit = next((s for s in known if s["domain"].lower() == d.lower()), None)
            if not hit:
                f = docroot_for(d)
                if f and os.path.exists(os.path.join(f[1], "wp-config.php")):
                    hit = {"domain": d.lower(), "user": f[0], "docroot": f[1], "manual": True}
            if hit:
                entries.append(hit)
    else:
        entries = known
        for s in old.values():                    # manually added sites stay in the list
            if s.get("manual") and s["domain"] not in {e["domain"] for e in entries}:
                entries.append({"domain": s["domain"], "user": s["user"], "docroot": s["docroot"], "manual": True})
    state = {"updated": int(time.time()), "scanning": True, "done": 0, "total": len(entries), "sites": [] if not domains else list(old.values())}
    lock = threading.Lock()
    merged = dict(old) if domains else {}

    def flush(final=False):
        state["sites"] = sorted(merged.values(), key=lambda r: r["domain"])
        state["scanning"] = not final
        state["updated"] = int(time.time())
        write_json(SITES_CACHE, state)

    def work(e):
        try:
            row = scan_site(e, fresh)
        except Exception as ex:      # noqa
            row = {"domain": e["domain"], "user": e["user"], "docroot": e["docroot"], "error": "%s: %s" % (type(ex).__name__, ex), "plugins": [], "themes": [],
                   "wp_version": "", "core_update": "", "wc": False, "wc_db_update": False, "checked": int(time.time()), "manual": bool(e.get("manual"))}
        with lock:
            merged[row["domain"]] = row
            state["done"] += 1
            if state["done"] % 4 == 0:
                flush()
        return row

    flush()
    with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as ex:
        list(ex.map(work, entries))
    flush(final=True)
    return state


# -- bulk plugin / theme operations ---------------------------------------------------------------
def ops_site(job, job_id, site, ops, rb_root):
    """Run the requested operation for every item on one site. Returns {"domain", "items", "note"}."""
    res = {"domain": site.domain, "user": site.user, "items": [], "note": "", "suspended": False}
    action, kind = ops["action"], ops["kind"]
    if is_suspended(site.user):
        res["note"], res["suspended"] = "account is suspended - skipped", True
        return res
    rc, out = site.wp("core is-installed", 90)
    if rc != 0:
        res["note"] = "not a working WordPress install"
        return res
    ok, why = site.healthy()
    if not ok:
        res["note"] = "site was already broken before the change, left untouched (%s)" % why
        return res
    installed, _ = site.wp_json("%s list --fields=name,version,status" % kind, 180)
    have = {d["name"]: d for d in (installed or [])}
    for it in ops.get("items", []):
        slug = it.get("slug", "")
        if it.get("sites") and site.domain.lower() not in [str(d).lower() for d in it["sites"]]:
            continue                    # this item was chosen for other sites only
        cur = have.get(slug)
        label = "%s %s" % (action, slug)
        try:
            done = ops_one(job, job_id, site, kind, action, it, cur, ops, rb_root, label)
        except Exception as e:      # noqa
            done = item(kind, slug, label, status=FAILED, detail="%s: %s" % (type(e).__name__, e))
        done["action"] = action
        res["items"].append(done)
        info, _ = site.wp_json("%s list --fields=name,version,status" % kind, 120)
        have = {d["name"]: d for d in (info or [])}
    return res


def ops_one(job, job_id, site, kind, action, it, cur, ops, rb_root, label):
    slug = it.get("slug", "")
    q = shlex.quote
    activate_after = bool(ops.get("activate"))
    if action == "install":
        z = next((z for z in job.get("zips", []) if z.get("slug") == slug and z.get("type") == kind), None) if it.get("source") == "zip" else None
        if cur:
            if z:      # a zip for something already there is a version-checked update
                c = vercmp(z.get("version", ""), cur.get("version", ""))
                if c == 0:
                    return item(kind, slug, label, cur.get("version", ""), z.get("version", ""), UPTODATE, "already installed with the same version", "zip")
                staged = stage_zip(job_id, z, site)
                if not staged:
                    return item(kind, slug, label, status=FAILED, detail="could not stage the zip", source="zip")
                r = update_one(site, kind, slug, cur.get("version", ""), z["version"], lambda: site.wp("%s install %s --force" % (kind, q(staged)), 600), rb_root, "zip", "updated from the zip" if c > 0 else "downgraded: the zip is older than the installed version")
                sh("rm -f %s" % q(staged), 60)
                z["used"] = True
                return r
            return item(kind, slug, label, cur.get("version", ""), "", UPTODATE, "already installed (%s)" % cur.get("status", ""), "wordpress.org")
        flag = " --activate" if activate_after else ""
        if it.get("source") == "zip":
            if not z:
                return item(kind, slug, label, status=FAILED, detail="the zip for %s was not found in this job" % slug, source="zip")
            staged = stage_zip(job_id, z, site)
            if not staged:
                return item(kind, slug, label, status=FAILED, detail="could not stage the zip", source="zip")
            rc, out = site.wp("%s install %s%s" % (kind, q(staged), flag), 600)
            sh("rm -f %s" % q(staged), 60)
            z["used"] = True
            src, ver = "zip", z.get("version", "")
        else:
            rc, out = site.wp("%s install %s%s" % (kind, q(slug), flag), 600)
            src, ver = "wordpress.org", ""
        okk, why = (True, "") if rc == 0 else (False, "install failed: " + re.sub(r"\s+", " ", out)[-200:])
        if okk:
            okk, why = site.healthy()
        if okk:
            done = item(kind, slug, label, "", ver, UPDATED, "installed%s" % (" and activated" if activate_after else ""), src)
            info, _ = site.wp_json("%s get %s --fields=title,version,status" % (kind, q(slug)), 60)
            if isinstance(info, dict):
                done["title"], done["to"] = info.get("title") or "", info.get("version") or ver
                done["active"] = info.get("status", "") in ("active", "active-network")
            return done
        site.wp("%s delete %s" % (kind, q(slug)), 300)
        return item(kind, slug, label, "", ver, FAILED, why + " | the new files were removed again", src, True)
    if not cur:
        return item(kind, slug, label, status=SKIPPED, detail="not installed on this site")
    ver = cur.get("version", "")
    active = cur.get("status", "") in ("active", "active-network")
    if action == "activate":
        if active:
            return item(kind, slug, label, ver, "", UPTODATE, "already active")
        rc, out = site.wp("%s activate %s" % (kind, q(slug)), 300)
        ok, why = (True, "") if rc == 0 else (False, "activate failed: " + re.sub(r"\s+", " ", out)[-200:])
        if ok:
            ok, why = site.healthy()
        if ok:
            return item(kind, slug, label, ver, "", UPDATED, "activated")
        if kind == "plugin":
            site.wp("plugin deactivate %s" % q(slug), 300)
        return item(kind, slug, label, ver, "", FAILED, why + " | switched off again", "", True)
    if action == "deactivate":
        if kind != "plugin":
            return item(kind, slug, label, status=SKIPPED, detail="a theme cannot be deactivated - activate another theme instead")
        if not active:
            return item(kind, slug, label, ver, "", UPTODATE, "already inactive")
        rc, out = site.wp("plugin deactivate %s" % q(slug), 300)
        ok, why = (True, "") if rc == 0 else (False, "deactivate failed: " + re.sub(r"\s+", " ", out)[-200:])
        if ok:
            ok, why = site.healthy()
        if ok:
            return item(kind, slug, label, ver, "", UPDATED, "deactivated")
        site.wp("plugin activate %s" % q(slug), 300)
        return item(kind, slug, label, ver, "", FAILED, "the site broke without it (%s) | activated again" % why, "", True)
    if action == "uninstall":
        if kind == "theme" and active:
            return item(kind, slug, label, ver, "", SKIPPED, "this is the active theme - activate another one first")
        _rc, base = site.wp("%s path --dir" % kind, 60)
        base = base.strip().splitlines()[-1].strip() if base.strip() else ""
        folder = os.path.join(base, slug) if os.path.isabs(base) else ""
        keep = os.path.join(rb_root, "removed-" + slug)
        copied = False
        if folder and os.path.isdir(folder):
            sh("rm -rf %s && mkdir -p %s && cp -a %s %s" % (q(keep), q(rb_root), q(folder), q(keep)), 600)
            copied = os.path.isdir(keep)
        if kind == "plugin" and active:
            site.wp("plugin deactivate %s" % q(slug), 300)
        rc, out = site.wp("%s delete %s" % (kind, q(slug)), 300)     # files only: the plugin's data in the database stays
        ok, why = (True, "") if rc == 0 else (False, "delete failed: " + re.sub(r"\s+", " ", out)[-200:])
        if ok:
            ok, why = site.healthy()
        if ok:
            sh("rm -rf %s" % q(keep), 120)
            return item(kind, slug, label, ver, "", UPDATED, "files deleted (its data in the database is kept)")
        if copied and folder:
            sh("rm -rf %s && cp -a %s %s" % (q(folder), q(keep), q(folder)), 600)
            if kind == "plugin" and active:
                site.wp("plugin activate %s" % q(slug), 300)
            sh("rm -rf %s" % q(keep), 120)
        return item(kind, slug, label, ver, "", FAILED, why + " | the files were put back", "", copied)
    return item(kind, slug, label, status=FAILED, detail="unknown action %s" % action)


def cmd_scan(args):
    domains = [d for d in (args.domains or "").split(",") if d.strip()] or None
    st = scan_sites(domains, fresh=not args.quick, parallel=args.parallel)
    return {"sites": len(st["sites"]), "done": st["done"]}


def cmd_lookup(domain):
    """One domain -> {domain, user, docroot} when it is a WordPress site on this server (for 'add a site by hand')."""
    for s in list_wp_sites():
        if s["domain"].lower() == domain.lower():
            return s
    f = docroot_for(domain)
    if f and os.path.exists(os.path.join(f[1], "wp-config.php")):
        return {"domain": domain.lower(), "user": f[0], "docroot": f[1], "manual": True}
    return None


def discover_sites(job):
    sel = job.get("sites", {})
    if sel.get("mode") == "list":
        return [Site(s["domain"], s["user"], s["docroot"]) for s in sel.get("list", [])]
    if sel.get("mode") == "domains":
        # only the sites the user picked; their user and folder come from this server, never from the tool
        known = {s["domain"].lower(): s for s in list_wp_sites()}
        picked = []
        for d in sel.get("domains", []):
            hit = known.get(str(d).lower())
            if not hit:
                f = docroot_for(d)
                if f and os.path.exists(os.path.join(f[1], "wp-config.php")):
                    hit = {"domain": str(d).lower(), "user": f[0], "docroot": f[1]}
            if hit:
                picked.append(Site(hit["domain"], hit["user"], hit["docroot"]))
            else:
                log("picked site %s is not a WordPress site on this server - left out" % d, "WARN")
        return picked
    rc, out = sh("wp-toolkit --list -format json 2>/dev/null", 180)
    sites = []
    try:
        for row in json.loads(out):
            path = (row.get("fullPath") or "").rstrip("/")
            if not path.startswith("/home/"):
                continue
            dom = re.sub(r"^https?://", "", row.get("siteUrl") or "").split("/")[0]
            sites.append(Site(dom or path, path.split("/")[2], path))
    except Exception:       # noqa
        log("could not read the WP Toolkit list: %s" % out[:200], "ERROR")
    return sites


def site_lines(r, dry):
    """What happened on one site, for the console: the items that matter, then one closing line."""
    d = r["domain"]
    if r.get("note") and not r["items"]:
        log("[%s] skipped: %s" % (d, r["note"]), "INFO" if r.get("suspended") else "WARN")
        return
    premium, custom = [], []
    for i in r["items"]:
        if i["status"] == UPTODATE:     # incl. "no database update required" (WooCommerce / Elementor)
            continue
        if i["status"] == SKIPPED and i.get("source") == "premium":
            premium.append(i["slug"])
            continue
        if i["status"] == SKIPPED and i.get("source") == "custom":
            custom.append(i["slug"])
            continue
        if i["type"] == "wc_db" and i["status"] == SKIPPED and "not installed" in (i.get("detail") or ""):
            continue                    # no WooCommerce on this site: nothing to say
        log("[%s] %s" % (d, item_line(i)), "WARN" if i["status"] == FAILED else "INFO")
    c = lambda st: sum(1 for i in r["items"] if i["status"] == st)
    if dry:
        n = sum(1 for i in r["items"] if i.get("available") or i.get("outdated"))
        tail = "%d update(s) available" % n if n else "nothing to update"
    else:
        old = sum(1 for i in r["items"] if i.get("outdated"))
        tail = "%d updated, %d failed, %d skipped%s" % (c(UPDATED), c(FAILED), c(SKIPPED) - len(premium) - len(custom) - old,
                                                       (", %d update available (pro)" % old) if old else "")
    names = lambda l: ", ".join(l[:4]) + ((" +%d" % (len(l) - 4)) if len(l) > 4 else "")
    log("[%s] done - %s%s%s%s" % (d, tail,
                                  (", %d pro with no update information (%s)" % (len(premium), names(premium))) if premium else "",
                                  (", %d custom skipped (%s)" % (len(custom), names(custom))) if custom else "",
                                  ("; NOTE: " + r["note"]) if r.get("note") else ""), "WARN" if c(FAILED) or r.get("note") else "INFO")


def summarize(sites_res):
    tot = {UPDATED: 0, UPTODATE: 0, SKIPPED: 0, FAILED: 0}
    by_type = {}
    for s in sites_res:
        for it in s["items"]:
            tot[it["status"]] = tot.get(it["status"], 0) + 1
            by_type.setdefault(it["type"], {UPDATED: 0, UPTODATE: 0, SKIPPED: 0, FAILED: 0})[it["status"]] += 1
    tot["items"] = sum(tot.values())
    real = [s for s in sites_res if s["domain"] != "(server)"]
    tot["sites"] = len(sites_res)
    # what a check found: updates waiting, and plugins / themes nobody offers an update for (premium without licence)
    tot["AVAILABLE"] = sum(1 for s in sites_res for i in s["items"] if i.get("available"))
    tot["NO_SOURCE"] = sum(1 for s in sites_res for i in s["items"] if i["status"] == SKIPPED and i.get("source") == "premium")
    tot["CUSTOM"] = sum(1 for s in sites_res for i in s["items"] if i["status"] == SKIPPED and i.get("source") == "custom")
    tot["OUTDATED"] = sum(1 for s in sites_res for i in s["items"] if i.get("outdated"))
    tot["sites_with_updates"] = sum(1 for s in real if any(i.get("available") or i.get("outdated") for i in s["items"]))
    tot["suspended"] = sum(1 for s in real if s.get("suspended"))
    tot["sites_with_issues"] = sum(1 for s in sites_res if (s["note"] and not s.get("suspended")) or any(i["status"] == FAILED for i in s["items"]))
    return {"totals": tot, "by_type": by_type}


def build_email(job, result):
    t = result["summary"]["totals"]
    if result["status"] == "DRY_RUN":
        subj = "[Update Center] %s: check - %d updates available on %d site(s)" % (
            job.get("server_name", socket.gethostname()), t.get("AVAILABLE", 0), t.get("sites_with_updates", 0))
    else:
        subj = "[Update Center] %s: %s - %d updated, %d failed, %d skipped" % (
            job.get("server_name", socket.gethostname()), result["status"], t.get(UPDATED, 0), t.get(FAILED, 0), t.get(SKIPPED, 0))
    lines = ["Server: %s" % job.get("server_name", socket.gethostname()), "Run: %s  (%s)" % (result["status"], result.get("started_text", "")), "",
             "OVERALL  total items %d | updated %d | already up to date %d | skipped %d | failed %d | sites %d" % (
                 t["items"], t.get(UPDATED, 0), t.get(UPTODATE, 0), t.get(SKIPPED, 0), t.get(FAILED, 0), t["sites"]), ""]
    for kind, c in sorted(result["summary"]["by_type"].items()):
        lines.append("  %-8s updated %d | up to date %d | skipped %d | failed %d" % (kind, c[UPDATED], c[UPTODATE], c[SKIPPED], c[FAILED]))
    lines.append("")
    rows_html = []
    for s in result["sites"]:
        if s["note"]:
            lines.append("%s - NOTE: %s" % (s["domain"], s["note"]))
            rows_html.append("<tr><td>%s</td><td colspan=4>NOTE: %s</td></tr>" % (html.escape(s["domain"]), html.escape(s["note"])))
        for it in s["items"]:
            if it["status"] == UPTODATE:
                continue
            ver = ("%s -> %s" % (it["from"], it["to"])) if it["from"] or it["to"] else ""
            lines.append("%s | %-6s %-28s | %-20s | %s | %s" % (s["domain"], it["type"], it["slug"][:28], item_state(it), ver, it["detail"]))
            rows_html.append("<tr><td>%s</td><td>%s</td><td>%s</td><td><b>%s</b></td><td>%s %s</td></tr>" % (
                html.escape(s["domain"]), it["type"], html.escape(it["slug"]), item_state(it), html.escape(ver), html.escape(it["detail"])))
    body_html = ("<h3>%s</h3><p>total %d | updated %d | up to date %d | skipped %d | failed %d | sites %d</p>"
                 "<table border=1 cellpadding=4 style='border-collapse:collapse;font:13px Arial'>"
                 "<tr><th>Site</th><th>Type</th><th>Item</th><th>Status</th><th>Detail</th></tr>%s</table>" % (
                     html.escape(subj), t["items"], t.get(UPDATED, 0), t.get(UPTODATE, 0), t.get(SKIPPED, 0), t.get(FAILED, 0), t["sites"], "".join(rows_html)))
    return subj, "\n".join(lines), body_html


def send_email(to_list, subject, text, body_html):
    if not to_list:
        return "no recipient"
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"], msg["To"] = subject, ", ".join(to_list)
    msg["From"] = "Update Center <root@%s>" % socket.getfqdn()
    msg.set_content(text)
    msg.add_alternative(body_html, subtype="html")
    p = subprocess.run(["/usr/sbin/sendmail", "-t", "-oi"], input=msg.as_bytes(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return "sent" if p.returncode == 0 else "sendmail failed: " + p.stdout.decode("utf-8", "replace")[:200]


def finish_result(job, run_dir, run_id, status, started, sites_res, extra=None, persist=True):
    result = {"run_id": run_id, "job_id": job["id"], "owner": job.get("owner"), "status": status,
              "started": started, "finished": int(time.time()), "started_text": time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(started)),
              "sites": sites_res, "summary": summarize(sites_res), "zips_used": [z["file"] for z in job.get("zips", []) if z.get("used")]}
    result.update(extra or {})
    if persist:
        write_json(os.path.join(run_dir, run_id + ".json"), result)
    return result


def cleanup_after(job, job_id, status):
    """Pro zips belong to ONE run.  After a run that really worked on them (not after a conflict / a miss):
    a recurring job forgets them (the next weekly run does only the automatic updates until the schedule is
    edited with new zips), and with Auto cleanup on the files are deleted from the server too; with it off
    they stay in the zips folder until they are trashed from the tool."""
    if status in ("SKIPPED_CONFLICT", "MISSED"):
        return False
    if job.get("schedule", {}).get("kind") == "weekly" and job.get("zips"):
        job["retired_zips"] = job.get("retired_zips", []) + job["zips"]
        job["zips"] = []
    if job.get("options", {}).get("auto_cleanup"):
        shutil.rmtree(os.path.join(ZIPS, job_id), ignore_errors=True)
        return True
    return False


def _retire_cron(job):
    """A one-time job that did not run must not fire again next year (its cron line has no year)."""
    if job.get("schedule", {}).get("kind") == "once":
        try:
            os.remove("/etc/cron.d/wpsched-%s" % job["id"])
        except OSError:
            pass


def set_cron_days(job_id, days):
    """Rewrite the weekday field of a weekly job's cron line (python Mon=0 -> cron Sun=0); False when there is no such file."""
    path = os.path.join(CRON_D, "wpsched-%s" % job_id)
    try:
        text = open(path).read()
    except OSError:
        return False
    dows = ",".join(str(x) for x in sorted({(int(d) + 1) % 7 for d in days}))
    new = re.sub(r"^(\d+ \d+ \* \* )[0-9,]+( root )", lambda m: m.group(1) + dows + m.group(2), text, flags=re.M)
    if new != text:
        with open(path + ".new", "w") as f:
            f.write(new)
        os.chmod(path + ".new", 0o644)
        os.replace(path + ".new", path)
    return True


def weekly_after_run(job, path, started, now):
    """What a weekly job adds to its result: when it runs next.  A job that is NOT recurring drops the weekday that just ran
    (a manual 'run now' drops nothing) and ends with its last day: its cron line is removed and the tool marks it done."""
    sch = job.get("schedule", {})
    if sch.get("kind") != "weekly":
        return {}
    days = [int(x) for x in sch.get("weekdays", [])]
    extra = {}
    if not sch.get("recurring", True) and not now:
        try:
            import datetime
            from zoneinfo import ZoneInfo
            today = datetime.datetime.fromtimestamp(started, ZoneInfo(sch["tz"])).weekday()
        except Exception:       # noqa
            today = None
        if today in days:
            days = [d for d in days if d != today]
            sch["weekdays"] = days
            job["schedule"] = sch
            write_json(path, job)
            if days:
                set_cron_days(job["id"], days)
            else:
                try:
                    os.remove(os.path.join(CRON_D, "wpsched-%s" % job["id"]))
                except OSError:
                    pass
                extra["schedule_done"] = True
            extra["weekdays_left"] = days
    if days:
        try:
            extra["next_run_utc"] = when(sch["tz"], sch["time"], "", days, after=started + 60)
        except Exception:       # noqa
            pass
    return extra


def hosted_domains():
    """Use cPanel's inventory for actions that affect every site on the server."""
    with open("/etc/userdatadomains", encoding="utf-8", errors="replace") as source:
        return {line.split(":", 1)[0].strip() for line in source if ":" in line}


def request_site_claim(job_id, domains, nonce=None, partial=False):
    """The app grants the claim over its existing SSH connection while we hold run.lock."""
    nonce = nonce or uuid.uuid4().hex
    request_path = os.path.join(HOME, "site-claim.json")
    response_path = os.path.join(HOME, "site-claim-" + nonce + ".json")
    write_json(request_path, {"job": job_id, "nonce": nonce, "domains": sorted(set(domains)), "partial": partial})
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                with open(response_path, encoding="utf-8") as source:
                    result = json.load(source)
                if isinstance(result, dict) and isinstance(result.get("error"), str):
                    if not partial or result["error"]:
                        return result["error"]
                    if isinstance(result.get("blocked"), dict):
                        return result["blocked"]
                return "The HostPilot returned an invalid site ownership response."
            except FileNotFoundError:
                time.sleep(1)
        return "The HostPilot did not confirm site ownership."
    finally:
        for path in (request_path, response_path):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


def run_job(job_id, now=False, dry=False):
    path = os.path.join(JOBS, job_id + ".json")
    with open(path, encoding="utf-8") as source:
        job = json.load(source)
    run_dir = os.path.join(RUNS, job_id)
    os.makedirs(run_dir, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S")
    _LOG["fh"] = open(os.path.join(run_dir, run_id + ".log"), "a")
    started = int(time.time())
    opt = job.get("options", {})
    log("run %s of job %s (now=%s dry=%s) runner %s" % (run_id, job_id, now, dry, RUNNER_VERSION))

    sch = job.get("schedule", {})
    if not now and sch.get("kind") == "once" and abs(started - int(sch.get("run_at_utc", started))) > MISSED_AFTER:
        res = finish_result(job, run_dir, run_id, "MISSED", started, [], {"note": "the server was not ready at the scheduled time"})
        _retire_cron(job)
        _notify(job, res)
        return res

    try:
        import fcntl
        lock = open(LOCK_FILE, "w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        lock = None
    except (IOError, OSError):
        extra = {"note": "skipped because another task was already running on this server"}
        extra.update(weekly_after_run(job, path, started, now))
        res = finish_result(job, run_dir, run_id, "SKIPPED_CONFLICT", started, [], extra)
        _retire_cron(job)
        _notify(job, res)
        return res

    if not dry and glob.glob(os.path.join(POSTBOOT, "*.json")):
        if lock:
            lock.close()
        extra = {"note": "the server is waiting to finish a scheduled reboot"}
        extra.update(weekly_after_run(job, path, started, now))
        res = finish_result(job, run_dir, run_id, "SKIPPED_CONFLICT", started, [], extra)
        _retire_cron(job)
        _notify(job, res)
        return res

    live = os.path.join(run_dir, "live.json")
    profile = "updates:" + ("check:" if dry else "apply:") + ",".join(sorted(k for k, v in opt.items()
                  if v is True and k.startswith(("wp_", "srv_", "wc_"))))
    estimate = OverallEstimate(profile, History(os.path.join(HOME, "work-cost.sqlite")))
    estimate.add("discover", "discover")
    estimate.add("finalize", "finalize")
    estimate.start("discover")
    live_state = {"run_id": run_id, "pid": os.getpid(), "started": started, "phase": "preparing"}
    live_lock = threading.RLock()
    heartbeat_stop = threading.Event()

    def publish(values):
        with live_lock:
            live_state.update(values)
            live_state["overall"] = estimate.snapshot("finished" if live_state.get("phase") == "finished" else "running")
            try:
                write_json(live, dict(live_state))
            except OSError:
                pass

    def heartbeat():
        while not heartbeat_stop.wait(1):
            publish({})

    reporter = threading.Thread(target=heartbeat, daemon=True)
    reporter.start()
    _LOG["progress"] = lambda msg: publish({"last": msg})
    try:
        ops = job.get("ops")
        wp_any = bool(ops) or any(opt.get(k) for k in ("wp_plugins", "wp_themes", "wp_core", "wc_db"))
        server_any = any(opt.get(k) for k in ("srv_os", "srv_cpanel", "srv_ea", "srv_plugins", "srv_other"))
        if wp_any:
            publish({"phase": "finding the sites", "total": 0, "done": 0})
            log("finding the WordPress sites on this server ...")
        sites = discover_sites(job) if wp_any else []
        domains = {site.domain for site in sites}
        domains.update(job.get("sites", {}).get("domains") or [])
        whole_server = bool(server_any or opt.get("reboot_only") or opt.get("reboot_after"))
        if whole_server:
            domains.update(hosted_domains())
        publish({"phase": "waiting for site ownership", "total": len(sites), "done": 0})
        claim_nonce = uuid.uuid4().hex
        completed_path = os.path.join(HOME, "site-done.json")
        completed_domains = set()
        domain_counts = {}
        for site in sites:
            domain_counts[site.domain] = domain_counts.get(site.domain, 0) + 1
        admission = request_site_claim(job_id, domains, claim_nonce, partial=not whole_server)
        blocked = admission if isinstance(admission, dict) else {}
        error = admission if isinstance(admission, str) else ""
        if error:
            extra = {"note": error}
            extra.update(weekly_after_run(job, path, started, now))
            res = finish_result(job, run_dir, run_id, "SKIPPED_CONFLICT", started, [], extra)
            _retire_cron(job)
            _notify(job, res)
            return res
        for site in sites:
            estimate.add(("site", site.domain), "wordpress_work")
        if server_any:
            estimate.add("server", "server_updates")
        if server_any or opt.get("reboot_after") or opt.get("reboot_only"):
            estimate.add("server_status", "server_status")
        estimate.end("discover")
        log("%d site(s) to check" % len(sites))
        results, done = [], [0]
        server_info = {}
        server_counts = {}
        if server_any:                              # server first: OS -> cPanel -> EasyApache -> plugins -> other software
            publish({"phase": "server updates", "total": len(sites), "done": 0})
            def server_progress(done, total, label):
                server_counts.update(server_done=done, server_total=total)
                publish({"run_id": run_id, "pid": os.getpid(), "phase": "server updates",
                                  "server_done": done, "server_total": total, "last": label,
                                  "total": len(sites), "done": 0, "started": started})

            with estimate.operation("server", "server_updates"):
                srv_items = run_server_steps(opt, dry, server_progress)
            results.append({"domain": "(server)", "user": "", "items": srv_items, "note": ""})
        if server_any or opt.get("reboot_after") or opt.get("reboot_only"):
            try:
                with estimate.operation("server_status", "server_status"):
                    server_info = server_status()
            except Exception as e:      # noqa
                log("server status failed: %s" % e, "WARN")
        if server_counts:
            server_counts["server_done"] = server_counts["server_total"]
        guard = threading.Lock()
        publish({"run_id": run_id, "pid": os.getpid(), "phase": "running", "total": len(sites), "done": 0, "started": started, **server_counts})

        def work(site):
            log("[%s] %s ..." % (site.domain, "checking" if dry else ("working" if ops else "updating")))
            try:
                with estimate.operation(("site", site.domain), "wordpress_work"):
                    r = ops_site(job, job_id, site, ops, os.path.join(RB, job_id, site.domain)) if ops else process_site(job, job_id, site, run_dir, dry)
            except Exception as e:      # noqa
                log("site %s crashed: %s" % (site.domain, traceback.format_exc()), "ERROR")
                r = {"domain": site.domain, "user": site.user, "items": [item("site", "*", "site", status=FAILED, detail="%s: %s" % (type(e).__name__, e))], "note": ""}
            with guard:
                if not whole_server:
                    domain_counts[site.domain] -= 1
                    if not domain_counts[site.domain]:
                        completed_domains.add(site.domain)
                        try:
                            write_json(completed_path, {"nonce": claim_nonce, "domains": sorted(completed_domains)})
                        except OSError as exc:
                            log("Could not publish site completion: %s" % exc, "WARN")
                results.append(r)
                done[0] += 1
                publish({"run_id": run_id, "pid": os.getpid(), "phase": "running", "total": len(sites), "done": done[0], "started": started, "updated": int(time.time()), "last": r["domain"], **server_counts})
            site_lines(r, dry)
            return r

        workers = max(1, int(opt.get("parallel", 3)))
        if dry or (ops is None and not any(opt.get(k) for k in ("wp_plugins", "wp_themes", "wp_core", "wc_db"))):
            workers = max(workers, min(8, os.cpu_count() or 4))     # a check only reads: use the cores
        ready = [site for site in sites if site.domain not in blocked]
        deferred = [site for site in sites if site.domain in blocked]
        retry = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(work, ready))
            if deferred:
                claim_nonce = uuid.uuid4().hex
                completed_domains.clear()
                retry = request_site_claim(job_id, [site.domain for site in deferred], claim_nonce, partial=True)
                if isinstance(retry, str):
                    retry = {site.domain: retry for site in deferred}
                list(ex.map(work, [site for site in deferred if site.domain not in retry]))
                for site in deferred:
                    if site.domain in retry:
                        result = {"domain": site.domain, "user": site.user, "note": retry[site.domain],
                                  "items": [item("site", "*", "site", status=SKIPPED, detail=retry[site.domain])]}
                        results.append(result)
                        estimate.end(("site", site.domain), "skipped")
                        site_lines(result, dry)
        estimate.start("finalize")
        results.sort(key=lambda r: (r["domain"] != "(server)", r["domain"]))
        updated_any = any(i["status"] == UPDATED for r in results for i in r["items"])
        reboot_why = ""
        if not dry:
            if opt.get("reboot_only"):
                reboot_why = "reboot only (no updates were asked for)"
            elif opt.get("reboot_after") and updated_any:
                reboot_why = "something was updated"
        if reboot_why:
            rb_item = item("reboot", "server", "Server reboot", status=UPDATED,
                           detail="graceful reboot in about 1 minute (%s); LiteSpeed is restarted after it" % reboot_why)
            if results and results[0]["domain"] == "(server)":
                results[0]["items"].append(rb_item)
            else:
                results.insert(0, {"domain": "(server)", "user": "", "note": "", "items": [rb_item]})
        failed = any(i["status"] == FAILED for r in results for i in r["items"])
        if retry and not done[0]:
            status = "SKIPPED_CONFLICT"
        else:
            status = "COMPLETED_WITH_ISSUES" if failed or retry else "COMPLETED"
        extra = {"server": server_info} if server_info else {}
        if not dry:
            extra.update(weekly_after_run(job, path, started, now))
        res = finish_result(job, run_dir, run_id, "DRY_RUN" if dry else status, started, results, extra or None, persist=False)
        publish({"phase": "finalizing"})
        if not dry:
            res["zips_cleaned"] = False if retry else cleanup_after(job, job_id, res["status"])
            write_json(path, job)           # zips marked used / retired, for the tool to show
            _notify(job, res)
            if sch.get("kind") == "once":
                try:
                    os.remove("/etc/cron.d/wpsched-%s" % job_id)
                except OSError:
                    pass
            if reboot_why:                  # last of all: the result is saved and the email is out
                res["finished"] = int(time.time())
                if request_reboot(job, run_id, reboot_why):
                    res["reboot_pending"] = True
                    write_json(os.path.join(run_dir, run_id + ".json"), dict(res))
                    publish({"phase": "rebooting", "last": "Waiting for the server to come back."})
                    return res
                res["status"] = "COMPLETED_WITH_ISSUES"
                res["note"] = "The server could not schedule the reboot."
        res["finished"] = int(time.time())
        write_json(os.path.join(run_dir, run_id + ".json"), dict(res))
        estimate.end("finalize")
        publish({"phase": "finished"})
        return res
    except Exception as exc:
        # Deferring publication until cleanup/email must never lose the update
        # results if a finalization service (for example sendmail) fails.
        if "res" in locals():
            res["status"] = "COMPLETED_WITH_ISSUES"
            res["finalization_error"] = "%s: %s" % (type(exc).__name__, exc)
            res["finished"] = int(time.time())
            write_json(os.path.join(run_dir, run_id + ".json"), dict(res))
        publish({"phase": "failed", "last": "%s: %s" % (type(exc).__name__, exc)})
        log("Run could not finish: %s: %s" % (type(exc).__name__, exc), "ERROR")
        raise
    finally:
        try:
            os.remove(os.path.join(HOME, "site-done.json"))
        except OSError:
            pass
        heartbeat_stop.set()
        reporter.join(timeout=5)
        _LOG["progress"] = None
        estimate.save()
        if lock:
            lock.close()
        _LOG["fh"].close()
        _LOG["fh"] = None


def _notify(job, res):
    to = job.get("options", {}).get("emails") or []
    if not to:
        return
    if job.get("options", {}).get("mail_by_app"):
        log("email: sent by HostPilot relay when it reads this result")
        return
    subj, text, body = build_email(job, res)
    log("email: %s" % send_email(to, subj, text, body))


def when(tz, time_text, date_text="", weekdays=None, after=None):
    """Epoch of a wall-clock time in any timezone (the server has the tz database, the laptop may not).
    date_text given -> that day.  weekdays (Python numbering, Mon=0) given -> the next such day after `after`."""
    import datetime
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tz)
    parts = [int(x) for x in time_text.split(":")]
    hh, mm, ss = parts[0], parts[1], (parts[2] if len(parts) > 2 else 0)
    if date_text:
        y, mo, d = [int(x) for x in date_text.split("-")]
        return int(datetime.datetime(y, mo, d, hh, mm, ss, tzinfo=z).timestamp())
    start = datetime.datetime.fromtimestamp(after or time.time(), z)
    for add in range(0, 8):
        day = (start + datetime.timedelta(days=add)).date()
        if weekdays and day.weekday() not in weekdays:
            continue
        cand = datetime.datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=z)
        if cand.timestamp() > (after or time.time()):
            return int(cand.timestamp())
    return 0


def reboot_with_site_claim(job_id):
    import fcntl

    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "another Update Center run is active"
        if glob.glob(os.path.join(POSTBOOT, "*.json")):
            return "a previous reboot is still pending"
        with open(os.path.join(JOBS, job_id + ".json"), encoding="utf-8") as source:
            job = json.load(source)
        error = request_site_claim(job_id, hosted_domains())
        if error:
            return error
        run_id = time.strftime("%Y%m%d-%H%M%S")
        return ("reboot requested" if request_reboot(job, run_id, "requested from the tool")
                else "could not start the reboot")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--job", required=True)
    r.add_argument("--now", action="store_true")
    r.add_argument("--dry-run", action="store_true")
    e = sub.add_parser("email-test")
    e.add_argument("--to", required=True)
    sub.add_parser("version")
    sub.add_parser("postboot")
    sc = sub.add_parser("scan")
    sc.add_argument("--domains", default="")
    sc.add_argument("--quick", action="store_true")
    sc.add_argument("--parallel", type=int, default=8)
    lk = sub.add_parser("lookup")
    lk.add_argument("--domain", required=True)
    rb = sub.add_parser("reboot")
    rb.add_argument("--job", required=True)
    w = sub.add_parser("when")
    w.add_argument("--tz", required=True)
    w.add_argument("--time", required=True)
    w.add_argument("--date", default="")
    w.add_argument("--weekdays", default="")
    w.add_argument("--after", type=int, default=0)
    a = ap.parse_args()
    for d in (JOBS, RUNS, ZIPS, RB):
        os.makedirs(d, exist_ok=True)
    if a.cmd == "version":
        print(RUNNER_VERSION)
    elif a.cmd == "scan":
        print(json.dumps(cmd_scan(a)))
    elif a.cmd == "lookup":
        print(json.dumps(cmd_lookup(a.domain)))
    elif a.cmd == "postboot":
        print(postboot())
    elif a.cmd == "reboot":
        print(reboot_with_site_claim(a.job))
    elif a.cmd == "when":
        wd = [int(x) for x in a.weekdays.split(",") if x != ""] if a.weekdays else None
        try:
            print(when(a.tz, a.time, a.date, wd, a.after or None))
        except Exception as e:      # noqa
            print("ERROR %s: %s" % (type(e).__name__, e))
    elif a.cmd == "email-test":
        print(send_email([x.strip() for x in a.to.split(",") if x.strip()], "[Update Center] test email from %s" % socket.getfqdn(),
                         "This is a test from the Update Center on %s." % socket.getfqdn(), "<p>This is a test from the Update Center.</p>"))
    elif a.cmd == "run":
        res = run_job(a.job, a.now, a.dry_run)
        print(json.dumps({"status": res["status"], "summary": res["summary"]["totals"]}))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
