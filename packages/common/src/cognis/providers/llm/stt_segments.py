"""Timed transcription segments, per-model speech-to-text limits and delivery evidence.

Portable between the controller and the executor: both send the same request
fields, parse the same provider payloads and report the same failure details.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from cognis.models.config import SpeechSegment

# Negotiated at executor.ready: the executor returns segments, accepts the
# measured input duration for usage and reports non-delivery evidence.
STT_SEGMENTS_PROTOCOL = "stt_segments_v1"

_MB = 1024 * 1024


class SpeechNotDelivered(RuntimeError):
    """Evidence that the request never left Cognis (no executor, no connection)."""


class AudioTooLarge(ValueError):
    """The audio exceeds the selected transcription model's size limit."""


class SpeechCapabilityMissing(RuntimeError):
    """The selected executor cannot serve recording transcription."""


@dataclass(frozen=True)
class SttCapabilities:
    """Conservative provider limits; values not reported by any model catalog."""

    max_bytes: int = 25 * _MB
    max_seconds: int = 600
    segments: bool = False
    diarization: bool = False


def stt_capabilities(model: str, provider_preset: str | None) -> SttCapabilities:
    """Limits and features for one resolved transcription model."""
    name = model.rsplit("/", 1)[-1].lower()
    if (provider_preset or "").lower() == "elevenlabs" or name.startswith("scribe"):
        if "realtime" in name or "live" in name:
            return SttCapabilities(max_bytes=1024 * _MB, max_seconds=3600)
        return SttCapabilities(
            max_bytes=1024 * _MB, max_seconds=3600, segments=True, diarization=True
        )
    if "diarize" in name:
        return SttCapabilities(max_seconds=1400, segments=True, diarization=True)
    if "whisper" in name:
        return SttCapabilities(max_seconds=1500, segments=True)
    if "gpt-4o" in name and "transcribe" in name:
        return SttCapabilities(max_seconds=1500)
    return SttCapabilities()


def openai_request_fields(model: str, *, segments: bool) -> dict[str, str]:
    """Form fields for an OpenAI-compatible transcription request."""
    name = model.rsplit("/", 1)[-1].lower()
    if "diarize" in name:
        return {"response_format": "diarized_json", "chunking_strategy": "auto"}
    if name == "whisper-1" or (segments and "whisper" in name):
        fields = {"response_format": "verbose_json"}
        if segments:
            fields["timestamp_granularities[]"] = "segment"
        return fields
    return {}


def elevenlabs_request_fields(*, segments: bool) -> dict[str, str]:
    """Scribe returns word timestamps; diarization labels speakers."""
    if not segments:
        return {}
    return {"timestamps_granularity": "word", "diarize": "true"}


def _ms(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return None
    return int(round(float(value) * 1000))


def parse_openai_segments(payload: dict[str, Any]) -> list[SpeechSegment] | None:
    """verbose_json and diarized_json segments, in seconds from the audio start."""
    raw = payload.get("segments")
    if not isinstance(raw, list):
        return None
    segments = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        start, end = _ms(item.get("start")), _ms(item.get("end"))
        if start is None or end is None or end < start:
            continue
        speaker = item.get("speaker")
        segments.append(
            SpeechSegment(
                start_ms=start,
                end_ms=end,
                text=item["text"].strip(),
                speaker=str(speaker)[:100] if isinstance(speaker, str | int) else None,
            )
        )
    return segments


def parse_elevenlabs_segments(payload: dict[str, Any]) -> list[SpeechSegment] | None:
    """Group Scribe words into utterances at speaker changes and pauses."""
    words = payload.get("words")
    if not isinstance(words, list):
        return None
    segments: list[SpeechSegment] = []
    text: list[str] = []
    start = end = 0
    speaker: str | None = None

    def flush() -> None:
        joined = "".join(text).strip()
        if joined:
            segments.append(SpeechSegment(start_ms=start, end_ms=end, text=joined, speaker=speaker))
        text.clear()

    for word in words:
        if not isinstance(word, dict) or not isinstance(word.get("text"), str):
            continue
        if word.get("type") not in {"word", "spacing", None}:
            continue
        w_start, w_end = _ms(word.get("start")), _ms(word.get("end"))
        if w_start is None or w_end is None:
            continue
        label = word.get("speaker_id")
        label = str(label)[:100] if isinstance(label, str | int) else None
        if (
            word.get("type") != "spacing"
            and text
            and (label != speaker or w_start - end > 1500 or end - start > 30_000)
        ):
            flush()
        if not text:
            if word.get("type") == "spacing":
                continue
            start, speaker = w_start, label
        text.append(word["text"])
        if word.get("type") != "spacing":
            end = max(end, w_end)
    flush()
    return segments


def _not_sent(exc: BaseException) -> bool:
    cause: BaseException | None = exc
    for _ in range(8):
        if cause is None:
            return False
        if isinstance(cause, httpx.ConnectError | httpx.ConnectTimeout):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


def _status(exc: BaseException) -> int | None:
    cause: BaseException | None = exc
    for _ in range(8):
        if cause is None:
            return None
        if isinstance(cause, httpx.HTTPStatusError):
            return cause.response.status_code
        cause = cause.__cause__ or cause.__context__
    return None


def transcription_failure_details(exc: BaseException) -> dict[str, Any]:
    """Content-free evidence of how far a failed transcription request got."""
    if _not_sent(exc):
        return {"delivery": "not_sent"}
    status = _status(exc)
    return {"status_code": status} if status is not None else {}
