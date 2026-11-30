"""Server package updates (EasyApache / OS ...) that DNF blocks because packages must be replaced or removed.

An admin fixes those by hand with `dnf update --allowerasing`; the runner now does the same as a fallback,
after a preview, and never when the preview would remove a protected system package.
Run: venv/Scripts/python.exe -m unittest test_dnf_allowerasing
"""
import unittest
from unittest.mock import patch

import uc_runner as runner

PENDING = [("ea-apache24.x86_64", "2.4.63-1", "EA4"), ("ea-php83.x86_64", "8.3.20-1", "EA4")]


def preview(upgrading=("ea-apache24",), removing=(), downgrading=()):
    """What `dnf ... --assumeno` prints for a resolved transaction (DNF4)."""
    lines = ["Dependencies resolved.", "=" * 40, " Package  Arch  Version  Repository  Size", "=" * 40]
    if upgrading:
        lines.append("Upgrading:")
        lines += [" %s  x86_64  9.9-1  EA4  1.0 M" % n for n in upgrading]
    if downgrading:
        lines.append("Downgrading:")
        lines += [" %s  x86_64  1.0-1  EA4  1.0 M" % n for n in downgrading]
    if removing:
        lines.append("Removing:")
        lines += [" %s  x86_64  1.0-1  @System  1.0 M" % n for n in removing]
    lines += ["", "Transaction Summary", "=" * 40, "Upgrade  %d Packages" % len(upgrading), "",
              "Operation aborted."]
    return "\n".join(lines)


CONFLICT = preview(removing=("ea-libcurl",))      # what the normal (strict) preview sees for a stuck EasyApache update


class FakeDnf:
    """sh() stand-in: answers previews with `plain` normally and `erasing` when --allowerasing is in the command."""

    def __init__(self, plain, erasing):
        self.plain, self.erasing, self.commands = plain, erasing, []

    def __call__(self, cmd, timeout=300):
        self.commands.append(cmd)
        if "--assumeno" in cmd:
            return 1, self.erasing if "--allowerasing" in cmd else self.plain
        return 0, ""


class AllowErasingFallback(unittest.TestCase):
    def run_item(self, plain, erasing, dry=False, left=()):
        dnf = FakeDnf(plain, erasing)
        calls = {"pending": 0}

        def pending(repos=None):
            calls["pending"] += 1
            return list(PENDING) if calls["pending"] == 1 else list(left)

        with patch.object(runner, "sh", side_effect=dnf), patch.object(runner, "log"), \
                patch.object(runner, "pending_packages", side_effect=pending), \
                patch.object(runner, "stream_update", return_value=(0, "Complete!")) as stream:
            it = runner.pkg_item("ea", dry, ["EA4"], "EasyApache (PHP / Apache)")
        return it, stream, dnf

    def test_normal_update_does_not_use_allowerasing(self):
        it, stream, dnf = self.run_item(preview(), preview())
        self.assertEqual(it["status"], runner.UPDATED)
        self.assertNotIn("--allowerasing", stream.call_args[0][0])
        self.assertFalse(any("--allowerasing" in c for c in dnf.commands))

    def test_blocked_update_is_done_with_allowerasing(self):
        it, stream, _dnf = self.run_item(CONFLICT, preview(removing=("ea-libcurl",)))
        command = stream.call_args[0][0]
        self.assertIn("--allowerasing", command)
        self.assertTrue(command.endswith(" -y"))
        self.assertIn("ea-apache24.x86_64", command)
        self.assertEqual(it["status"], runner.UPDATED)
        self.assertIn("--allowerasing", it["detail"])
        self.assertIn("ea-libcurl", it["detail"])

    def test_unresolved_update_is_done_with_allowerasing(self):
        unresolved = "Error:\n Problem: package ea-php83 conflicts with ea-libcurl\n"
        it, stream, _dnf = self.run_item(unresolved, preview(removing=("ea-libcurl",)))
        self.assertIn("--allowerasing", stream.call_args[0][0])
        self.assertEqual(it["status"], runner.UPDATED)

    def test_protected_package_is_never_erased(self):
        for victim in ("kernel-core", "cpanel-perl-536", "MariaDB-server", "ea-apache24", "openssh-server", "systemd"):
            it, stream, _dnf = self.run_item(CONFLICT, preview(removing=("ea-libcurl", victim)))
            self.assertEqual(it["status"], runner.FAILED, victim)
            self.assertIn(victim, it["detail"])
            stream.assert_not_called()

    def test_downgrade_is_still_refused_with_allowerasing(self):
        it, stream, _dnf = self.run_item(CONFLICT, preview(downgrading=("ea-php83",)))
        self.assertEqual(it["status"], runner.FAILED)
        stream.assert_not_called()

    def test_check_run_reports_that_allowerasing_is_needed_and_changes_nothing(self):
        it, stream, _dnf = self.run_item(CONFLICT, preview(removing=("ea-libcurl",)), dry=True)
        self.assertEqual(it["status"], runner.SKIPPED)
        self.assertTrue(it.get("available"))
        self.assertIn("--allowerasing", it["detail"])
        self.assertIn("ea-libcurl", it["detail"])
        stream.assert_not_called()


class CombinedTransaction(unittest.TestCase):
    """OS + EasyApache chosen together: one DNF transaction, with the same --allowerasing fallback."""

    def test_combined_update_uses_allowerasing_when_blocked(self):
        rows = {"os": [("openssl.x86_64", "3.2-1", "baseos")], "ea": list(PENDING)}
        seen = {"n": 0}

        def pending(repos=None):
            seen["n"] += 1
            if seen["n"] <= 2:
                return rows["os"] if repos == ["baseos"] else rows["ea"]
            return []

        dnf = FakeDnf(CONFLICT, preview(removing=("ea-libcurl",)))
        with patch.object(runner, "sh", side_effect=dnf), patch.object(runner, "log"), \
                patch.object(runner, "pending_packages", side_effect=pending), \
                patch.object(runner, "stream_update", return_value=(0, "Complete!")) as stream:
            res = runner.combined_package_items({"os": ["baseos"], "ea": ["EA4"]}, dry=False)
        self.assertIn("--allowerasing", stream.call_args[0][0])
        self.assertEqual(res["ea"]["status"], runner.UPDATED)
        self.assertIn("ea-libcurl", res["ea"]["detail"])


class PreviewParsing(unittest.TestCase):
    def test_removed_packages_are_listed_when_erasing_is_allowed(self):
        removed = set()
        with patch.object(runner, "sh", return_value=(1, preview(removing=("ea-libcurl", "ea-nghttp2")))):
            ok, _ = runner.preview_packages("dnf update --allowerasing", removed=removed)
        self.assertTrue(ok)
        self.assertEqual(removed, {"ea-libcurl", "ea-nghttp2"})

    def test_strict_preview_still_refuses_removals(self):
        with patch.object(runner, "sh", return_value=(1, preview(removing=("ea-libcurl",)))):
            ok, detail = runner.preview_packages("dnf update")
        self.assertFalse(ok)
        self.assertIn("remove", detail)


if __name__ == "__main__":
    unittest.main()
