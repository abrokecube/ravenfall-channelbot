"""A pool of `compute` worker processes (`worker.py`).

A script can run for up to `timeout` seconds without blocking the bot: the interpreter is
pure Python and would hold the GIL, so it runs in a child process instead of a thread,
where the pool can also kill it. A worker that goes over its time or memory limit, or
dies, is killed and replaced.

The pool doesn't belong to an event loop. The bot runs several (see CLAUDE.md), so each
job runs in a thread from `asyncio.to_thread`, and workers are plain `subprocess.Popen`
processes shared by every loop.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import psutil

logger = logging.getLogger(__name__)

_WORKER = Path(__file__).with_name("worker.py")
EXIT_MEMORY = 4  # worker.EXIT_MEMORY
POLL_SECONDS = 0.05
# Long enough for any exact calculation; a runaway simulation fails fast instead of holding
# a worker (and the agent) for a minute.
DEFAULT_TIMEOUT_SECONDS = 15.0
TIMEOUT_HINT = (
    "Use exact math instead of simulating (a closed form, or a loop over probabilities rather "
    "than random trials), or far fewer iterations."
)


class ComputeError(Exception):
    """The script failed, was stopped, or couldn't run. The message is for the model."""


class _Worker:
    def __init__(self, init_line: str):
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(_WORKER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            text=True,
            encoding="utf-8",
        )
        self.lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._read, name=f"compute-reader-{self.proc.pid}", daemon=True).start()
        try:
            self.ps: psutil.Process | None = psutil.Process(self.proc.pid)
        except psutil.Error:
            self.ps = None
        self.send(init_line)

    def _read(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self.lines.put(line)
        except (OSError, ValueError):
            pass
        self.lines.put(None)

    def send(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def rss(self) -> int:
        """Memory in use by the worker. On Windows a venv's python.exe is a launcher that runs
        the real interpreter as its child, so children count too."""
        if self.ps is None:
            return 0
        total = 0
        try:
            total += self.ps.memory_info().rss
            for child in self.ps.children(recursive=True):
                try:
                    total += child.memory_info().rss
                except psutil.Error:
                    pass
        except psutil.Error:
            pass
        return total

    def alive(self) -> bool:
        return self.proc.poll() is None

    def kill(self) -> None:
        if self.ps is not None:
            try:
                children = self.ps.children(recursive=True)
            except psutil.Error:
                children = []
            for child in children:
                try:
                    child.kill()
                except psutil.Error:
                    pass
        try:
            self.proc.kill()
        except OSError:
            pass
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass


class ComputePool:
    """Runs `compute` scripts in up to `size` worker processes at once.

    Args:
        size: Workers kept running, and the most scripts that run at the same time.
        timeout: Seconds one script may run before its worker is killed.
        memory_mb: A worker using more memory than this is killed.
        max_waiting: Scripts that may wait for a free worker; more are refused.
        game_data: The `game.*` tables sent to each worker when it starts
            (`{"exp_for_level": [...], "item_values": {...}}`).
    """

    def __init__(
        self,
        size: int = 2,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        memory_mb: int = 512,
        max_waiting: int = 8,
        game_data: dict[str, Any] | None = None,
    ):
        self.size = max(1, int(size))
        self.timeout = float(timeout)
        self.memory_bytes = int(memory_mb) * 1024 * 1024
        self.max_waiting = max_waiting
        # The worker's own backstop limits, a little past the pool's, which normally act first
        self._init_line = json.dumps({
            **(game_data or {}),
            "hard_timeout": self.timeout + 30,
            "max_memory_bytes": int(self.memory_bytes * 1.25) or None,
        })
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(self.size)
        self._idle: list[_Worker] = []
        self._starting = 0
        self._busy = 0
        self._waiting = 0
        self._closed = False

    # Workers

    def warm(self) -> None:
        """Starts workers in the background until `size` exist."""
        with self._lock:
            if self._closed:
                return
            missing = self.size - len(self._idle) - self._starting - self._busy
            self._starting += max(0, missing)
        for _ in range(max(0, missing)):
            threading.Thread(target=self._start_one, name="compute-start", daemon=True).start()

    def _start_one(self) -> None:
        try:
            worker = _Worker(self._init_line)
        except Exception:
            logger.warning("Couldn't start a compute worker", exc_info=True)
            with self._lock:
                self._starting -= 1
            return
        with self._lock:
            self._starting -= 1
            if self._closed:
                worker.kill()
                return
            self._idle.append(worker)

    def _checkout(self) -> _Worker:
        with self._lock:
            while self._idle:
                worker = self._idle.pop()
                if worker.alive():
                    self._busy += 1
                    return worker
                worker.kill()
            self._busy += 1
        try:
            return _Worker(self._init_line)
        except Exception:
            with self._lock:
                self._busy -= 1
            raise

    def _checkin(self, worker: _Worker, healthy: bool) -> None:
        with self._lock:
            self._busy -= 1
            if healthy and not self._closed and worker.alive():
                self._idle.append(worker)
                return
        worker.kill()

    def close(self) -> None:
        """Kills every idle worker; busy ones are killed when their script ends."""
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for worker in idle:
            worker.kill()

    # Jobs

    def run_sync(
        self,
        script: str,
        results: dict[str, Any] | None,
        cancel: threading.Event | None = None,
        max_output: int | None = None,
    ) -> dict[str, str]:
        """Runs one script, blocking the calling thread. See `run`."""
        cancel = cancel or threading.Event()
        job: dict[str, Any] = {"script": script, "results": results}
        if max_output is not None:
            job["max_output"] = max_output
        payload = json.dumps(job)
        with self._lock:
            if self._closed:
                raise ComputeError("The compute pool is shut down")
            if self._waiting >= self.max_waiting:
                raise ComputeError("Too many scripts are running; try again shortly")
            self._waiting += 1
        try:
            while not self._slots.acquire(timeout=POLL_SECONDS * 4):
                if cancel.is_set():
                    raise ComputeError("Cancelled")
        finally:
            with self._lock:
                self._waiting -= 1
        try:
            return self._run_on_worker(payload, cancel)
        finally:
            self._slots.release()
            self.warm()

    def _run_on_worker(self, payload: str, cancel: threading.Event) -> dict[str, str]:
        try:
            worker = self._checkout()
        except Exception as e:
            raise ComputeError(f"Couldn't start a compute worker: {e}") from None
        healthy = False
        try:
            try:
                worker.send(payload)
            except OSError:
                raise ComputeError("The compute worker stopped unexpectedly") from None
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    line = worker.lines.get(timeout=POLL_SECONDS)
                except queue.Empty:
                    if cancel.is_set():
                        raise ComputeError("Cancelled") from None
                    if time.monotonic() > deadline:
                        raise ComputeError(
                            f"The script was stopped after {self.timeout:g} seconds. {TIMEOUT_HINT}"
                        ) from None
                    if self.memory_bytes and worker.rss() > self.memory_bytes:
                        raise ComputeError(
                            f"The script was stopped for using over {self.memory_bytes // (1024 * 1024)} MB of memory"
                        ) from None
                    continue
                if line is None:
                    try:
                        code = worker.proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        code = None
                    if code == EXIT_MEMORY:
                        raise ComputeError(
                            f"The script was stopped for using over {self.memory_bytes // (1024 * 1024)} MB of memory"
                        )
                    raise ComputeError("The script crashed the compute worker (likely too deep or too large)")
                reply = json.loads(line)
                healthy = True
                if not reply.get("ok"):
                    raise ComputeError(reply.get("error") or "The script failed")
                return reply["output"]
        finally:
            self._checkin(worker, healthy)

    async def run(
        self, script: str, results: dict[str, Any] | None = None, max_output: int | None = None,
    ) -> dict[str, str]:
        """Runs a script in a worker without blocking the event loop.

        Args:
            script: The script text.
            results: Named tool results (`r1`, ...) the script may read.
            max_output: Where to cut the result and printed text; `lang.MAX_OUTPUT_CHARS`
                when omitted.

        Returns:
            The worker's output: `{"result": repr}` and/or `{"printed": text}`, plus
            `{"random_seed": ...}` when the script drew random numbers.

        Raises:
            ComputeError: The script failed or was refused, went over a limit, or the
                pool is full. Cancelling the awaiting task kills the script's worker.
        """
        cancel = threading.Event()
        try:
            return await asyncio.to_thread(self.run_sync, script, results, cancel, max_output)
        except asyncio.CancelledError:
            cancel.set()
            raise


_POOL: ComputePool | None = None
_POOL_LOCK = threading.Lock()


def _game_data(item_values_path: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    try:
        from ravenpy import experience_for_level

        from bot.ai_help.scripting.lang import MAX_LEVEL

        data["exp_for_level"] = [int(experience_for_level(level)) for level in range(MAX_LEVEL + 1)]
    except Exception:
        logger.warning("Couldn't load the exp table for compute", exc_info=True)
    try:
        data["item_values"] = json.loads(Path(item_values_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("Couldn't read item values from %s for compute", item_values_path)
    return data


def game_data() -> dict[str, Any]:
    """The `game.*` tables: exp per level from ravenpy, and the item credit values."""
    from bot.config import get_settings

    try:
        path = get_settings().item_values_path
    except Exception:
        path = "data/item_values.json"
    return _game_data(path)


def get_pool() -> ComputePool:
    """The process's compute pool, created (and warmed) on first use from the settings."""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            from bot.config import get_settings

            s = get_settings()
            _POOL = ComputePool(
                size=s.ai_help_compute_workers,
                timeout=s.ai_help_compute_timeout_seconds,
                memory_mb=s.ai_help_compute_memory_mb,
                game_data=game_data(),
            )
            atexit.register(_POOL.close)
        pool = _POOL
    pool.warm()
    return pool


def set_pool(pool: ComputePool | None) -> ComputePool | None:
    """Replaces the process's pool (tests). Returns the old one, which the caller closes."""
    global _POOL
    with _POOL_LOCK:
        old, _POOL = _POOL, pool
    return old
