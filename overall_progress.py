"""Overall work-cost estimates. Never confuse an estimate with measured completion.

Weights are seconds of observed operation cost, learned locally by operation type.
The first run uses a neutral prior and reports that it is an initial estimate.
Opaque operations use an exponential remaining-cost model; only a completed run
reaches 100. No domain names, commands, credentials or user data are persisted.
"""
from contextlib import contextmanager, closing
import math
import os
import sqlite3
import statistics
import threading
import time


class History:
    def __init__(self, path=None):
        self.path = path
        self._lock = threading.RLock()
        self._samples = {}
        if path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                with closing(sqlite3.connect(path, timeout=2)) as conn, conn:
                    conn.execute("CREATE TABLE IF NOT EXISTS work_cost (kind TEXT, seconds REAL, amount REAL)")
                    for kind, seconds, amount in conn.execute("SELECT kind, seconds, amount FROM work_cost"):
                        if seconds > 0 and amount > 0:
                            self._samples.setdefault(kind, []).append(seconds / amount)
            except (OSError, sqlite3.Error):
                self.path = None  # telemetry storage must never break a real task

    def estimate(self, kind, amount=1):
        with self._lock:
            samples = self._samples.get(kind, [])
            return ((statistics.median(samples) if samples else 1.0) * amount, bool(samples))

    def learn(self, observations):
        rows = [(str(k), float(s), float(a)) for k, s, a in observations
                if math.isfinite(s) and math.isfinite(a) and s > 0 and a > 0]
        with self._lock:
            for kind, seconds, amount in rows:
                self._samples.setdefault(kind, []).append(seconds / amount)
                self._samples[kind] = self._samples[kind][-64:]
            if self.path and rows:
                try:
                    with closing(sqlite3.connect(self.path, timeout=2)) as conn, conn:
                        conn.executemany("INSERT INTO work_cost VALUES (?, ?, ?)", rows)
                        for kind in {r[0] for r in rows}:
                            conn.execute("DELETE FROM work_cost WHERE kind=? AND rowid NOT IN "
                                         "(SELECT rowid FROM work_cost WHERE kind=? ORDER BY rowid DESC LIMIT 64)",
                                         (kind, kind))
                except sqlite3.Error:
                    pass


class OverallEstimate:
    def __init__(self, profile, history=None, clock=None):
        self.profile = str(profile)
        self.history = history or History()
        self.clock = clock or time.monotonic
        self._lock = threading.RLock()
        self.nodes = {}
        self._observations = []
        self._saved = False

    def add(self, key, kind, amount=1):
        try:
            amount = float(amount)
        except (TypeError, ValueError, OverflowError):
            amount = 1.0
        if not math.isfinite(amount) or amount <= 0:
            amount = 1.0
        with self._lock:
            if key not in self.nodes:
                name = self.profile + ":" + str(kind)
                weight, calibrated = self.history.estimate(name, amount)
                self.nodes[key] = dict(kind=name, amount=amount, weight=max(weight, 1e-9),
                                       calibrated=calibrated, state="pending", started=None, fraction=None)
        return key

    def start(self, key):
        with self._lock:
            node = self.nodes[key]
            if node["state"] == "pending":
                node.update(state="running", started=self.clock())

    def fraction(self, key, value):
        if value is not None and (not math.isfinite(value) or not 0 <= value <= 1):
            return
        with self._lock:
            if key in self.nodes and self.nodes[key]["state"] == "running":
                self.nodes[key]["fraction"] = value

    def end(self, key, outcome="done"):
        with self._lock:
            node = self.nodes.get(key)
            if not node or node["state"] in ("done", "skipped", "failed"):
                return
            if node["started"] is not None and outcome != "skipped":
                elapsed = max(0, self.clock() - node["started"])
                if outcome == "done":
                    self._observations.append((node["kind"], elapsed, node["amount"]))
                # Completed work has an observed cost; new operation types are
                # not forever credited with the neutral prior of one second.
                if not node["calibrated"] and elapsed > 0:
                    node["weight"] = elapsed
            node["state"] = outcome

    @contextmanager
    def operation(self, key, kind=None, amount=1):
        self.add(key, kind or key, amount)
        self.start(key)
        try:
            yield
        except BaseException:
            self.end(key, "failed")
            raise
        else:
            self.end(key)

    def save(self):
        with self._lock:
            if self._saved:
                return
            self._saved = True
            observations = list(self._observations)
        self.history.learn(observations)

    def snapshot(self, status="running"):
        now = self.clock()
        with self._lock:
            nodes = [dict(n) for n in self.nodes.values() if n["state"] != "skipped"]
        total = sum(n["weight"] for n in nodes)
        done = 0.0
        for n in nodes:
            if n["state"] in ("done", "failed"):
                done += n["weight"]
            elif n["state"] == "running":
                fraction = n["fraction"]
                if fraction is None:
                    elapsed = max(0, now - n["started"])
                    fraction = -math.expm1(-elapsed / n["weight"])
                done += n["weight"] * fraction
        # A finished operation is not necessarily a finished task (verification,
        # report saving and cleanup still count). Round DOWN while it is active.
        pct = math.floor((done / total * 100 if total else 0) * 10) / 10
        if status == "finished":
            pct = 100
        elif pct >= 100:
            pct = 99.9
        return {"mode": "estimated", "scope": "run", "pct": pct,
                "basis": "history" if nodes and all(n["calibrated"] for n in nodes) else "initial",
                "estimated_total_work": total, "estimated_done_work": done}
