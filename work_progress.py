"""Work telemetry shared by tools. Counts of sites and elapsed time are not work.

An operation's percentage is available only for compatible, measured active work.
It is explicitly scoped to that work, never advertised as a whole-run estimate.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import math
import threading
import time
import uuid
import os
from overall_progress import OverallEstimate, History


_current = ContextVar("work_progress", default=None)
_upload = ContextVar("work_upload", default=False)
_MISSING = object()
_scope = ContextVar("overall_work_scope", default="root")
_active = ContextVar("overall_active_operation", default=None)
_history = None
_history_lock = threading.Lock()


def default_history():
    global _history
    with _history_lock:
        if _history is None:
            _history = History(os.path.join(os.path.dirname(__file__), "Progress Data", "history.sqlite"))
        return _history


def operation(kind):
    """Instrument a real operation without changing its arguments or results."""
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            tracker = current()
            if tracker is None:
                return fn(*args, **kwargs)
            with tracker.operation(kind):
                return fn(*args, **kwargs)
        wrapped.work_kind = kind
        return wrapped
    return decorate


def skip(kind):
    tracker = current()
    if tracker is not None and tracker.overall:
        tracker.overall.end((_scope.get(), kind), "skipped")


@contextmanager
def span(kind):
    tracker = current()
    if tracker is None:
        yield
    else:
        with tracker.operation(kind):
            yield


def current():
    return _current.get()


@contextmanager
def bind(tracker):
    token = _current.set(tracker)
    try:
        yield
    finally:
        _current.reset(token)


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) and value >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


class WorkTracker:
    def __init__(self, profile=None, history=None, clock=None):
        self._lock = threading.RLock()
        self._operations = {}
        self._activity = "Preparing work…"
        self._updated = time.time()
        self.overall = OverallEstimate(profile, history or default_history(), clock) if profile else None
        self._planned = False
        if self.overall:
            self.overall.add(("root", "prepare"), "prepare")
            self.overall.add(("root", "finalize"), "finalize")
            self.overall.start(("root", "prepare"))

    def plan(self, scopes, kinds=("work",)):
        if not self.overall:
            return
        with self._lock:
            for item in scopes:
                scope, amount = item if isinstance(item, tuple) else (item, 1)
                for kind in kinds:
                    self.overall.add((str(scope), kind), kind, amount)
            self._planned = True
            self.overall.end(("root", "prepare"))

    @contextmanager
    def scope(self, scope):
        token = _scope.set(str(scope))
        try:
            with bind(self):
                yield
        finally:
            if self.overall:
                # Optional work that was never invoked is skipped, not credited
                # as completed work, and never trains the duration model.
                with self.overall._lock:
                    pending = [k for k, n in self.overall.nodes.items()
                               if k[0] == str(scope) and n["state"] == "pending"]
                for key in pending:
                    self.overall.end(key, "skipped")
            _scope.reset(token)

    @contextmanager
    def operation(self, kind):
        if not self.overall:
            yield
            return
        key = (_scope.get(), str(kind))
        token = _active.set(key)
        try:
            with self.overall.operation(key, str(kind)):
                yield
        finally:
            _active.reset(token)

    def finishing(self, status="finished"):
        if self.overall:
            self.overall.end(("root", "prepare"), "done" if status == "finished" else "failed")
            self.overall.start(("root", "finalize"))

    def finish(self, status):
        if self.overall:
            self.finishing(status)
            self.overall.end(("root", "finalize"), "done" if status == "finished" else "failed")
            self.overall.save()

    def activity(self, text):
        if text:
            with self._lock:
                self._activity = str(text)
                self._updated = time.time()

    @contextmanager
    def measure(self, label, unit, total=None):
        key = uuid.uuid4().hex
        parent = _active.get()
        # A whole opaque workflow is not the same thing as its current upload.
        # Only a planned, specific operation may use its measured fraction.
        correlate = self.overall and parent and parent[1] not in ("work", "prepare", "finalize")
        with self._lock:
            self._operations[key] = {"label": str(label), "unit": str(unit),
                                     "done": 0, "total": _number(total)}
            self._activity = str(label)
            self._updated = time.time()

        def update(done, expected=_MISSING):
            with self._lock:
                op = self._operations.get(key)
                if op is None:
                    return
                value = _number(done)
                if value is None:
                    return
                if expected is not _MISSING:
                    op["total"] = _number(expected)
                # An upload can restart from zero after a reconnect. Show the
                # actual offset, not a historical maximum that hides a retry.
                op["done"] = min(value, op["total"]) if op["total"] is not None else value
                if correlate and op["total"] and op["total"] > 0:
                    self.overall.fraction(parent, op["done"] / op["total"])
                self._updated = time.time()
        try:
            yield update
        finally:
            with self._lock:
                self._operations.pop(key, None)
                if correlate:
                    self.overall.fraction(parent, None)
                self._updated = time.time()

    def snapshot(self, status="running", summary=""):
        with self._lock:
            operations = [dict(op) for op in self._operations.values()]
            activity, updated = self._activity, self._updated
        if status != "running":
            complete = status == "finished"
            return {"mode": "complete" if complete else "stopped", "pct": 100 if complete else None,
                    "current": summary or activity, "scope": "run", "updated": updated,
                    "measurements": []}
        if self.overall:
            return dict(self.overall.snapshot(status), current=activity, updated=updated,
                        measurements=operations)
        units = {op["unit"] for op in operations}
        if operations:
            activity = " · ".join(dict.fromkeys(op["label"] for op in operations))
        known = bool(operations) and len(units) == 1 and all(
            op["total"] is not None and op["total"] > 0 for op in operations)
        done = sum(op["done"] for op in operations) if len(units) == 1 else None
        total = sum(op["total"] for op in operations) if known else None
        # Bytes from concurrent transfers add by bytes, never by site averages.
        pct = round(min(100, done / total * 100), 1) if known else None
        return {"mode": "measured" if known else "indeterminate", "pct": pct,
                "current": activity, "scope": "current work", "done": done, "total": total,
                "unit": next(iter(units)) if len(units) == 1 else "", "updated": updated,
                "measurements": operations}


def measured_upload(fn):
    """Observe real SFTP offsets, including small files, resumed and retried uploads."""
    @wraps(fn)
    def wrapped(self, local_path, remote_path, progress=None, *args, **kwargs):
        tracker = current()
        if tracker is None or _upload.get():
            return fn(self, local_path, remote_path, progress, *args, **kwargs)
        import os
        total = os.path.getsize(local_path)
        token = _upload.set(True)
        try:
            with tracker.measure("Uploading " + os.path.basename(local_path), "bytes", total) as update:
                def cb(done, expected):
                    update(done, expected)
                    if progress:
                        progress(done, expected)
                result = fn(self, local_path, remote_path, cb, *args, **kwargs)
                update(total, total)
                return result
        finally:
            _upload.reset(token)
    return wrapped


class StreamMeasurement:
    """A remote scanner may move from byte processing to file processing."""
    def __init__(self, tracker, prefix=""):
        self.tracker, self.prefix = tracker, prefix
        self._measurement = None
        self._key = None

    def event(self, event):
        if self.tracker is None or not isinstance(event, dict):
            return
        label, unit = str(event.get("label") or ""), event.get("unit")
        if not label or unit not in ("bytes", "files", "rows") or _number(event.get("done")) is None:
            return
        if self._key != (label, unit):
            self.close()
            self._measurement = self.tracker.measure(self.prefix + label, unit, event.get("total"))
            self._update = self._measurement.__enter__()
            self._key = (label, unit)
        self._update(event["done"], event.get("total"))

    def close(self):
        if self._measurement is not None:
            self._measurement.__exit__(None, None, None)
            self._measurement, self._key = None, None
