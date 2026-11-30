"""Same cPanel user name on both servers for two different sites (brightsmilestudio.com on the source,
brightsmilestudio.co on the destination, both "brightsmilestudi"): the transfer must never report SUCCESS for a
site that is not there, and must never overwrite the other site."""
import json
import unittest
from unittest.mock import MagicMock, patch

import transfer_engine
import transfer_plan
import transfer_ssh

SRC = {"id": "s", "name": "Kids", "host": "1.1.1.1", "token": "t", "port": 2087, "ssh_enabled": True,
       "ssh_priv_key": "k", "ssh_port": 22}
DEST = {"id": "d", "name": "SEO", "host": "2.2.2.2", "token": "t", "port": 2087, "ssh_enabled": True,
        "ssh_priv_key": "k", "ssh_port": 22}
USER = "brightsmilestudi"


class PlanTests(unittest.TestCase):
    def test_same_name_same_domain_is_the_same_account(self):
        p = transfer_plan.plan_account(USER, "brightsmilestudio.com", {USER: "brightsmilestudio.com"},
                                       {"brightsmilestudio.com"}, {"brightsmilestudio.com": USER})
        self.assertEqual((p.local_user, p.exists, p.renamed_from, p.clash), (USER, True, None, None))

    def test_same_name_other_domain_gets_a_free_name_and_is_not_existing(self):
        p = transfer_plan.plan_account(USER, "brightsmilestudio.com", {USER: "brightsmilestudio.co"},
                                       {"brightsmilestudio.com"}, {"brightsmilestudio.co": USER},
                                       is_free=lambda n: True)
        self.assertFalse(p.exists)
        self.assertEqual(p.renamed_from, USER)
        self.assertNotEqual(p.local_user, USER)
        self.assertLessEqual(len(p.local_user), 16)
        self.assertTrue(p.local_user.startswith("brightsmiles"))
        self.assertIsNone(p.clash)
        self.assertIn("not touched", transfer_plan.rename_note(p, {USER: "brightsmilestudio.co"}))

    def test_free_name_skips_taken_and_refused_names(self):
        taken = {"brightsmilestud1"}
        name, _ = transfer_plan.free_username("brightsmilestudio.com", taken, is_free=lambda n: n != "brightsmilestud2")
        self.assertEqual(name, "brightsmilestud3")
        self.assertIsNone(transfer_plan.free_username("x.com", set(), is_free=lambda n: False)[0])
        self.assertTrue(transfer_plan.free_username("123.com", set())[0][0].isalpha())

    def test_unreachable_name_check_stops_at_once_with_a_true_reason(self):
        asked = []
        name, why = transfer_plan.free_username("x.com", set(), is_free=lambda n: asked.append(n))
        self.assertIsNone(name)
        self.assertEqual(len(asked), 1)
        self.assertIn("could not be asked", why)

    def test_two_accounts_in_one_run_never_get_the_same_new_name(self):
        accounts = [{"user": "brightsmilestudi", "domain": "brightsmilestudio.com"},
                    {"user": "brightsmilestudb", "domain": "brightsmilestudio.net"}]
        dest = {"brightsmilestudi": "other.co", "brightsmilestudb": "other2.co"}
        plans = transfer_plan.plan_all(accounts, dest, {}, {}, is_free=lambda n: True)
        names = [p.local_user for p in plans.values()]
        self.assertEqual(len(set(names)), 2, names)
        self.assertFalse(set(names) & {"brightsmilestudi", "brightsmilestudb"})

    def test_no_free_name_is_a_clash(self):
        p = transfer_plan.plan_account(USER, "brightsmilestudio.com", {USER: "brightsmilestudio.co"},
                                       None, {}, is_free=lambda n: False)
        self.assertIn("no free name", p.clash)

    def test_domain_owned_by_another_account_is_a_clash(self):
        p = transfer_plan.plan_account("alpha", "alpha.test", {}, {"alpha.test", "shop.test"},
                                       {"shop.test": "someone"})
        self.assertIn("shop.test (account someone)", p.clash)

    def test_whm_failure_reads_real_log_entries(self):
        failed = {"action": "failed-item", "queue": "TRANSFER", "item": USER,
                  "msg": {"failure": "A user named “brightsmilestudi” already exists on this server."}}
        self.assertIn("already exists", transfer_plan.whm_failure(failed))
        restore = {"queue": "RESTORE", "action": "start-item",
                   "msg": {"size": 1, "failure": "A user named “x” already exists on this server."}}
        self.assertIn("already exists", transfer_plan.whm_failure(restore))
        self.assertEqual(transfer_plan.whm_failure({"action": "success-item", "msg": {"size": 1}}), "")
        self.assertEqual(transfer_plan.whm_failure({"action": "complete"}), "")


def whm_session(dest_accounts, log_entries, dest_after=None):
    """A fake WHM for run_transfer_job: one session that COMPLETES with the given master.log."""
    calls = []

    def call(host, token, func, params=None, port=2087, timeout=45):
        calls.append((host, func, dict(params or {})))
        on_dest = host == DEST["host"]
        accts = dest_accounts if on_dest else {USER: "brightsmilestudio.com"}
        if on_dest and dest_after is not None and any(c[1] == "start_transfer_session" for c in calls):
            accts = dest_after
        if func == "listaccts":
            return {"data": {"acct": [{"user": u, "domain": d, "diskused": "1M"} for u, d in accts.items()]}}
        if func == "get_domain_info":
            return {"data": {"domains": [{"user": u, "domain": d} for u, d in accts.items()]}}
        if func == "verify_new_username":
            return {"metadata": {"result": 1}}
        if func == "create_remote_root_transfer_session":
            return {"metadata": {"result": 1}, "data": {"transfer_session_id": "sess1"}}
        if func in ("enqueue_transfer_item", "start_transfer_session"):
            return {"metadata": {"result": 1}}
        if func == "get_transfer_session_state":
            return {"data": {"state_name": "COMPLETED"}}
        if func == "fetch_transfer_session_log":
            return {"data": {"log": "\n".join(json.dumps({"type": "control", "contents": c}) for c in log_entries)}}
        raise AssertionError(func)
    return call, calls


class WhmPathTests(unittest.TestCase):
    def setUp(self):
        self.fix = patch.object(transfer_ssh, "fix_renamed_site", return_value="WordPress settings updated in 1 file(s)")
        self.connect = patch.object(transfer_engine.term_engine, "connect", return_value=MagicMock())
        self.fixed = self.fix.start()
        self.connect.start()
        self.addCleanup(self.fix.stop)
        self.addCleanup(self.connect.stop)

    def run_job(self, call, overwrite=True, dest=DEST):
        rows = {}
        with patch.object(transfer_engine, "_whm_call", side_effect=call), \
                patch.object(transfer_engine.whm_fallback, "whm_state", return_value=("ok", "")), \
                patch.object(transfer_engine, "acquire_link", return_value=({}, "tool_xfer_k", False)), \
                patch.object(transfer_engine, "release_link", return_value=(True, [])), \
                patch.object(transfer_engine, "_get_dest_key_name", return_value="k"), \
                patch.object(transfer_engine.time, "sleep"):
            res = transfer_engine.run_transfer_job(SRC, dest, [USER], mode="custom", overwrite=overwrite,
                                                   log_cb=lambda *a: None,
                                                   row_cb=lambda r: rows.__setitem__(r["user"], dict(r)))
        return res, rows

    def test_regression_whm_refusal_read_after_a_one_poll_session_wins_over_a_present_account(self):
        """The live case: the session was over at the first look and WHM's refusal was only in its log. Even with
        an account of the planned name AND domain present, the refusal must make it FAILED."""
        new_name = transfer_plan.free_username("brightsmilestudio.com", {USER})[0]
        refusal = {"action": "failed-item", "queue": "RESTORE", "item": USER, "local_item": new_name,
                   "msg": {"failure": "A user named “brightsmilestudi” already exists on this server."}}
        call, _calls = whm_session({USER: "brightsmilestudio.co"}, [refusal],
                                   dest_after={USER: "brightsmilestudio.co", new_name: "brightsmilestudio.com"})
        res, rows = self.run_job(call)
        self.assertEqual(rows[USER]["status"], "FAILED")
        self.assertIn("WHM refused it", rows[USER]["details"])
        self.assertEqual(res["success"], 0)

    def test_same_account_overwrite_needs_the_log_to_be_read(self):
        call, _calls = whm_session({USER: "brightsmilestudio.com"}, [], dest_after={USER: "brightsmilestudio.com"})

        def no_log(host, token, func, params=None, port=2087, timeout=45):
            if func == "fetch_transfer_session_log":
                raise TimeoutError("timed out")
            return call(host, token, func, params, port, timeout)
        _res, rows = self.run_job(no_log, overwrite=True)
        self.assertEqual(rows[USER]["status"], "FAILED")
        self.assertIn("cannot be confirmed", rows[USER]["details"])

    def test_same_account_overwrite_with_log_succeeds(self):
        done = {"action": "success-item", "queue": "RESTORE", "item": USER, "local_item": USER}
        call, calls = whm_session({USER: "brightsmilestudio.com"}, [done], dest_after={USER: "brightsmilestudio.com"})
        _res, rows = self.run_job(call, overwrite=True)
        enq = next(p for _h, f, p in calls if f == "enqueue_transfer_item")
        self.assertEqual(enq["force"], 1)
        self.assertEqual(rows[USER]["status"], "SUCCESS")

    def test_all_refused_up_front_marks_the_run_failed(self):
        def call(host, token, func, params=None, port=2087, timeout=45):
            if func == "listaccts":
                accts = {USER: "brightsmilestudio.co"} if host == DEST["host"] else {USER: "brightsmilestudio.com"}
                return {"data": {"acct": [{"user": u, "domain": d} for u, d in accts.items()]}}
            if func == "get_domain_info":
                return {"data": {"domains": []}}
            if func == "verify_new_username":
                return {"metadata": {"result": 0, "reason": "Access denied"}}
            if func == "create_remote_root_transfer_session":
                return {"metadata": {"result": 1}, "data": {"transfer_session_id": "s"}}
            raise AssertionError(func)
        res, rows = self.run_job(call)
        self.assertFalse(res["ok"])
        self.assertIn("could not be asked", rows[USER]["details"])

    def test_whm_failure_text_is_shown(self):
        new_name = transfer_plan.free_username("brightsmilestudio.com", {USER})[0]
        refusal = {"action": "failed-item", "queue": "RESTORE", "item": USER, "local_item": new_name,
                   "msg": {"failure": "Disk quota exceeded"}}
        call, _calls = whm_session({USER: "brightsmilestudio.co"}, [refusal],
                                   dest_after={USER: "brightsmilestudio.co"})
        _res, rows = self.run_job(call)
        self.assertEqual(rows[USER]["status"], "FAILED")
        self.assertIn("Disk quota exceeded", rows[USER]["details"])

    def test_other_site_with_same_name_is_transferred_under_a_new_name_and_never_overwritten(self):
        new_name = transfer_plan.free_username("brightsmilestudio.com", {USER})[0]
        done = {"action": "success-item", "queue": "RESTORE", "item": USER, "local_item": new_name}
        call, calls = whm_session({USER: "brightsmilestudio.co"}, [done],
                                  dest_after={USER: "brightsmilestudio.co", new_name: "brightsmilestudio.com"})
        _res, rows = self.run_job(call, overwrite=True)
        enq = next(p for _h, f, p in calls if f == "enqueue_transfer_item")
        self.assertEqual(enq["localuser"], new_name)
        self.assertEqual((enq["force"], enq["overwrite_with_delete"]), (0, 0))   # the .co site is never replaced
        self.assertEqual(rows[USER]["status"], "SUCCESS")
        self.assertIn("Restored as " + new_name, rows[USER]["details"])
        self.assertIn("WordPress settings updated", rows[USER]["details"])
        self.fixed.assert_called_once()
        self.assertEqual(self.fixed.call_args[0][1:], (USER, new_name, "brightsmilestudio.com"))

    def test_renamed_site_that_does_not_open_is_failed(self):
        self.fixed.side_effect = transfer_ssh.XferError("Restored as x, but brightsmilestudio.com does not open")
        new_name = transfer_plan.free_username("brightsmilestudio.com", {USER})[0]
        done = {"action": "success-item", "queue": "RESTORE", "item": USER, "local_item": new_name}
        call, _calls = whm_session({USER: "brightsmilestudio.co"}, [done],
                                   dest_after={USER: "brightsmilestudio.co", new_name: "brightsmilestudio.com"})
        res, rows = self.run_job(call)
        self.assertEqual(rows[USER]["status"], "FAILED")
        self.assertIn("does not open", rows[USER]["details"])
        self.assertEqual(res["success"], 0)

    def test_rename_without_ssh_on_destination_copies_nothing(self):
        call, calls = whm_session({USER: "brightsmilestudio.co"}, [])
        res, rows = self.run_job(call, dest=dict(DEST, ssh_enabled=False))
        self.assertEqual(rows[USER]["status"], "FAILED")
        self.assertIn("SSH", rows[USER]["details"])
        self.assertFalse(any(f == "enqueue_transfer_item" for _h, f, _p in calls))
        self.assertFalse(res["ok"])

    def test_success_needs_the_right_domain_not_just_the_name(self):
        done = {"action": "success-item", "queue": "RESTORE", "item": USER, "local_item": USER}
        call, _calls = whm_session({}, [done], dest_after={USER: "some-other-site.com"})
        _res, rows = self.run_job(call)
        self.assertEqual(rows[USER]["status"], "FAILED")
        self.assertIn("no account", rows[USER]["details"])

    def test_same_account_without_overwrite_is_still_skipped(self):
        call, calls = whm_session({USER: "brightsmilestudio.com"}, [])
        _res, rows = self.run_job(call, overwrite=False)
        self.assertEqual(rows[USER]["status"], "SKIPPED")
        self.assertFalse(any(f == "enqueue_transfer_item" for _h, f, _p in calls))


class FixRenamedSiteTests(unittest.TestCase):
    """A small fake destination: wp-config files, cPanel's database record, real sed applied to the files."""
    ROWS = ("brightsmilestudio.com|/home/brightsmilestud1/public_html|2.2.2.2:80\n"
            "shop.brightsmilestudio.com|/home/brightsmilestud1/shop|2.2.2.2:80\n")
    WP = ("<?php\ndefine( 'DB_NAME', 'brightsmilestudi_brightsmilestudi' );\n"
          "define( 'DB_USER', 'brightsmilestudi_brightsmilestudi' );\ndefine( 'DB_PASSWORD', 'p@ss\"w0rd' );\n"
          "define( 'DB_HOST', 'localhost' );\n")
    # what cPanel really did live: the database got a number, the user did not
    OWNED = {"MYSQL": {"dbs": {"brightsmilestud1_brightsmilestudi2": "x"},
                       "dbusers": {"brightsmilestud1_brightsmilestudi": {"dbs": {}}}}}

    def fix(self, curl="CODE 200 https://brightsmilestudio.com/\n0\n", login=(0, "1\n"), owned=None, files=None,
            repath=("/home/brightsmilestud1/public_html/.htaccess\n", "")):
        import re as _re
        import shlex as _shlex
        self.files = dict(files if files is not None else {"/home/brightsmilestud1/public_html/wp-config.php": self.WP})
        self.cmds, self.secrets = [], []
        repath_answers = list(repath)

        def run(client, cmd, timeout=600):
            self.cmds.append(cmd)
            if "/etc/userdatadomains" in cmd:
                return 0, self.ROWS
            if "getent passwd" in cmd:
                return 0, "/home/brightsmilestud1\n"
            if " sh -c " in cmd and "find " in cmd:
                return 0, repath_answers.pop(0)
            if "/var/cpanel/databases/" in cmd:
                return 0, json.dumps(owned or self.OWNED)
            if " sed -i -E " in cmd:
                args = _shlex.split(cmd)
                expr, path = args[-2], args[-1]
                pat, rep = expr[2:-1].split("/")
                self.files[path] = _re.sub(pat, rep, self.files[path])
                return 0, ""
            if " cat " in cmd and "wp-config.php" in cmd:
                path = _shlex.split(cmd.split("||")[-1].split(";")[-1])[-1]
                return (0, self.files[path]) if path in self.files else (3, "")
            if "curl" in cmd:
                return 0, curl
            return 0, ""

        def run_stdin(client, cmd, data, timeout=120):
            self.cmds.append(cmd)
            self.secrets.append(data)
            return login
        with patch.object(transfer_ssh, "run", side_effect=run), patch.object(transfer_ssh, "run_stdin", side_effect=run_stdin):
            return transfer_ssh.fix_renamed_site(MagicMock(), USER, "brightsmilestud1", "brightsmilestudio.com")

    def test_settings_get_the_real_renamed_names_from_cpanel_and_the_login_is_checked(self):
        note = self.fix()
        conf = self.files["/home/brightsmilestud1/public_html/wp-config.php"]
        self.assertIn("'DB_NAME', 'brightsmilestud1_brightsmilestudi2'", conf)    # the numbered name, as live
        self.assertIn("'DB_USER', 'brightsmilestud1_brightsmilestudi'", conf)
        self.assertIn("p@ss\"w0rd", conf)                                         # password untouched
        self.assertTrue(all("runuser -u brightsmilestud1" in c for c in self.cmds if "sed -i" in c))
        login = next(c for c in self.cmds if "mysql --no-defaults" in c)
        self.assertNotIn("p@ss", login)                                            # secret only on stdin
        self.assertEqual(self.secrets, ['p@ss"w0rd\n'])
        self.assertIn("database login checked", note)
        self.assertIn("old home paths updated in 1 file(s)", note)
        repath = next(c for c in self.cmds if " sh -c " in c and "find " in c)
        self.assertIn("runuser -u brightsmilestud1", repath)
        self.assertIn("/home[0-9]*/brightsmilestudi/", repath)
        curls = [c for c in self.cmds if "curl" in c]
        self.assertIn("--resolve www.brightsmilestudio.com:443:2.2.2.2", curls[0])
        self.assertIn("suite_check=", curls[0])
        self.assertTrue(any("/wp-login.php?suite_check=" in c for c in curls))     # never served from cache

    def test_old_home_path_left_behind_fails_it(self):
        with self.assertRaises(transfer_ssh.XferError) as ctx:
            self.fix(repath=("", "/home/brightsmilestud1/public_html/.htaccess\n"))
        self.assertIn("old home folder", str(ctx.exception))

    def test_database_login_failure_fails_it(self):
        with self.assertRaises(transfer_ssh.XferError) as ctx:
            self.fix(login=(1, "ERROR 1045 (28000): Access denied"))
        self.assertIn("database login", str(ctx.exception))

    def test_database_error_page_fails_it(self):
        with self.assertRaises(transfer_ssh.XferError) as ctx:
            self.fix(curl="CODE 500 https://brightsmilestudio.com/\n1\n")
        self.assertIn("does not open", str(ctx.exception))
        with self.assertRaises(transfer_ssh.XferError):
            self.fix(curl="CODE 200 https://brightsmilestudio.com/\n2\n")

    def test_unclear_renamed_database_is_not_guessed(self):
        owned = {"MYSQL": {"dbs": {"brightsmilestud1_a": 1, "brightsmilestud1_b": 1},
                           "dbusers": {"brightsmilestud1_brightsmilestudi": {}}}}
        with self.assertRaises(transfer_ssh.XferError) as ctx:
            self.fix(owned=owned)
        self.assertIn("could not be told for sure", str(ctx.exception))

    def test_site_without_wordpress_is_only_checked(self):
        note = self.fix(files={})
        self.assertIn("no WordPress settings", note)
        self.assertFalse(any("-- sed -i" in c for c in self.cmds))            # no wp-config edit

    def test_renamed_name_rules(self):
        names = ["quickfixingme1_quickfixing2"]
        self.assertEqual(transfer_ssh.renamed_name("quickfixing_quickfixing", "quickfixing", "quickfixingme1", names),
                         "quickfixingme1_quickfixing2")
        self.assertIsNone(transfer_ssh.renamed_name("quickfixing_other", "quickfixing", "quickfixingme1", names))
        self.assertEqual(transfer_ssh.renamed_name("x", "quickfixing", "quickfixingme1", names, only_one_ok=True),
                         names[0])
        both = ["quickfixingme1_quickfixing", "quickfixingme1_quickfixing2"]
        self.assertEqual(transfer_ssh.renamed_name("quickfixing_quickfixing", "quickfixing", "quickfixingme1", both),
                         "quickfixingme1_quickfixing")

    def test_refuses_odd_names(self):
        with self.assertRaises(transfer_ssh.XferError):
            transfer_ssh.fix_renamed_site(MagicMock(), USER, "x;rm -rf /", "brightsmilestudio.com")
        with self.assertRaises(transfer_ssh.XferError):
            transfer_ssh.fix_renamed_site(MagicMock(), USER, "brightsmilestud1", "a.com; id")


class SshPathTests(unittest.TestCase):
    def test_run_job_restores_under_the_new_name_without_force(self):
        seen = []

        def fake_account(src, dest, link, user, overwrite, exists, should_stop, step, local=None):
            seen.append((user, exists, local))
            return {"files": 5, "dbs": 1, "archive_mb": 1}

        def whm(server, func, params=None):
            if func == "verify_new_username":
                return {"metadata": {"result": 1}}
            if server is DEST and func == "listaccts":
                accts = {USER: "brightsmilestudio.co"}
                if seen:
                    accts[seen[0][2]] = "brightsmilestudio.com"
                return {"data": {"acct": [{"user": u, "domain": d} for u, d in accts.items()]}}
            if func == "get_domain_info":
                d = {USER: "brightsmilestudio.co"} if server is DEST else {USER: "brightsmilestudio.com"}
                return {"data": {"domains": [{"user": u, "domain": x} for u, x in d.items()]}}
            raise AssertionError(func)
        rows = {}
        with patch.object(transfer_ssh, "connect_pair", return_value=(MagicMock(), MagicMock())), \
                patch.object(transfer_ssh, "fix_renamed_site", return_value="settings updated") as fixed, \
                patch.object(transfer_ssh, "clean_stale"), patch.object(transfer_ssh, "Link"), \
                patch.object(transfer_ssh, "transfer_account", side_effect=fake_account):
            transfer_ssh.run_job(SRC, DEST, [{"user": USER, "domain": "brightsmilestudio.com"}], True, whm,
                                 lambda *a: None, lambda r: rows.__setitem__(r["user"], dict(r)),
                                 lambda *a, **k: None, lambda d: None, lambda: False, lambda r, a: None)
        _user, exists, local = seen[0]
        self.assertFalse(exists)                 # so no --force onto the .co site
        self.assertNotEqual(local, USER)
        self.assertEqual(rows[USER]["status"], "SUCCESS")
        fixed.assert_called_once()
        self.assertIn("settings updated", rows[USER]["details"])

    def test_restorepkg_gets_newuser_and_never_force_when_renamed(self):
        class Client:
            def __init__(self, answers):
                self.answers, self.cmds = answers, []

            def answer(self, cmd):
                self.cmds.append(cmd)
                return next(((0, out) for frag, out in self.answers if frag in cmd), (0, ""))
        src = Client([("getent passwd", "/home/x\n"), ("du -sk", "HOME 1\nDBS 1\n"), ("df -Pk", "f 1 1 9999999 1% /"),
                      ("sha256sum", "abc f"), ("stat -c", "1024")])
        dest = Client([("getent passwd", "/home/x\n"), ("df -Pk", "f 1 1 9999999 1% /"), ("sha256sum", "abc f"),
                       ("tar -tzf", "DB %s_wp\nFILES 3\n" % USER),
                       ("find ", "FILES 9\nDB brightsmilestud1_wp\n")])
        inner = []

        def fake_detached(client, workdir, name, cmd, should_stop, on_tick=None, timeout=0):
            inner.append((name, cmd))
            return 0, "pkgacct completed"
        link = MagicMock(run_id="r1", ssh="ssh", src_host="1.1.1.1", problems=[])
        with patch.object(transfer_ssh, "run", side_effect=lambda c, cmd, t=600: c.answer(cmd)), \
                patch.object(transfer_ssh, "detached", side_effect=fake_detached):
            res = transfer_ssh.transfer_account(src, dest, link, USER, True, True, lambda: False, lambda m: None,
                                                "brightsmilestud1")
        restore = dict(inner)["restorepkg"]
        self.assertIn("--newuser brightsmilestud1", restore)
        self.assertNotIn("--force", restore)
        self.assertEqual(res["dbs"], 1)          # brightsmilestudi_wp came back as brightsmilestud1_wp

    def test_the_other_sites_database_is_never_taken_as_restored(self):
        dbs = {USER + "_wp"}                     # only the OTHER site's database is there
        self.assertFalse(transfer_ssh._restored_db(USER + "_wp", USER, "brightsmilestud1", dbs))
        self.assertTrue(transfer_ssh._restored_db(USER + "_wp", USER, "brightsmilestud1", dbs | {"brightsmilestud1_wp"}))
        self.assertFalse(transfer_ssh._restored_db("brightsm_wp", USER, "brightsmilestud1", {"brightsm_wp"}))
        self.assertTrue(transfer_ssh._restored_db("legacydb", USER, "brightsmilestud1", {"legacydb"}))


if __name__ == "__main__":
    unittest.main()
