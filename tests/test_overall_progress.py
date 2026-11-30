from contextlib import ExitStack
import datetime
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from overall_progress import History, OverallEstimate
import work_progress as work


class Clock:
    def __init__(self):
        self.value = 0.0
    def __call__(self):
        return self.value
    def advance(self, seconds):
        self.value += seconds


class OverallTests(unittest.TestCase):
    def test_work_costs_are_weighted_not_step_or_site_counts(self):
        history, clock = History(), Clock()
        history.learn([("test:small", 1, 1), ("test:large", 99, 1)])
        p = OverallEstimate("test", history, clock)
        p.add("a", "small")
        p.add("b", "large")
        p.start("a")
        clock.advance(1)
        p.end("a")
        self.assertEqual(p.snapshot()["pct"], 1)  # one of two operations != 50%
        self.assertEqual(p.snapshot()["basis"], "history")
        p.start("b")
        p.fraction("b", 0.5)
        self.assertEqual(p.snapshot()["pct"], 50.5)
        self.assertEqual(p.snapshot()["scope"], "run")

    def test_single_opaque_operation_is_numeric_before_it_finishes(self):
        clock = Clock()
        p = OverallEstimate("ssl", History(), clock)
        p.add("install", "install")
        p.add("verify", "verify")
        p.start("install")
        a = p.snapshot()
        clock.advance(0.5)
        b = p.snapshot()
        self.assertEqual(a["pct"], 0)
        self.assertGreater(b["pct"], 0)
        self.assertLess(b["pct"], 100)
        self.assertEqual(b["basis"], "initial")
        clock.advance(10000)
        self.assertLess(p.snapshot()["pct"], 100)

    def test_history_persists_and_initial_estimate_is_not_called_calibrated(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "cost.sqlite")
            history = History(path)
            clock = Clock()
            p = OverallEstimate("tool", history, clock)
            p.add("work", "request", amount=4)
            self.assertEqual(p.snapshot()["basis"], "initial")
            with p.operation("work"):
                clock.advance(20)
            p.save()
            p.save()  # saves once, not once per poll
            fresh = History(path)
            self.assertEqual(fresh.estimate("tool:request", 2), (10, True))
            self.assertEqual(fresh.estimate("another-tool:request", 2), (2, False))

    def test_failed_and_skipped_work_do_not_train_success_costs(self):
        history, clock = History(), Clock()
        p = OverallEstimate("tool", history, clock)
        p.add("optional", "optional")
        p.end("optional", "skipped")
        with self.assertRaises(RuntimeError):
            with p.operation("bad", "bad"):
                clock.advance(5)
                raise RuntimeError("network")
        p.save()
        self.assertFalse(history.estimate("tool:bad")[1])
        self.assertFalse(history.estimate("tool:optional")[1])
        self.assertLess(p.snapshot("failed")["pct"], 100)

    def test_100_parallel_operations_share_one_work_budget(self):
        p, clock = OverallEstimate("bulk", History(), Clock()), Clock()
        # Each planned operation represents a different measured work quantity.
        for i in range(100):
            p.add(i, "process", i + 1)
            p.start(i)
        threads = [threading.Thread(target=p.fraction, args=(i, 0.25)) for i in range(100)]
        for t in threads: t.start()
        for t in threads: t.join()
        snap = p.snapshot()
        self.assertEqual(snap["pct"], 25)
        self.assertEqual(snap["estimated_total_work"], 5050)
        self.assertEqual(snap["scope"], "run")

    def test_measurement_refines_planned_work_and_finalization_is_not_100(self):
        history, clock = History(), Clock()
        history.learn([("rebuild:prepare", 1, 1), ("rebuild:scan", 10, 1),
                       ("rebuild:verify", 89, 1), ("rebuild:finalize", 1, 1)])
        tracker = work.WorkTracker("rebuild", history, clock)
        tracker.plan(["fixture"], ("scan", "verify"))
        with tracker.scope("fixture"), tracker.operation("scan"):
            with tracker.measure("Scan", "files", 100) as update:
                update(50)
                p = tracker.snapshot()
                self.assertEqual(p["mode"], "estimated")
                self.assertLess(p["pct"], 10)  # current scan is 50%; whole task is not
        tracker.finishing()
        clock.advance(100)
        self.assertLess(tracker.snapshot()["pct"], 100)
        tracker.finish("finished")
        self.assertEqual(tracker.snapshot("finished")["pct"], 100)

    def test_operation_exception_is_preserved(self):
        tracker = work.WorkTracker("tool", History(), Clock())
        @work.operation("request")
        def request():
            raise OSError("original error")
        with work.bind(tracker), self.assertRaisesRegex(OSError, "original error"):
            request()


class SSLFlowTests(unittest.TestCase):
    def test_real_ssl_control_flow_reports_overall_during_work(self):
        import ssl_engine
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "example.test")])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(123).not_valid_before(datetime.datetime.now(datetime.timezone.utc))
                .not_valid_after(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1))
                .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode())
        engine = ssl_engine.SSLEngine.__new__(ssl_engine.SSLEngine)
        engine.config = {"settings": {}}
        clock, seen = Clock(), []
        tracker = work.WorkTracker("ssl", History(), clock)
        responses = {
            "find_cf_zone": {"zone_id": "fixture", "account_name": "fixture", "headers": {}},
            "cf_ssl_mode": "strict", "zone_a_record_ips": [],
            "find_hosting": {"server": {"name": "fixture"}, "user": "fixture", "ip": "127.0.0.1"},
            "install_hosts_for": ["example.test"], "generate_rsa_key_and_csr": ("key", "csr"),
            "create_cf_origin_cert": ({"id": "fixture", "certificate": cert}, {}),
            "install_cpanel": ["example.test"], "verify_origin": ([], {}), "verify_live": 200,
            "delete_old_cf_certs": None, "clean_old_cpanel_ssl": None, "_remove_local_certs": None,
        }
        def stub(kind, value):
            @work.operation(kind)
            def call(*args, **kwargs):
                clock.advance(0.5)
                seen.append(tracker.snapshot())
                clock.advance(0.5)
                return value
            return call
        with tempfile.TemporaryDirectory() as folder, ExitStack() as patches:
            for method, value in responses.items():
                kind = getattr(engine, method).work_kind
                patches.enter_context(patch.object(engine, method, stub(kind, value)))
            patches.enter_context(patch.object(ssl_engine, "fetch_cf_root_ca", stub("root_certificate", "root")))
            patches.enter_context(patch.object(engine, "save_files", return_value=None))
            tracker.plan(["target"], engine.progress_plan())
            with tracker.scope("target"):
                result = engine.process_single_domain("example.test", options={"output_dir": folder})
        self.assertEqual(result["status"], "SUCCESS")
        self.assertGreater(len(seen), 5)
        self.assertTrue(all(p["mode"] == "estimated" and p["scope"] == "run" for p in seen))
        self.assertTrue(all(0 < p["pct"] < 100 for p in seen))
        self.assertGreater(seen[-1]["pct"], seen[0]["pct"])
        self.assertLess(tracker.snapshot()["pct"], 100)
        tracker.finish("finished")
        self.assertEqual(tracker.snapshot("finished")["pct"], 100)


class RunnerFlowTests(unittest.TestCase):
    def test_runner_publishes_percentage_before_site_finishes_and_waits_for_cleanup_email(self):
        import uc_runner as runner
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            root = Path(folder)
            for name in ("jobs", "runs", "zips", "rb"):
                (root / name).mkdir()
            job = {"id": "fixture", "owner": "fixture", "schedule": {"kind": "weekly"},
                   "options": {"wp_plugins": True, "emails": []}, "zips": []}
            (root / "jobs/fixture.json").write_text(json.dumps(job))
            stack.enter_context(patch.multiple(runner, HOME=str(root), JOBS=str(root / "jobs"),
                RUNS=str(root / "runs"), ZIPS=str(root / "zips"), RB=str(root / "rb"),
                LOCK_FILE=str(root / "run.lock"), _LOG={"fh": None, "progress": None}))
            site = SimpleNamespace(domain="example.test", user="fixture")
            started, release = threading.Event(), threading.Event()
            cleanup = []
            def update(*args):
                started.set()
                if not release.wait(10): raise AssertionError("test worker not released")
                return {"domain": site.domain, "user": site.user, "items": [], "note": ""}
            stack.enter_context(patch.object(runner, "discover_sites", return_value=[site]))
            stack.enter_context(patch.object(runner, "request_site_claim", return_value=""))
            stack.enter_context(patch.object(runner, "process_site", side_effect=update))
            stack.enter_context(patch.object(runner, "weekly_after_run", return_value={}))
            stack.enter_context(patch.object(runner, "site_lines", return_value=None))
            def clean(*args):
                cleanup.append(True)
                return True
            def notify(*args):
                self.assertTrue(cleanup)
                self.assertFalse(list((root / "runs/fixture").glob("2*.json")))
                p = json.loads((root / "runs/fixture/live.json").read_text())
                self.assertLess(p["overall"]["pct"], 100)
            stack.enter_context(patch.object(runner, "cleanup_after", side_effect=clean))
            stack.enter_context(patch.object(runner, "_notify", side_effect=notify))
            results, errors = [], []
            def run():
                try: results.append(runner.run_job("fixture", now=True))
                except BaseException as e: errors.append(e)
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(started.wait(10))
                path = root / "runs/fixture/live.json"
                before = json.loads(path.read_text())["overall"]
                time.sleep(1.2)  # verify the real heartbeat while the action is still running
                after = json.loads(path.read_text())["overall"]
                self.assertGreater(after["pct"], before["pct"])
                self.assertLess(after["pct"], 100)
            finally:
                release.set()
                thread.join(10)
            self.assertFalse(thread.is_alive())
            if errors: raise errors[0]
            self.assertEqual(results[0]["status"], "COMPLETED")
            final = json.loads(path.read_text())
            self.assertEqual(final["phase"], "finished")
            self.assertEqual(final["overall"]["pct"], 100)
            self.assertTrue(list((root / "runs/fixture").glob("2*.json")))


if __name__ == "__main__":
    unittest.main()
