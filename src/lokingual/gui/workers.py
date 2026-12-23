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
touch widgets. A started Job is kept alive until its thread has ended; a window that closes earlier
calls ``detach(job)``.
"""
from __future__ import annotations

import atexit
import inspect
import re
import threading
import time
import traceback
from typing import Any, Callable

import shiboken6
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


_BEARER_RE = re.compile(r"(?i)bearer\s+\S+")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")


def redact_secrets(text: str) -> str:
    """Redact Bearer tokens and sk-… API keys from user-facing error text."""
    text = _BEARER_RE.sub("Bearer [redacted]", text)
    return _SK_RE.sub("sk-[redacted]", text)


class _Runner(QObject):
    log = Signal(str)
    progress = Signal(object)          # free-form payload from the job (e.g. (stats, n, total, model))
    done = Signal(object)
    failed = Signal(str)
    failed_details = Signal(str, str)
    finished = Signal()

    def __init__(self, fn: Callable[..., Any], stop: threading.Event):
        super().__init__()
        self._fn, self._stop = fn, stop
        self.details: str = ""

    def run(self) -> None:
        self.details = ""
        try:
            result = self._fn(self.log.emit, self._stop.is_set, self.progress.emit) \
                if _wants_progress(self._fn) else self._fn(self.log.emit, self._stop.is_set)
            self.done.emit(result)
        except AuthError as e:
            msg = redact_secrets(f"Access denied by the LLM provider – check the API key in Settings.\n\n{e}")
            self.failed.emit(msg)
            self.failed_details.emit(msg, "")
        except BadRequest as e:
            msg = redact_secrets(f"The provider rejected the request – check model name and URL.\n\n{e}")
            self.failed.emit(msg)
            self.failed_details.emit(msg, "")
        except (WorkspaceError, ProviderError) as e:
            msg = redact_secrets(str(e))
            self.failed.emit(msg)
            self.failed_details.emit(msg, "")
        except Exception as e:                                  # unexpected: traceback in details
            msg = redact_secrets(f"Unexpected error: {e}")
            self.details = redact_secrets(traceback.format_exc(limit=5))
            self.failed.emit(msg)
            self.failed_details.emit(msg, self.details)
        finally:
            self.finished.emit()


def _wants_progress(fn: Callable) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    pos = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return sum(1 for p in params if p.kind in pos) >= 3


_jobs: set["Job"] = set()       # started jobs whose thread has not ended (destroying a running QThread aborts)


def running_jobs() -> list["Job"]:
    """All started jobs, detached ones too, whose thread still runs."""
    return [job for job in list(_jobs) if job.is_running()]


def detach(job: "Job") -> None:
    """Cancel ``job`` and forget it: its signals no longer arrive and its owner may go away at
    once; the thread ends by itself. ``MainWindow.shutdown`` waits for what is left at the end."""
    job.cancel()
    if not shiboken6.isValid(job):
        return
    job.blockSignals(True)
    job.setParent(None)
    if job in _jobs:
        job.detached = True                    # _release deletes it
    else:
        job.deleteLater()


@atexit.register
def _end_jobs() -> None:
    for job in running_jobs():
        job.cancel()
        job._thread.wait(10000)


class Job(QObject):
    """Owns a QThread. ``fn(log, should_stop)`` or ``fn(log, should_stop, progress)``."""
    log = Signal(str)
    progress = Signal(object)
    done = Signal(object)
    failed = Signal(str)
    failed_details = Signal(str, str)
    finished = Signal()

    def __init__(self, fn: Callable[..., Any], parent: QObject | None = None):
        super().__init__(parent)
        self._stop = threading.Event()
        self.detached = False
        self._thread = QThread()
        self._runner = _Runner(fn, self._stop)
        self._runner.moveToThread(self._thread)
        self._thread.started.connect(self._runner.run)
        self._runner.log.connect(self.log)
        self._runner.progress.connect(self.progress)
        self._runner.done.connect(self.done)
        self._runner.failed.connect(self.failed)
        self._runner.failed_details.connect(self.failed_details)
        self._runner.finished.connect(self._thread.quit, Qt.ConnectionType.DirectConnection)
        self._thread.finished.connect(self.finished)

    @property
    def details(self) -> str:
        return self._runner.details

    def start(self) -> None:
        beat = _beat()
        if beat is not None:
            beat.acquire()
            self._thread.finished.connect(beat.release)
        _jobs.add(self)
        self._thread.finished.connect(self._release)
        self._thread.start()

    def _release(self) -> None:
        """The thread has ended (GUI thread)."""
        self._thread.wait(1000)
        _jobs.discard(self)
        if self.detached:
            self.deleteLater()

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
