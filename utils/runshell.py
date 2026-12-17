import asyncio
import subprocess
import logging
import time

import psutil

from bot.config import get_settings
from utils import windows

# Configure logger for this module
logger = logging.getLogger(__name__)

CLOSE_POLL_SECONDS = 0.5
KILL_WAIT_SECONDS = 5  # How long a killed process may take to be gone

async def runshell(cmd) -> str | None:
    proc = await asyncio.create_subprocess_shell(
        cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)

    stdout, stderr = await proc.communicate()
    out_text = None
    logger.debug(f'Command {cmd!r} exited with code {proc.returncode}')
    if stdout:
        stdout_text = stdout.decode()
        logger.debug(f'Command stdout: {stdout_text.replace("\n", "\\n")}')
        out_text = stdout_text
    if stderr:
        logger.error(f'Command stderr: {stderr.decode().replace("\n", "\\n")}')
    return proc.returncode, out_text

def runshell_detached(cmd):
    DETACHED_PROCESS = 0x00000008
    subprocess.Popen(
        cmd,
        shell=True,
        creationflags=DETACHED_PROCESS
    )

async def stop_process(box_name, process_name, close_timeout: float = 0):
    """Stops a box's processes of this name.

    They are killed at once, unless close_timeout is given: then those with a
    window are asked to close it first, and killed if they're still running
    that many seconds later.
    """
    if not (close_timeout and await _close_processes(box_name, process_name, close_timeout)):
        shellcmd = (
            f"\"{get_settings().sandboxie_start_path}\" /box:{box_name} /silent /wait "
            f"taskkill /f /im {process_name}"
        )
        await runshell(shellcmd)
    await asyncio.sleep(5)

async def _close_processes(box_name, process_name, timeout: float) -> bool:
    """Closes a box's processes of this name, killing those without a window and those still up after timeout.

    False if they couldn't be found or some are still running.
    """
    running = await _box_processes(box_name)
    processes = [process for process, name in running or () if name == process_name.lower()]
    if not processes:
        return False

    started = time.monotonic()
    closing = []
    for process in processes:
        label = f"{process_name} (pid {process.pid}) in box {box_name}"
        # Asked only once: Ravenfall saves its players before it closes, and
        # quits without waiting for that if it's asked again
        hwnd = windows.main_window(process.pid)
        if hwnd and windows.ask_to_close(hwnd):
            logger.info(f"Asked {label} to close")
            closing.append(process)
        else:
            logger.info(f"Killing {label}: it has no window to close")
            _kill(process)

    while closing:
        waited = time.monotonic() - started
        for process in [process for process in closing if not process.is_running()]:
            logger.info(f"{process_name} (pid {process.pid}) in box {box_name} closed itself in {waited:.1f} s")
            closing.remove(process)
        if not closing:
            break
        if waited >= timeout:
            for process in closing:
                logger.warning(
                    f"Killing {process_name} (pid {process.pid}) in box {box_name}: "
                    f"still running {waited:.0f} s after it was asked to close"
                )
                _kill(process)
            break
        await asyncio.sleep(CLOSE_POLL_SECONDS)

    # A killed process can take a moment to go
    deadline = time.monotonic() + KILL_WAIT_SECONDS
    while any(process.is_running() for process in processes):
        if time.monotonic() >= deadline:
            logger.warning(f"{process_name} in box {box_name} is still running after it was killed")
            return False
        await asyncio.sleep(CLOSE_POLL_SECONDS)
    return True

def _kill(process: psutil.Process) -> None:
    try:
        process.kill()
    except psutil.NoSuchProcess:
        pass
    except psutil.Error as e:
        logger.warning(f"Failed to kill pid {process.pid}: {e}")

async def start_process(box_name, startup_command: str):
    shellcmd = (
        f"\"{get_settings().sandboxie_start_path}\" /box:{box_name} /silent /wait "
        f"cmd /c \"{startup_command.replace("\"", "\\\"")}\""
    )
    return await runshell(shellcmd)

async def list_box_processes(box_name) -> set[str] | None:
    """The lowercase names of the processes running in a Sandboxie box.

    None if they couldn't be listed, so a caller can't mistake a failed
    listing for an empty box.
    """
    processes = await _box_processes(box_name)
    return None if processes is None else {name for _, name in processes}

async def _box_processes(box_name) -> list[tuple[psutil.Process, str]] | None:
    """The processes running in a Sandboxie box with their lowercase names, None if they couldn't be listed."""
    start_path = get_settings().sandboxie_start_path
    if not start_path or not box_name:
        return None
    try:
        code, output = await runshell(f"\"{start_path}\" /box:{box_name} /silent /listpids")
    except Exception as e:
        logger.warning(f"Failed to list the processes in box {box_name}: {e}")
        return None
    if code != 0:
        logger.warning(f"Failed to list the processes in box {box_name}: exit code {code}")
        return None
    pids = [int(word) for word in (output or "").split() if word.isdigit()]
    # Sandboxie prints the number of processes before the ids
    if pids and pids[0] == len(pids) - 1:
        pids = pids[1:]
    processes = []
    for pid in pids:
        try:
            process = psutil.Process(pid)
            processes.append((process, process.name().lower()))
        except psutil.Error:
            pass
    return processes

async def restart_process(box_name, process_name, startup_command: str, close_timeout: float = 0):
    await stop_process(box_name, process_name, close_timeout)
    return await start_process(box_name, startup_command)
