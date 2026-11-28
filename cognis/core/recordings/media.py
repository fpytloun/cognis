"""Recording media operations on staged segment files, through the bounded runner.

Owns the container, codec and stream allowlists and the four operations the
transcription worker needs: probe, speech regions, chunk encoding and the
playback copy. Every failure is a content-free ``MediaProcessError`` code.
"""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from pathlib import Path

from cognis.audio.media_process import FILE_ONLY, MediaProcessError, media_deadline, run_media

FORMAT_WHITELIST = "mov,matroska,ogg,mp3,wav,flac"
# Probed format names (first demuxer alias) that may be decoded.
ALLOWED_FORMATS = {
    "mov": "mov",
    "matroska": "matroska",
    "ogg": "ogg",
    "mp3": "mp3",
    "wav": "wav",
    "flac": "flac",
}
ALLOWED_CODECS = {
    "aac",
    "alac",
    "opus",
    "vorbis",
    "mp3",
    "flac",
    "pcm_s16le",
    "pcm_s24le",
    "pcm_f32le",
}
# Decoder names for -codec_whitelist (several codecs have more than one decoder).
DECODER_WHITELIST = (
    "aac,aac_fixed,alac,opus,libopus,vorbis,libvorbis,mp3,mp3float,flac,"
    "pcm_s16le,pcm_s24le,pcm_f32le"
)
MAX_CHANNELS = 8
WINDOW_MS = 50
SAMPLE_RATE = 16_000
MP3_BITRATE = "32k"
DURATION_TOLERANCE_MS = 2000


@dataclass(frozen=True)
class AudioStream:
    """One decodable audio stream of a probed segment."""

    index: int
    channels: int


@dataclass(frozen=True)
class Probe:
    """Validated facts about one staged segment."""

    format: str
    duration_ms: int
    streams: tuple[AudioStream, ...]

    def locate(self, channel_index: int) -> tuple[int, int]:
        """Map a recording channel index onto (audio stream ordinal, channel)."""
        remaining = channel_index
        for ordinal, stream in enumerate(self.streams):
            if remaining < stream.channels:
                return ordinal, remaining
            remaining -= stream.channels
        raise MediaProcessError("media_unsupported_streams")


def _input_args(fmt: str | None = None) -> list[str]:
    args = [*FILE_ONLY, "-format_whitelist", FORMAT_WHITELIST]
    if fmt is not None:
        args += ["-f", fmt]
    if fmt in (None, "mov"):
        args += ["-enable_drefs", "0"]
    return args


async def probe(
    path: Path,
    *,
    max_duration_ms: int,
    declared_duration_ms: int | None,
    log_id: str | None = None,
) -> Probe:
    """Probe with the allowlists; reject anything that is not plain audio."""
    result = await run_media(
        "ffprobe",
        [
            *_input_args(),
            "-show_entries",
            "format=format_name,duration:stream=index,codec_type,codec_name,channels:"
            "stream_disposition=attached_pic",
            "-of",
            "json",
            path.name,
        ],
        cwd=path.parent,
        deadline_seconds=60,
        operation="recording_probe",
        stdout_cap_bytes=256 * 1024,
        log_id=log_id,
    )
    if result.returncode != 0:
        raise MediaProcessError("media_unsupported_container")
    try:
        data = json.loads(result.stdout)
        format_name = str(data["format"]["format_name"]).split(",", 1)[0]
        declared = data["format"].get("duration")
        duration_ms = None if declared is None else int(round(float(declared) * 1000))
        raw_streams = list(data.get("streams") or [])
    except (KeyError, TypeError, ValueError) as exc:
        raise MediaProcessError("media_probe_failed") from exc
    if format_name not in ALLOWED_FORMATS:
        raise MediaProcessError("media_unsupported_container")
    streams = []
    for stream in raw_streams:
        kind = stream.get("codec_type")
        if kind == "video" and (stream.get("disposition") or {}).get("attached_pic") == 1:
            continue
        if kind != "audio":
            raise MediaProcessError("media_unsupported_streams")
        if stream.get("codec_name") not in ALLOWED_CODECS:
            raise MediaProcessError("media_unsupported_codec")
        channels = stream.get("channels")
        if not isinstance(channels, int) or not 1 <= channels <= MAX_CHANNELS:
            raise MediaProcessError("media_unsupported_streams")
        streams.append(AudioStream(index=int(stream["index"]), channels=channels))
    if not 1 <= len(streams) <= 2:
        raise MediaProcessError("media_unsupported_streams")
    if duration_ms is None:
        duration_ms = await _copied_duration_ms(
            path, ALLOWED_FORMATS[format_name], max_duration_ms=max_duration_ms, log_id=log_id
        )
    if duration_ms <= 0:
        raise MediaProcessError("media_probe_failed")
    if duration_ms > max_duration_ms:
        raise MediaProcessError("media_too_long")
    if (
        declared_duration_ms is not None
        and abs(duration_ms - declared_duration_ms) > DURATION_TOLERANCE_MS
    ):
        raise MediaProcessError("media_duration_mismatch")
    return Probe(
        format=ALLOWED_FORMATS[format_name], duration_ms=duration_ms, streams=tuple(streams)
    )


async def _copied_duration_ms(
    path: Path, fmt: str, *, max_duration_ms: int, log_id: str | None
) -> int:
    """Duration of a file whose container has none (a browser's live WebM).

    Copies the audio packets to a null muxer without decoding and reads the
    final position from the progress report.
    """
    result = await run_media(
        "ffmpeg",
        [
            *_input_args(fmt),
            "-i",
            path.name,
            "-map",
            "0:a",
            "-c",
            "copy",
            "-f",
            "null",
            "-progress",
            "pipe:1",
            "-nostats",
            "-",
        ],
        cwd=path.parent,
        deadline_seconds=media_deadline(max_duration_ms / 1000),
        operation="recording_duration",
        stdout_cap_bytes=256 * 1024,
        log_id=log_id,
    )
    if result.returncode != 0:
        raise MediaProcessError("media_probe_failed")
    positions = [
        line.split("=", 1)[1]
        for line in result.stdout.decode("ascii", errors="replace").splitlines()
        if line.startswith("out_time_us=")
    ]
    try:
        return int(positions[-1]) // 1000
    except (IndexError, ValueError) as exc:
        raise MediaProcessError("media_probe_failed") from exc


def _decode_args(path: Path, info: Probe) -> list[str]:
    return [
        *_input_args(info.format),
        "-codec_whitelist",
        DECODER_WHITELIST,
        "-t",
        f"{info.duration_ms / 1000 + 1:.3f}",
        "-i",
        path.name,
    ]


def _channel_filter(info: Probe, channel_index: int | None) -> tuple[str, str]:
    """``None`` downmixes the first audio stream (uploaded files, mixed tracks)."""
    if channel_index is None:
        return "0:a:0", "aformat=channel_layouts=mono"
    ordinal, channel = info.locate(channel_index)
    return f"0:a:{ordinal}", f"pan=mono|c0=c{channel}"


def _parse_rms(stats: Path) -> list[float]:
    """astats prints one RMS level per window; silence is -inf."""
    levels: list[float] = []
    with stats.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if "RMS_level=" not in line:
                continue
            value = line.rsplit("=", 1)[1].strip()
            try:
                level = float(value)
            except ValueError:
                level = -math.inf
            levels.append(level if math.isfinite(level) else -120.0)
    return levels


async def window_levels(
    path: Path, info: Probe, channel_index: int | None, *, scratch: Path, log_id: str | None = None
) -> list[float]:
    """RMS level in dBFS of every 50 ms window of one channel at 16 kHz mono."""
    stream, pan = _channel_filter(info, channel_index)
    stats = scratch / f"levels-{channel_index if channel_index is not None else 'mix'}.txt"
    samples = SAMPLE_RATE * WINDOW_MS // 1000
    result = await run_media(
        "ffmpeg",
        [
            *_decode_args(path, info),
            "-map",
            stream,
            "-af",
            f"{pan},aresample={SAMPLE_RATE},asetnsamples=n={samples}:p=0,"
            "astats=metadata=1:reset=1,"
            f"ametadata=print:key=lavfi.astats.Overall.RMS_level:file={stats.name}",
            "-f",
            "null",
            "-",
        ],
        cwd=scratch,
        deadline_seconds=media_deadline(info.duration_ms / 1000),
        operation="recording_levels",
        log_id=log_id,
    )
    if result.returncode != 0:
        raise MediaProcessError("media_decode_failed")
    return await asyncio.to_thread(_parse_rms, stats)


def _active(levels: list[float]) -> list[bool]:
    """Adaptive threshold above the noise floor, with hangover."""
    if not levels:
        return []
    ordered = sorted(levels)
    floor = ordered[len(ordered) // 10]
    threshold = max(floor + 12.0, -55.0)
    active = [level >= threshold for level in levels]
    hang = 6  # 300 ms
    run = 0
    for i, on in enumerate(active):
        if on:
            run = hang
        elif run > 0:
            active[i] = True
            run -= 1
    return active


def _pad_and_merge(active: list[bool], *, pad: int = 4, gap: int = 10) -> list[bool]:
    """Pad 200 ms each side and close gaps shorter than 500 ms."""
    n = len(active)
    padded = [False] * n
    for i, on in enumerate(active):
        if on:
            for j in range(max(0, i - pad), min(n, i + pad + 1)):
                padded[j] = True
    i = 0
    while i < n:
        if not padded[i]:
            j = i
            while j < n and not padded[j]:
                j += 1
            if i > 0 and j < n and j - i < gap:
                for k in range(i, j):
                    padded[k] = True
            i = j
        else:
            i += 1
    return padded


def speech_regions(levels_by_track: dict[str, list[float]]) -> dict[str, list[tuple[int, int]]]:
    """Exclusive speech regions per track in milliseconds of the segment.

    A window active on several tracks goes to the louder one, with 3 dB
    hysteresis in favour of the previous owner, so regions never overlap.
    """
    masks = {track: _pad_and_merge(_active(levels)) for track, levels in levels_by_track.items()}
    windows = max((len(m) for m in masks.values()), default=0)
    owner: str | None = None
    owners: list[str | None] = []
    for i in range(windows):
        candidates = [t for t, mask in masks.items() if i < len(mask) and mask[i]]
        if not candidates:
            owner = None
        elif len(candidates) == 1:
            owner = candidates[0]
        else:
            loudest = max(candidates, key=lambda t: levels_by_track[t][i])
            if owner not in candidates or (
                levels_by_track[loudest][i] > levels_by_track[owner][i] + 3.0
            ):
                owner = loudest
        owners.append(owner)
    regions: dict[str, list[tuple[int, int]]] = {track: [] for track in levels_by_track}
    start = 0
    for i in range(1, windows + 1):
        if i == windows or owners[i] != owners[start]:
            track = owners[start]
            if track is not None and (i - start) * WINDOW_MS >= 250:
                regions[track].append((start * WINDOW_MS, i * WINDOW_MS))
            start = i
    return regions


def quietest_split(levels: list[float], start_ms: int, end_ms: int) -> int:
    """The quietest window in the middle half of a region, in milliseconds."""
    lo = (start_ms + (end_ms - start_ms) // 4) // WINDOW_MS
    hi = max(lo + 1, (end_ms - (end_ms - start_ms) // 4) // WINDOW_MS)
    window = min(range(lo, min(hi, len(levels))), key=lambda i: levels[i], default=lo)
    return window * WINDOW_MS


async def encode_chunk(
    path: Path,
    info: Probe,
    channel_index: int | None,
    pieces: list[tuple[int, int]],
    *,
    output: Path,
    max_bytes: int,
    log_id: str | None = None,
) -> None:
    """Concatenate the pieces of one channel into MP3 mono 16 kHz."""
    stream, pan = _channel_filter(info, channel_index)
    selection = "+".join(f"between(t,{s / 1000:.3f},{e / 1000:.3f})" for s, e in pieces)
    total = sum(e - s for s, e in pieces) / 1000
    result = await run_media(
        "ffmpeg",
        [
            *_decode_args(path, info),
            "-map",
            stream,
            "-af",
            f"{pan},aselect='{selection}',asetpts=N/SR/TB,aresample={SAMPLE_RATE}",
            "-ac",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            MP3_BITRATE,
            "-fs",
            str(max_bytes),
            "-y",
            output.name,
        ],
        cwd=output.parent,
        deadline_seconds=media_deadline(max(total, info.duration_ms / 1000)),
        operation="recording_chunk",
        log_id=log_id,
    )
    if result.returncode != 0 or not await asyncio.to_thread(output.exists):
        raise MediaProcessError("media_decode_failed")
    if (await asyncio.to_thread(output.stat)).st_size >= max_bytes:
        raise MediaProcessError("media_scratch_exceeded")


async def encoded_duration_ms(path: Path, *, log_id: str | None = None) -> int:
    """Duration of the exact bytes that will be sent, padding included."""
    result = await run_media(
        "ffprobe",
        [*FILE_ONLY, "-f", "mp3", "-show_entries", "format=duration", "-of", "json", path.name],
        cwd=path.parent,
        deadline_seconds=60,
        operation="recording_measure",
        stdout_cap_bytes=64 * 1024,
        log_id=log_id,
    )
    try:
        return int(math.ceil(float(json.loads(result.stdout)["format"]["duration"]) * 1000))
    except (KeyError, TypeError, ValueError) as exc:
        raise MediaProcessError("media_probe_failed") from exc


async def playback_copy(
    path: Path, info: Probe, *, output: Path, max_bytes: int, log_id: str | None = None
) -> None:
    """AAC/M4A copy for a segment that Safari cannot play (WebM, Ogg)."""
    result = await run_media(
        "ffmpeg",
        [
            *_decode_args(path, info),
            "-map",
            "0:a",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            "-fs",
            str(max_bytes),
            "-y",
            output.name,
        ],
        cwd=output.parent,
        deadline_seconds=media_deadline(info.duration_ms / 1000),
        operation="recording_playback",
        log_id=log_id,
    )
    if result.returncode != 0 or not await asyncio.to_thread(output.exists):
        raise MediaProcessError("media_decode_failed")
    # ffmpeg stops at -fs without an error; a copy that reached it is truncated.
    if (await asyncio.to_thread(output.stat)).st_size >= max_bytes:
        await asyncio.to_thread(output.unlink)
        raise MediaProcessError("media_scratch_exceeded")
