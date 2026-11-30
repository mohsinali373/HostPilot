"""WordPress packages belong to the tool they were uploaded in (WP Migration or WP Rebuild) and leave once a
task with them ends; server-to-server links close after 5 idle minutes.
Run: venv/Scripts/python.exe -m unittest test_wp_package_tools
"""
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("LICENCE_MONITOR", "0")
import transfer_engine  # noqa: E402
import web_app  # noqa: E402
import wp_server_migrate  # noqa: E402

ALICE = {"username": "alice", "role": "user"}


class PackagesPerTool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.core = os.path.join(self.tmp.name, "_wordpress")
        os.makedirs(self.core)
        self.names = {"mig": "alice_111111_wp.zip", "reb": "alice_222222_wp.zip", "old": "alice_333333_wp.zip"}
        for name in self.names.values():
            open(os.path.join(self.core, name), "wb").close()
        owners = os.path.join(self.core, ".owners.json")
        with open(owners, "w", encoding="utf-8") as f:
            json.dump({n: "alice" for n in self.names.values()}, f)
        for p in (patch.object(web_app, "WPMIG_CORE_DIR", self.core), patch.object(web_app, "WPMIG_PKG_OWNERS", owners),
                  patch.object(web_app, "WPMIG_PKG_TOOLS", os.path.join(self.core, ".tools.json"))):
            p.start()
            self.addCleanup(p.stop)
        web_app._pkg_tool_set(self.names["mig"], "wp_migrate")
        web_app._pkg_tool_set(self.names["reb"], "wp_rebuild")      # "old" was uploaded before tools were recorded

    def test_each_tool_lists_only_its_own_uploads(self):
        self.assertEqual(web_app._pkg_user_zips(ALICE, "wp_migrate"), [self.names["mig"], self.names["old"]])
        self.assertEqual(web_app._pkg_user_zips(ALICE, "wp_rebuild"), [self.names["reb"], self.names["old"]])

    def test_a_package_of_the_other_tool_cannot_be_used(self):
        self.assertFalse(web_app._pkg_allowed(self.names["reb"], ALICE, tool="wp_migrate"))
        self.assertTrue(web_app._pkg_allowed(self.names["mig"], ALICE, tool="wp_migrate"))

    def run_job(self, name, others=()):
        job = {"id": "j1", "wp_zip": name, "status": "failed", "logs": []}
        jobs = {"j1": job, **{o["id"]: o for o in others}}
        with patch.object(web_app, "JOBS", jobs), patch.object(web_app, "job_log"), \
                patch.object(web_app, "_pkg_drop_remote_copies") as remote, \
                patch.object(web_app.threading, "Thread") as thread:
            web_app._wpmig_drop_package(job, {"wp_zip_path": os.path.join(self.core, name), "owner": "alice"})
        return remote, thread

    def test_package_is_removed_when_the_task_ends_even_after_a_failure(self):
        name = self.names["mig"]
        _remote, thread = self.run_job(name)
        self.assertFalse(os.path.exists(os.path.join(self.core, name)))
        self.assertNotIn(name, web_app._pkg_owners_read())
        self.assertNotIn(name, web_app._pkg_tools_read())
        self.assertTrue(thread.called)          # the copy a failed run left on the servers goes too

    def test_package_stays_while_another_running_task_uses_it(self):
        name = self.names["mig"]
        self.run_job(name, others=[{"id": "j2", "status": "running", "wp_zip": name}])
        self.assertTrue(os.path.exists(os.path.join(self.core, name)))


class IdleLinks(unittest.TestCase):
    def test_idle_limits_are_five_minutes(self):
        self.assertEqual(wp_server_migrate.SESSION_IDLE, 300)
        self.assertEqual(transfer_engine.LINK_TTL, 300)

    def test_migration_link_closes_after_five_idle_minutes_but_not_while_a_run_holds_it(self):
        src, dest = {"host": "1.1.1.1"}, {"host": "2.2.2.2"}
        key = wp_server_migrate._session_key(src, dest)
        old = time.time() - 301
        with patch.object(wp_server_migrate, "_close"), patch.object(wp_server_migrate, "ON_LINK", None), \
                patch.dict(wp_server_migrate._SESSIONS, {}, clear=True):
            wp_server_migrate._SESSIONS[key] = {"holders": {"user:alice": old, "job:j1": old}}
            wp_server_migrate.expire_sessions()
            self.assertEqual(list(wp_server_migrate._SESSIONS[key]["holders"]), ["job:j1"])
            wp_server_migrate._SESSIONS[key]["holders"] = {"user:alice": old}
            self.assertEqual(wp_server_migrate.expire_sessions(), [key])
            self.assertNotIn(key, wp_server_migrate._SESSIONS)

    def test_recent_work_keeps_the_link(self):
        src, dest = {"host": "1.1.1.1"}, {"host": "2.2.2.2"}
        key = wp_server_migrate._session_key(src, dest)
        with patch.object(wp_server_migrate, "_close"), patch.object(wp_server_migrate, "ON_LINK", None), \
                patch.dict(wp_server_migrate._SESSIONS, {}, clear=True):
            wp_server_migrate._SESSIONS[key] = {"holders": {"user:alice": time.time() - 301}}
            wp_server_migrate.touch_session(src, dest, "user:alice")
            self.assertEqual(wp_server_migrate.expire_sessions(), [])


if __name__ == "__main__":
    unittest.main()
