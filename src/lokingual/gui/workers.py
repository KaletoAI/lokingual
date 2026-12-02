"""Run long operations (scan, translate, build) off the GUI thread.

Usage::

    job = Job(lambda log, should_stop: ws.scan(log=log, should_stop=should_stop))
    job.log.connect(text_edit.appendPlainText)
    job.done.connect(on_done)          # receives the function's return value
    job.failed.connect(on_error)       # receives a user-facing message (str)
    job.start()
    ...
    job.cancel()                       # cooperative: should_stop() becomes True

All signals are delivered on the GUI thread (queued connections), so slots may
touch widgets. Keep a reference to the Job until ``finished`` fires.
"""
from __future__ import annotations

import threading
import time
import traceback
from typing import Any, Callable

from PySide6.QtCore import QCoreApplication, QObject, Qt, QThread, QTimer, Signal

from ..core.llm import AuthError, BadRequest, ProviderError
from ..core import workspace as _workspace
from ..core.workspace import WorkspaceError

HEARTBEAT_MS = 20             # the GUI thread's heartbeat while a job runs
BUSY_AFTER = 0.06             # a heartbeat this late means the GUI thread is busy


class _Heartbeat(QObject):
    """Lets CPU-bound workers (core.workspace._Breather) see when the GUI thread is busy: a timer
    on the GUI thread records when the event loop last ran. Runs only while jobs run."""

    def __init__(self):
        super().__init__()
        self.last = time.monotonic()
        self.users = 0
        self.waiting = 0             # the GUI thread blocks in Job.wait(): idle, not busy
        self.timer = QTimer(self)
        self.timer.setInterval(HEARTBEAT_MS)
        self.timer.timeout.connect(self.beat)

    def beat(self) -> None:
        self.last = time.monotonic()

    def busy(self) -> bool:
        return self.users > 0 and not self.waiting and time.monotonic() - self.last > BUSY_AFTER

    def acquire(self) -> None:
        self.users += 1
        if self.users == 1:
            self.last = time.monotonic()
            self.timer.start()
            _workspace.foreground_busy = self.busy

    def release(self) -> None:
        self.users = max(0, self.users - 1)
        if not self.users:
            self.timer.stop()


_heartbeat: _Heartbeat | None = None


def _beat() -> _Heartbeat | None:
    """The heartbeat (created on first use; only from the GUI thread, None elsewhere)."""
    global _heartbeat
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() is not app.thread():
        return None
    if _heartbeat is None:
        _heartbeat = _Heartbeat()
    return _heartbeat


class _Runner(QObject):
    log = Signal(str)
    progress = Signal(object)          # free-form payload from the job (e.g. (stats, n, total, model))
    done = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, fn: Callable[..., Any], stop: threading.Event):
        super().__init__()
        self._fn, self._stop = fn, stop

    def run(self) -> None:
        try:
            result = self._fn(self.log.emit, self._stop.is_set, self.progress.emit) \
                if _wants_progress(self._fn) else self._fn(self.log.emit, self._stop.is_set)
            self.done.emit(result)
        except AuthError as e:
            self.failed.emit(f"Access denied by the LLM provider – check the API key in Settings.\n\n{e}")
        except BadRequest as e:
            self.failed.emit(f"The provider rejected the request – check model name and URL.\n\n{e}")
        except (WorkspaceError, ProviderError) as e:
            self.failed.emit(str(e))
        except Exception as e:                                  # unexpected: show details
            self.failed.emit(f"Unexpected error: {e}\n\n{traceback.format_exc(limit=5)}")
        finally:
            self.finished.emit()


def _wants_progress(fn: Callable) -> bool:
    try:
        import inspect
        return len(inspect.signature(fn).parameters) >= 3
    except (TypeError, ValueError):
        return False


class Job(QObject):
    """Owns a QThread. ``fn(log, should_stop)`` or ``fn(log, should_stop, progress)``."""
    log = Signal(str)
    progress = Signal(object)
    done = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, fn: Callable[..., Any], parent: QObject | None = None):
        super().__init__(parent)
        self._stop = threading.Event()
        self._thread = QThread()
        self._runner = _Runner(fn, self._stop)
        self._runner.moveToThread(self._thread)
        self._thread.started.connect(self._runner.run)
        self._runner.log.connect(self.log)
        self._runner.progress.connect(self.progress)
        self._runner.done.connect(self.done)
        self._runner.failed.connect(self.failed)
        self._runner.finished.connect(self._thread.quit, Qt.ConnectionType.DirectConnection)
        self._thread.finished.connect(self.finished)

    def start(self) -> None:
        beat = _beat()
        if beat is not None:
            beat.acquire()
            self._thread.finished.connect(beat.release)
        self._thread.start()

    def cancel(self) -> None:
        self._stop.set()

    def is_running(self) -> bool:
        return self._thread.isRunning()

    def wait(self, ms: int = 10000) -> bool:
        beat = _beat()
        if beat is None:
            return self._thread.wait(ms)
        beat.waiting += 1
        try:
            return self._thread.wait(ms)
        finally:
            beat.waiting -= 1
            beat.last = time.monotonic()
