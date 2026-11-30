"""WP Rebuild & Clean - clean a WordPress site on the server it already lives on.

Same pipeline ideas as the migration tool, minus the second server: take a full
backup, clean the database and wp-content on a working copy, drop the old
database, build a new one, put a fresh WordPress in place and load the cleaned
data back. Anything that goes wrong after the point of no return is undone from
the backup.

The cleaning itself (SQL clean, virus scans, wp-content strip, unused media,
WP Toolkit scan and security) is the migration tool's own code, reused here.
"""

import os
import re
import json
import time
import threading
import uuid
from datetime import datetime

import wp_clean_engine as ce
import wp_migrate_engine as wme
import wp_server_migrate as wsm
from wp_migrate_engine import shq, strip_php_headers
from wp_server_migrate import (SiteMigration, BulkMigration, SiteFailure, LONG_OP,
                               ssh_home)

try:
    import whm_db_engine
except Exception:                                   # pragma: no cover
    whm_db_engine = None


# --------------------------------------------------------------------------
# the pipeline
# --------------------------------------------------------------------------

_REBUILD_CONNECT_LOCK = threading.RLock()

class RebuildRemote(wme.Remote):
    """A rebuild-only channel lease on the server's existing SSH transport."""

    def __init__(self, server, log=None, should_stop=None):
        server = dict(server)
        # A failed acquisition must not burst through the firewall's new-login limit.
        server["ssh_connect_attempts"] = 1
        super().__init__(server, log, "rebuild server", should_stop)
        self._lease = None
        self._channels = None

    def connect(self, timeout=20):
        import update_center_engine as connections
        with self._conn_lock, _REBUILD_CONNECT_LOCK:
            if self._lease is None:
                lease = connections._connect(self.server)
                try:
                    entry = lease._e
                    with connections._POOL_LOCK:
                        channels = entry.get("rebuild_channels")
                    if channels is None:
                        rc, out, _ = lease.run(
                            "sshd -T 2>/dev/null | awk '$1 == \"maxsessions\" {print $2}'", timeout=30)
                        limit = max(1, int(out.strip()) - 2) if rc == 0 and out.strip().isdigit() else 1
                        with connections._POOL_LOCK:
                            channels = entry.setdefault("rebuild_channels", threading.BoundedSemaphore(limit))
                    self._channels = channels
                    self.client = lease.connect(timeout)
                    self._lease = lease
                except Exception:
                    lease.close()
                    raise
            return self.client

    def close(self):
        with self._conn_lock:
            try:
                if self._sftp:
                    self._sftp.close()
            except Exception:
                pass
            finally:
                self._sftp = None
                self.client = None
                if self._lease is not None:
                    self._lease.close()
                    self._lease = None

    def run(self, *args, **kwargs):
        self.connect()
        with self._channels:
            return super().run(*args, **kwargs)

    def run_input(self, *args, **kwargs):
        self.connect()
        with self._channels:
            return super().run_input(*args, **kwargs)

    def write_file(self, path, content, mode=0o644, owner=""):
        # One exec channel instead of a persistent SFTP channel per worker.
        temporary = path + ".wprebuild-" + uuid.uuid4().hex
        command = f"umask 077; cat > {shq(temporary)} && chmod {oct(mode)[2:]} {shq(temporary)}"
        if owner:
            command += f" && chown {shq(owner)} {shq(temporary)}"
        command += f" && mv -f {shq(temporary)} {shq(path)}"
        command += f"; result=$?; rm -f {shq(temporary)}; exit $result"
        rc, _out, err = self.run_input(command, content, timeout=120, retry_on_drop=False)
        if rc:
            raise wme.RemoteError(f"Could not write {path}: {err.strip()[:200]}")
        return True

    def put_resumable(self, *args, **kwargs):
        self.connect()
        with self._channels:
            try:
                return super().put_resumable(*args, **kwargs)
            finally:
                if self._sftp:
                    self._sftp.close()
                    self._sftp = None

REBUILD_STEPS = [
    ("prepare", "Pre-checks: account, WordPress, disk room"),
    ("backup", "Full backup: home tar.gz + database .sql"),
    ("keepvals", "Read DB_HOST, DB_CHARSET, $table_prefix"),
    ("maint", "Maintenance page on"),
    ("isolate", "Take wp-content aside to clean it"),
    ("export", "Export SQL"),
    ("sqlclean", "Clean the SQL"),
    ("sqlvirus", "Virus scan of the SQL"),
    ("strip", "Keep plugins, active theme, year uploads"),
    ("media", "Move unused images out, delete empty folders"),
    ("virus", "Virus scan of wp-content"),
    ("reset", "Move the old files aside"),
    ("dropdb", "Drop the old database and its user"),
    ("newdb", "Create the new database and user"),
    ("core", "Fresh WordPress from your zip"),
    ("import", "Import the cleaned SQL"),
    ("config", "Write the new wp-config.php"),
    ("content", "Put the cleaned wp-content back"),
    ("dbtest", "Test the database connection"),
    ("verify", "WP Toolkit reload, else scan"),
    ("updates", "Free updates: core, plugins, themes"),
    ("secure", "Security measures"),
    ("deactivate", "Deactivate all plugins (WP-CLI)"),
    ("finish", "Final check, maintenance off"),
    ("cleanup", "Cleanup"),
]
REBUILD_LABELS = {k: v for k, v in REBUILD_STEPS}
REBUILD_LABELS["rollback"] = "Restore from the backup"
REBUILD_OPTIONAL = {"cleanup"}

# what the UI draws as the five segments of every site card
PHASES = [
    ("Protect", ["prepare", "backup", "keepvals"]),
    ("Clean", ["maint", "isolate", "export", "sqlclean", "sqlvirus", "strip", "media", "virus"]),
    ("Reset", ["reset", "dropdb", "newdb"]),
    ("Rebuild", ["core", "import", "config", "content", "dbtest"]),
    ("Verify", ["verify", "updates", "secure", "deactivate", "finish", "cleanup"]),
]

# stages, so a failure knows how far the site got
STAGE_NONE, STAGE_MAINT, STAGE_ISOLATED, STAGE_RESET, STAGE_REBUILT = 0, 1, 2, 3, 4

# files in the docroot that the reset leaves where they are
KEEP_IN_DOCROOT = ("robots.txt", "llms.txt", "maintenance.html", ".htaccess")

MAINTENANCE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Back shortly</title>
<style>body{font-family:system-ui,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0;background:#f5f6f8;color:#222}
div{text-align:center;padding:24px}h1{font-size:22px;margin:0 0 8px}p{margin:0;color:#666}</style></head>
<body><div><h1>We are doing some maintenance</h1><p>This site will be back in a few minutes.</p></div></body></html>
"""

MAINTENANCE_HTACCESS = """# WP Rebuild & Clean - maintenance (removed when the rebuild finishes)
<IfModule mod_rewrite.c>
RewriteEngine On
RewriteCond %{REQUEST_URI} !^/\\.well-known/
RewriteCond %{REQUEST_URI} !^/maintenance\\.html$
RewriteRule ^ - [R=503,L]
</IfModule>
ErrorDocument 503 /maintenance.html
"""


def _uapi_state(resp):
    """(ok, error text) of one cPanel UAPI answer."""
    result = resp.get("result", {}) if isinstance(resp, dict) else {}
    errors = result.get("errors") or []
    if not isinstance(errors, list):
        errors = [errors]
    return result.get("status") == 1, "; ".join(str(e) for e in errors if e)


class RebuildSite(SiteMigration):
    STEPS = REBUILD_STEPS
    LABELS = REBUILD_LABELS
    OPTIONAL_STEPS = REBUILD_OPTIONAL

    def __init__(self, domain, ctx):
        super().__init__(domain, ctx)
        self.state["stage"] = STAGE_NONE
        self.state["rollback"] = {}

    # -- small helpers --------------------------------------------------
    def srv(self):
        return self.ctx.src_conn()

    def paths(self):
        old = self.state["old"]
        return old["rebuild_base"], old["rebuild_work"], old["rebuild_old_files"]

    def disk_need(self, home_bytes):
        # the working copy is moved, not copied: only the archive needs room
        return int(home_bytes * 0.7), int(home_bytes * 0.05)

    def uapi(self, module, func, args=None):
        host, token, _port = self.ctx.dest_api
        user = self.state["old"]["cpanel_user"]
        return whm_db_engine.call_cpanel_uapi(host, token, user, module, func, args or {})

    def summary(self):
        new, old = self.state["new"], self.state["old"]
        sql = self.report.get("sql", {}) or {}
        moved = int(old.get("moved_bytes") or 0) + int(old.get("unused_bytes") or 0)
        return (f"{new.get('cpanel_user', '')} | {new.get('tables', '?')} tables | "
                f"moved out {ce.human(moved)} files, {len(sql.get('dropped', []))} tables dropped | "
                f"{len(new.get('plugins_deactivated') or [])} plugins deactivated | "
                f"backup {ce.human(old.get('backup_bytes') or 0)} kept")

    # -- run, with the safety net ------------------------------------------
    def run(self):
        ok = super().run()
        failed = any(v.get("status") == "FAILED" for v in self.state["steps"].values())
        if not ok and not failed:
            # stopped between two steps: the site may be mid-way, and the run
            # never recorded it
            if not self.state.get("rollback") and self.state["stage"] >= STAGE_MAINT:
                self.rollback("stopped by the user")
            self.ctx.finish_site(self, False)
        return ok

    def on_failure(self, key, error):
        self.state["failed_key"] = key
        self.rollback(f"{REBUILD_LABELS.get(key, key)} failed")

    def rollback(self, why):
        """Put the old site back. Before anything was moved that only means
        taking the maintenance page down; after that the files (and the
        database, when it was already dropped) come back from the backup."""
        stage = self.state["stage"]
        if stage < STAGE_MAINT or self.state.get("rollback"):
            return
        if not self.o.get("auto_rollback", True):
            self.log("Automatic restore is switched off - the site stays in maintenance "
                     f"until you restore it by hand from {self.state['old'].get('backup_tar', 'the backup')}.",
                     "WARN")
            self.state["rollback"] = {"ok": False, "detail": "restore switched off"}
            return
        self.log(f"Putting the old site back ({why})...", "WARN")
        fk = {"failed_key": self.state.get("failed_key", "")}
        self.row("rollback", "RUNNING", f"Restoring from the backup ({why})", fk)
        try:
            detail = self._restore(stage)
            self.state["rollback"] = {"ok": True, "detail": detail, "why": why}
            self.log(f"✓ {detail}", "SUCCESS")
            self.row("rollback", "RESTORED", detail, fk)
        except Exception as e:
            detail = f"{type(e).__name__}: {e}"
            self.state["rollback"] = {"ok": False, "detail": detail, "why": why}
            self.log(f"The restore did not finish ({detail}). The full backup is at "
                     f"{self.state['old'].get('backup_tar', '?')} - restore from it by hand.", "ERROR")
            self.row("rollback", "FAILED", f"Restore failed: {detail}", fk)

    def _restore(self, stage):
        r = self.srv()
        old = self.state["old"]
        user, docroot = old["cpanel_user"], old["docroot"]
        if stage == STAGE_MAINT:
            if self.state.get("maint_on"):
                self._maintenance_off(restore_htaccess=True)
                return "Maintenance page taken down - nothing had been changed yet."
            return "Nothing had been changed yet."

        tar_path = old.get("backup_tar", "")
        if not tar_path or not r.exists(tar_path):
            raise SiteFailure("The full backup is missing, so nothing can be restored from it.")
        inside = docroot[len("/home/"):].rstrip("/") if docroot.startswith("/home/") else ""
        if not inside:
            raise SiteFailure(f"Cannot work out where {docroot} sits inside the backup.")

        # the old database first, when the rebuild had already dropped it
        if old.get("db_dropped"):
            self._restore_database()
        r.run(f"find {shq(docroot)} -mindepth 1 -maxdepth 1 -exec rm -rf {{}} +",
              timeout=LONG_OP, retry_on_drop=False)
        rc, out, err = r.run(f"tar -xzf {shq(tar_path)} -C /home {shq(inside)}",
                             timeout=LONG_OP, retry_on_drop=False)
        if rc not in (0, 1):
            raise SiteFailure(f"tar could not restore the files: {(err or out).strip()[:200]}")
        rc, out, _e = r.run(f"test -f {shq(docroot)}/wp-config.php && echo OK")
        if "OK" not in out:
            raise SiteFailure("The restored files carry no wp-config.php.")
        when = old.get("backup_at", "")
        return (f"Old site restored from the backup{f' taken at {when}' if when else ''}: "
                f"files back in {docroot}"
                + (", old database recreated and reloaded" if old.get("db_dropped") else "")
                + ". The site is live again.")

    def _restore_database(self):
        r = self.srv()
        old, new = self.state["old"], self.state["new"]
        creds = old.get("old_db") or {}
        name, dbuser, pw = creds.get("name", ""), creds.get("user", ""), creds.get("password", "")
        # the dump taken after maintenance went up is newer than the backup's
        # (which was taken while visitors could still write), so it restores more
        sql = old.get("restore_sql", "")
        if not (sql and r.exists(sql)):
            sql = old.get("backup_sql", "")
        if not (name and dbuser and sql and r.exists(sql)):
            raise SiteFailure("The old database details or its .sql backup are missing.")
        # whatever the rebuild created has to make room first
        for n in {new.get("db_name"), name}:
            if n:
                self.uapi("Mysql", "delete_database", {"name": n})
        if new.get("db_user") and new["db_user"] != dbuser:
            self.uapi("Mysql", "delete_user", {"name": new["db_user"]})
        ok, err = _uapi_state(self.uapi("Mysql", "create_database", {"name": name}))
        if not ok and "already" not in err.lower():
            raise SiteFailure(f"Could not recreate the old database: {err}")
        ok, err = _uapi_state(self.uapi("Mysql", "create_user", {"name": dbuser, "password": pw}))
        if not ok:
            self.uapi("Mysql", "set_password", {"user": dbuser, "password": pw})
        self.uapi("Mysql", "set_privileges_on_database",
                  {"user": dbuser, "database": name, "privileges": "ALL PRIVILEGES"})
        charset = (old.get("keep_values") or {}).get("DB_CHARSET") or "utf8mb4"
        rc, out, err = r.run(f"mysql --default-character-set={shq(charset)} {shq(name)} < {shq(sql)} "
                             f"2>/tmp/.wprebuild_resterr; echo RC=$?; head -c 300 /tmp/.wprebuild_resterr",
                             timeout=LONG_OP, retry_on_drop=False)
        if "RC=0" not in out:
            raise SiteFailure(f"Reloading the old database failed: {out.strip()[-250:]}")

    # -- 1. protect -------------------------------------------------------
    def step_prepare(self):
        detail = super().step_prepare()
        old = self.state["old"]
        user, docroot = old["cpanel_user"], old["docroot"]
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = f"/home/{user}/.wprebuild-{stamp}"
        old.update({"rebuild_base": base, "rebuild_work": f"{base}/work",
                    "rebuild_old_files": f"{base}/old-files", "rebuild_stamp": stamp})
        self.state["new"].update({"domain": self.domain, "cpanel_user": user, "docroot": docroot,
                                  "created": False})
        self.ctx.remember_account(user, self.domain)
        return detail

    def step_backup(self):
        out = super().step_backup()
        self.state["old"]["backup_at"] = datetime.now().strftime("%H:%M")
        return out

    def step_keepvals(self):
        r = self.srv()
        old = self.state["old"]
        cfg = ce.parse_wp_config(r.read_file(f"{old['docroot']}/wp-config.php"))
        keep = {"DB_HOST": cfg.get("DB_HOST") or "localhost",
                "DB_CHARSET": cfg.get("DB_CHARSET") or "utf8mb4",
                "table_prefix": cfg.get("table_prefix") or "wp_"}
        for k, v in keep.items():
            self.log(f"  wp-config -> {k} = {v}", "SUCCESS")
        if not cfg.get("DB_NAME") or not cfg.get("DB_USER"):
            raise SiteFailure("wp-config.php names no database or database user.")
        old.update({"keep_values": keep, "db_name": cfg.get("DB_NAME", ""),
                    "prefix": keep["table_prefix"],
                    "old_db": {"name": cfg.get("DB_NAME", ""), "user": cfg.get("DB_USER", ""),
                               "password": cfg.get("DB_PASSWORD", "")}})
        return (f"DB_HOST={keep['DB_HOST']}, DB_CHARSET={keep['DB_CHARSET']}, "
                f"table_prefix={keep['table_prefix']}")

    # -- 2. clean ---------------------------------------------------------
    def _make_dirs(self):
        r = self.srv()
        old = self.state["old"]
        user = old["cpanel_user"]
        base, work, aside = self.paths()
        r.run(f"mkdir -p {shq(work)} {shq(aside)} && chown {shq(user)}:{shq(user)} {shq(base)}",
              timeout=120, check=True)

    def _maintenance_on(self):
        r = self.srv()
        old = self.state["old"]
        user, docroot = old["cpanel_user"], old["docroot"]
        base, work, aside = self.paths()
        r.run(f"test -f {shq(docroot)}/.htaccess && cp -a {shq(docroot)}/.htaccess "
              f"{shq(base)}/htaccess.orig; true", timeout=60)
        r.write_file(f"{docroot}/maintenance.html", MAINTENANCE_HTML, mode=0o644,
                     owner=f"{user}:{user}")
        r.write_file(f"{docroot}/.htaccess", MAINTENANCE_HTACCESS, mode=0o644,
                     owner=f"{user}:{user}")

    def _maintenance_off(self, restore_htaccess=False):
        r = self.srv()
        old = self.state["old"]
        docroot, base = old["docroot"], old.get("rebuild_base", "")
        r.run(f"rm -f {shq(docroot)}/maintenance.html", timeout=60)
        if restore_htaccess and base:
            r.run(f"if [ -f {shq(base)}/htaccess.orig ]; then cp -a {shq(base)}/htaccess.orig "
                  f"{shq(docroot)}/.htaccess; else rm -f {shq(docroot)}/.htaccess; fi", timeout=60)

    def step_maint(self):
        self._make_dirs()
        if not self.o.get("maintenance", True):
            self.state["stage"] = STAGE_MAINT
            self.state["maint_on"] = False
            return "skipped (switched off) - visitors keep seeing the live site while it is cleaned"
        self._maintenance_on()
        self.state["stage"] = STAGE_MAINT
        self.state["maint_on"] = True
        return "maintenance page is up (visitors get a 503 page, /.well-known stays open)"

    def step_isolate(self):
        r = self.srv()
        old = self.state["old"]
        docroot = old["docroot"]
        base, work, _aside = self.paths()
        if not r.exists(f"{docroot}/wp-content"):
            raise SiteFailure(f"{docroot}/wp-content not found.")
        r.run(f"mv {shq(docroot)}/wp-content {shq(work)}/wp-content", timeout=1800, check=True)
        rc, out, _e = r.run(f"du -sb {shq(work)}/wp-content | cut -f1")
        size = int(out.strip()) if out.strip().isdigit() else 0
        old.update({"extract_root": work, "extract_content": f"{work}/wp-content",
                    "extract_bytes": size})
        self.state["stage"] = STAGE_ISOLATED
        return f"wp-content ({ce.human(size)}) is in {work} - cleaned there, not on the live path"

    def step_export(self):
        r = self.srv()
        old = self.state["old"]
        base, work, _aside = self.paths()
        db = old["old_db"]["name"]
        charset = old["keep_values"]["DB_CHARSET"]
        out_sql = f"{work}/site.sql"
        rc, out, err = r.run(
            f"{wme.LOW_PRIORITY_DUMP} --default-character-set={shq(charset)} {shq(db)} > {shq(out_sql)} "
            f"2>/tmp/.wprebuild_dumperr; echo RC=$?; head -c 300 /tmp/.wprebuild_dumperr",
            timeout=3600, retry_on_drop=False)
        if "RC=0" not in out:
            raise SiteFailure(f"mysqldump failed: {out.strip()[-250:]}")
        rc, out, _e = r.run(f"stat -c %s {shq(out_sql)}; grep -c '^CREATE TABLE' {shq(out_sql)}; "
                            f"tail -1 {shq(out_sql)}")
        parts = [x.strip() for x in out.splitlines() if x.strip()]
        if "Dump completed" not in (parts[2] if len(parts) > 2 else ""):
            raise SiteFailure("The export has no 'Dump completed' marker - it is truncated.")
        size = int(parts[0]) if parts and parts[0].isdigit() else 0
        old["work_sql"] = out_sql
        old["restore_sql"] = out_sql
        return f"{ce.human(size)}, {parts[1] if len(parts) > 1 else '?'} tables"

    # sqlclean, sqlvirus, strip, media and virus are the migration tool's own steps

    # -- 3. reset (the point of no return) ----------------------------------
    def step_reset(self):
        r = self.srv()
        old = self.state["old"]
        docroot = old["docroot"]
        base, _work, aside = self.paths()
        self.state["stage"] = STAGE_RESET            # from here a failure is undone from the backup
        excl = " ".join(f"! -name {shq(n)}" for n in KEEP_IN_DOCROOT)
        r.run(f"find {shq(docroot)} -mindepth 1 -maxdepth 1 {excl} -exec mv -f -t {shq(aside)} {{}} +",
              timeout=1800, check=True)
        rc, out, _e = r.run(f"ls -A {shq(aside)} | wc -l; du -sb {shq(aside)} | cut -f1")
        nums = [x.strip() for x in out.splitlines() if x.strip().isdigit()]
        n = int(nums[0]) if nums else 0
        size = int(nums[1]) if len(nums) > 1 else 0
        old.update({"aside_items": n, "aside_bytes": size})
        return f"{n} item(s) ({ce.human(size)}) moved to {aside}; robots.txt and llms.txt stayed"

    def step_dropdb(self):
        old = self.state["old"]
        name, dbuser = old["old_db"]["name"], old["old_db"]["user"]
        old["db_dropped"] = True            # before the drop, so a half-done drop is restored too
        ok, err = _uapi_state(self.uapi("Mysql", "delete_database", {"name": name}))
        if not ok:
            # a database cPanel never registered still has to go
            rc, out, _e = self.srv().run(
                f"mysql -N -e \"DROP DATABASE IF EXISTS \\`{name}\\`\" 2>&1 | tail -1", timeout=300)
            if out.strip():
                raise SiteFailure(f"Could not drop {name}: {err or out.strip()[:200]}")
        rc, out, _e = self.srv().run(f"mysql -N -e \"SHOW DATABASES LIKE '{name}'\"", timeout=120)
        if name in out:
            raise SiteFailure(f"{name} is still there after the drop.")
        # the user goes with it, unless it still serves another database
        left = []
        resp = self.uapi("Mysql", "list_users")
        for u in ((resp.get("result") or {}).get("data") or []):
            if u.get("user") == dbuser:
                left = u.get("databases") or []
        if not left:
            self.uapi("Mysql", "delete_user", {"name": dbuser})
            return f"database {name} dropped, user {dbuser} removed"
        return f"database {name} dropped, user {dbuser} kept (it still serves {', '.join(left[:3])})"

    def step_newdb(self):
        if whm_db_engine is None:
            raise SiteFailure("whm_db_engine is not available.")
        host, token, _port = self.ctx.dest_api
        user = self.state["old"]["cpanel_user"]
        res = whm_db_engine.provision_single_site_db(
            self.domain, host, token, plan=self.o.get("plan") or "default",
            # the account exists, so naming it here keeps the call from creating one
            existing_accts={user: {"domain": whm_db_engine.clean_domain(self.domain), "user": user}},
            log_cb=lambda m, l="INFO": self.log(m, l))
        if res.get("status") not in ("SUCCESS", "WARNING_UNVERIFIED"):
            raise SiteFailure(res.get("error_reason") or "Could not create the new database.")
        new = self.state["new"]
        new.update({"db_name": res["db_name"], "db_user": res["db_user"],
                    "db_pass": res["db_pass"]})
        self.log(f"Database {res['db_name']} and user {res['db_user']} created "
                 f"(ALL PRIVILEGES). Passwords stay in the run's state file.", "SUCCESS")
        return f"{res['db_name']} / {res['db_user']}"

    # -- 4. rebuild ---------------------------------------------------------
    def step_core(self):
        dest = self.ctx.dest_conn()
        old, new = self.state["old"], self.state["new"]
        user, docroot = old["cpanel_user"], old["docroot"]
        zip_remote = self.ctx.ensure_wp_zip(dest)
        keep_x = " ".join(f"'{n}' 'wordpress/{n}'" for n in KEEP_IN_DOCROOT)
        rc, out, err = dest.run(
            f"mkdir -p {shq(docroot)} && cd {shq(docroot)} && unzip -q -o {shq(zip_remote)} "
            f"-x 'wp-content/*' 'wordpress/wp-content/*' {keep_x}", timeout=1800)
        if rc != 0:
            raise SiteFailure(f"Could not unpack the WordPress package: {(err or out).strip()[:200]}")
        dest.run(f"cd {shq(docroot)} && if [ -d wordpress ] && [ -f wordpress/wp-settings.php ]; then "
                 f"rm -rf wordpress/wp-content && "
                 + " && ".join(f"rm -f wordpress/{shq(n)}" for n in KEEP_IN_DOCROOT)
                 + " && cp -a wordpress/. . && rm -rf wordpress; fi", timeout=900)
        rc, out, _e = dest.run(
            f"for f in wp-settings.php wp-load.php wp-login.php index.php wp-admin wp-includes; do "
            f"test -e {shq(docroot)}/$f || echo MISSING:$f; done")
        missing = [x.split(":", 1)[1] for x in out.splitlines() if x.startswith("MISSING:")]
        if missing:
            raise SiteFailure(f"The WordPress package is incomplete, missing: {missing[:5]}")
        if not dest.exists(f"{docroot}/wp-config.php"):
            raise SiteFailure("The WordPress package has no wp-config.php.",
                              "Put a fresh wp-config.php inside the zip - the tool fills its values "
                              "in but never invents the file.")
        dest.run(f"chown -R {shq(user)}:{shq(user)} {shq(docroot)} && "
                 f"chown {shq(user)}:nobody {shq(docroot)}", timeout=900)
        rc, ver, _e = dest.run(f"grep -m1 \"wp_version = \" {shq(docroot)}/wp-includes/version.php | "
                               f"sed -E \"s/.*'([^']+)'.*/\\1/\"")
        new["wp_version"] = ver.strip()
        return f"WordPress {ver.strip() or '(core)'} unpacked, zip left alone for the next site"

    def step_import(self):
        self.state["new"]["sql_remote"] = self.state["old"].get("cleaned_sql", "")
        return super().step_import()

    def step_content(self):
        """Put the cleaned wp-content where WordPress expects it."""
        r = self.srv()
        old, new = self.state["old"], self.state["new"]
        user, docroot = old["cpanel_user"], old["docroot"]
        src = old.get("extract_content", "")
        target = f"{docroot}/wp-content"
        if r.exists(src):
            if r.exists(target):
                rc, out, _e = r.run(f"ls -A {shq(target)} | wc -l")
                if out.strip() != "0":
                    raise SiteFailure(f"{target} already holds files - refusing to overwrite them.")
                r.run(f"rmdir {shq(target)}", timeout=60)
            r.run(f"mv {shq(src)} {shq(target)}", timeout=1800, check=True)
        elif not r.exists(target):
            raise SiteFailure("The cleaned wp-content is nowhere to be found.")
        r.run(f"chown -R {shq(user)}:{shq(user)} {shq(target)} && "
              f"find {shq(target)} -type d -exec chmod 755 {{}} + && "
              f"find {shq(target)} -type f -exec chmod 644 {{}} +", timeout=1800)
        rc, out, _e = r.run(
            f"for d in plugins themes uploads; do test -d {shq(target)}/$d "
            f"&& echo OK_$d || echo MISS_$d; done; du -sb {shq(target)} | cut -f1; "
            f"find {shq(target)} -type f | wc -l", timeout=1800)
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        missing = [x[5:] for x in lines if x.startswith("MISS_")]
        if missing:
            raise SiteFailure(f"wp-content landed incomplete - missing {', '.join(missing)}.")
        nums = [x for x in lines if x.isdigit()]
        new.update({"wp_content_bytes": int(nums[0]) if nums else 0,
                    "wp_content_files": nums[1] if len(nums) > 1 else "?"})
        old["content_files"] = new["wp_content_files"]
        return f"{ce.human(new['wp_content_bytes'])}, {new['wp_content_files']} files in place"

    # the verify step walks back over these by name when a scan fails
    def step_transfer(self):
        return self.step_content()

    def step_dbtest(self):
        dest = self.ctx.dest_conn()
        rc, out, err = self.ctx.wp(dest, self, "core is-installed", timeout=600)
        if rc != 0:
            raise SiteFailure("WordPress does not see its database: " + (out or err).strip()[:200])
        rc, out, err = self.ctx.wp(dest, self, "option get siteurl --skip-plugins --skip-themes",
                                   timeout=600)
        url = strip_php_headers(out).strip().splitlines()[-1] if out.strip() else ""
        if rc != 0 or not url:
            raise SiteFailure("WP-CLI could not read the site address from the new database.")
        self.state["new"]["siteurl"] = url
        return f"WordPress reads the new database (siteurl {url})"

    # -- 5. verify and harden ---------------------------------------------------
    def _healthy(self, dest):
        rc, out, _e = self.ctx.wp(dest, self, "option get siteurl", timeout=300)
        return rc == 0 and bool(out.strip())

    def step_updates(self):
        if not self.o.get("free_updates", True):
            return "skipped (switched off)"
        dest = self.ctx.dest_conn()
        old, new = self.state["old"], self.state["new"]
        docroot = new["docroot"]
        base, _work, _aside = self.paths()
        done, kept_back, failed = [], [], []

        rc, out, _e = self.ctx.wp(dest, self, "core update --skip-plugins --skip-themes", timeout=1800)
        text = strip_php_headers(out)
        if rc == 0:
            self.ctx.wp(dest, self, "core update-db --skip-plugins --skip-themes", timeout=900)
            if "up to date" not in text.lower():
                done.append("WordPress core")
        else:
            failed.append("core")
            self.log(f"Core update did not run: {text.strip()[:160]}", "WARN")

        locale = ""
        rc, out, _e = self.ctx.wp(dest, self, "option get WPLANG --skip-plugins --skip-themes", timeout=300)
        if rc == 0:
            locale = strip_php_headers(out).strip().splitlines()[-1] if out.strip() else ""
        if locale and locale != "en_US":
            self.ctx.wp(dest, self, f"language core install {shq(locale)} --activate", timeout=900)

        for kind, folder in (("plugin", "plugins"), ("theme", "themes")):
            rc, out, _e = self.ctx.wp(
                dest, self, f"{kind} list --update=available --field=name"
                + (" --skip-plugins" if kind == "plugin" else ""), timeout=900)
            names = [x.strip() for x in strip_php_headers(out).splitlines()
                     if x.strip() and re.match(r"^[A-Za-z0-9._-]+$", x.strip())] if rc == 0 else []
            for name in names:
                keep_copy = f"{base}/prev-{kind}/{name}"
                dest.run(f"mkdir -p {shq(base)}/prev-{kind} && rm -rf {shq(keep_copy)} && "
                         f"cp -a {shq(docroot)}/wp-content/{folder}/{shq(name)} {shq(keep_copy)}",
                         timeout=900)
                rc, out, _e = self.ctx.wp(dest, self, f"{kind} update {shq(name)}", timeout=1800)
                if rc == 0 and self._healthy(dest):
                    done.append(f"{kind} {name}")
                    continue
                # the update broke it or failed: the copy taken just before goes back
                dest.run(f"rm -rf {shq(docroot)}/wp-content/{folder}/{shq(name)} && "
                         f"cp -a {shq(keep_copy)} {shq(docroot)}/wp-content/{folder}/{shq(name)}",
                         timeout=900)
                kept_back.append(f"{kind} {name}")
                self.log(f"  {kind} {name}: the update was undone ({strip_php_headers(out).strip()[:100]})",
                         "WARN")
        new["updates_done"] = done
        new["updates_kept_back"] = kept_back
        if done:
            self.log("  updated: " + ", ".join(done), "INFO")
        return (f"{len(done)} updated" + (f", {len(kept_back)} undone because they broke the site"
                                          if kept_back else "")
                + (f", core update failed" if "core" in failed else ""))

    # -- 6. finish -------------------------------------------------------------
    def step_finish(self):
        dest = self.ctx.dest_conn()
        new, old = self.state["new"], self.state["old"]
        docroot = new["docroot"]
        # the cPanel PHP blocks of the original .htaccess stay (saved aside while the
        # maintenance page was up, else still in the docroot); nothing else of it comes back
        base = old.get("rebuild_base", "")
        orig = f"{base}/htaccess.orig" if base and dest.exists(f"{base}/htaccess.orig") else f"{docroot}/.htaccess"
        _rc, text, _e = dest.run(f"cat {shq(orig)} 2>/dev/null", timeout=60)
        keep, dropped = wsm.cpanel_htaccess_blocks(text)
        if dropped:
            self.log(f"  .htaccess: {dropped} cPanel block(s) held unexpected lines and were not kept.", "WARN")
        self._maintenance_off(restore_htaccess=False)
        dest.run(f"rm -f {shq(docroot)}/.htaccess", timeout=60)
        if keep:
            user = old["cpanel_user"]
            dest.write_file(f"{docroot}/.htaccess", keep + "\n", mode=0o644, owner=f"{user}:{user}")
            self.log("  .htaccess: cPanel's PHP settings kept.", "INFO")
        self.ctx.wp(dest, self, wsm.WP_HTACCESS_FLUSH, timeout=600)
        self.state["maint_on"] = False
        code = wsm.site_http_code(dest, self.ctx.src_server, self.domain)   # on the server's own IP
        if not (code.isdigit() and 0 < int(code) < 500):
            raise SiteFailure(f"The site answers with HTTP {code} after the rebuild.")
        self.state["stage"] = STAGE_REBUILT
        new["http_code"] = code
        return f"maintenance page gone, site answers HTTP {code}"

    # -- cleanup ---------------------------------------------------------------
    def _leftover_inventory(self):
        """What is still on the server, in two groups: scratch (safe to purge)
        and the full backup (only ever deleted by hand)."""
        r = self.srv()
        old = self.state["old"]
        items = []

        def look(paths, group, why):
            paths = [p for p in paths if p]
            if not paths:
                return
            try:
                rc, out, _e = r.run("; ".join(f"du -sb {shq(p)} 2>/dev/null" for p in paths),
                                    timeout=LONG_OP)
            except Exception:
                return
            for line in out.splitlines():
                parts = line.strip().split("\t", 1)
                if len(parts) == 2 and parts[0].strip().isdigit():
                    items.append({"domain": self.domain, "server": self.ctx.src_server.get("host", ""),
                                  "path": parts[1].strip(), "bytes": int(parts[0]),
                                  "size_h": ce.human(int(parts[0])), "what": why, "group": group})

        look([old.get("backup_tar")], "backup", "full backup of the home folder (tar.gz)")
        look([old.get("backup_sql")], "backup", "database export taken before the rebuild")
        look([old.get("rebuild_base")], "scratch",
             "old files moved aside, working copy, cleaned SQL, scan scratch")
        return items

    def step_cleanup(self):
        r = self.srv()
        old = self.state["old"]
        self._save_scan_reports()
        inventory = self._leftover_inventory()
        self.state["leftovers"] = inventory
        scratch = [i for i in inventory if i["group"] == "scratch"]
        backups = [i for i in inventory if i["group"] == "backup"]
        total = sum(i["bytes"] for i in scratch)
        if not self.o.get("auto_cleanup", False):
            for i in inventory:
                self.log(f"  kept: {i['path']}  {i['size_h']} - {i['what']}", "INFO")
            self.state["new"]["cleanup_mode"] = "manual"
            return (f"nothing deleted - {len(scratch)} scratch item(s) ({ce.human(total)}) and "
                    f"{len(backups)} backup file(s) are listed in the report")
        base = old.get("rebuild_base", "")
        if base and base.startswith("/home/") and ".wprebuild-" in base:
            r.run(f"rm -rf {shq(base)}", timeout=LONG_OP)
        self.state["leftovers"] = [i for i in inventory if i["group"] == "backup"]
        self.state["new"]["cleanup_mode"] = "auto"
        self.log(f"Scratch removed ({ce.human(total)}). The full backup stays: "
                 f"{old.get('backup_tar', '')}", "SUCCESS")
        return f"scratch removed ({ce.human(total)}); full backup kept"


# --------------------------------------------------------------------------
# the run
# --------------------------------------------------------------------------

class RebuildBulk(BulkMigration):
    SITE_CLASS = RebuildSite
    REQUIRE_SESSION = False

    def __init__(self, options, **kw):
        options = dict(options or {})
        options.setdefault("workers", 3)
        server = options.get("server") or options.get("src_server") or {}
        options["src_server"] = options["dest_server"] = server
        super().__init__(options, **kw)

    def src_conn(self):
        if getattr(self._local, "server", None) is None:
            self._local.server = RebuildRemote(self.src_server, self.log, self._should_stop)
        self._local.server.connect()
        return self._local.server

    def dest_conn(self):
        return self.src_conn()

    def close_thread_conns(self):
        remote = getattr(self._local, "server", None)
        if remote is not None:
            remote.close()
            self._local.server = None

    def log(self, message, level="INFO"):
        super().log(message.replace("old server", "server").replace("new server", "server"), level)

    def preflight(self):
        blockers = []
        try:
            h = wsm.server_health(self.src_conn())
        except Exception as e:
            h = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        for lvl, msg in wsm.health_lines(f"Server ({self.src_host})", h):
            self.log(msg, lvl)
        why = wsm.health_blocker(h)
        if why:
            return f"server: {why}"
        self.log(f"Using one shared SSH connection for rebuild on {self.src_host}.", "INFO")
        return self.check_package()

    def check_package(self):
        """Put the WordPress zip on the server and look inside it before any site
        is touched. Doing it later - in the core step - meant a bad or slow
        upload happened with the old files already moved aside and the old
        database already dropped."""
        self.stop_hint = ("Check the WordPress zip (it needs wp-config.php and wp-settings.php) "
                          "and the connection, then start again.")
        try:
            dest = self.dest_conn()
            remote = self.ensure_wp_zip(dest)
            rc, out, _e = dest.run(f"unzip -Z1 {shq(remote)} 2>/dev/null", timeout=300)
        except SiteFailure as e:
            return f"WordPress package: {e}"
        except Exception as e:
            return f"WordPress package could not be uploaded ({type(e).__name__}: {e})"
        names = [x.strip() for x in out.splitlines() if x.strip()]
        missing = [f for f in ("wp-config.php", "wp-settings.php", "wp-load.php")
                   if f not in names and f"wordpress/{f}" not in names]
        if missing:
            self.drop_remote_package()
            return f"the WordPress zip is missing {', '.join(missing)}"
        self.log("WordPress package is on the server and complete - it is not uploaded again "
                 "during the run.", "SUCCESS")
        return ""

    def run(self):
        res = super().run()
        if isinstance(res, dict) and res.get("summary"):
            res["summary"] = res["summary"].replace("migrated and cleaned", "rebuilt and cleaned")
        return res

    def finish_site(self, site, ok):
        super().finish_site(site, ok)
        # every full backup is remembered until you delete it, whatever happens to the report
        old = site.state.get("old", {})
        if old.get("backup_tar") or old.get("backup_sql"):
            try:
                add_backups(self.o.get("work_root") or REBUILD_ROOT_DEFAULT, [{
                    "domain": site.domain, "server_id": self.src_server.get("id", ""),
                    "server": self.src_server.get("name") or self.src_server.get("host", ""),
                    "owner": self.o.get("owner", ""),
                    "user": old.get("cpanel_user", ""), "tar": old.get("backup_tar", ""),
                    "sql": old.get("backup_sql", ""), "bytes": int(old.get("backup_bytes") or 0),
                    "job": self.job_id, "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "ok": bool(ok)}])
            except Exception:
                pass

    def save_state(self):
        path = os.path.join(self.dir, "state.json")
        try:
            wme.atomic_write_json(path, {
                "job_id": self.job_id, "kind": "rebuild",
                "started": getattr(self, "started_at", ""),
                "owner": self.o.get("owner", ""),
                "server": self.src_server.get("name", ""),
                "server_id": self.src_server.get("id", ""),
                "source": self.src_server.get("name", ""),
                "destination": self.src_server.get("name", ""),
                "domains": self.domains, "results": self._results})
        except Exception:
            pass


REBUILD_ROOT_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Rebuild Data")


# --------------------------------------------------------------------------
# the list of full backups that outlives every report
# --------------------------------------------------------------------------

_LEDGER_NAME = "_backups.json"


def _ledger_path(root):
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, _LEDGER_NAME)


def read_backups(root):
    try:
        with open(_ledger_path(root), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def add_backups(root, entries):
    cur = read_backups(root)
    seen = {(e.get("server_id"), e.get("tar"), e.get("sql")) for e in cur}
    for e in entries:
        key = (e.get("server_id"), e.get("tar"), e.get("sql"))
        if key not in seen:
            cur.append(e)
    wme.atomic_write_json(_ledger_path(root), cur)


def remove_backups(root, keys):
    """Forget backups (after they were deleted). keys = set of (server_id, tar, sql)."""
    cur = [e for e in read_backups(root)
           if (e.get("server_id"), e.get("tar"), e.get("sql")) not in keys]
    wme.atomic_write_json(_ledger_path(root), cur)


# --------------------------------------------------------------------------
# before the run: what is in each site's database
# --------------------------------------------------------------------------

def inspect_sites(server, host_token_port, domains, log=None):
    """Read-only look at every selected site: its account, database and any
    table that does not belong to WordPress. Never raises per site."""
    host, token, port = host_token_port
    remote = RebuildRemote(server, log or (lambda m, l="INFO": None))
    out = {}
    try:
        remote.connect()
        for domain in domains:
            d = wme.normalize_domain(domain)
            row = {"domain": d, "ok": False, "foreign": [], "tables": 0}
            try:
                acct, _all = wme.find_account(host, token, d, port=port)
                if not acct:
                    row["error"] = "no cPanel account found"
                    out[d] = row
                    continue
                docroot, _u = wme.domain_docroot(host, token, d, port=port)
                docroot = docroot or f"/home/{acct['user']}/public_html"
                cfg = ce.parse_wp_config(remote.read_file(f"{docroot}/wp-config.php"))
                db, prefix = cfg.get("DB_NAME", ""), (cfg.get("table_prefix") or "wp_")
                rc, txt, _e = remote.run(f"mysql -N -e \"SHOW TABLES FROM \\`{db}\\`\"", timeout=120)
                tables = [t.strip() for t in txt.splitlines() if t.strip()]
                # the same classifier the cleaner uses, fed the plugins really installed
                rc, pl, _e = remote.run(f"ls -1p {shq(docroot)}/wp-content/plugins 2>/dev/null", timeout=60)
                plugins = [x.strip().rstrip("/") for x in pl.splitlines() if x.strip().endswith("/")]
                unknown = [t for t in tables
                           if ce.classify_table(t, prefix, plugins)[0] == "unknown"]
                counts = {}
                countable = [t for t in unknown if ce.is_safe_ident(t)]   # odd names never reach a shell
                if countable:
                    # exact row counts, so "unrecognised" shows what is really in it
                    sel = " UNION ALL ".join(
                        f"SELECT '{t}', COUNT(*) FROM \\`{db}\\`.\\`{t}\\`" for t in countable[:60])
                    rc, cnt, _e = remote.run(f"mysql -N -e \"{sel}\"", timeout=300)
                    for line in cnt.splitlines():
                        name, _s, n = line.strip().partition("\t")
                        if n.strip().isdigit():
                            counts[name] = int(n.strip())
                row.update({"ok": True, "user": acct["user"], "db": db, "prefix": prefix,
                            "tables": len(tables),
                            "foreign": [t for t in tables if not t.lower().startswith(prefix.lower())],
                            "unknown": [{"table": t, "rows": counts.get(t)} for t in unknown]})
            except Exception as e:
                row["error"] = f"{type(e).__name__}: {e}"
            out[d] = row
    finally:
        remote.close()
    return out
