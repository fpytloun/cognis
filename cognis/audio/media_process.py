"""Process bounds for every controller-side ffprobe and ffmpeg call.

Media tools decode client bytes. Each call runs in its own process group with a
wall deadline, file-only protocols, capped output and a guaranteed kill and reap
on timeout or cancellation. Neither stdout nor stderr is logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from cognis.logging import get_logger

logger = get_logger(__name__)

STDERR_CAP_BYTES = 64 * 1024
MAX_DEADLINE_SECONDS = 30 * 60
# Global options placed before the inputs; ffprobe never reads stdin and has no -threads.
COMMON_ARGS = {
    "ffmpeg": ("-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "2"),
    "ffprobe": ("-hide_banner", "-loglevel", "error"),
}
FILE_ONLY = ("-protocol_whitelist", "file")


class MediaProcessError(RuntimeError):
    """A content-free media failure; ``code`` is safe to persist and show."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class MediaResult:
    """Exit status and the capped outputs of one finished process."""

    returncode: int
    stdout: bytes
    stderr: bytes


def media_deadline(duration_seconds: float | None) -> float:
    """60 s plus a tenth of the media duration, at most 30 minutes."""
    return min(60.0 + max(0.0, duration_seconds or 0.0) / 10, MAX_DEADLINE_SECONDS)


def media_tool(name: str) -> str:
    """Resolve ffmpeg or ffprobe, or fail with media_tool_missing."""
    path = shutil.which(name)
    if path is None:
        raise MediaProcessError("media_tool_missing")
    return path


async def _read_capped(stream: asyncio.StreamReader, cap: int) -> tuple[bytes, bool]:
    data = bytearray()
    overflow = False
    while chunk := await stream.read(65536):
        if len(data) + len(chunk) > cap:
            data.extend(chunk[: cap - len(data)])
            overflow = True
            # Keep draining so the child never blocks on a full pipe.
            continue
        data.extend(chunk)
    return bytes(data), overflow


def _kill_group(process: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


async def run_media(
    tool: str,
    args: Sequence[str],
    *,
    cwd: Path,
    deadline_seconds: float,
    operation: str,
    stdout_cap_bytes: int = 1024 * 1024,
    log_id: str | None = None,
) -> MediaResult:
    """Run one bounded media process; raise media_timeout on the deadline."""
    executable = media_tool(tool)
    started = monotonic()
    process = await asyncio.create_subprocess_exec(
        executable,
        *COMMON_ARGS[tool],
        *args,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None and process.stderr is not None
    stdout_task = asyncio.ensure_future(_read_capped(process.stdout, stdout_cap_bytes))
    stderr_task = asyncio.ensure_future(_read_capped(process.stderr, STDERR_CAP_BYTES))
    status = "ok"
    try:
        async with asyncio.timeout(deadline_seconds):
            returncode = await process.wait()
            (stdout, overflow), (stderr, _) = await asyncio.gather(stdout_task, stderr_task)
    except BaseException as exc:
        status = "timeout" if isinstance(exc, TimeoutError) else "cancelled"
        _kill_group(process)
        # The reap must finish even when the caller is being cancelled.
        await asyncio.shield(process.wait())
        stdout_task.cancel()
        stderr_task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        if isinstance(exc, TimeoutError):
            raise MediaProcessError("media_timeout") from exc
        raise
    finally:
        logger.info(
            "Media process finished",
            extra={
                "extra_data": {
                    "operation": operation,
                    "tool": tool,
                    "status": status,
                    "returncode": process.returncode,
                    "duration_ms": int((monotonic() - started) * 1000),
                    "recording_id": log_id,
                }
            },
        )
    if overflow:
        raise MediaProcessError("media_output_exceeded")
    return MediaResult(returncode, stdout, stderr)
