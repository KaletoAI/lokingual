"""Read a game's compiled scripts in a separate process.

The scripts are pickles from the internet. The restricted unpickler (``rpyc.py``) lets them build
nothing but data, but crafted data can still crash the interpreter (deeply nested tuples hashed as
dict keys crash CPython in C), take very long or allocate a lot. So all unpickling runs in a
separate reader process with limits on time, memory and answer size, which writes plain JSON to a
file. A crash, hang or blow-up then only ends that process and is reported as an error.

The reader is started as ``python -I -c …`` (from source) or as the Lokingual CLI executable with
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
MAX_ANSWER = 128 * 1024 ** 2              # bytes of JSON (real games: 10–20 MB)
READER_FLAG = "--lokingual-renpy-reader"
# Plugins whose ``_isolated_task`` may run in the reader (Conan Exiles decompresses Workshop mod data
# with a C Oodle library, Unreal Engine the paks of the game; ANToolkit runs TypeTreeGenerator's native library
# and reads Unity assets, Unity Localization does the same and unpacks asset bundles).
MODULES = ("lokingual.plugins.renpy", "lokingual.plugins.conan", "lokingual.plugins.antoolkit",
           "lokingual.plugins.unreal", "lokingual.plugins.unityloc")


class ScanError(ValueError):
    """The reader failed, crashed, hit a limit or answered with something unexpected."""


# ------------------------------------------------------------------ reader process
def _set_limits(memory_limit: int, max_answer: int, timeout: float) -> None:
    """Inside the reader: no crash dialogs or core dumps; memory, file size and CPU limits."""
    if os.name == "nt":
        try:
            import ctypes
            # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX: a crash ends the process silently
            ctypes.WinDLL("kernel32").SetErrorMode(0x0001 | 0x0002)
        except (OSError, AttributeError):
            pass
        return                            # memory: the parent put the reader into a job object
    try:
        import resource
    except ImportError:
        return

    def lower(which, value):
        try:
            _soft, hard = resource.getrlimit(which)
            new = value if hard == resource.RLIM_INFINITY else min(value, hard)
            resource.setrlimit(which, (new, hard))
        except (ValueError, OSError):     # e.g. macOS refuses RLIMIT_AS: the other limits still apply
            pass

    lower(resource.RLIMIT_CORE, 0)
    if memory_limit:
        lower(resource.RLIMIT_AS, memory_limit)
    if max_answer:
        lower(resource.RLIMIT_FSIZE, max_answer + 1024 * 1024)
    # ends a reader whose caller died (the caller's timeout no longer applies then)
    lower(resource.RLIMIT_CPU, int(timeout) + 30)


class _AnswerTooLarge(Exception):
    pass


class _CappedWriter:
    """A text sink that refuses to grow beyond ``limit`` characters (ASCII JSON: = bytes)."""

    def __init__(self, f, limit: int):
        self.f, self.left = f, limit

    def write(self, s: str) -> None:
        self.left -= len(s)
        if self.left < 0:
            raise _AnswerTooLarge()
        self.f.write(s)


def _write_answer(path: str, answer: dict, limit: int) -> None:
    tmp = path + ".part"
    with open(tmp, "w", encoding="ascii") as f:
        json.dump(answer, _CappedWriter(f, limit), ensure_ascii=True)
    os.replace(tmp, path)


def child_main(argv: list[str]) -> int:
    """Entry of the reader process: ``argv = [request.json, answer.json]``. Never raises (a windowed
    executable would show a dialog and wait)."""
    try:
        if len(argv) != 2:
            return 2
        request_path, answer_path = argv
        with open(request_path, encoding="utf-8") as f:
            request = json.load(f)
        limit = int(request.get("max_answer") or MAX_ANSWER)
        _set_limits(int(request.get("memory_limit") or 0), limit, float(request.get("timeout") or TIMEOUT))
        try:
            module = str(request.get("module") or MODULES[0])
            if module not in MODULES:
                raise ValueError(f"unknown reader module {module!r}")
            import importlib
            task = importlib.import_module(module)._isolated_task
            answer = {"ok": task(str(request["task"]), *request["args"])}
            _write_answer(answer_path, answer, limit)
            return 0
        except MemoryError:
            answer = {"error": "The data needs more memory than allowed."}
        except _AnswerTooLarge:
            answer = {"error": "The data produces more text than allowed."}
        except BaseException as e:            # noqa: BLE001 – report everything, the parent decides
            msg = str(e).splitlines()[0] if str(e) else ""
            answer = {"error": f"{type(e).__name__}: {msg}"[:300]}
        _write_answer(answer_path, answer, 16384)       # 300 chars, each at most 12 bytes escaped
        return 0
    except BaseException:                     # noqa: BLE001 – even the error report failed
        return 3


# ------------------------------------------------------------------ Windows job object
def _windows_start_in_job(cmd: list[str], limit: int):
    """Start ``cmd`` suspended, put it into a job object (killed as a whole when the job handle is
    closed; with a per-process memory limit), then let it run. Returns ``(Popen, job or None)``."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    k32.CreateJobObjectW.restype = wintypes.HANDLE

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

    # The job is best effort: where nested jobs are refused, the reader runs with the time limit only.
    job = None
    raw = k32.CreateJobObjectW(None, None)
    if raw:
        job = wintypes.HANDLE(raw)
        info = EXTENDED()
        JOB_OBJECT_LIMIT_PROCESS_MEMORY, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x100, 0x2000
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | (
            JOB_OBJECT_LIMIT_PROCESS_MEMORY if limit else 0)
        info.ProcessMemoryLimit = limit or 0
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            job = None
    CREATE_SUSPENDED, CREATE_NO_WINDOW = 0x4, 0x08000000
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW)
    except BaseException:
        if job:
            k32.CloseHandle(job)
        raise
    try:
        handle = wintypes.HANDLE(int(proc._handle))      # the process handle Popen keeps open
        if job and not k32.AssignProcessToJobObject(job, handle):
            k32.CloseHandle(job)
            job = None
        if ntdll.NtResumeProcess(handle) != 0:
            raise OSError("could not start the script reader")
    except BaseException:
        proc.kill()
        proc.wait()
        if job:
            k32.CloseHandle(job)
        raise
    return proc, ((k32, job) if job else None)


def _end_job(job) -> None:
    """Terminate every process of the job (the PyInstaller bootloader's child too) and close it."""
    if job:
        k32, handle = job
        k32.TerminateJobObject(handle, 1)
        k32.CloseHandle(handle)


# ------------------------------------------------------------------ caller side
def _reader_command(request: str, answer: str) -> list[str]:
    if getattr(sys, "frozen", False):
        # PyInstaller: prefer the small CLI executable next to us (no Qt to unpack) – both know READER_FLAG
        folder = os.path.dirname(sys.executable)
        cli = os.path.join(folder, "lokingual-cli.exe" if os.name == "nt" else "lokingual-cli")
        exe = cli if os.path.isfile(cli) else sys.executable
        return [exe, READER_FLAG, request, answer]
    paths = [p for p in sys.path if p and os.path.exists(p)]
    code = ("import sys, json; sys.path[:0] = json.loads(sys.argv[1]); "
            "from lokingual.plugins.renpy.isolate import child_main; sys.exit(child_main(sys.argv[2:]))")
    return [sys.executable, "-I", "-c", code, json.dumps(paths), request, answer]


def _crashed(code) -> bool:
    """Exit code of a process that died (signal on POSIX, NTSTATUS exception code on Windows)."""
    if code is None:
        return True
    return code < 0 if os.name != "nt" else (code & 0xFFFFFFFF) >= 0xC0000000


def run(task: str, *args, timeout: float = TIMEOUT, memory_limit: int = MEMORY_LIMIT,
        max_answer: int = MAX_ANSWER, module: str = MODULES[0], what: str = "the game's scripts"):
    """Run ``_isolated_task(task, *args)`` of ``module`` (one of :data:`MODULES`) in a reader process
    and return its JSON result. Raises :class:`ScanError` on failure, crash, timeout or a limit.
    ``what`` names the data in error messages."""
    if module not in MODULES:
        raise ValueError(f"unknown reader module {module!r}")
    with tempfile.TemporaryDirectory(prefix="lokingual-renpy-", ignore_cleanup_errors=True) as tmp:
        request, answer = os.path.join(tmp, "request.json"), os.path.join(tmp, "answer.json")
        with open(request, "w", encoding="utf-8") as f:
            json.dump({"task": task, "args": list(args), "module": module, "memory_limit": memory_limit,
                       "max_answer": max_answer, "timeout": timeout}, f)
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
        timed_out = False
        try:
            code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            code = None
        finally:
            _end_job(job)
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    pass
        if timed_out:
            raise ScanError(f"Reading {what} took longer than {int(timeout)} s and was stopped.")
        try:
            size = os.path.getsize(answer)
        except OSError:
            size = -1
        if size < 0:
            if _crashed(code):
                raise ScanError(f"Reading {what} crashed (exit code {code}). A file may be "
                                "damaged, crafted to crash readers, or need more memory than allowed.")
            raise ScanError(f"The script reader could not run (exit code {code}).")
        if size > max_answer + 16384:
            raise ScanError("The script reader sent a too large answer.")
        try:
            with open(answer, encoding="ascii") as f:
                msg = json.load(f)
        except (OSError, UnicodeDecodeError, ValueError) as e:
            raise ScanError("The script reader sent an unreadable answer.") from e
    if not isinstance(msg, dict) or ("ok" not in msg and "error" not in msg):
        raise ScanError("The script reader sent an unexpected answer.")
    if "error" in msg:
        raise ScanError(f"Reading {what} failed: {msg['error']}")
    return msg["ok"]
