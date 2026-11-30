"""Account transfer when the SOURCE server's cPanel does not answer (expired licence, cpsrvd stopped).

WHM's own transfer needs the source's WHM API (it imports a temporary SSH key there and drives the session), so
it cannot run then.  cPanel's backup script (/scripts/pkgacct) still works without a licence - checked on a real
server with the licence file hidden from it - so this mode does the same work over SSH, per account:

    source:  /scripts/pkgacct <user>            full cpmove backup (files, databases + grants, email, DNS, SSL)
    dest:    ssh ... cat <archive> > <archive>   pulls it over a one-run key (see Link) - checksum compared
    dest:    /scripts/restorepkg [--force]       the destination's cPanel (licence required there) restores it
    check:   at least as many files as the archive holds, and every database of the archive exists
    always:  the archive is deleted on both servers, the one-run key is removed from both (and checked)

The one-run key is made on the destination; on the source it is only accepted from the destination's IPs, with
`restrict` and a forced command (a gate script) that can do nothing but `cat` a backup archive of this run, and
it expires by itself after KEY_DAYS where OpenSSH supports expiry-time.

The destination must answer its WHM API (restorepkg and the checks need its cPanel).  Long steps run detached
(setsid) and are polled, so a dropped SSH channel does not stop them and Stop kills the whole process group.
"""
import json
import re
import secrets
import shlex
import socket
import time

import term_engine
import transfer_plan

STAGE = "/root/.suite_xfer"
MARK = "suite-xfer"
PKGACCT = "/scripts/pkgacct"         # the live test swaps in a wrapper that hides the licence
RESTOREPKG = "/scripts/restorepkg"
POLL = 5
STEP_TIMEOUT = 8 * 3600
KEY_DAYS = 3                         # the one-run key expires by itself (OpenSSH >= 8.2)
STALE_MINUTES = 7 * 24 * 60          # leftovers of crashed runs; a live run keeps its own files
KEYS_LOCK = "/run/lock/suite-xfer-keys.lock"   # tmpfs: nothing is left behind in /root/.ssh
SQL = "$(command -v mariadb || command -v mysql)"
GB = 1024 * 1024                     # in KB
NAME = r"[a-z][a-z0-9_-]{0,31}"
USER_RE = re.compile(NAME)
SSH_OPTS = ("-F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none -o StrictHostKeyChecking=yes "
            "-o GlobalKnownHostsFile=/dev/null -o UpdateHostKeys=no -o VerifyHostKeyDNS=no -o ProxyCommand=none")


class XferError(Exception):
    """One account's transfer failed; the message is shown to the user."""


class Stopped(Exception):
    pass


def shq(value):
    return shlex.quote(str(value))


def run(client, cmd, timeout=600):
    """(exit code, stdout+stderr) of a short command."""
    _i, out, err = client.exec_command(cmd, timeout=timeout)
    text = (out.read() + err.read()).decode("utf-8", "replace")
    return out.channel.recv_exit_status(), text


def must(client, cmd, what, timeout=600):
    rc, out = run(client, cmd, timeout)
    if rc != 0:
        raise XferError("%s failed (exit %s): %s" % (what, rc, " ".join(out.split())[-300:]))
    return out


def cleanup(client, server, cmd):
    """Run a cleanup command; on a broken connection connect again once.  '' when it worked, else the reason."""
    last = ""
    for attempt in range(2):
        fresh = None
        try:
            if attempt:
                fresh = client = term_engine.connect(server)
            rc, out = run(client, cmd, 300)
            if rc == 0:
                return ""
            return "exit %s: %s" % (rc, " ".join(out.split())[-200:])
        except Exception as exc:      # noqa - broken channel: one fresh connection
            last = "%s: %s" % (type(exc).__name__, str(exc)[:160])
        finally:
            if fresh is not None:
                fresh.close()
    return last


def _kill(client, base, sig):
    """Signal the step's process group - only while it has not written its exit code (no PID-reuse kill)."""
    run(client, "[ -f {rc} ] || {{ p=$(cat {pid} 2>/dev/null) && [ -n \"$p\" ] && kill -{sig} -- -$p 2>/dev/null; }}; true"
        .format(rc=shq(base + ".rc"), pid=shq(base + ".pid"), sig=sig), 60)


def check_stop(should_stop):
    if should_stop():
        raise Stopped()


def detached(client, workdir, name, inner, should_stop, on_tick=None, timeout=STEP_TIMEOUT):
    """Run inner in its own session / process group, detached from this SSH channel, and wait for its exit code.
    Returns (rc, log tail).  A Stop asked before the start means it never starts; during it the whole group is
    killed and Stopped is raised.  on_tick() may return a reason to abort the step (it is killed, XferError)."""
    check_stop(should_stop)
    base = "%s/%s" % (workdir, name)
    script = "echo $$ > %s; %s; echo $? > %s" % (shq(base + ".pid"), inner, shq(base + ".rc"))
    must(client, "cd %s && setsid sh -c %s > %s 2>&1 < /dev/null &"
         % (shq(workdir), shq(script), shq(base + ".log")), "start " + name, 60)
    started = time.time()

    def stop_it():
        _kill(client, base, "TERM")
        time.sleep(2)
        _kill(client, base, "KILL")

    while True:
        time.sleep(POLL)
        _rc, out = run(client, "if [ -f {rc} ]; then cat {rc}; elif p=$(cat {pid} 2>/dev/null) && kill -0 $p 2>/dev/null"
                               "; then echo RUNNING; elif [ -f {rc} ]; then cat {rc}; elif [ -f {pid} ]; then echo GONE;"
                               " else echo NOPID; fi".format(rc=shq(base + ".rc"), pid=shq(base + ".pid")), 60)
        state = out.strip()
        if state.lstrip("-").isdigit():
            _rc, tail = run(client, "tail -c 1500 %s" % shq(base + ".log"), 60)
            return int(state), tail
        if state == "GONE":
            _rc, tail = run(client, "tail -c 600 %s" % shq(base + ".log"), 60)
            raise XferError("%s stopped without finishing: %s" % (name, " ".join(tail.split())[-300:]))
        if state == "NOPID" and time.time() - started > 60:
            raise XferError("%s did not start on the server." % name)
        if should_stop():
            stop_it()
            raise Stopped()
        if time.time() - started > timeout:
            stop_it()
            raise XferError("%s did not finish within %d hours." % (name, timeout // 3600))
        reason = on_tick() if on_tick else None
        if reason:
            stop_it()
            raise XferError(reason)


def free_kb(client, path):
    out = must(client, "df -Pk %s | tail -1" % shq(path), "check free space", 60)
    return int(out.split()[3])


def home_of(client, user):
    home = must(client, "getent passwd %s | cut -d: -f6" % shq(user), "find the account's home folder", 60).strip()
    if not home.startswith("/") or "\n" in home:
        raise XferError("The account %s has no home folder on this server." % user)
    return home


def account_size_kb(client, user, home):
    """Home folder + databases of an account, in KB.  Databases carry the first 8 letters of the user name."""
    out = must(client, "echo HOME $(du -sk %s 2>/dev/null | cut -f1); echo DBS $(%s -N -e \"select coalesce(sum("
                       "data_length+index_length),0) from information_schema.tables where table_schema like '%s%%'\")"
               % (shq(home), SQL, user[:8]), "measure the account", 1800)
    nums = {l.split()[0]: int(l.split()[1]) for l in out.splitlines() if len(l.split()) == 2 and l.split()[1].isdigit()}
    return nums.get("HOME", 0) + nums.get("DBS", 0) // 1024


def ips_of(client, extra_host=""):
    out = must(client, "hostname -I", "read the destination's IPs", 60)
    ips = [ip for ip in out.split() if re.fullmatch(r"[0-9.]+|[0-9a-fA-F:]+", ip)]
    try:
        public = socket.gethostbyname(extra_host) if extra_host else ""
    except OSError:
        public = ""
    if public and public not in ips:
        ips.append(public)
    return ips


def known_hosts_line(client, host, port):
    key = client.get_transport().get_remote_server_key()
    name = host if int(port) == 22 else "[%s]:%d" % (host, int(port))
    return "%s %s %s" % (name, key.get_name(), key.get_base64())


def _edit_keys(filter_cmd):
    """Shell for a locked, all-or-nothing rewrite of root's authorized_keys through filter_cmd ($f = the file)."""
    return ("mkdir -p -m 700 /root/.ssh && f=/root/.ssh/authorized_keys && touch $f && "
            "flock -w 60 %s sh -c %s" % (KEYS_LOCK, shq(
                "f=/root/.ssh/authorized_keys; %s > $f.suite; rc=$?; if [ $rc -le 1 ] && [ -s $f.suite -o ! -s $f -o "
                "$rc -eq 1 ]; then chmod --reference=$f $f.suite && mv -f $f.suite $f; else rm -f $f.suite; exit 2; fi"
                % filter_cmd)))


def clean_stale(src, dest):
    """Leftovers of runs that died long ago (app restart, crash): staging files and one-run keys."""
    for client in (src, dest):
        run(client, "find %s -mindepth 1 -maxdepth 1 -mmin +%d -exec rm -rf {} + 2>/dev/null; true"
            % (STAGE, STALE_MINUTES), 300)
    cutoff = int(time.time()) - STALE_MINUTES * 60
    run(src, "grep -q ' %s-[0-9]*-[0-9a-f]*$' /root/.ssh/authorized_keys 2>/dev/null && %s; true" % (MARK, _edit_keys(
        "awk -v c=%d '{ if (match($0, / %s-[0-9]+-[0-9a-f]+$/)) { t = substr($0, RSTART + %d); sub(/-.*/, \"\", t); "
        "if (t + 0 < c) next } print }' $f" % (cutoff, MARK, len(MARK) + 2))), 60)


def _gate_script(run_id):
    """Forced command of the one-run key: it may only `cat` a backup archive of this run."""
    return ("#!/bin/bash\n"
            "re='^cat /root/\\.suite_xfer/%s-%s/cpmove-%s\\.tar\\.gz$'\n"
            "[[ $SSH_ORIGINAL_COMMAND =~ $re ]] || { echo 'suite-xfer gate: refused' >&2; exit 1; }\n"
            "exec cat -- \"${SSH_ORIGINAL_COMMAND#cat }\"\n" % (run_id, NAME, NAME))


class Link:
    """A one-run key: the destination may read this run's backup archives on the source until close()."""

    def __init__(self, src, dest, source_server, dest_server, run_id):
        self.src, self.dest, self.run_id = src, dest, run_id
        self.source_server, self.dest_server = source_server, dest_server
        self.src_host = source_server["host"].strip()
        port = int(source_server.get("ssh_port") or 22)
        self.tag = "%s-%d-%s" % (MARK, int(time.time()), run_id)
        self.dir = "%s/%s" % (STAGE, run_id)
        self.gate = "%s/%s.gate" % (STAGE, run_id)
        self.key = self.dir + "/key"
        self.ssh = "ssh %s -i %s -p %d -o UserKnownHostsFile=%s/known_hosts" % (SSH_OPTS, self.key, port, self.dir)
        self.opened = False
        self.problems = []
        try:
            self._open(port)
        except Exception as exc:
            self.close()
            if not self.problems:
                raise
            raise XferError("%s - and CLEANUP NEEDED: %s" % (exc, "; ".join(self.problems)))

    def _open(self, port):
        src, dest = self.src, self.dest
        must(dest, "mkdir -p -m 700 %s && ssh-keygen -q -t ed25519 -N '' -C %s -f %s"
             % (shq(self.dir), shq(self.tag), shq(self.key)), "make the one-run key", 60)
        must(dest, "printf '%%s\\n' %s > %s/known_hosts" % (shq(known_hosts_line(src, self.src_host, port)),
                                                         shq(self.dir)), "pin the source's host key", 60)
        pub = must(dest, "cat %s.pub" % shq(self.key), "read the one-run key", 60).strip()
        if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+ " + re.escape(self.tag), pub):
            raise XferError("The one-run key could not be read on the destination.")
        ips = ips_of(dest, self.dest_server.get("host", "").strip())
        if not ips:
            raise XferError("Could not find the destination's IP addresses for the one-run key.")
        must(src, "mkdir -p -m 700 %s && printf '%%s' %s > %s && chmod 700 %s"
             % (STAGE, shq(_gate_script(self.run_id)), shq(self.gate), shq(self.gate)), "set up the key gate", 60)
        options = 'restrict,from="%s",command="/bin/bash %s"' % (",".join(ips), self.gate)
        ver = run(src, "ssh -V 2>&1", 60)[1]
        m = re.search(r"OpenSSH_(\d+)\.(\d+)", ver)
        if m and (int(m.group(1)), int(m.group(2))) >= (8, 2):
            until = must(src, "date -d '+%d days' +%%Y%%m%%d%%H%%M" % KEY_DAYS, "read the source's clock", 60).strip()
            if re.fullmatch(r"\d{12}", until):
                options += ',expiry-time="%s"' % until
        self.opened = True
        must(src, _edit_keys("{ cat $f; [ -z \"$(tail -c1 $f)\" ] || echo; printf '%%s\\n' %s; }"
                             % shq("%s %s" % (options, pub))), "allow the one-run key on the source", 60)

    def close(self):
        """Remove the key from both servers and check it is gone; problems are kept in self.problems."""
        if self.opened:
            why = cleanup(self.src, self.source_server, "%s; rm -f %s; ! grep -qF %s /root/.ssh/authorized_keys"
                          % (_edit_keys("grep -vF %s $f" % shq(self.tag)), shq(self.gate), shq(self.tag)))
            if why:
                self.problems.append("the one-run key could not be removed from the source's /root/.ssh/"
                                     "authorized_keys (line ending %s): %s" % (self.tag, why))
        else:
            cleanup(self.src, self.source_server, "rm -f %s" % shq(self.gate))
        why = cleanup(self.dest, self.dest_server, "rm -rf %s" % shq(self.dir))
        if why:
            self.problems.append("the one-run key folder %s could not be removed from the destination: %s"
                                 % (self.dir, why))


def archive_contents(client, archive, user):
    """(files under homedir, database names) inside a cpmove archive (the listing must succeed)."""
    listing = archive + ".list"
    out = must(client, "tar -tzf %s > %s && awk -v p=%s 'index($0, p \"homedir/\") == 1 && substr($0, length($0)) != \"/\""
                       " { f++ } index($0, p \"mysql/\") == 1 && $0 ~ /\\.sql$/ { n = $0; sub(\".*/\", \"\", n); "
                       "sub(/\\.sql$/, \"\", n); print \"DB \" n } END { print \"FILES\", f + 0 }' %s"
               % (shq(archive), shq(listing), shq("cpmove-%s/" % user), shq(listing)), "read the archive", 3600)
    files = next(int(l.split()[1]) for l in out.splitlines() if l.startswith("FILES "))
    if files == 0:
        raise XferError("The backup holds no home folder files - it looks incomplete.")
    return files, sorted(l[3:].strip() for l in out.splitlines() if l.startswith("DB "))


def restored_contents(client, user):
    home = home_of(client, user)
    out = must(client, "echo FILES $(find %s -xdev ! -type d 2>/dev/null | wc -l); %s -N -e 'show databases' | "
                       "sed 's/^/DB /'" % (shq(home), SQL), "count the restored account", 3600)
    files = next(int(l.split()[1]) for l in out.splitlines() if l.startswith("FILES "))
    return files, {l[3:].strip() for l in out.splitlines() if l.startswith("DB ")}


def renamed_name(old, user, local, names, only_one_ok=False):
    """The name a database / database user `old` of `user` got when cPanel restored the account as `local`.
    cPanel swaps the prefix and, when that name is taken on the server, adds a number (seen live:
    quickfixing_quickfixing -> quickfixingme1_quickfixing2).  names = what the restored account owns.
    None when it cannot be told for sure (with only_one_ok, a single owned name is taken)."""
    names = list(names)
    if local == user or old in names:
        return old if old in names else None
    core = None
    for prefix in (user + "_", user[:8] + "_"):
        if old.startswith(prefix):
            core = old[len(prefix):]
            break
    if core is not None:
        hits = [n for n in names if n.startswith(local + "_") and re.fullmatch(re.escape(core) + r"\d*", n[len(local) + 1:])]
        exact = [n for n in hits if n == local + "_" + core]
        if exact:
            return exact[0]
        if len(hits) == 1:
            return hits[0]
    return names[0] if (only_one_ok and len(names) == 1) else None


def _restored_db(name, user, local, dbs):
    """True when the archive's database `name` exists after a restore as `local` - for a renamed account only
    its renamed copy counts (the unchanged name may be the OTHER site's database)."""
    owned = [d for d in dbs if local == user or d.startswith(local + "_") or not d.startswith(user[:8])]
    return renamed_name(name, user, local, owned) is not None


def transfer_account(src, dest, link, user, overwrite, exists, should_stop, step, local_user=None):
    """Back up, copy, restore and check one account (restored as local_user when given).  Raises XferError /
    Stopped; always deletes the archives.  --force only when overwriting the SAME account (exists)."""
    local = local_user or user
    if not USER_RE.fullmatch(user or "") or not USER_RE.fullmatch(local):
        raise XferError("Unexpected account name %r." % user)
    work = "%s/%s-%s" % (STAGE, link.run_id, user)
    archive = "%s/cpmove-%s.tar.gz" % (work, user)
    try:
        step("Checking free space...")
        size = account_size_kb(src, user, home_of(src, user))
        must(src, "mkdir -p -m 700 %s" % shq(work), "make the backup folder", 60)
        must(dest, "mkdir -p -m 700 %s" % shq(work), "make the restore folder", 60)
        if free_kb(src, work) < 2 * size + GB:
            raise XferError("Not enough free space on the source for the backup (needs about %d MB)."
                            % ((2 * size + GB) // 1024))

        def source_space():
            return ("The source is running out of disk space during the backup - stopped it to keep the server "
                    "safe." if free_kb(src, work) < GB // 2 else None)

        step("Backing up on the source (cPanel pkgacct)...")
        rc, tail = detached(src, work, "pkgacct", "%s %s %s" % (PKGACCT, shq(user), shq(work)), should_stop,
                            on_tick=source_space)
        if rc != 0 or "pkgacct completed" not in tail:
            raise XferError("Backup on the source failed (exit %s): %s" % (rc, " ".join(tail.split())[-300:]))
        sha = must(src, "sha256sum %s" % shq(archive), "hash the backup", 3600).split()[0]
        total = int(must(src, "stat -c %%s %s" % shq(archive), "size the backup", 60).strip())
        need = total // 1024 + 2 * size + GB
        if free_kb(dest, work) < need or free_kb(dest, "/home") < size + GB:
            raise XferError("Not enough free space on the destination (needs about %d MB)." % (need // 1024))

        def copied():
            _rc, out = run(dest, "stat -c %%s %s 2>/dev/null || echo 0" % shq(archive), 60)
            done = int(out.strip()) if out.strip().isdigit() else 0
            step("Copying to the destination... %d%% of %d MB" % (min(99, done * 100 // max(total, 1)), total >> 20))

        step("Copying to the destination...")
        rc, tail = detached(dest, work, "copy", "%s %s %s > %s"
                            % (link.ssh, shq("root@" + link.src_host), shq("cat " + archive), shq(archive)),
                            should_stop, on_tick=copied)
        if rc != 0:
            hint = (" - the source refused the one-run key; the destination may reach the source from an address "
                    "that is not on its own network cards (NAT)" if "denied" in tail.lower() else "")
            raise XferError("Copy to the destination failed (exit %s)%s: %s"
                            % (rc, hint, " ".join(tail.split())[-300:]))
        if must(dest, "sha256sum %s" % shq(archive), "hash the copy", 3600).split()[0] != sha:
            raise XferError("The copy on the destination does not match the backup (checksum differs).")
        run(src, "rm -rf %s" % shq(work), 300)        # the source copy is not needed any more
        want_files, want_dbs = archive_contents(dest, archive, user)
        check_stop(should_stop)                         # nothing on the destination changes after a Stop
        step("Restoring on the destination (cPanel restorepkg)...")
        flags = "--force " if (overwrite and exists and local == user) else ""
        if local != user:
            flags += "--newuser %s " % shq(local)
        rc, tail = detached(dest, work, "restorepkg", "%s %s%s" % (RESTOREPKG, flags, shq(archive)), should_stop)
        if rc != 0:
            raise XferError("Restore on the destination failed (exit %s): %s"
                            % (rc, " ".join(tail.split())[-300:]))
        step("Checking the restored account...")
        files, dbs = restored_contents(dest, local)
        missing = [d for d in want_dbs if not _restored_db(d, user, local, dbs)]
        if files < want_files or missing:
            raise XferError("Restored, but the check failed: %d of %d files%s on the destination. The account was "
                            "left on the destination for you to inspect."
                            % (files, want_files, ("; databases missing: " + ", ".join(missing)) if missing else ""))
        return {"files": files, "dbs": len(want_dbs), "archive_mb": total >> 20}
    finally:
        for client, server, side in ((src, link.source_server, "source"), (dest, link.dest_server, "destination")):
            why = cleanup(client, server, "rm -rf %s" % shq(work))
            if why:
                link.problems.append("the backup folder %s could not be removed from the %s: %s" % (work, side, why))


DB_ERROR_RE = re.compile(r"error establishing a database connection|database connection error|"
                         r"access denied for user", re.I)


def fix_renamed_site(client, user, local, domain):
    """After a restore under a new name, cPanel renamed the databases / database users (prefix user_ -> local_)
    but not the sites' settings.  Point every WordPress wp-config.php of the account at the renamed names (as
    the account user, never as root), then check the site answers on the destination.  Returns a note;
    raises XferError when the site does not work there."""
    if not (USER_RE.fullmatch(user or "") and USER_RE.fullmatch(local or "")) or user == local:
        raise XferError("Unexpected account names for the settings update: %r -> %r." % (user, local))
    if not re.fullmatch(r"[a-z0-9.-]+", domain or ""):
        raise XferError("Unexpected domain %r." % domain)
    rows = must(client, "awk -F'==' '{ split($1, a, \": \"); if (a[2] == \"%s\") print a[1] \"|\" $5 \"|\" $6 }' "
                        "/etc/userdatadomains" % local, "find the restored account's folders", 60)
    roots, ip = set(), ""
    for line in rows.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[1].startswith("/"):
            roots.add(parts[1].rstrip("/"))
            if parts[0].strip().lower() == domain:
                ip = parts[2].rsplit(":", 1)[0]
    if not roots or not re.fullmatch(r"[0-9.]+", ip):
        raise XferError("Restored as %s, but its folders / IP for %s were not found on the destination." % (local, domain))
    repathed = repath_home(client, user, local)
    owned = _owned_db_names(client, local)
    fixed = []
    for root in sorted(roots):
        conf = root + "/wp-config.php"
        rc, text = run(client, "[ -f %s ] || exit 3; runuser -u %s -- cat %s" % (shq(conf), shq(local), shq(conf)), 120)
        if rc == 3:
            continue
        if rc != 0:
            raise XferError("Restored as %s, but %s could not be read: %s" % (local, conf, " ".join(text.split())[-200:]))
        settings = {k: wp_setting(text, k) for k in ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST")}
        new = {"DB_NAME": renamed_name(settings["DB_NAME"] or "", user, local, owned["dbs"], only_one_ok=True),
               "DB_USER": renamed_name(settings["DB_USER"] or "", user, local, owned["users"], only_one_ok=True)}
        if not all(new.values()):
            raise XferError("Restored as %s, but the renamed database of %s could not be told for sure (cPanel lists "
                            "databases %s, users %s). The account was left there for you to set up."
                            % (local, conf, ", ".join(owned["dbs"]) or "-", ", ".join(owned["users"]) or "-"))
        for key in ("DB_NAME", "DB_USER"):
            if new[key] != settings[key]:
                expr = r"s/(define\(\s*['\"]%s['\"]\s*,\s*['\"])%s(['\"])/\1%s\2/" % (key, re.escape(settings[key]), new[key])
                must(client, "runuser -u %s -- sed -i -E %s %s" % (shq(local), shq(expr), shq(conf)),
                     "update %s in %s" % (key, conf), 120)
        _rc, text = run(client, "runuser -u %s -- cat %s" % (shq(local), shq(conf)), 120)
        if any(wp_setting(text, k) != new[k] for k in new):
            raise XferError("Restored as %s, but %s did not take the renamed database settings." % (local, conf))
        if (settings["DB_HOST"] or "localhost").split(":")[0] in ("localhost", "127.0.0.1"):
            ok, said = run_stdin(client, "IFS= read -r MYSQL_PWD; export MYSQL_PWD; mysql --no-defaults -h localhost "
                                         "-u %s %s -N -e 'select 1'" % (shq(new["DB_USER"]), shq(new["DB_NAME"])),
                                 (settings["DB_PASSWORD"] or "") + "\n")
            if ok != 0 or said.strip().splitlines()[-1:] != ["1"]:
                raise XferError("Restored as %s, but the site's database login (%s on %s) does not work: %s"
                                % (local, new["DB_USER"], new["DB_NAME"], " ".join(said.split())[-160:]))
        fixed.append(conf)
    # the home page may come out of LiteSpeed's page cache (copied with the site) without PHP running at all;
    # wp-login.php is never cached and loads WordPress, its plugins and the database every time
    paths = ["/"] + (["/wp-login.php"] if fixed else [])
    for path in paths:
        code, db_error, where = page_check(client, domain, ip, path)
        if code == "000" or code.startswith("5") or db_error:
            raise XferError("Restored as %s, but %s does not open properly on the destination (HTTP %s%s at %s). The "
                            "account was left there for you to check."
                            % (local, domain, code, ", database error" if db_error else "", where))
    moved = ("; old home paths updated in %d file(s)" % len(repathed)) if repathed else ""
    return ("WordPress settings updated in %d file(s), database login checked%s; site and wp-login answer on the "
            "destination" % (len(fixed), moved) if fixed else
            "no WordPress settings to update%s; site answers HTTP %s" % (moved, code))


HOME_FILES = (".htaccess", ".user.ini", "php.ini", "wp-config.php", "wordfence-waf.php", "advanced-cache.php",
              "object-cache.php", "wp-cache-config.php")


def repath_home(client, user, local):
    """Files that name the OLD home folder (/home/<user>/ - e.g. an .htaccess auto_prepend_file, a Wordfence WAF
    include) still point there after a restore under a new name; on the destination that folder may be another
    site's.  Rewrite them to the new home, as the account user.  Returns the files changed."""
    home = home_of(client, local)
    old = r"/home[0-9]*/%s/" % user
    names = " -o ".join("-name %s" % shq(n) for n in HOME_FILES)
    script = ("find %s -xdev -maxdepth 8 -type f \\( %s \\) -size -4M -print0 2>/dev/null | "
              "xargs -0 -r grep -lE %s 2>/dev/null | while IFS= read -r f; do sed -i -E %s \"$f\" && echo \"$f\"; done"
              % (shq(home), names, shq(old), shq("s#%s#%s/#g" % (old, home))))
    out = must(client, "runuser -u %s -- sh -c %s" % (shq(local), shq(script)), "update old home paths", 600)
    left = run(client, "runuser -u %s -- sh -c %s" % (shq(local), shq(
        "find %s -xdev -maxdepth 8 -type f \\( %s \\) -size -4M -print0 2>/dev/null | xargs -0 -r grep -lE %s 2>/dev/null"
        % (shq(home), names, shq(old)))), 600)[1].strip()
    if left:
        raise XferError("Restored as %s, but these files still point at the old home folder: %s"
                        % (local, " ".join(left.split())[:300]))
    return [l for l in out.splitlines() if l.startswith("/")]


def run_stdin(client, cmd, data, timeout=120):
    """(exit code, output) of a command fed `data` on stdin - for secrets, which never go on a command line."""
    stdin, out, err = client.exec_command(cmd, timeout=timeout)
    stdin.write(data)
    stdin.channel.shutdown_write()
    text = (out.read() + err.read()).decode("utf-8", "replace")
    return out.channel.recv_exit_status(), text


def wp_setting(text, key):
    m = re.search(r"define\(\s*['\"]%s['\"]\s*,\s*(['\"])(.*?)\1\s*\)" % key, text or "")
    return m.group(2) if m else None


def _owned_db_names(client, local):
    """{"dbs": [...], "users": [...]} the account owns, from cPanel's own record of it."""
    raw = must(client, "cat /var/cpanel/databases/%s.json" % shq(local), "read the account's database list", 60)
    try:
        mysql = (json.loads(raw).get("MYSQL") or {})
    except ValueError:
        raise XferError("cPanel's database list of %s could not be read." % local)
    return {"dbs": sorted(mysql.get("dbs") or {}), "users": sorted(mysql.get("dbusers") or {})}


def page_check(client, domain, ip, path="/"):
    """(final HTTP code, database error seen, final URL) of the site served by the destination itself: the
    domain and www. are pinned to its IP, redirects are followed, and a fresh query string avoids caches."""
    pins = " ".join("--resolve %s:%d:%s" % (h, port, ip) for h in (domain, "www." + domain) for port in (80, 443))
    out = must(client, "f=$(mktemp); curl -sk -L --max-redirs 5 -m 40 -H 'Cache-Control: no-cache' %s -o $f "
                       "-w 'CODE %%{http_code} %%{url_effective}\\n' %s; head -c 300000 $f | grep -ciE %s; rm -f $f; true"
               % (pins, shq("https://%s%s?suite_check=%s" % (domain, path, secrets.token_hex(4))),
                  shq(DB_ERROR_RE.pattern)),
               "open the site on the destination", 120)
    line = next((l.split() for l in out.splitlines() if l.startswith("CODE ")), ["CODE", "000", "-"])
    counts = [int(l.strip()) for l in out.splitlines() if l.strip().isdigit()]
    return (line[1] if len(line) > 1 else "000", any(counts), line[2] if len(line) > 2 else "-")


def connect_pair(source_server, dest_server):
    """SSH clients for both servers, or XferError saying which one cannot be reached."""
    clients = []
    for role, server in (("source", source_server), ("destination", dest_server)):
        try:
            clients.append(term_engine.connect(server))
        except term_engine.TermError as exc:
            for c in clients:
                c.close()
            raise XferError("The %s server cannot be reached over SSH: %s" % (role, exc))
    return clients


def new_run_id():
    return secrets.token_hex(6)


# ----------------------------------------------------------------------------------------------- the run
def _row(acc, src_host, dest_host):
    return {"domain": acc["domain"], "user": acc["user"], "source_ip": src_host, "dest_ip": dest_host, "mode": "SSH",
            "status": "QUEUED", "progress": None, "src_disk": acc.get("diskused", "-"), "dest_disk": "-",
            "details": "Waiting (source cPanel is down - transfer over SSH)"}


def _domains_by_user(answer):
    out = {}
    for d in (answer.get("data") or {}).get("domains") or []:
        if d.get("user") and d.get("domain"):
            out.setdefault(d["user"], set()).add(d["domain"].strip().lower())
    return out


def _report(link, log):
    """Say loudly what could not be cleaned up (never claim a removal that did not happen)."""
    for problem in link.problems:
        log("CLEANUP NEEDED: %s. Remove it by hand." % problem, "ERROR")
    link.problems = []


def run_job(source_server, dest_server, accounts, overwrite, whm, log, row_cb, progress_cb, site_done,
            should_stop, on_success):
    """Transfer accounts one by one over SSH.  whm(server, func) -> WHM JSON (the source's is answered over SSH
    from cPanel's files); on_success(row, dest_account) adds the Cloudflare step."""
    src_host, dest_host = source_server["host"].strip(), dest_server["host"].strip()
    rows = {a["user"]: _row(a, src_host, dest_host) for a in accounts}
    for r in rows.values():
        row_cb(r)

    def settle(row, status, details, **extra):
        row.update(status=status, details=details, **extra)
        row_cb(row)
        site_done(row["domain"])

    def fail_rest(status, details):
        for r in rows.values():
            if r["status"] in ("QUEUED", "PACKAGING", "TRANSFERRING", "RESTORING"):
                settle(r, status, details, progress=0)

    try:
        src, dest = connect_pair(source_server, dest_server)
    except XferError as exc:
        log(str(exc), "ERROR")
        fail_rest("FAILED", str(exc))
        return {"ok": False, "error": str(exc), "rows": list(rows.values())}
    link = None
    try:
        dest_accounts = {a["user"]: a.get("domain", "") for a in
                         (whm(dest_server, "listaccts").get("data") or {}).get("acct") or [] if a.get("user")}
        dest_owner = {d: u for u, ds in _domains_by_user(whm(dest_server, "get_domain_info")).items() for d in ds}

        def is_free(name):
            """True / False from the destination's WHM; None when it cannot be asked (never guess)."""
            try:
                meta = whm(dest_server, "verify_new_username", {"user": name}).get("metadata") or {}
            except Exception:         # noqa - unreachable: the plan reports it instead of guessing
                return None
            if meta.get("result") == 1:
                return True
            if not meta or re.search(r"unknown app|access denied|permission|not allowed|privilege",
                                     str(meta.get("reason", "")), re.I):
                return None
            return False
        src_domains = _domains_by_user(whm(source_server, "get_domain_info"))
        plans = transfer_plan.plan_all(accounts, dest_accounts, src_domains, dest_owner, is_free)
        clean_stale(src, dest)
        link = Link(src, dest, source_server, dest_server, new_run_id())
        log("One-run SSH key set up: the destination may only read this run's backups on the source.", "INFO")
        total = len(accounts)
        for i, acc in enumerate(accounts):
            row = rows[acc["user"]]
            if should_stop():
                fail_rest("STOPPED", "Stopped before it started - nothing was copied.")
                break
            user = acc["user"]
            plan = plans[user]
            exists, local = plan.exists, plan.local_user
            if plan.clash:
                log("[%s] %s" % (user, plan.clash), "ERROR")
                settle(row, "FAILED", plan.clash, progress=0, dest_disk="Not Found")
                continue
            if exists and not overwrite:
                log("[%s] already exists on the destination and Overwrite is off - skipped." % user, "WARN")
                settle(row, "SKIPPED", "Already exists on the destination - nothing was copied. "
                                       "Tick 'Overwrite existing accounts' to replace it.", progress=0)
                continue
            if plan.renamed_from:
                log("[%s] %s." % (user, transfer_plan.rename_note(plan, dest_accounts)), "WARN")

            def step(msg, row=row, user=user, i=i):
                status = ("RESTORING" if msg.startswith(("Restoring", "Checking the restored")) else
                          "TRANSFERRING" if msg.startswith("Copying") else "PACKAGING")
                row.update(status=status, details=msg)
                row_cb(row)
                progress_cb(i, total, current="[%s] %s" % (user, msg))

            log("[%s] transfer over SSH started (%s)." % (user, "overwrite" if exists else "new account"), "INFO")
            try:
                res = transfer_account(src, dest, link, user, overwrite, exists, should_stop, step, local)
                found = next((a for a in (whm(dest_server, "listaccts").get("data") or {}).get("acct") or []
                              if a.get("user") == local), None)
                if not found or (found.get("domain") or "").lower() != acc["domain"].lower():
                    raise XferError("Restore finished, but the destination WHM does not list %s with %s."
                                    % (local, acc["domain"]))
                renamed = ""
                if plan.renamed_from:
                    step("Checking the restored account... (updating its settings for the new name)")
                    renamed = " | Restored as %s (the name %s belongs to another site there); %s" % (
                        local, user, fix_renamed_site(dest, user, local, acc["domain"].lower()))
                row.update(status="SUCCESS", progress=100, dest_disk=found.get("diskused", "-"),
                           details="Complete & Verified over SSH (%d files, %d database(s), backup %d MB)%s"
                                   % (res["files"], res["dbs"], res["archive_mb"], renamed))
                log("[%s] done: %s" % (user, row["details"]), "SUCCESS")
                on_success(row, found)
                row_cb(row)
                site_done(row["domain"])
            except Stopped:
                log("[%s] stopped by the user; its backup files were removed." % user, "WARN")
                settle(row, "STOPPED", "Stopped by the user - backup files removed. If the restore had started, "
                                       "check the account on the destination.", progress=0)
                fail_rest("STOPPED", "Stopped before it started - nothing was copied.")
                break
            except Exception as exc:  # noqa - one account failing must not stop the others
                msg = str(exc) if isinstance(exc, XferError) else "%s: %s" % (type(exc).__name__, exc)
                log("[%s] %s" % (user, msg), "ERROR")
                settle(row, "FAILED", msg, progress=0, dest_disk="Not Found")
            finally:
                _report(link, log)
    except Exception as exc:          # noqa - setup failed: no account was touched
        msg = str(exc) if isinstance(exc, XferError) else "%s: %s" % (type(exc).__name__, exc)
        log("SSH transfer could not start: %s" % msg, "ERROR")
        fail_rest("FAILED", msg)
    finally:
        if link is not None:
            link.close()
            if link.problems:
                _report(link, log)
            else:
                log("One-run SSH key removed from both servers (checked).", "INFO")
        src.close()
        dest.close()
    progress_cb(len(accounts), len(accounts), current="Transfer over SSH finished")
    ok = sum(1 for r in rows.values() if r["status"] == "SUCCESS")
    skipped = sum(1 for r in rows.values() if r["status"] == "SKIPPED")
    stopped = sum(1 for r in rows.values() if r["status"] == "STOPPED")
    failed = len(rows) - ok - skipped - stopped
    summary = ("Transfer over SSH finished: %d succeeded, %d failed%s%s out of %d total."
               % (ok, failed, (", %d skipped (already on the destination)" % skipped) if skipped else "",
                  (", %d stopped" % stopped) if stopped else "", len(rows)))
    log(summary, "SUCCESS" if failed == stopped == skipped == 0 else "WARN")
    return {"ok": True, "summary": summary, "total": len(rows), "success": ok, "failed": failed,
            "skipped": skipped, "stopped": stopped, "rows": list(rows.values())}
