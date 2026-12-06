"""A `compute` worker process, started by `pool.py` as `python -I worker.py`.

Runs scripts with `lang.py` outside the bot's process, so a long script never holds the
bot's GIL and the pool can kill it at its time or memory limit. Uses only the standard
library and reads no settings or `.env`.

Protocol, one JSON object per line:
- stdin, first line: {"exp_for_level": [...], "item_values": {...}, "hard_timeout": seconds,
  "max_memory_bytes": bytes} (the `game.*` tables, and the limits at which the worker exits
  on its own with `EXIT_TIMEOUT` or `EXIT_MEMORY`, in case the pool can't kill it)
- stdin, then one job per line: {"script": str, "results": {name: value} | null,
  "max_output"?: chars}
- stdout, one reply per job: {"ok": true, "output": {"result"?: str, "printed"?: str,
  "random_seed"?: str}}
  or {"ok": false, "error": str}
"""

import json
import os
import sys
import threading
import time

# `-I` leaves the script's folder off sys.path. Append it (after the standard library) so
# `lang` imports without any of its siblings shadowing a standard module.
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import lang  # noqa: E402

# Deep script recursion needs Python recursion; the script's own depth limit
# (`Limits.max_depth`) stops it long before these.
RECURSION_LIMIT = 50_000
THREAD_STACK_BYTES = 128 * 1024 * 1024  # the largest Windows accepts is just under 256 MB


# The largest output cap a job may ask for.
MAX_OUTPUT_LIMIT = 50_000

EXIT_TIMEOUT = 3
EXIT_MEMORY = 4
WATCHDOG_SECONDS = 0.05

_job_started: list[float | None] = [None]


def _windows_memory() -> "callable | None":
    """A function returning this process's memory use in bytes (the larger of its working
    set and its private bytes), or None if it can't be read."""
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    get_info = kernel32.K32GetProcessMemoryInfo
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    get_info.restype = wintypes.BOOL
    handle = kernel32.GetCurrentProcess()
    counters = Counters()
    counters.cb = ctypes.sizeof(Counters)

    def read() -> int:
        if not get_info(handle, ctypes.byref(counters), counters.cb):
            return 0
        return max(counters.WorkingSetSize, counters.PagefileUsage)

    return read


def _limit_memory(max_bytes: int) -> "callable | None":
    """Caps this process's memory. Returns a function the watchdog polls for the current
    use (Windows), or None when the OS enforces the cap itself (`RLIMIT_AS`)."""
    if sys.platform == "win32":
        try:
            return _windows_memory()
        except (OSError, AttributeError):
            return None
    try:
        import resource

        # Address space runs well above resident memory, so allow some headroom
        resource.setrlimit(resource.RLIMIT_AS, (max_bytes * 2, max_bytes * 2))
    except (ImportError, ValueError, OSError):
        pass
    return None


def _watchdog(hard_timeout: float | None, max_bytes: int | None, memory) -> None:
    """Exits the process when a job runs past `hard_timeout` or memory goes over `max_bytes`.

    The pool enforces its own, lower limits and kills the worker first; this is the backstop
    for when the pool can't (the bot died, or couldn't read the worker's memory).
    """
    while True:
        time.sleep(WATCHDOG_SECONDS)
        if memory is not None and max_bytes and memory() > max_bytes:
            os._exit(EXIT_MEMORY)
        started = _job_started[0]
        if hard_timeout and started is not None and time.monotonic() - started > hard_timeout:
            os._exit(EXIT_TIMEOUT)


def handle(line: str) -> dict:
    try:
        job = json.loads(line)
        result = lang.run_script(job["script"], job.get("results") or None)
        max_output = job.get("max_output")
        if not isinstance(max_output, int) or not 0 < max_output <= MAX_OUTPUT_LIMIT:
            max_output = lang.MAX_OUTPUT_CHARS
        return {"ok": True, "output": lang.format_output(result, max_output)}
    except lang.ScriptError as e:
        return {"ok": False, "error": str(e)}
    except MemoryError:
        return {"ok": False, "error": "Out of memory"}
    except Exception as e:  # a bug in the interpreter; report it rather than die
        return {"ok": False, "error": f"Internal error: {type(e).__name__}: {e}"}


def main() -> None:
    out = sys.stdout
    sys.stdout = sys.stderr  # nothing else may write to the reply stream
    lang.LIMITS = lang.WORKER_LIMITS
    init = json.loads(sys.stdin.readline() or "{}")
    lang.set_game_data(init.get("exp_for_level"), init.get("item_values"))
    hard_timeout = init.get("hard_timeout")
    max_bytes = init.get("max_memory_bytes")
    memory = _limit_memory(int(max_bytes)) if max_bytes else None
    threading.Thread(target=_watchdog, args=(hard_timeout, max_bytes, memory), daemon=True).start()
    for line in sys.stdin:
        if not line.strip():
            continue
        _job_started[0] = time.monotonic()
        reply = handle(line)
        _job_started[0] = None
        out.write(json.dumps(reply) + "\n")
        out.flush()


if __name__ == "__main__":
    sys.setrecursionlimit(RECURSION_LIMIT)
    threading.stack_size(THREAD_STACK_BYTES)
    runner = threading.Thread(target=main, name="compute-worker")
    runner.start()
    runner.join()
