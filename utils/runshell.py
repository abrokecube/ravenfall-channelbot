import asyncio
import subprocess
import logging

import psutil

from bot.config import get_settings

# Configure logger for this module
logger = logging.getLogger(__name__)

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

async def stop_process(box_name, process_name):
    shellcmd = (
        f"\"{get_settings().sandboxie_start_path}\" /box:{box_name} /silent /wait "
        f"taskkill /f /im {process_name}"
    )
    await runshell(shellcmd)
    await asyncio.sleep(5)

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
    names = set()
    # Sandboxie may print the number of processes before the ids. Taken as an
    # id, it can only add a process that isn't the box's.
    for word in (output or "").split():
        if not word.isdigit():
            continue
        try:
            names.add(psutil.Process(int(word)).name().lower())
        except psutil.Error:
            pass
    return names

async def restart_process(box_name, process_name, startup_command: str):
    await stop_process(box_name, process_name)
    return await start_process(box_name, startup_command)
