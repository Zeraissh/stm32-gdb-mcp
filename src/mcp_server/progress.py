"""MCP progress notifications for long tool calls.

Flashing, building, ``run_and_wait`` and ``flash_and_run`` take seconds to
minutes, and a tool call is otherwise silent until it returns. Clients either
show a frozen spinner or give up at their request timeout -- and some (the
TypeScript SDK's ``resetTimeoutOnProgress``) only keep waiting when progress
arrives. When the client asked for progress (``_meta.progressToken`` on the
request), this module sends it:

* a heartbeat while a dispatch is running ("flash_and_run: 8s elapsed, last:
  flashing"), so even an uninstrumented tool is visibly alive;
* explicit stage reports from handlers via :func:`report_progress` -- which is
  safe to call from the worker thread the dispatch runs on, and a no-op when no
  client is listening (tests, clients without progress support).

Progress values only ever increase, as the protocol requires.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import threading
import time
from typing import Any

HEARTBEAT_FIRST_SEC = 3.0
HEARTBEAT_EVERY_SEC = 5.0

_current: contextvars.ContextVar[ProgressReporter | None] = contextvars.ContextVar(
    "stm32_gdb_mcp_progress", default=None
)


def _accepts_message(session: Any) -> bool:
    try:
        return "message" in inspect.signature(session.send_progress_notification).parameters
    except (TypeError, ValueError, AttributeError):
        return False


class ProgressReporter:
    """Sends progress for one client request; callable from any thread."""

    def __init__(self, session: Any, token: str | int, loop: asyncio.AbstractEventLoop):
        self._session = session
        self._token = token
        self._loop = loop
        self._lock = threading.Lock()
        self._progress = 0.0
        self._with_message = _accepts_message(session)
        self.last_message: str | None = None
        self.sent = 0

    def report(self, message: str | None = None, progress: float | None = None,
               total: float | None = None, *, heartbeat: bool = False) -> None:
        with self._lock:
            step = 0.01 if heartbeat else 1.0
            value = self._progress + step if progress is None else max(float(progress), self._progress + 0.01)
            self._progress = value
            if message and not heartbeat:
                self.last_message = message
            self.sent += 1
        kwargs: dict[str, Any] = {"total": total}
        if self._with_message and message:
            kwargs["message"] = message
        try:
            coro = self._session.send_progress_notification(self._token, value, **kwargs)
        except Exception:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        try:
            if running is self._loop:
                task = self._loop.create_task(coro)
                task.add_done_callback(_swallow)
            else:
                future = asyncio.run_coroutine_threadsafe(coro, self._loop)
                future.add_done_callback(_swallow)
        except RuntimeError:  # loop closed: the client is gone
            coro.close()


def _swallow(future) -> None:
    with contextlib.suppress(BaseException):
        future.result()


def current() -> ProgressReporter | None:
    return _current.get()


def report_progress(message: str, progress: float | None = None, total: float | None = None) -> None:
    """Stage report from a handler. No-op unless the client asked for progress."""
    reporter = _current.get()
    if reporter is not None:
        reporter.report(message, progress, total)


def install_for_request(server: Any) -> ProgressReporter | None:
    """Bind a reporter to the current request if it carries a progress token.

    Reuses the one already bound (call/batch re-enter handle_call_tool for each
    inner step, all inside the same client request).
    """
    existing = _current.get()
    if existing is not None:
        return existing
    try:
        ctx = server.request_context
    except LookupError:  # called directly (tests, scenarios), not from a client request
        return None
    meta = getattr(ctx, "meta", None)
    token = getattr(meta, "progressToken", None) if meta is not None else None
    if token is None:
        return None
    reporter = ProgressReporter(ctx.session, token, asyncio.get_running_loop())
    _current.set(reporter)
    return reporter


async def heartbeat(reporter: ProgressReporter, label: str) -> None:
    """Report every few seconds until cancelled."""
    start = time.monotonic()
    await asyncio.sleep(HEARTBEAT_FIRST_SEC)
    while True:
        elapsed = time.monotonic() - start
        last = f", last: {reporter.last_message}" if reporter.last_message else ""
        reporter.report(f"{label}: {elapsed:.0f}s elapsed{last}", heartbeat=True)
        await asyncio.sleep(HEARTBEAT_EVERY_SEC)


@contextlib.asynccontextmanager
async def heartbeat_while(reporter: ProgressReporter | None, label: str):
    if reporter is None:
        yield
        return
    task = asyncio.create_task(heartbeat(reporter, label))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
