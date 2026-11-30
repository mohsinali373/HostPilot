"""Server Terminal tests: screen-text cleaning, command capture from the prompt marker, session limits and idle
close, routes (access, ownership, logging) and the session log. No network: SSH is replaced by a fake.
Run: venv/Scripts/python.exe -m unittest test_terminal
"""
import base64
import functools
import os
import queue
import shutil
import subprocess
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask, jsonify

import term_engine as te
import term_routes
import term_store as ts


def mark(cmd, exit_code=0, n=1):
    return "\x1b]777;suite;%d;%d;%s\x07" % (exit_code, n, base64.b64encode(cmd.encode()).decode())


class FakeChan:
    def __init__(self):
        self.inbox, self.sent, self.size, self.closed, self.ran = queue.Queue(), [], None, False, ""

    def get_pty(self, term, width, height): self.size = (width, height)
    def exec_command(self, cmd): self.ran = cmd
    def recv(self, n): return self.inbox.get()
    def sendall(self, data): self.sent.append(data)
    def resize_pty(self, width, height): self.size = (width, height)

    def close(self):
        self.closed = True
        self.inbox.put(b"")


class FakeStream:
    def __init__(self):
        self.text, self.channel = "", self

    def write(self, t): self.text += t
    def shutdown_write(self): pass
    def recv_exit_status(self): return 0


class FakeTransport:
    def __init__(self, chan): self.chan, self.keepalive = chan, None
    def set_keepalive(self, n): self.keepalive = n
    def open_session(self): return self.chan


class FakeClient:
    def __init__(self):
        self.chan, self.rc, self.closed, self.rc_cmd = FakeChan(), FakeStream(), False, ""

    def exec_command(self, cmd, timeout=None):
        self.rc_cmd = cmd
        return self.rc, self.rc, self.rc

    def get_transport(self): return FakeTransport(self.chan)
    def close(self): self.closed = True


def wait_for(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


SERVER = {"id": "whm_1", "name": "Main Server", "host": "203.0.113.7", "ssh_enabled": True, "ssh_priv_key": "KEY", "ssh_port": 22}


class Text(unittest.TestCase):
    def test_plain_removes_colours_and_applies_carriage_returns(self):
        self.assertEqual(te.plain("\x1b[1;32mok\x1b[0m\r\nline\rLINE\nab\bc"), "ok\nLINE\nac")

    def test_command_output_drops_banner_and_prompt_line(self):
        seg = "Last login: today\r\n[root@kids ~]# ls -la /tmp\r\nfile1\r\nfile2\r\n"
        self.assertEqual(te.command_output(seg, "ls -la /tmp"), "file1\nfile2")

    def test_command_output_without_echo_drops_first_line(self):
        self.assertEqual(te.command_output("[root@x ~]# \r\nhello\r\n", "something else"), "hello")


class Capture(unittest.TestCase):
    def setUp(self):
        self.logged = []
        self.client = FakeClient()
        self.s = te.Session("alice", "user", SERVER, on_command=lambda s, c, e, o: self.logged.append((c, e, o)))
        self.s.start(100, 30, client=self.client)
        self.addCleanup(self.s.close)

    def test_rc_file_is_written_and_shell_started_with_it(self):
        self.assertIn("cat > ~/.suite_term_rc", self.client.rc_cmd)
        self.assertIn("PROMPT_COMMAND", self.client.rc.text)
        self.assertEqual(self.client.chan.ran, te.SHELL_COMMAND)
        self.assertEqual(self.client.chan.size, (100, 30))

    def test_marker_is_hidden_and_command_logged_with_output(self):
        self.client.chan.inbox.put(b"[root@kids ~]# uptime\r\n 10:00 up 3 days\r\n")
        self.client.chan.inbox.put(mark("uptime", 0, 7).encode() + b"[root@kids ~]# ")
        self.assertTrue(wait_for(lambda: self.logged))
        self.assertEqual(self.logged[0], ("uptime", 0, " 10:00 up 3 days"))
        out = self.s.read(0, wait=0)["data"]
        self.assertNotIn("777;suite", out)
        self.assertIn("up 3 days", out)
        self.assertTrue(out.endswith("[root@kids ~]# "))

    def test_marker_split_across_reads_and_exit_code(self):
        m = mark("false", 1, 9).encode()
        self.client.chan.inbox.put(b"# false\r\n" + m[:9])
        self.client.chan.inbox.put(m[9:] + b"# ")
        self.assertTrue(wait_for(lambda: self.logged))
        self.assertEqual(self.logged[0][:2], ("false", 1))
        self.assertNotIn("\x1b]777", self.s.read(0, wait=0)["data"])

    def test_utf8_split_across_reads(self):
        data = "héllo ✓\r\n".encode()
        self.client.chan.inbox.put(data[:2])
        self.client.chan.inbox.put(data[2:])
        self.assertTrue(wait_for(lambda: "✓" in self.s.read(0, wait=0)["data"]))

    def test_read_waits_for_output_and_reports_close(self):
        r = self.s.read(0, wait=0.05)
        self.assertEqual((r["data"], r["closed"]), ("", False))
        self.client.chan.inbox.put(b"x")
        r = self.s.read(0, wait=1)
        self.assertEqual(r["data"], "x")
        self.s.close("Closed by the user.")
        r = self.s.read(r["next"], wait=1)
        self.assertTrue(r["closed"])
        self.assertTrue(self.client.closed)

    def test_write_and_resize(self):
        self.s.write("ls\r")
        self.s.resize(1000, 2)
        self.assertEqual(self.client.chan.sent, [b"ls\r"])
        self.assertEqual(self.client.chan.size, (500, 5))
        with self.assertRaises(te.TermError):
            self.s.write("x" * (te.INPUT_LIMIT + 1))


@unittest.skipUnless(shutil.which("bash"), "bash is needed for the real shell test")
class RealBash(unittest.TestCase):
    def test_rc_marks_only_commands_typed_in_this_session(self):
        with tempfile.TemporaryDirectory() as d:
            rc, hist = Path(d) / "rc", Path(d) / "hist"
            rc.write_text(te.RC_SCRIPT, newline="\n")
            hist.write_text("old-command-from-history\n", newline="\n")
            env = dict(os.environ, HOME=d, HISTFILE=str(hist))
            out = subprocess.run(["bash", "--rcfile", str(rc), "-i"], input="echo hi\nfalse\nexit\n", env=env,
                                 capture_output=True, text=True, timeout=30)
            marks = te.MARK_RE.findall(out.stdout + out.stderr)
        got = [(int(ec), base64.b64decode(c).decode().strip()) for ec, _n, c in marks]
        self.assertEqual(got, [(0, "echo hi"), (1, "false")])


class Limits(unittest.TestCase):
    def test_no_per_user_limit_only_app_cap_and_idle_close(self):
        m = te.Manager()
        m._start_reaper = lambda: None
        opened = [m.open("bob", "user", SERVER, 80, 24, client=FakeClient()) for _ in range(8)]   # more than the old 5
        other = m.open("carol", "user", SERVER, 80, 24, client=FakeClient())
        with self.assertRaises(LookupError):
            m.get(opened[0].id, "carol")
        with patch.object(te, "MAX_TOTAL", 9):
            with self.assertRaises(te.TermError):
                m.open("bob", "user", SERVER, 80, 24, client=FakeClient())
        opened[0].seen -= te.IDLE_SECONDS + 1
        m.reap()
        self.assertTrue(opened[0].closed)
        self.assertFalse(opened[1].closed)
        for s in opened + [other]:
            s.close()

    def test_connect_explains_missing_ssh(self):
        with self.assertRaises(te.TermError) as e:
            te.connect(dict(SERVER, ssh_enabled=False))
        self.assertIn("SSH is not turned on", str(e.exception))
        with self.assertRaises(te.TermError):
            te.connect(dict(SERVER, ssh_priv_key=""))


class Routes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p = patch.object(ts, "DB_PATH", Path(self.tmp.name) / "t.sqlite")
        p.start()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(p.stop)
        self.user = {"username": "alice", "role": "user", "tools": ["terminal"]}
        self.audits, self.logs, self.clients = [], [], []

        def tool_required(tool):
            def deco(fn):
                @functools.wraps(fn)
                def wrap(*a, **k):
                    if self.user["role"] == "admin" or tool in self.user["tools"]:
                        return fn(*a, **k)
                    return jsonify(ok=False, error="No access."), 403
                return wrap
            return deco

        def fake_connect(server):
            c = FakeClient()
            self.clients.append(c)
            return c

        cp = patch.object(te, "connect", fake_connect)
        cp.start()
        self.addCleanup(cp.stop)
        self.mgr = te.Manager()
        self.mgr._start_reaper = lambda: None
        app = Flask(__name__)
        app.secret_key = "t"
        servers = [SERVER, {"id": "whm_2", "name": "No SSH", "host": "203.0.113.8", "ssh_enabled": False},
                   dict(SERVER, id="whm_3", name="Not active", host="203.0.113.9")]
        self.active = ["whm_1", "whm_2"]
        term_routes.register(app, lambda: servers, lambda: self.user, tool_required,
                             lambda *a: self.audits.append(a), lambda *a: self.logs.append(a), manager=self.mgr,
                             get_active_ids=lambda: self.active)
        self.c = app.test_client()
        self.addCleanup(lambda: [s.close() for s in list(self.mgr.sessions.values())])
        ts.set_default_password("default-pass-1")
        self.unlock()

    def unlock(self, password="default-pass-1"):
        r = self.c.post("/api/term/unlock", json={"password": password})
        if r.status_code == 200:
            self.c.environ_base["HTTP_X_TERM_KEY"] = r.get_json()["key"]
        return r

    def open(self):
        r = self.c.post("/api/term/open", json={"server_id": "whm_1", "cols": 90, "rows": 25})
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()["session"]["id"]

    def test_only_active_ssh_ready_servers_are_listed_and_opened(self):
        d = self.c.get("/api/term/servers").get_json()
        self.assertEqual([r["id"] for r in d["servers"]], ["whm_1"])
        self.assertEqual({h["name"]: h["why"] for h in d["hidden"]},
                         {"No SSH": "SSH is off (WHM Server Settings)", "Not active": "not active in your Working Servers"})
        self.assertNotIn("KEY", self.c.get("/api/term/servers").get_data(as_text=True))
        r = self.c.post("/api/term/open", json={"server_id": "whm_3"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("not active", r.get_json()["error"])
        self.active = ["whm_1", "whm_3"]
        self.assertEqual([r["id"] for r in self.c.get("/api/term/servers").get_json()["servers"]], ["whm_1", "whm_3"])

    def test_same_server_many_times(self):
        ids = {self.open() for _ in range(7)}
        self.assertEqual(len(ids), 7)
        self.assertEqual(len(self.c.get("/api/term/sessions").get_json()["sessions"]), 7)

    def test_settings_are_per_user_and_checked(self):
        d = self.c.get("/api/term/prefs").get_json()
        self.assertEqual(d["prefs"]["shortcuts"]["copy"], "Ctrl+Shift+C")
        self.assertIn("duplicate", [a["id"] for a in d["actions"]])
        r = self.c.post("/api/term/prefs", json={"font_size": 18, "shortcuts": {"copy": "Alt+C", "paste": ""}}).get_json()
        self.assertEqual((r["prefs"]["font_size"], r["prefs"]["shortcuts"]["copy"], r["prefs"]["shortcuts"]["paste"]), (18, "Alt+C", ""))
        self.assertEqual(self.c.get("/api/term/prefs").get_json()["prefs"]["shortcuts"]["copy"], "Alt+C")
        self.assertEqual(self.c.post("/api/term/prefs", json={"shortcuts": {"copy": "C"}}).status_code, 400)
        self.assertEqual(self.c.post("/api/term/prefs", json={"shortcuts": {"copy": "Ctrl+Shift+V"}}).status_code, 400)
        self.user = {"username": "bob", "role": "user", "tools": ["terminal"]}
        self.assertEqual(self.c.get("/api/term/prefs").get_json()["prefs"]["shortcuts"]["copy"], "Ctrl+Shift+C")

    def test_locked_without_key_and_wrong_password(self):
        self.c.environ_base.pop("HTTP_X_TERM_KEY")
        r = self.c.get("/api/term/servers")
        self.assertEqual((r.status_code, r.get_json()["locked"]), (423, True))
        self.assertEqual(self.c.post("/api/term/open", json={"server_id": "whm_1"}).status_code, 423)
        self.assertEqual(self.unlock("wrong-pass").status_code, 403)
        self.assertEqual(self.audits[-1][:2], ("terminal", "unlock failed"))
        self.assertEqual(self.unlock().status_code, 200)
        self.assertEqual(self.c.get("/api/term/servers").status_code, 200)

    def test_five_wrong_passwords_lock_the_user_out(self):
        for _ in range(ts.MAX_FAILS):
            self.unlock("wrong-pass")
        r = self.unlock()                          # even the right one is refused while locked out
        self.assertEqual(r.status_code, 423)
        self.assertIn("Too many wrong passwords", r.get_json()["error"])
        self.assertTrue(ts.lock_state("alice")["locked_until"])

    def test_key_is_per_user_and_relock_ends_it(self):
        self.user = {"username": "bob", "role": "user", "tools": ["terminal"]}
        self.assertEqual(self.c.get("/api/term/servers").status_code, 423)        # alice's key does not open bob's
        self.user = {"username": "alice", "role": "user", "tools": ["terminal"]}
        self.assertEqual(self.c.get("/api/term/servers").status_code, 200)
        self.c.post("/api/term/relock", json={})
        self.assertEqual(self.c.get("/api/term/servers").status_code, 423)

    def test_own_password_default_and_admin_reset(self):
        r = self.c.post("/api/term/password", json={"current": "nope-nope", "new": "alice-pass-1"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.c.post("/api/term/password", json={"current": "default-pass-1", "new": "short"}).status_code, 400)
        r = self.c.post("/api/term/password", json={"current": "default-pass-1", "new": "alice-pass-1"})
        self.assertTrue(r.get_json()["ok"])
        self.c.environ_base["HTTP_X_TERM_KEY"] = r.get_json()["key"]
        self.assertEqual(self.unlock("default-pass-1").status_code, 403)          # her own one now
        self.assertEqual(self.unlock("alice-pass-1").status_code, 200)
        self.assertEqual(self.c.post("/api/term/password/reset", json={"username": "alice"}).status_code, 403)  # not admin
        self.user = {"username": "boss", "role": "admin", "tools": []}
        self.assertEqual(self.c.post("/api/term/password/default", json={"current": "x", "new": "new-default-9"}).status_code, 403)
        self.assertTrue(self.c.post("/api/term/password/default", json={"current": "default-pass-1", "new": "new-default-9"}).get_json()["ok"])
        self.assertTrue(self.c.post("/api/term/password/reset", json={"username": "alice"}).get_json()["ok"])
        self.user = {"username": "alice", "role": "user", "tools": ["terminal"]}
        self.assertEqual(self.unlock("alice-pass-1").status_code, 403)
        self.assertEqual(self.unlock("new-default-9").status_code, 200)

    def test_admin_sets_a_users_terminal_password(self):
        r = self.c.post("/api/term/password/set", json={"username": "alice", "password": "self-made-1"})
        self.assertEqual(r.status_code, 403)                                        # users cannot set it
        self.user = {"username": "boss", "role": "admin", "tools": []}
        self.assertEqual(self.c.post("/api/term/password/set", json={"username": "alice", "password": "short"}).status_code, 400)
        self.assertTrue(self.c.post("/api/term/password/set", json={"username": "alice", "password": "given-by-admin"}).get_json()["ok"])
        self.user = {"username": "alice", "role": "user", "tools": ["terminal"]}
        self.assertEqual(self.c.get("/api/term/servers").status_code, 423)          # her old unlock ended
        self.assertEqual(self.unlock("given-by-admin").status_code, 200)

    def test_forgot_needs_admin_and_login_password(self):
        self.assertEqual(self.c.post("/api/term/password/forgot", json={"login_password": "x", "new": "brand-new-1"}).status_code, 403)
        self.assertEqual(term_routes.KEY_IDLE_SECONDS, 600)

    def test_passwords_are_stored_hashed(self):
        with ts.db() as c:
            stored = c.execute("SELECT value FROM term_meta WHERE key='default_hash'").fetchone()[0]
        self.assertNotIn("default-pass-1", stored)
        self.assertTrue(stored.startswith("pbkdf2$"))

    def test_typing_reply_brings_the_echo_and_keeps_order(self):
        sid = self.open()
        chan = self.clients[0].chan
        chan.inbox.put(b"prompt$ ")
        self.assertTrue(wait_for(lambda: self.c.get("/api/term/%s/read?since=0&wait=0" % sid).get_json()["next"] == 8))
        self.c.post("/api/term/%s/write" % sid, json={"data": "b", "seq": 1})        # arrives first, waits for seq 0
        self.assertEqual(chan.sent, [])
        threading.Timer(0.03, lambda: chan.inbox.put(b"ab")).start()
        r = self.c.post("/api/term/%s/write" % sid, json={"data": "a", "seq": 0, "since": 8}).get_json()
        self.assertEqual(chan.sent, [b"a", b"b"])
        self.assertEqual((r["start"], r["data"], r["next"]), (8, "ab", 10))
        self.c.post("/api/term/%s/write" % sid, json={"data": "a", "seq": 0})        # a retried request is ignored
        self.assertEqual(chan.sent, [b"a", b"b"])
        self.assertEqual(self.c.get("/api/term/sessions").get_json()["sessions"][0]["seq"], 2)

    def test_needs_the_terminal_tool(self):
        self.user = {"username": "dave", "role": "user", "tools": ["ssl"]}
        self.assertEqual(self.c.get("/api/term/servers").status_code, 403)
        self.assertEqual(self.c.post("/api/term/open", json={"server_id": "whm_1"}).status_code, 403)

    def test_open_run_command_is_logged_and_session_log_shows_output(self):
        sid = self.open()
        opened = [a for a in self.audits if a[1] == "open terminal"]
        self.assertEqual(len(opened), 1)
        self.assertIn("[ref term:%s]" % sid, opened[0][2])
        self.assertTrue(self.c.post("/api/term/%s/write" % sid, json={"data": "whoami\r"}).get_json()["ok"])
        chan = self.clients[0].chan
        self.assertEqual(chan.sent, [b"whoami\r"])
        chan.inbox.put(b"[root@s ~]# whoami\r\nroot\r\n" + mark("whoami", 0, 3).encode() + b"[root@s ~]# ")
        self.assertTrue(wait_for(lambda: self.logs))
        user, role, tool, action, detail = self.logs[0]
        self.assertEqual((user, tool, action), ("alice", "terminal", "command"))
        self.assertRegex(detail, r"^Main Server: whoami \(exit 0\) \[ref term:%s-\d+\]$" % sid)
        r = self.c.get("/api/term/%s/read?since=0&wait=0" % sid).get_json()
        self.assertIn("root", r["data"])
        log = self.c.get("/api/term/log/%s" % sid).get_json()
        self.assertEqual([(c["command"], c["exit_code"], c["output"]) for c in log["commands"]], [("whoami", 0, "root")])
        self.assertEqual(log["session"]["server_name"], "Main Server")
        self.assertTrue(self.c.post("/api/term/%s/close" % sid, json={}).get_json()["ok"])
        self.assertEqual(self.logs[-1][3], "close terminal")
        self.assertIn("1 command(s)", self.logs[-1][4])
        self.assertIsNotNone(ts.session(sid)["closed_at"])

    def test_other_users_cannot_use_or_read_a_session(self):
        sid = self.open()
        self.user = {"username": "eve", "role": "user", "tools": ["terminal"]}
        self.assertEqual(self.c.post("/api/term/%s/write" % sid, json={"data": "x"}).status_code, 423)   # not unlocked
        self.unlock()
        self.assertEqual(self.c.post("/api/term/%s/write" % sid, json={"data": "x"}).status_code, 404)
        self.assertEqual(self.c.get("/api/term/%s/read?wait=0" % sid).status_code, 404)
        self.assertEqual(self.c.get("/api/term/log/%s" % sid).status_code, 404)
        self.assertEqual(self.c.get("/api/term/sessions").get_json()["sessions"], [])
        self.user = {"username": "boss", "role": "admin", "tools": []}
        self.assertTrue(self.c.get("/api/term/log/%s" % sid).get_json()["ok"])     # admins read every session log
        self.unlock()
        self.assertEqual(self.c.post("/api/term/%s/write" % sid, json={"data": "x"}).status_code, 404)   # but not type in it

    def test_bad_input(self):
        self.assertEqual(self.c.post("/api/term/open", json={"server_id": "nope"}).status_code, 400)
        sid = self.open()
        self.assertEqual(self.c.post("/api/term/%s/write" % sid, json={"data": 5}).status_code, 400)
        self.assertEqual(self.c.post("/api/term/%s/resize" % sid, json={"cols": "x"}).status_code, 400)

    def test_ssh_failure_is_reported(self):
        with patch.object(te, "connect", side_effect=te.TermError("SSH timed out (203.0.113.7:22)")):
            r = self.c.post("/api/term/open", json={"server_id": "whm_1"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("timed out", r.get_json()["error"])

    def test_restart_closes_open_sessions_in_the_log(self):
        sid = self.open()
        self.assertEqual(ts.close_all_open("Closed: the app was restarted."), 1)
        self.assertEqual(ts.session(sid)["close_reason"], "Closed: the app was restarted.")

    def test_long_output_is_clipped(self):
        text, cut = ts.clip("a" * (ts.OUTPUT_LIMIT + 50))
        self.assertTrue(cut)
        self.assertIn("characters not kept", text)


if __name__ == "__main__":
    unittest.main()
