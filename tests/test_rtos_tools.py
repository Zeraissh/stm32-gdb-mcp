"""Unit tests for FreeRTOS MCP tools (detect_rtos, read_freertos, capture_rtos_snapshot)."""

import json
from types import SimpleNamespace

import pytest

from mcp_server.tools import rtos_tools


class _FakeFreeRTOSInspector:
    def __init__(self):
        self.calls = []

    def detect(self):
        self.calls.append(("detect",))
        return {"detected": True, "rtos": "FreeRTOS"}

    def read_current_task(self):
        self.calls.append(("current_task",))
        return {"name": "ControlTask", "priority": 3}

    def read_tasks(self, max_priorities=None, max_tasks=64):
        self.calls.append(("tasks", max_priorities, max_tasks))
        return {"tasks": [{"name": "ControlTask"}]}

    def read_task_lists(self, max_priorities=None, max_tasks=128):
        self.calls.append(("task_lists", max_priorities, max_tasks))
        return {"ready": ["ControlTask"], "delayed": []}

    def read_queue(self, handle):
        self.calls.append(("queue", handle))
        return {"handle": handle, "messages_waiting": 2}

    def read_mutex(self, handle):
        self.calls.append(("mutex", handle))
        return {"handle": handle, "holder": "ControlTask"}

    def read_heap(self):
        self.calls.append(("heap",))
        return {"free_bytes": 4096}

    def capture_snapshot(self):
        self.calls.append(("snapshot",))
        return {"detected": True, "current_task": {"name": "ControlTask"}}


def _ctx():
    inspector = _FakeFreeRTOSInspector()
    return SimpleNamespace(freertos_inspector=inspector), inspector


def test_detect_rtos_and_capture_snapshot():
    ctx, inspector = _ctx()

    det = json.loads(rtos_tools.detect_rtos(ctx, {})[0].text)
    assert det["ok"] is True
    assert det["data"] == {"detected": True, "rtos": "FreeRTOS"}

    snap = json.loads(rtos_tools.capture_rtos_snapshot(ctx, {})[0].text)
    assert snap["ok"] is True
    assert snap["data"]["detected"] is True
    assert ("detect",) in inspector.calls
    assert ("snapshot",) in inspector.calls


def test_read_freertos_all_branches_and_unknown_what():
    ctx, inspector = _ctx()

    cur = json.loads(rtos_tools.read_freertos(ctx, {"what": "current_task"})[0].text)
    assert cur["data"] == {"what": "current_task", "name": "ControlTask", "priority": 3}

    tasks = json.loads(rtos_tools.read_freertos(ctx, {"what": "tasks", "max_priorities": 8, "max_tasks": 16})[0].text)
    assert tasks["data"]["what"] == "tasks"
    assert ("tasks", 8, 16) in inspector.calls

    lists = json.loads(rtos_tools.read_freertos(ctx, {"what": "task_lists", "max_tasks": 32})[0].text)
    assert lists["data"]["what"] == "task_lists"
    assert ("task_lists", None, 32) in inspector.calls

    q = json.loads(rtos_tools.read_freertos(ctx, {"what": "queue", "handle": "xCmdQueue"})[0].text)
    assert q["data"] == {"what": "queue", "handle": "xCmdQueue", "messages_waiting": 2}

    m = json.loads(rtos_tools.read_freertos(ctx, {"what": "mutex", "handle": "xBusMutex"})[0].text)
    assert m["data"] == {"what": "mutex", "handle": "xBusMutex", "holder": "ControlTask"}

    h = json.loads(rtos_tools.read_freertos(ctx, {"what": "heap"})[0].text)
    assert h["data"] == {"what": "heap", "free_bytes": 4096}

    with pytest.raises(ValueError, match="Unknown read_freertos what"):
        rtos_tools.read_freertos(ctx, {"what": "bogus"})
