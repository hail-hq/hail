"""Runs a native file decoder in a child process with no credentials.

Untrusted files (email attachments, verification documents) are decoded by
``python -m <module>`` in a child process: its environment holds only
``PATH``, the module sets its own CPU and memory limits, and the child is
killed when the time is up or the caller stops waiting. A crash, a hang or
a memory bug in a native decoder never reaches the service process or its
credentials. Used by the voicebot's attachment reader and the verification
document reader.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import weakref
from collections.abc import AsyncIterator

__all__ = ["LARGE_FILE_BYTES", "large_file_slot", "run_isolated"]


async def run_isolated(
    module: str,
    *args: str,
    stdin: bytes,
    timeout_s: float,
    max_output: int,
) -> bytes:
    """The child's stdout. Raises ``TimeoutError`` past ``timeout_s``, and
    ``ValueError`` when the child fails, writes nothing, or writes more than
    ``max_output`` bytes. The child is killed on any way out."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        module,
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(stdin), timeout_s)
        if process.returncode or not stdout or len(stdout) > max_output:
            raise ValueError("the file could not be decoded")
        return stdout
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


# A file over this may be read with more memory (``knowledge.decode``).
LARGE_FILE_BYTES = 10 * 1024**2
# Large files are read one at a time in a process, whoever asks: each may use
# more memory, and live calls run beside it. One
# semaphore per event loop (tests run several loops; the API runs one).
_large_slots: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


@contextlib.asynccontextmanager
async def large_file_slot(
    size_bytes: int, wait_s: float | None = None
) -> AsyncIterator[None]:
    """Hold this from the download to the end of its read. A file that
    is not large waits for nothing. ``TimeoutError`` when the slot is not
    free within ``wait_s``."""
    if size_bytes <= LARGE_FILE_BYTES:
        yield
        return
    slot = _large_slots.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(1))
    await asyncio.wait_for(slot.acquire(), wait_s)
    try:
        yield
    finally:
        slot.release()
