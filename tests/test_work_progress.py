import concurrent.futures
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import work_progress as wp
import wp_clean_engine as clean
import wp_migrate_engine as remote
import wp_server_migrate as migration
from overall_progress import History


class TrackerTests(unittest.TestCase):
    def test_unknown_work_never_invents_a_percentage(self):
        tracker = wp.WorkTracker()
        tracker.activity("Creating an archive")
        for _ in range(3):
            p = tracker.snapshot()
            self.assertIsNone(p["pct"])
            self.assertEqual(p["mode"], "indeterminate")
        with tracker.measure("Archive output", "bytes") as update:
            update(12345)
            self.assertEqual(tracker.snapshot()["done"], 12345)
            self.assertIsNone(tracker.snapshot()["pct"])

    def test_single_and_bulk_use_amounts_not_site_averages(self):
        tracker = wp.WorkTracker()
        with tracker.measure("Small upload", "bytes", 100) as small:
            small(50)
            self.assertEqual(tracker.snapshot()["pct"], 50)
            with tracker.measure("Large upload", "bytes", 900) as large:
                large(90)
                self.assertEqual(tracker.snapshot()["pct"], 14)
                self.assertEqual(tracker.snapshot()["scope"], "current work")
            self.assertEqual(tracker.snapshot()["pct"], 50)
        self.assertIsNone(tracker.snapshot()["pct"])

    def test_incompatible_or_unknown_units_are_not_added(self):
        tracker = wp.WorkTracker()
        with tracker.measure("Upload", "bytes", 100) as a:
            a(50)
            with tracker.measure("Scan", "files", 10) as b:
                b(2)
                self.assertIsNone(tracker.snapshot()["pct"])
            with tracker.measure("Archive", "bytes"):
                self.assertIsNone(tracker.snapshot()["pct"])

    def test_invalid_numbers_retry_and_failure(self):
        tracker = wp.WorkTracker()
        with self.assertRaisesRegex(RuntimeError, "network"):
            with tracker.measure("Upload", "bytes", 100) as update:
                update(80)
                for invalid in (float("nan"), float("inf"), -1, "bad"):
                    update(invalid)
                    self.assertEqual(tracker.snapshot()["pct"], 80)
                update(20)  # actual restart offset, not an ever-increasing guess
                self.assertEqual(tracker.snapshot()["pct"], 20)
                update(500)
                self.assertEqual(tracker.snapshot()["pct"], 100)
                raise RuntimeError("network")
        self.assertEqual(tracker.snapshot()["measurements"], [])
        for status in ("failed", "stopped"):
            self.assertIsNone(tracker.snapshot(status)["pct"])
        self.assertEqual(tracker.snapshot("finished")["pct"], 100)

    def test_parallel_100_sites_are_thread_safe_and_jobs_isolated(self):
        tracker, other = wp.WorkTracker(), wp.WorkTracker()
        barrier = threading.Barrier(101)
        release = threading.Event()
        def task(i):
            with wp.bind(tracker):
                self.assertIs(wp.current(), tracker)
                with tracker.measure(str(i), "bytes", i + 1) as update:
                    update((i + 1) / 2)
                    barrier.wait(timeout=15)
                    release.wait(timeout=15)
            self.assertIsNone(wp.current())
        with concurrent.futures.ThreadPoolExecutor(max_workers=100) as ex:
            futures = [ex.submit(task, i) for i in range(100)]
            try:
                barrier.wait(timeout=15)
                p = tracker.snapshot()
                self.assertEqual(len(p["measurements"]), 100)
                self.assertEqual(p["pct"], 50)
                self.assertEqual(p["total"], 5050)
                self.assertEqual(other.snapshot()["measurements"], [])
            finally:
                release.set()
            for future in futures:
                future.result()
        self.assertEqual(tracker.snapshot()["measurements"], [])

    def test_nested_upload_no_double_count_small_files_and_resume(self):
        tracker, seen = wp.WorkTracker(), []
        class Uploader:
            @wp.measured_upload
            def put(self, local, dest, progress=None):
                progress(2, 8)
                seen.append(tracker.snapshot())
                progress(8, 8)
                return 8
            @wp.measured_upload
            def put_resumable(self, local, dest, progress=None):
                return self.put(local, dest, progress)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tiny.zip"
            path.write_bytes(b"12345678")
            callbacks = []
            with wp.bind(tracker):
                result = Uploader().put_resumable(str(path), "remote", lambda d, t: callbacks.append((d, t)))
            self.assertEqual(result, 8)
            self.assertEqual(len(seen[0]["measurements"]), 1)
            self.assertEqual(seen[0]["pct"], 25)
            self.assertEqual(callbacks, [(2, 8), (8, 8)])

    def test_stream_switches_unit_and_cleans_up(self):
        tracker = wp.WorkTracker()
        stream = wp.StreamMeasurement(tracker)
        stream.event({"label": "Reading SQL", "unit": "bytes", "done": 50, "total": 100})
        stream.event({"label": "Scan", "unit": "files", "done": 2, "total": 10})
        p = tracker.snapshot()
        self.assertEqual(p["pct"], 20)
        self.assertEqual(len(p["measurements"]), 1)
        stream.event({"label": "Bad", "unit": "seconds", "done": 80, "total": 100})
        self.assertEqual(tracker.snapshot()["pct"], 20)
        stream.close()
        self.assertEqual(tracker.snapshot()["measurements"], [])


class EngineTelemetryTests(unittest.TestCase):
    def test_sql_telemetry_preserves_exact_statements_and_cleaned_data(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "db.sql"
            path.write_bytes(b"CREATE TABLE `wp_options` (`option_name` text);\r\nINSERT INTO `wp_options` VALUES ('caf\xe9');\r\n")
            events = []
            before = list(clean.iter_statements(path))
            after = list(clean.iter_statements(path, progress=lambda d, t: events.append((d, t))))
            self.assertEqual(before, after)
            self.assertEqual(events[-1], (path.stat().st_size, path.stat().st_size))
            analysis, _ = clean.analyze_sql(path, progress=lambda d, t: None)
            a, b = Path(folder) / "a.sql", Path(folder) / "b.sql"
            clean.clean_sql(path, a, analysis)
            clean.clean_sql(path, b, analysis, progress=lambda d, t: None)
            self.assertEqual(a.read_bytes().splitlines()[2:], b.read_bytes().splitlines()[2:])

    def test_live_scanner_protocol_before_command_returns(self):
        tracker, seen, logs = wp.WorkTracker(), [], []
        with tempfile.TemporaryDirectory() as folder:
            content = Path(folder) / "content"
            content.mkdir()
            for i in range(4):
                (content / f"{i}.php").write_text("<?php echo 'safe';", encoding="utf-8")
            report = Path(folder) / "report.txt"
            class LocalScanner:
                def run(self, command, **kwargs):
                    self_outer.assertFalse(kwargs["retry_on_drop"])
                    proc = subprocess.Popen([sys.executable, "-u", "wp_media_scan.py", "--mode", "virus",
                                             "--content", str(content), "--report", str(report), "--domain", "example.test"],
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                            cwd=Path(__file__).resolve().parent.parent)
                    lines = []
                    for line in proc.stdout:
                        lines.append(line)
                        kwargs["on_line"](line.rstrip())
                        if line.startswith("::WORK::"):
                            seen.append(tracker.snapshot())
                    error = proc.stderr.read()
                    proc.wait(timeout=10)
                    proc.stdout.close()
                    proc.stderr.close()
                    return proc.returncode, "".join(lines), error
            self_outer = self
            ctx = SimpleNamespace(work_tracker=tracker, options={}, src_server={},
                                  ensure_cleaner=lambda _r: None,
                                  log=lambda m, l="INFO": logs.append(m))
            site = migration.SiteMigration("example.test", ctx)
            result = site._run_scanner(LocalScanner(), "fixture", 30)
            self.assertTrue(result["ok"])
            self.assertTrue(seen)
            self.assertEqual(seen[-1]["done"], 4)
            self.assertEqual(seen[-1]["total"], 4)
            self.assertEqual(seen[-1]["pct"], 100)
            self.assertEqual(tracker.snapshot()["measurements"], [])
            self.assertEqual(len(logs), len(set(logs)))

    def test_command_stream_preserves_output_and_delivers_live_lines(self):
        channel = SimpleNamespace(recv_exit_status=lambda: 0, close=lambda: None)
        out = io.BytesIO(b"first\nsecond\n")
        out.channel = channel
        client = SimpleNamespace(exec_command=lambda *_a, **_k: (None, out, io.BytesIO(b"warning")))
        obj = remote.Remote({"host": "fixture"})
        lines = []
        with patch.object(obj, "connect", return_value=client):
            rc, stdout, stderr = obj.run("fixture", on_line=lines.append)
        self.assertEqual((rc, stdout, stderr), (0, "first\nsecond\n", "warning"))
        self.assertEqual(lines, ["first", "second"])


class JobProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import web_app
        cls.web = web_app

    def setUp(self):
        self.history_patch = patch.object(wp, "default_history", return_value=History())
        self.history_patch.start()

    def tearDown(self):
        self.history_patch.stop()

    def test_every_background_tool_exposes_work_not_site_count(self):
        web = self.web
        tools = ("ssl", "cf_setup", "whm_db", "site_builder", "migrator", "purge", "wp_scan", "wp",
                 "redirect_scan", "redirect", "suspend_scan", "suspend", "transfer", "wp_migrate", "wp_rebuild")
        for tool in tools:
            with self.subTest(tool=tool), web.app.test_request_context("/api/job/test"):
                ident = web.new_job(tool)
                job = web.get_job(ident)
                ticks = [0.0]
                job["work"] = wp.WorkTracker(tool, History(), clock=lambda: ticks[0])
                try:
                    job["progress"] = {"cur": 1, "total": 1, "pct": 100, "current": "1/1 sites finished"}
                    web.job_log(job, "Working on the database")
                    with patch.object(web, "_own_job", return_value=job):
                        p = web.api_job(ident).get_json()["progress"]
                        self.assertEqual(p["pct"], 0)
                        self.assertEqual(p["mode"], "estimated")
                        self.assertEqual(p["current"], "Working on the database")
                        ticks[0] = 0.5
                        with job["work"].measure("Reading dump", "bytes", 1000) as update:
                            update(275)
                            p = web.api_job(ident).get_json()["progress"]
                            self.assertGreater(p["pct"], 0)
                            self.assertLess(p["pct"], 100)
                            self.assertNotEqual(p["pct"], 27.5)
                            self.assertEqual(p["scope"], "run")
                        job["status"] = "failed"
                        self.assertIsNone(web.api_job(ident).get_json()["progress"]["pct"])
                finally:
                    web.JOBS.pop(ident, None)

    def test_update_center_request_measures_upload_not_fixed_steps(self):
        web = self.web
        ident = "worktest12345"
        try:
            web._uc_op_open({"op_id": ident}, "fixture", 2)
            web._uc_op_on(ident, "Fixture server")
            import update_center_engine as engine
            engine.step("Preparing upload", 65)
            tracker = web._UC_OPS[ident]["work"]
            self.assertEqual(tracker.snapshot()["mode"], "estimated")
            with tracker.measure("Upload", "bytes", 800) as update:
                update(200)
                self.assertNotEqual(tracker.snapshot()["pct"], 25)
                self.assertEqual(tracker.snapshot()["scope"], "run")
            self.assertLess(tracker.snapshot()["pct"], 100)
        finally:
            web._uc_op_close(ident)
            web._UC_OPS.pop(ident, None)

    def test_job_does_not_reach_100_while_final_report_is_saving(self):
        web = self.web
        with web.app.test_request_context("/"):
            ident = web.new_job("ssl")
            job = web.get_job(ident)
            def audit(_job):
                self.assertEqual(job["status"], "running")
                self.assertLess(job["work"].snapshot()["pct"], 100)
            try:
                with patch.object(web, "_audit_job_result", side_effect=audit):
                    web.finish_job(job, "Done")
                self.assertEqual(job["status"], "finished")
                self.assertEqual(job["work"].snapshot(job["status"])["pct"], 100)
            finally:
                web.JOBS.pop(ident, None)

    def test_old_update_runner_counts_do_not_drive_overall_percentage(self):
        import update_center_engine as engine
        ticks = [0.0]
        tracker = wp.WorkTracker("legacy", History(), clock=lambda: ticks[0])
        server = {"host": "fixture"}
        key = ("fixture", "fixture-schedule", "fixture-run")
        try:
            with patch.object(wp, "WorkTracker", return_value=tracker):
                a = engine._overall_for_legacy(server, "fixture-schedule", {
                    "run_id": "fixture-run", "phase": "running", "done": 0, "total": 100})
                b = engine._overall_for_legacy(server, "fixture-schedule", {
                    "run_id": "fixture-run", "phase": "running", "done": 100, "total": 100})
                self.assertEqual(a["overall"]["pct"], b["overall"]["pct"])
                ticks[0] = 0.5
                c = engine._overall_for_legacy(server, "fixture-schedule", {
                    "run_id": "fixture-run", "phase": "running", "done": 0, "total": 100})
                self.assertGreater(c["overall"]["pct"], b["overall"]["pct"])
        finally:
            engine._LEGACY_PROGRESS.pop(key, None)


if __name__ == "__main__":
    unittest.main()
