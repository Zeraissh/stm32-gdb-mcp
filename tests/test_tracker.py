"""Unit tests for VariableTracker (lock protection, restart, error recording)."""

import threading
import time
from contextlib import contextmanager

from mcp_server.tracker import VariableTracker


class _FakeGdbClient:
    def __init__(self, fail=False):
        self.fail = fail
        self.lock_entries = 0
        self.calls = []
        self._lock = threading.Lock()

    @contextmanager
    def gdb_lock(self):
        with self._lock:
            self.lock_entries += 1
            yield

    def read_variable(self, variable: str):
        self.calls.append(variable)
        if self.fail:
            raise RuntimeError("target busy")
        return {"variable": variable, "value": len(self.calls)}


def test_variable_tracker_collects_samples_under_gdb_lock_and_restarts():
    gdb = _FakeGdbClient()
    tracker = VariableTracker(gdb)

    tracker.start("g_ticks", interval_ms=5)
    deadline = time.monotonic() + 2.0
    while len(tracker.get_data()) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)

    # Restarting replaces variable and resets buffer cleanly
    tracker.start("g_temp", interval_ms=5)
    deadline = time.monotonic() + 2.0
    while len(tracker.get_data()) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    tracker.stop()

    samples = tracker.get_data()
    assert len(samples) >= 1
    assert all(sample["response"]["variable"] == "g_temp" for sample in samples)
    assert gdb.lock_entries >= len(samples)
    assert tracker.tracking is False


def test_variable_tracker_records_errors_without_crashing_thread():
    gdb = _FakeGdbClient(fail=True)
    tracker = VariableTracker(gdb)

    tracker.start("g_bad", interval_ms=5)
    deadline = time.monotonic() + 2.0
    while len(tracker.get_data()) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    tracker.stop()

    samples = tracker.get_data()
    assert len(samples) >= 1
    assert samples[0]["error"] == "target busy"
