import os
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import uc_runner as runner


class PhpRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.site = SimpleNamespace(domain="example.test", docroot="/home/test/public_html", php="/old/php")
        self.snapshot = {"plugins": [{"name": "any-plugin", "status": "active", "update": "2",
                                      "requires_php": "7.0", "update_requires_php": "8.3"}], "themes": []}
        self.job = {"options": {"wp_plugins": True}}
        self.versions = [{"tag": "ea-php91", "binary": "/new/php", "version": "9.1.2"}]

    def run_plan(self, *, healthy=True, web=True, dry=False, versions=None):
        calls = []
        current = {"version": "ea-php82", "documentroot": self.site.docroot,
                   "phpversion_source": {"domain": self.site.domain}}

        def change(function, **params):
            calls.append(params["version"])
            current["version"] = params["version"]

        self.site.healthy = lambda: (healthy if self.site.php == "/new/php" else True, "health")
        self.site.verify_web_php = lambda version: (web, "web mismatch")
        with patch.object(runner, "sh", return_value=(0, "8.2.35")), \
                patch.object(runner, "installed_php", return_value=self.versions if versions is None else versions), \
                patch.object(runner, "php_vhosts", side_effect=lambda: {self.site.domain: dict(current)}), \
                patch.object(runner, "whm_php", side_effect=change), patch.object(runner, "log"), patch.object(runner.time, "sleep"):
            result = runner.prepare_site_php(self.site, self.snapshot, self.job, "job", dry)
        return result, calls

    def test_selects_installed_runtime_without_fixed_version_list(self):
        result, calls = self.run_plan()
        self.assertEqual(result["status"], runner.UPDATED)
        self.assertEqual(calls, ["ea-php91"])
        self.assertEqual(self.site.php, "/new/php")

    def test_restores_php_before_updates_when_boot_fails(self):
        result, calls = self.run_plan(healthy=False)
        self.assertEqual(result["status"], runner.FAILED)
        self.assertEqual(calls, ["ea-php91", "ea-php82"])
        self.assertEqual(self.site.php, "/old/php")

    def test_restores_php_when_web_runtime_does_not_switch(self):
        result, calls = self.run_plan(web=False)
        self.assertEqual(result["status"], runner.FAILED)
        self.assertEqual(calls[-1], "ea-php82")

    def test_uses_the_configured_origin_instead_of_default_localhost_vhost(self):
        site = runner.Site.__new__(runner.Site)
        site.domain, site.docroot = self.site.domain, self.site.docroot
        with patch.object(runner, "whm_php", return_value={"userdata": {
                "ip": "192.0.2.17", "documentroot": site.docroot}}), \
                patch.object(runner.socket, "create_connection", side_effect=OSError("test")) as connect:
            self.assertFalse(site.http_ok()[0])
        self.assertTrue(all(call.args[0][0] == "192.0.2.17" for call in connect.call_args_list))

    def test_current_runtime_needs_no_switch(self):
        self.snapshot["plugins"][0]["update_requires_php"] = "8.1"
        result, calls = self.run_plan()
        self.assertIsNone(result)
        self.assertEqual(calls, [])

    def test_unavailable_runtime_and_dry_run_do_not_change_php(self):
        result, calls = self.run_plan(versions=[])
        self.assertEqual(result["status"], runner.FAILED)
        self.assertEqual(calls, [])
        result, calls = self.run_plan(dry=True)
        self.assertTrue(result["available"])
        self.assertEqual(calls, [])

    def test_combines_selected_plugin_theme_and_core_requirements(self):
        self.snapshot["themes"] = [{"name": "any-theme", "status": "active", "update": "2",
                                     "requires_php": "7.4", "update_requires_php": "8.4"}]
        self.snapshot["core_php"] = "8.5"
        self.job["options"].update(wp_themes=True, wp_core=True)
        self.assertEqual(runner.required_php(self.snapshot, self.job, "job")[0], "8.5")
        self.job["options"]["wp_core"] = False
        self.assertEqual(runner.required_php(self.snapshot, self.job, "job")[0], "8.4")

    def test_pro_zip_reads_its_own_requirement(self):
        with tempfile.TemporaryDirectory() as folder:
            os.mkdir(os.path.join(folder, "job"))
            with zipfile.ZipFile(os.path.join(folder, "job", "upload.zip"), "w") as package:
                package.writestr("any-pro/any-pro.php", "<?php\n/* Plugin Name: Any Pro\nRequires PHP: 8.6\n*/")
            with patch.object(runner, "ZIPS", folder):
                self.assertEqual(runner.zip_php_requirement("job", {"file": "upload.zip"}), "8.6")


if __name__ == "__main__":
    unittest.main()
