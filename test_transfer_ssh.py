"""Transfer over SSH (source cPanel down): when it is chosen, what each account ends as, and that the archives
and the one-run key are always cleaned up."""
import io
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

import transfer_engine
import transfer_ssh
import whm_fallback

SRC = {"id": "s", "name": "Src", "host": "1.1.1.1", "token": "t", "port": 2087, "ssh_enabled": True,
       "ssh_priv_key": "k", "ssh_port": 22}
DEST = {"id": "d", "name": "Dest", "host": "2.2.2.2", "token": "t", "port": 2087, "ssh_enabled": True,
        "ssh_priv_key": "k", "ssh_port": 22}
ACCTS = [{"user": "alpha", "domain": "alpha.test", "diskused": "10M"},
         {"user": "beta", "domain": "beta.test", "diskused": "20M"}]


def whm_factory(dest_users=(), dest_domains=None, src_domains=None):
    dest_domains = dest_domains or {}
    src_domains = src_domains or {"alpha": ["alpha.test"], "beta": ["beta.test"]}

    def whm(server, func, params=None):
        if func == "verify_new_username":
            return {"metadata": {"result": 1}}
        if server is DEST and func == "listaccts":
            return {"data": {"acct": [{"user": u, "domain": f"{u}.test", "diskused": "9M"} for u in dest_users]}}
        if server is DEST and func == "get_domain_info":
            return {"data": {"domains": [{"user": u, "domain": d} for d, u in dest_domains.items()]}}
        if server is SRC and func == "get_domain_info":
            return {"data": {"domains": [{"user": u, "domain": d} for u, ds in src_domains.items() for d in ds]}}
        raise AssertionError(func)
    return whm


class RunJobTests(unittest.TestCase):
    def setUp(self):
        self.rows, self.done, self.logs, self.success = {}, [], [], []
        self.src, self.dest = MagicMock(), MagicMock()
        self.link = MagicMock()
        self.calls = []
        patches = [patch.object(transfer_ssh, "connect_pair", return_value=(self.src, self.dest)),
                   patch.object(transfer_ssh, "clean_stale"),
                   patch.object(transfer_ssh, "Link", return_value=self.link)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def go(self, accounts=ACCTS, overwrite=False, account_result=None, stop=lambda: False, whm=None, restored=True):
        def fake_account(src, dest, link, user, overwrite_, exists, should_stop, step, local=None):
            self.calls.append((user, overwrite_, exists))
            step("Backing up on the source (cPanel pkgacct)...")
            if account_result:
                return account_result(user)
            return {"files": 10, "dbs": 1, "archive_mb": 5}
        base = whm or whm_factory()

        def whm_after(server, func, params=None):
            if server is DEST and func == "listaccts" and self.calls and restored:
                users = [c[0] for c in self.calls]
                return {"data": {"acct": [{"user": u, "domain": f"{u}.test", "diskused": "9M"} for u in users]}}
            return base(server, func, params)
        with patch.object(transfer_ssh, "transfer_account", side_effect=fake_account):
            return transfer_ssh.run_job(SRC, DEST, accounts, overwrite, whm_after,
                                        lambda m, l="INFO": self.logs.append((l, m)),
                                        lambda r: self.rows.__setitem__(r["user"], dict(r)),
                                        lambda *a, **k: None, self.done.append, stop,
                                        lambda row, acct: self.success.append(row["user"]))

    def test_all_accounts_transferred_verified_and_key_removed(self):
        res = self.go()
        self.assertEqual(res["success"], 2)
        self.assertEqual({r["status"] for r in self.rows.values()}, {"SUCCESS"})
        self.assertIn("Verified over SSH", self.rows["alpha"]["details"])
        self.assertEqual(self.success, ["alpha", "beta"])
        self.assertEqual(sorted(self.done), ["alpha.test", "beta.test"])
        self.link.close.assert_called_once()
        self.src.close.assert_called_once()
        self.dest.close.assert_called_once()

    def test_existing_account_is_skipped_without_overwrite_and_forced_with_it(self):
        self.go(whm=whm_factory(dest_users=["alpha"]))
        self.assertEqual(self.rows["alpha"]["status"], "SKIPPED")
        self.assertEqual([c[0] for c in self.calls], ["beta"])
        self.calls.clear()
        self.go(overwrite=True, whm=whm_factory(dest_users=["alpha"]))
        self.assertIn(("alpha", True, True), self.calls)

    def test_domain_owned_by_another_account_on_destination_is_not_touched(self):
        self.go(whm=whm_factory(dest_domains={"alpha.test": "someoneelse"}))
        self.assertEqual(self.rows["alpha"]["status"], "FAILED")
        self.assertIn("someoneelse", self.rows["alpha"]["details"])
        self.assertEqual([c[0] for c in self.calls], ["beta"])

    def test_one_failure_does_not_stop_the_others(self):
        def result(user):
            if user == "alpha":
                raise transfer_ssh.XferError("Backup on the source failed")
            return {"files": 1, "dbs": 0, "archive_mb": 1}
        res = self.go(account_result=result)
        self.assertEqual(self.rows["alpha"]["status"], "FAILED")
        self.assertEqual(self.rows["beta"]["status"], "SUCCESS")
        self.assertEqual((res["success"], res["failed"]), (1, 1))
        self.link.close.assert_called_once()

    def test_restore_not_listed_by_destination_whm_is_a_failure(self):
        self.go(restored=False)
        self.assertEqual(self.rows["alpha"]["status"], "FAILED")
        self.assertIn("does not list", self.rows["alpha"]["details"])

    def test_stop_marks_current_and_remaining_stopped(self):
        def result(user):
            raise transfer_ssh.Stopped()
        res = self.go(account_result=result)
        self.assertEqual((res["stopped"], res["failed"]), (2, 0))
        self.assertIn("2 stopped", res["summary"])
        self.assertEqual(self.rows["alpha"]["status"], "STOPPED")
        self.assertEqual(self.rows["beta"]["status"], "STOPPED")
        self.assertEqual(len(self.calls), 1)
        self.link.close.assert_called_once()

    def test_setup_failure_fails_every_row_and_closes_connections(self):
        transfer_ssh.Link.side_effect = transfer_ssh.XferError("allow the one-run key on the source failed")
        self.go()
        self.assertEqual({r["status"] for r in self.rows.values()}, {"FAILED"})
        self.assertEqual(self.calls, [])
        self.src.close.assert_called_once()

    def test_unreachable_server_fails_every_row(self):
        with patch.object(transfer_ssh, "connect_pair", side_effect=transfer_ssh.XferError("source unreachable")):
            res = self.go()
        self.assertFalse(res["ok"])
        self.assertEqual({r["status"] for r in self.rows.values()}, {"FAILED"})


class FakeClient:
    """Answers transfer_ssh.run() by the first matching command fragment."""

    def __init__(self, answers):
        self.answers, self.cmds = answers, []

    def answer(self, cmd):
        self.cmds.append(cmd)
        for frag, out in self.answers:
            if frag in cmd:
                return out if isinstance(out, tuple) else (0, out)
        return 0, ""


class TransferAccountTests(unittest.TestCase):
    def run_account(self, src_answers, dest_answers, overwrite=False, exists=False, pkg=(0, "pkgacct completed")):
        self.src, self.dest = FakeClient(src_answers), FakeClient(dest_answers)
        link = MagicMock(run_id="r1", ssh="ssh -i k", src_host="1.1.1.1", problems=[])
        self.detached = []

        def fake_detached(client, workdir, name, inner, should_stop, on_tick=None, timeout=0):
            self.detached.append((name, inner))
            return pkg if name == "pkgacct" else (0, "Success")
        with patch.object(transfer_ssh, "run", side_effect=lambda c, cmd, t=600: c.answer(cmd)), \
                patch.object(transfer_ssh, "detached", side_effect=fake_detached):
            return transfer_ssh.transfer_account(self.src, self.dest, link, "alpha", overwrite, exists,
                                                 lambda: False, lambda m: None)

    SRC_OK = [("getent passwd", "/home/alpha\n"), ("du -sk", "HOME 100\nDBS 2048\n"),
              ("df -Pk", "fs 1 1 99999999 1% /"), ("sha256sum", "abc  f"), ("stat -c", "5242880")]
    DEST_OK = [("getent passwd", "/home/alpha\n"), ("df -Pk", "fs 1 1 99999999 1% /"), ("sha256sum", "abc  f"),
               ("tar -tzf", "DB alpha_wp\nFILES 10\n"), ("find /home/alpha", "FILES 12\nDB alpha_wp\nDB mysql\n")]

    def test_success_counts_and_archives_removed_on_both(self):
        res = self.run_account(self.SRC_OK, self.DEST_OK)
        self.assertEqual(res, {"files": 12, "dbs": 1, "archive_mb": 5})
        self.assertTrue(any(c.startswith("rm -rf /root/.suite_xfer/r1-alpha") for c in self.src.cmds))
        self.assertTrue(any(c.startswith("rm -rf /root/.suite_xfer/r1-alpha") for c in self.dest.cmds))
        self.assertNotIn("--force", self.detached[-1][1])

    def test_force_only_when_overwriting_an_existing_account(self):
        self.run_account(self.SRC_OK, self.DEST_OK, overwrite=True, exists=True)
        self.assertIn("--force", self.detached[-1][1])

    def test_missing_database_after_restore_fails(self):
        dest = [a for a in self.DEST_OK if a[0] != "find /home/alpha"] + [("find /home/alpha", "FILES 12\n")]
        with self.assertRaises(transfer_ssh.XferError) as ctx:
            self.run_account(self.SRC_OK, dest)
        self.assertIn("alpha_wp", str(ctx.exception))
        self.assertTrue(any(c.startswith("rm -rf") for c in self.dest.cmds))

    def test_copy_checksum_mismatch_fails_before_restore(self):
        dest = [("sha256sum", "zzz  f")] + self.DEST_OK
        with self.assertRaises(transfer_ssh.XferError):
            self.run_account(self.SRC_OK, dest)
        self.assertNotIn("restorepkg", [d[0] for d in self.detached])

    def test_backup_failure_and_low_space_stop_early(self):
        with self.assertRaises(transfer_ssh.XferError):
            self.run_account(self.SRC_OK, self.DEST_OK, pkg=(1, "error"))
        low = [("df -Pk", "fs 1 1 10 1% /")] + self.SRC_OK
        with self.assertRaises(transfer_ssh.XferError) as ctx:
            self.run_account(low, self.DEST_OK)
        self.assertIn("free space", str(ctx.exception))

    def test_stop_between_quick_steps_never_starts_the_restore(self):
        self.src, self.dest = FakeClient(self.SRC_OK), FakeClient(self.DEST_OK)
        link = MagicMock(run_id="r1", ssh="ssh -i k", src_host="1.1.1.1", problems=[])
        stop = {"now": False}
        started = []

        def instant(client, workdir, name, inner, should_stop, on_tick=None, timeout=0):
            transfer_ssh.check_stop(should_stop)
            started.append(name)
            stop["now"] = True                       # Stop pressed while this step ran; it finished first
            return 0, "pkgacct completed"
        with patch.object(transfer_ssh, "run", side_effect=lambda c, cmd, t=600: c.answer(cmd)), \
                patch.object(transfer_ssh, "detached", side_effect=instant):
            with self.assertRaises(transfer_ssh.Stopped):
                transfer_ssh.transfer_account(self.src, self.dest, link, "alpha", False, False,
                                              lambda: stop["now"], lambda m: None)
        self.assertEqual(started, ["pkgacct"])
        self.assertTrue(any(c.startswith("rm -rf") for c in self.dest.cmds))

    def test_detached_refuses_to_start_after_stop(self):
        client = MagicMock()
        with self.assertRaises(transfer_ssh.Stopped):
            transfer_ssh.detached(client, "/w", "restorepkg", "x", lambda: True)
        client.exec_command.assert_not_called()

    def test_empty_backup_listing_is_refused(self):
        dest = [("tar -tzf", "FILES 0\n")] + self.DEST_OK
        with self.assertRaises(transfer_ssh.XferError) as ctx:
            self.run_account(self.SRC_OK, dest)
        self.assertIn("incomplete", str(ctx.exception))
        self.assertNotIn("restorepkg", [d[0] for d in self.detached])

    def test_source_disk_filling_during_backup_aborts_it(self):
        self.src, self.dest = FakeClient(self.SRC_OK), FakeClient(self.DEST_OK)
        link = MagicMock(run_id="r1", ssh="ssh -i k", src_host="1.1.1.1", problems=[])
        free = {"kb": 99999999}

        def ticking(client, workdir, name, inner, should_stop, on_tick=None, timeout=0):
            free["kb"] = 100                      # the disk fills while pkgacct runs
            if on_tick:
                reason = on_tick()
                if reason:
                    raise transfer_ssh.XferError(reason)
            return 0, "pkgacct completed"
        with patch.object(transfer_ssh, "run", side_effect=lambda c, cmd, t=600: c.answer(cmd)),                 patch.object(transfer_ssh, "free_kb", side_effect=lambda c, p: free["kb"]),                 patch.object(transfer_ssh, "detached", side_effect=ticking):
            with self.assertRaises(transfer_ssh.XferError) as ctx:
                transfer_ssh.transfer_account(self.src, self.dest, link, "alpha", False, False, lambda: False,
                                              lambda m: None)
        self.assertIn("running out of disk space", str(ctx.exception))

    def test_cleanup_failure_is_reported_not_hidden(self):
        dead = MagicMock()
        dead.exec_command.side_effect = OSError("Socket is closed")
        with patch.object(transfer_ssh.term_engine, "connect", side_effect=transfer_ssh.term_engine.TermError("down")):
            why = transfer_ssh.cleanup(dead, SRC, "rm -rf /x")
        self.assertIn("down", why)

    def test_bad_account_name_is_refused(self):
        with self.assertRaises(transfer_ssh.XferError):
            transfer_ssh.transfer_account(None, None, MagicMock(run_id="r"), "a;rm -rf /", False, False,
                                          lambda: False, lambda m: None)


class ChoiceTests(unittest.TestCase):
    def test_source_down_goes_over_ssh_source_ok_does_not(self):
        accts = [{"user": "alpha", "domain": "alpha.test", "diskused": "1M", "suspended": False}]
        with patch.object(transfer_engine, "fetch_source_accounts", return_value=accts), \
                patch.object(whm_fallback, "whm_state", return_value=("down", "refused")), \
                patch.object(transfer_engine, "_transfer_over_ssh", return_value={"ok": True}) as ssh:
            transfer_engine.run_transfer_job(SRC, DEST, ["alpha"], log_cb=lambda *a: None)
        ssh.assert_called_once()
        with patch.object(transfer_engine, "fetch_source_accounts", return_value=accts), \
                patch.object(whm_fallback, "whm_state", return_value=("auth", "token")), \
                patch.object(transfer_engine, "_transfer_over_ssh") as ssh, \
                patch.object(transfer_engine, "_get_dest_key_name", return_value="id_rsa"), \
                patch.object(transfer_engine, "acquire_link", side_effect=RuntimeError("old path")):
            with self.assertRaises(RuntimeError):
                transfer_engine.run_transfer_job(SRC, DEST, ["alpha"], log_cb=lambda *a: None)
        ssh.assert_not_called()

    def test_destination_down_or_ssh_off_refuses_with_reason(self):
        with patch.object(whm_fallback, "whm_state", return_value=("down", "licence")):
            res = transfer_engine._transfer_over_ssh(SRC, DEST, ACCTS, "x", False, False, None, "custom",
                                                     lambda *a: None, None, None, None, None)
        self.assertIn("destination", res["error"])
        with patch.object(whm_fallback, "whm_state", return_value=("ok", "")):
            res = transfer_engine._transfer_over_ssh(SRC, dict(DEST, ssh_enabled=False), ACCTS, "x", False, False,
                                                     None, "custom", lambda *a: None, None, None, None, None)
        self.assertIn("SSH is not turned on", res["error"])
        with patch.object(whm_fallback, "whm_state", return_value=("ok", "")), \
                patch.object(transfer_ssh, "run_job", return_value={"ok": True}) as job:
            transfer_engine._transfer_over_ssh(SRC, DEST, ACCTS, "x", False, False, None, "live",
                                               lambda *a: None, None, None, None, None)
        job.assert_called_once()


class ConnectionTestTests(unittest.TestCase):
    def test_source_down_checks_the_ssh_route_instead_of_whm_keys(self):
        states = {"1.1.1.1": ("down", "refused"), "2.2.2.2": ("ok", "")}
        client = MagicMock()
        with patch.object(whm_fallback, "whm_state", side_effect=lambda h, t, p: states[h]), \
                patch.object(transfer_ssh, "connect_pair", return_value=(client, client)), \
                patch.object(transfer_engine, "acquire_link") as link:
            ok, msg = transfer_engine.test_transfer_connection(DEST, SRC)
        self.assertTrue(ok)
        self.assertIn("over SSH", msg)
        link.assert_not_called()
        states["2.2.2.2"] = ("down", "licence")
        with patch.object(whm_fallback, "whm_state", side_effect=lambda h, t, p: states[h]):
            ok, msg = transfer_engine.test_transfer_connection(DEST, SRC)
        self.assertFalse(ok)
        with patch.object(whm_fallback, "whm_state", side_effect=lambda h, t, p: ("down", "x")), \
                patch.object(transfer_ssh, "connect_pair", side_effect=transfer_ssh.XferError("no route")):
            states["2.2.2.2"] = ("ok", "")
            with patch.object(whm_fallback, "whm_state", side_effect=lambda h, t, p: states[h]):
                ok, msg = transfer_engine.test_transfer_connection(DEST, SRC)
        self.assertFalse(ok)
        self.assertIn("no route", msg)


class GateTests(unittest.TestCase):
    """The forced command of the one-run key (run with bash where this machine has it)."""

    def gate(self, command):
        import shutil
        import subprocess
        import tempfile
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("no bash here")
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, newline="\n") as handle:
            handle.write(transfer_ssh._gate_script("abc123"))
        proc = subprocess.run([bash, handle.name], env={"SSH_ORIGINAL_COMMAND": command, "PATH": "/usr/bin:/bin"},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        return proc.stderr

    def test_only_this_runs_archives_can_be_read(self):
        ok = "cat /root/.suite_xfer/abc123-alpha/cpmove-alpha.tar.gz"
        self.assertNotIn("refused", self.gate(ok))
        for bad in ("cat /etc/shadow", "cat /root/.suite_xfer/other1-alpha/cpmove-alpha.tar.gz", ok + "; id",
                    ok + "\nid", "sh -c id", "cat /root/.suite_xfer/abc123-alpha/../../etc/shadow",
                    "cat /root/.suite_xfer/abc123-alpha/cpmove-alpha.tar.gz /etc/shadow"):
            self.assertIn("refused", self.gate(bad), bad)


class WhmStateTests(unittest.TestCase):
    def state(self, behaviour):
        def opener(req, timeout=None, context=None):
            return behaviour()
        with patch.object(whm_fallback, "_original_urlopen", opener):
            return whm_fallback.whm_state("1.1.1.1", "t")[0]

    def test_states(self):
        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass
        self.assertEqual(self.state(lambda: R(b'{"metadata":{"result":1},"data":{"acct":[]}}')), "ok")
        self.assertEqual(self.state(lambda: R(b"<html>License File Expired</html>")), "down")

        def refused():
            raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
        self.assertEqual(self.state(refused), "down")

        def denied():
            raise urllib.error.HTTPError("u", 403, "x", {}, io.BytesIO(b'{"cpanelresult":{"error":"Access denied"}}'))
        self.assertEqual(self.state(denied), "auth")

        def slow():
            raise urllib.error.URLError(TimeoutError("timed out"))
        self.assertEqual(self.state(slow), "unknown")
        self.assertEqual(self.state(lambda: R(b"<html>Bad Gateway</html>")), "unknown")


if __name__ == "__main__":
    unittest.main()
