"""Audio preprocessing for STT pipelines.

Lifted from ``cognis/channels/inbound.py`` so the channel inbound flow and
the new web STT route share one implementation.

These helpers normalize incoming audio (any browser/channel format) into a
MIME type and filename a transcription provider will accept. Formats already
in the supported set pass through; unsupported formats are converted to WAV
via ``ffmpeg``.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path
from typing import Any

from cognis.audio.media_process import FILE_ONLY, MediaProcessError, media_tool, run_media
from cognis.logging import get_logger

logger = get_logger(__name__)


STT_DEFAULT_SUPPORTED_AUDIO_MIME_TYPES: dict[str, tuple[str, str]] = {
    "audio/mpeg": ("audio/mpeg", ".mp3"),
    "audio/mp3": ("audio/mpeg", ".mp3"),
    "audio/mp4": ("audio/mp4", ".m4a"),
    "audio/x-m4a": ("audio/mp4", ".m4a"),
    "audio/wav": ("audio/wav", ".wav"),
    "audio/x-wav": ("audio/wav", ".wav"),
    "audio/webm": ("audio/webm", ".webm"),
    "audio/ogg": ("audio/ogg", ".ogg"),
    "audio/oga": ("audio/ogg", ".oga"),
    "audio/flac": ("audio/flac", ".flac"),
}

_STT_AUDIO_EXTENSION_BY_MIME: dict[str, tuple[str, str]] = {
    **STT_DEFAULT_SUPPORTED_AUDIO_MIME_TYPES,
    "audio/aac": ("audio/aac", ".aac"),
    "audio/x-aac": ("audio/aac", ".aac"),
    "audio/opus": ("audio/opus", ".opus"),
    "audio/x-opus": ("audio/opus", ".opus"),
    "audio/amr": ("audio/amr", ".amr"),
}

_STT_TRANSCODE_TARGET_MIME = "audio/wav"
_STT_TRANSCODE_TARGET_EXTENSION = ".wav"
# Voice messages carry no trusted duration; bound wall time and output instead.
_STT_TRANSCODE_DEADLINE_SECONDS = 120.0
_STT_TRANSCODE_MAX_OUTPUT_BYTES = 200 * 1024 * 1024


def normalized_audio_filename(filename: str, default_stem: str = "attachment") -> str:
    """Return a sanitized filename, falling back to ``default_stem`` if empty."""
    candidate = Path(filename).name if filename else default_stem
    if candidate:
        return candidate
    return default_stem


def normalize_audio_mime_type(mime_type: str | None) -> str:
    """Return a lower-case audio MIME type without parameters."""

    if not isinstance(mime_type, str):
        return ""
    return mime_type.split(";", 1)[0].strip().lower()


def stt_supported_audio_mime_types(
    *,
    model: str | None = None,
    model_info: Any | None = None,
) -> list[str]:
    """Return the list of MIME types the STT provider/model accepts."""
    configured = getattr(model_info, "supported_audio_mime_types", None)
    if isinstance(configured, list) and configured:
        return [str(item).strip().lower() for item in configured if str(item).strip()]
    return sorted(STT_DEFAULT_SUPPORTED_AUDIO_MIME_TYPES)


def _stt_passthrough_target(
    mime_type: str,
    filename: str,
    *,
    supported_mime_types: list[str] | None = None,
) -> tuple[str, str] | None:
    supported = {item.strip().lower() for item in (supported_mime_types or []) if item.strip()}
    if supported:
        supported_map = {
            mime: _STT_AUDIO_EXTENSION_BY_MIME.get(mime, (mime, Path(filename).suffix or ".bin"))
            for mime in supported
        }
        for alias, target in _STT_AUDIO_EXTENSION_BY_MIME.items():
            if target[0] in supported:
                supported_map.setdefault(alias, target)
    else:
        supported_map = STT_DEFAULT_SUPPORTED_AUDIO_MIME_TYPES
    normalized = supported_map.get(normalize_audio_mime_type(mime_type))
    if normalized is None:
        return None
    normalized_mime, extension = normalized
    path = Path(normalized_audio_filename(filename))
    if path.suffix.lower() == extension:
        return normalized_mime, path.name
    return normalized_mime, f"{path.stem or 'attachment'}{extension}"


async def transcode_audio_for_stt(
    content: bytes,
    *,
    mime_type: str,
    filename: str,
) -> tuple[bytes, str, str]:
    """Run ``ffmpeg`` to convert *content* to WAV.

    Raises ``RuntimeError`` with a user-facing message when ffmpeg is missing
    or fails. Callers can surface the message verbatim.
    """
    try:
        media_tool("ffmpeg")
    except MediaProcessError:
        logger.warning(
            "audio preprocessing: ffmpeg required but unavailable",
            extra={"extra_data": {"mime_type": mime_type}},
        )
        raise RuntimeError(
            "I couldn't transcribe that voice message because its audio format requires ffmpeg "
            "conversion and ffmpeg is not installed on the host. Install ffmpeg or send "
            "MP3/M4A/WAV/OGG/WebM audio."
        ) from None

    # Cognis chooses every name in the scratch directory; the client filename
    # only contributes a sanitized suffix.
    suffix = "".join(c for c in Path(filename).suffix[:10] if c.isalnum() or c == ".") or ".bin"
    scratch = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="cognis_stt_"))
    try:
        input_path = scratch / f"input{suffix}"
        output_path = scratch / f"output{_STT_TRANSCODE_TARGET_EXTENSION}"
        await asyncio.to_thread(input_path.write_bytes, content)
        try:
            result = await run_media(
                "ffmpeg",
                [
                    *FILE_ONLY,
                    "-i",
                    input_path.name,
                    "-vn",
                    "-fs",
                    str(_STT_TRANSCODE_MAX_OUTPUT_BYTES),
                    "-y",
                    output_path.name,
                ],
                cwd=scratch,
                deadline_seconds=_STT_TRANSCODE_DEADLINE_SECONDS,
                operation="voice_transcode",
            )
            returncode: int | None = result.returncode
            failure: str | None = None
        except MediaProcessError as exc:
            returncode = None
            failure = exc.code
        exists = await asyncio.to_thread(output_path.exists)
        if failure is not None or returncode != 0 or not exists:
            logger.warning(
                "audio preprocessing: ffmpeg failed to normalize audio",
                extra={
                    "extra_data": {
                        "mime_type": mime_type,
                        "returncode": returncode,
                        "failure": failure,
                    }
                },
            )
            raise RuntimeError(
                "I couldn't transcribe that voice message because its audio format could not be "
                "converted. The recording may be corrupted, empty, or unsupported."
            )
        output = await asyncio.to_thread(output_path.read_bytes)
        return output, _STT_TRANSCODE_TARGET_MIME, "voice-input.wav"
    finally:
        await asyncio.to_thread(shutil.rmtree, scratch, True)


async def prepare_audio_for_stt(
    content: bytes,
    *,
    mime_type: str,
    filename: str,
    supported_mime_types: list[str] | None = None,
) -> tuple[bytes, str, str]:
    """Return ``(audio_bytes, mime_type, filename)`` ready for STT.

    Pass-through when the input MIME is already supported; otherwise
    transcode via ``ffmpeg``.
    """
    passthrough = _stt_passthrough_target(
        mime_type,
        filename,
        supported_mime_types=supported_mime_types,
    )
    if passthrough is not None:
        normalized_mime, normalized_filename = passthrough
        return content, normalized_mime, normalized_filename
    return await transcode_audio_for_stt(content, mime_type=mime_type, filename=filename)
