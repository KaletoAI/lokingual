"""Read a game's compiled scripts in a separate process.

The scripts are pickles from the internet. The restricted unpickler (``rpyc.py``) lets them build
nothing but data, but crafted data can still crash the interpreter (deeply nested tuples hashed as
dict keys crash CPython in C), take very long or allocate a lot. So all unpickling runs in a
separate process with a time limit and a memory limit, which writes plain JSON to a file. A crash,
hang or memory blow-up then only ends that process and is reported as an error.

The reader is started as ``python -I -c …`` (from source) or as the Lokingual executable itself with
``--lokingual-renpy-reader`` (PyInstaller build; see ``packaging/windows/entry_*.py``). It never
re-runs the caller's main script, unlike ``multiprocessing``'s spawn mode.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

TIMEOUT = 300.0                           # seconds for one scan
MEMORY_LIMIT = 2 * 1024 ** 3              # bytes: address space (POSIX) / committed memory (Windows)
READER_FLAG = "--lokingual-renpy-reader"
_MAX_ANSWER = 512 * 1024 ** 2


class ScanError(ValueError):
    """The reader failed, crashed, hit a limit or answered with something unexpected."""


# ------------------------------------------------------------------ reader process
def _limit_memory(limit: int) -> None:
    if not limit or os.name == "nt":      # Windows: the parent puts the reader into a job object
        return
    try:
        import resource
        _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        new = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
        resource.setrlimit(resource.RLIMIT_AS, (new, hard))
    except (ImportError, ValueError, OSError):   # e.g. macOS refuses RLIMIT_AS: the time limit still applies
        pass


def child_main(argv: list[str]) -> int:
    """Entry of the reader process: ``argv = [request.json, answer.json]``."""
    if len(argv) != 2:
        return 2
    request_path, answer_path = argv
    try:
        with open(request_path, encoding="utf-8") as f:
            request = json.load(f)
        _limit_memory(int(request.get("memory_limit") or 0))
        from . import _isolated_task          # the plugin; imported only now
        answer = {"ok": _isolated_task(str(request["task"]), *request["args"])}
    except MemoryError:
        answer = {"error": "The game's scripts need more memory than allowed."}
    except BaseException as e:                # noqa: BLE001 – report everything, the parent decides
        msg = str(e).splitlines()[0] if str(e) else ""
        answer = {"error": f"{type(e).__name__}: {msg}"[:500]}
    with open(answer_path, "w", encoding="ascii") as f:
        json.dump(answer, f, ensure_ascii=True)
    return 0


# ------------------------------------------------------------------ Windows job object
def _windows_start_in_job(cmd: list[str], limit: int):
    """Start ``cmd`` suspended, put it into a job object that kills it beyond ``limit`` bytes
    (and when the job handle is closed), then let it run. Returns ``(Popen, job)``; ``job`` is None
    when the limit could not be set (the reader still runs, with the time limit only)."""
    import ctypes
    from ctypes import wintypes

    CREATE_SUSPENDED, CREATE_NO_WINDOW = 0x4, 0x08000000
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    handle = wintypes.HANDLE(int(proc._handle))          # the process handle Popen keeps open
    job = None
    try:
        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        if limit:
            raw = k32.CreateJobObjectW(None, None)
            if raw:
                job = wintypes.HANDLE(raw)
                info = EXTENDED()
                # per-process memory limit; kill everything in the job when its handle closes
                info.BasicLimitInformation.LimitFlags = 0x100 | 0x2000
                info.ProcessMemoryLimit = limit
                ok = k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) \
                    and k32.AssignProcessToJobObject(job, handle)
                if not ok:
                    k32.CloseHandle(job)
                    job = None
    finally:
        if ntdll.NtResumeProcess(handle) != 0:           # still suspended: nothing will happen, stop it
            proc.kill()
    return proc, ((k32, job) if job else None)


def _close_job(job) -> None:
    if job:
        k32, handle = job
        k32.CloseHandle(handle)


# ------------------------------------------------------------------ caller side
def _reader_command(request: str, answer: str) -> list[str]:
    if getattr(sys, "frozen", False):              # PyInstaller: the executable knows READER_FLAG
        return [sys.executable, READER_FLAG, request, answer]
    paths = [p for p in sys.path if p and os.path.isdir(p)]
    code = ("import sys, json; sys.path[:0] = json.loads(sys.argv[1]); "
            "from lokingual.plugins.renpy.isolate import child_main; sys.exit(child_main(sys.argv[2:]))")
    return [sys.executable, "-I", "-c", code, json.dumps(paths), request, answer]


def run(task: str, *args, timeout: float = TIMEOUT, memory_limit: int = MEMORY_LIMIT):
    """Run ``_isolated_task(task, *args)`` (in ``lokingual.plugins.renpy``) in a reader process and
    return its JSON result. Raises :class:`ScanError` on failure, crash, timeout or memory limit."""
    with tempfile.TemporaryDirectory(prefix="lokingual-renpy-") as tmp:
        request, answer = os.path.join(tmp, "request.json"), os.path.join(tmp, "answer.json")
        with open(request, "w", encoding="utf-8") as f:
            json.dump({"task": task, "args": list(args), "memory_limit": memory_limit}, f)
        cmd = _reader_command(request, answer)
        job = None
        try:
            if os.name == "nt":
                proc, job = _windows_start_in_job(cmd, memory_limit)
            else:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, close_fds=True)
        except OSError as e:
            raise ScanError(f"Could not start the script reader: {e}") from e
        try:
            try:
                code = proc.wait(timeout)
            except subprocess.TimeoutExpired:
                raise ScanError(f"Reading the game's scripts took longer than {int(timeout)} s "
                                "and was stopped.") from None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)
            _close_job(job)
        try:
            if os.path.getsize(answer) > _MAX_ANSWER:
                raise ScanError("The script reader sent a too large answer.")
            with open(answer, encoding="ascii") as f:
                msg = json.load(f)
        except FileNotFoundError:
            raise ScanError(f"Reading the game's scripts crashed (exit code {code}). A script file may be "
                            "damaged, crafted to crash readers, or need more memory than allowed.") from None
        except (OSError, UnicodeDecodeError, ValueError) as e:
            raise ScanError("The script reader sent an unreadable answer.") from e
    if not isinstance(msg, dict) or ("ok" not in msg and "error" not in msg):
        raise ScanError("The script reader sent an unexpected answer.")
    if "error" in msg:
        raise ScanError(f"Reading the game's scripts failed: {msg['error']}")
    return msg["ok"]
