"""Bounded ffmpeg/ffprobe processes: deadline, cancellation and the voice transcoder."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
from pathlib import Path

import pytest

from cognis.audio.media_process import MediaProcessError, run_media
from cognis.audio.preprocessing import transcode_audio_for_stt


def _fake_tool(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def hanging_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "child.pid"
    # The tool starts a grandchild in its group to prove the whole group is killed.
    _fake_tool(bin_dir, "ffmpeg", f"sleep 600 & echo $! > {pid_file}\nwait")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return pid_file


async def _wait_for(path: Path) -> int:
    for _ in range(100):
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        await asyncio.sleep(0.02)
    raise AssertionError("fake tool did not start")


@pytest.mark.asyncio
async def test_hanging_tool_is_killed_and_reaped_on_timeout(
    hanging_ffmpeg: Path, tmp_path: Path
) -> None:
    with pytest.raises(MediaProcessError) as exc:
        await run_media("ffmpeg", [], cwd=tmp_path, deadline_seconds=0.5, operation="test")
    assert exc.value.code == "media_timeout"
    grandchild = await _wait_for(hanging_ffmpeg)
    await asyncio.sleep(0.1)
    assert not _alive(grandchild)


@pytest.mark.asyncio
async def test_hanging_tool_is_killed_and_reaped_on_cancellation(
    hanging_ffmpeg: Path, tmp_path: Path
) -> None:
    task = asyncio.create_task(
        run_media("ffmpeg", [], cwd=tmp_path, deadline_seconds=60, operation="test")
    )
    grandchild = await _wait_for(hanging_ffmpeg)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    assert not _alive(grandchild)


@pytest.mark.asyncio
async def test_missing_tool_has_a_content_free_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(MediaProcessError) as exc:
        await run_media("ffprobe", [], cwd=tmp_path, deadline_seconds=5, operation="test")
    assert exc.value.code == "media_tool_missing"


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_voice_transcoder_converts_through_the_runner(tmp_path: Path) -> None:
    source = tmp_path / "tone.amr"
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-ar", "8000", "-ac", "1", "-c:a", "libopencore_amrnb", "-y", str(source),
    )  # fmt: skip
    if await process.wait() != 0:
        source = tmp_path / "tone.aiff"
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-y", str(source),
        )  # fmt: skip
        assert await process.wait() == 0
    output, mime, name = await transcode_audio_for_stt(
        source.read_bytes(), mime_type="audio/x-unknown", filename=source.name
    )
    assert mime == "audio/wav" and name == "voice-input.wav"
    assert output[:4] == b"RIFF" and len(output) > 8000


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_voice_transcoder_rejects_non_file_protocols(tmp_path: Path) -> None:
    playlist = b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:9/a.ts\n"
    with pytest.raises(RuntimeError, match="could not be converted"):
        await transcode_audio_for_stt(playlist, mime_type="audio/x-mpegurl", filename="list.m3u8")
