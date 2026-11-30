import io
import os
import tempfile
import unittest
from unittest.mock import patch

import uc_runner as runner


class CpanelReleaseTests(unittest.TestCase):
    def test_target_is_read_from_vendor_data(self):
        for version in ("11.142.0.7", "11.150.0.23"):
            with patch.object(runner.urllib.request, "urlopen", return_value=io.BytesIO(
                    ("stable:11.140.0.1\nrelease:" + version + "\n").encode())):
                self.assertEqual(runner.cpanel_release_target(), version)

    def test_missing_release_is_rejected(self):
        with patch.object(runner.urllib.request, "urlopen", return_value=io.BytesIO(b"edge:11.150.0.2\n")):
            with self.assertRaises(ValueError):
                runner.cpanel_release_target()

    def test_unpins_build_without_changing_update_schedule(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "cpupdate.conf")
            with open(path, "w") as config:
                config.write("CPANEL=11.120.0.1\nUPDATES=manual\nRPMUP=manual\n")
            runner.configure_cpanel_release(path)
            with open(path) as config:
                self.assertEqual(config.read(), "CPANEL=release\nUPDATES=manual\nRPMUP=manual\n")
            count = len(os.listdir(folder))
            runner.configure_cpanel_release(path)
            self.assertEqual(len(os.listdir(folder)), count)

    def run_update(self, installed, after, *, dry=False):
        def command(text, timeout):
            if text.startswith("cat "):
                return 0, after if self.started else installed
            return 0, "0" if text.startswith("pgrep") else ""

        def update(*args):
            self.started = True
            return 0, "Completed all updates"

        self.started = False
        with patch.object(runner, "sh", side_effect=command), \
                patch.object(runner, "stream_update", side_effect=update), \
                patch.object(runner, "cpanel_release_target", return_value="11.142.0.7"), \
                patch.object(runner, "configure_cpanel_release") as configure, patch.object(runner, "log"):
            result = runner.update_cpanel(dry)
            if dry:
                configure.assert_not_called()
            elif self.started:
                self.assertEqual(configure.call_count, 2)
        return result

    def test_dry_run_does_not_change_settings_or_install(self):
        result = self.run_update("11.140.0.1", "", dry=True)
        self.assertTrue(result["available"])
        self.assertFalse(self.started)

    def test_release_must_actually_be_installed(self):
        self.assertEqual(self.run_update("11.140.0.1", "11.142.0.7")["status"], runner.UPDATED)
        self.assertEqual(self.run_update("11.140.0.1", "11.140.0.2")["status"], runner.FAILED)

    def test_newer_installed_build_is_kept(self):
        result = self.run_update("11.150.0.1", "")
        self.assertEqual(result["status"], runner.UPTODATE)
        self.assertFalse(self.started)


if __name__ == "__main__":
    unittest.main()
