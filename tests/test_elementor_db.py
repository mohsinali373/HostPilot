"""Elementor / Elementor Pro database step of the Update Center runner.

Like the WooCommerce database step, it asks each component whether its database needs an update on every
WordPress run (not only when the plugin itself was updated), runs the vendor updater only when needed, and
otherwise reports "no database update required".
Run: venv/Scripts/python.exe -m unittest test_elementor_db
"""
import unittest
from unittest.mock import patch

import uc_runner as runner

UPDATED_OUT = "Success: 3 updates(s) has been applied."      # what `wp elementor update db` prints


class FakeSite:
    """Answers WP-CLI calls from {slug: state}; state is 'needs', 'ok', 'none' (not active) or 'broken'."""

    def __init__(self, states, update_out=UPDATED_OUT):
        self.domain, self.user, self.docroot = "example.test", "exuser", "/home/exuser/public_html"
        self.states, self.update_out, self.calls = states, update_out, []

    def healthy(self):
        return True, ""

    def wp(self, cmd, timeout=60, as_root=False):
        self.calls.append(cmd)
        if cmd.startswith("eval") and "ELEMENTOR" in cmd:
            slug = "elementor-pro" if "ELEMENTOR_PRO_VERSION" in cmd else "elementor"
            state = self.states.get(slug, "none")
            if state == "broken":
                return 1, "Error: something went wrong"
            return 0, {"needs": "ELNEEDS", "ok": "ELOK", "none": "ELNONE"}[state]
        if cmd.endswith("update db"):
            return 0, self.update_out
        return 0, ""

    def updates_run(self):
        return [c for c in self.calls if c.endswith("update db")]


class ElementorDatabaseStep(unittest.TestCase):
    def setUp(self):
        p = patch.object(runner, "log")
        p.start()
        self.addCleanup(p.stop)

    def by_slug(self, items):
        return {i["slug"]: i for i in items}

    def test_needed_update_runs_the_vendor_updater(self):
        site = FakeSite({"elementor": "needs", "elementor-pro": "needs"})
        items = self.by_slug(runner.elementor_databases(site, dry=False))
        self.assertEqual(site.updates_run(), ["elementor update db", "elementor-pro update db"])
        self.assertEqual(items["elementor"]["status"], runner.UPDATED)
        self.assertEqual(items["elementor-pro"]["type"], "elementor_db")

    def test_up_to_date_database_is_skipped_without_running_the_updater(self):
        site = FakeSite({"elementor": "ok", "elementor-pro": "needs"})
        items = self.by_slug(runner.elementor_databases(site, dry=False))
        self.assertEqual(site.updates_run(), ["elementor-pro update db"])
        self.assertEqual(items["elementor"]["status"], runner.UPTODATE)
        self.assertIn("no database update required", items["elementor"]["detail"])

    def test_inactive_component_says_nothing(self):
        site = FakeSite({"elementor": "ok", "elementor-pro": "none"})
        items = runner.elementor_databases(site, dry=False)
        self.assertEqual([i["slug"] for i in items], ["elementor"])
        self.assertEqual(site.updates_run(), [])

    def test_check_run_reports_the_need_and_changes_nothing(self):
        site = FakeSite({"elementor": "needs", "elementor-pro": "ok"})
        items = self.by_slug(runner.elementor_databases(site, dry=True))
        self.assertEqual(site.updates_run(), [])
        self.assertEqual(items["elementor"]["status"], runner.SKIPPED)
        self.assertTrue(items["elementor"].get("available"))
        self.assertEqual(items["elementor-pro"]["status"], runner.UPTODATE)

    def test_unreadable_check_falls_back_to_the_vendor_updater(self):
        site = FakeSite({"elementor": "broken"}, update_out="Success: The DB is already updated!")
        items = self.by_slug(runner.elementor_databases(site, dry=False))
        self.assertEqual(site.updates_run(), ["elementor update db"])
        self.assertEqual(items["elementor"]["status"], runner.UPTODATE)

    def test_unreadable_check_in_a_check_run_changes_nothing(self):
        site = FakeSite({"elementor": "broken"})
        items = self.by_slug(runner.elementor_databases(site, dry=True))
        self.assertEqual(site.updates_run(), [])
        self.assertEqual(items["elementor"]["status"], runner.SKIPPED)


class ElementorDatabaseInSiteRun(unittest.TestCase):
    """The step runs on every WordPress run, also when Elementor itself had no update in it."""
    SNAP = {"wp": "6.8", "core": "", "wc": "none", "themes": [],
            "plugins": [{"name": "elementor", "version": "3.30.0", "update": "", "status": "active", "wporg": True},
                        {"name": "akismet", "version": "5.3", "update": "5.4", "status": "active", "wporg": True}]}

    def run_site(self, options, states, dry=False):
        site = FakeSite(states)
        job = {"options": options}
        with patch.object(runner, "log"), patch.object(runner, "is_suspended", return_value=False), \
                patch.object(runner, "site_state", return_value=dict(self.SNAP)), \
                patch.object(runner, "prepare_site_php", return_value=None), \
                patch.object(runner, "update_many", return_value=[]):
            res = runner.process_site(job, "job1", site, "/tmp/run", dry)
        return site, [i for i in res["items"] if i["type"] == "elementor_db"]

    def test_runs_when_another_plugin_is_updated(self):
        site, items = self.run_site({"wp_plugins": True, "only": {"plugin": ["akismet"]}}, {"elementor": "needs"})
        self.assertEqual(site.updates_run(), ["elementor update db"])
        self.assertEqual([i["status"] for i in items], [runner.UPDATED])

    def test_runs_with_only_the_woocommerce_database_option(self):
        site, _items = self.run_site({"wc_db": True}, {"elementor": "needs"})
        self.assertEqual(site.updates_run(), ["elementor update db"])

    def test_up_to_date_is_reported_without_an_update(self):
        site, items = self.run_site({"wp_plugins": True}, {"elementor": "ok"})
        self.assertEqual(site.updates_run(), [])
        self.assertEqual([i["status"] for i in items], [runner.UPTODATE])

    def test_check_run_lists_the_need(self):
        site, items = self.run_site({"wp_plugins": True}, {"elementor": "needs"}, dry=True)
        self.assertEqual(site.updates_run(), [])
        self.assertTrue(items and items[0].get("available"))


if __name__ == "__main__":
    unittest.main()
