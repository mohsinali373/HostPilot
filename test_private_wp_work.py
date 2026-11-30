"""WP Migration / WP Rebuild: uploaded WordPress packages and runs are private to their user, admins included."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("LICENCE_MONITOR", "0")
import web_app  # noqa: E402


class PrivateWordPressWork(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.core = os.path.join(self.tmp.name, "_wordpress")
        os.makedirs(self.core)
        for name in ("alice_123456_wp.zip", "bob_654321_wp.zip"):
            open(os.path.join(self.core, name), "wb").close()
        owners = os.path.join(self.core, ".owners.json")
        with open(owners, "w", encoding="utf-8") as f:
            json.dump({"alice_123456_wp.zip": "alice", "bob_654321_wp.zip": "bob"}, f)
        for p in (patch.object(web_app, "WPMIG_CORE_DIR", self.core), patch.object(web_app, "WPMIG_PKG_OWNERS", owners)):
            p.start()
            self.addCleanup(p.stop)

    def test_each_user_sees_only_their_own_packages_admin_too(self):
        self.assertEqual(web_app._pkg_user_zips({"username": "alice", "role": "user"}), ["alice_123456_wp.zip"])
        self.assertEqual(web_app._pkg_user_zips({"username": "bob", "role": "admin"}), ["bob_654321_wp.zip"])
        self.assertFalse(web_app._pkg_allowed("alice_123456_wp.zip", {"username": "bob", "role": "admin"}))

    def test_runs_are_private_admin_too(self):
        run = os.path.join(self.tmp.name, "alice-run1")
        os.makedirs(run)
        with open(os.path.join(run, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"owner": "alice"}, f)
        self.assertTrue(web_app._user_can_access_job(run, {"username": "alice", "role": "user"}))
        self.assertFalse(web_app._user_can_access_job(run, {"username": "bob", "role": "admin"}))


if __name__ == "__main__":
    unittest.main()
