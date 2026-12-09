"""Attachment compatibility helpers for provider-native model input."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import mimetypes
from collections.abc import Awaitable
from typing import Any

DEFAULT_NATIVE_IMAGE_MIME_TYPES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    }
)

_MIME_ALIASES = {
    "image/jpg": "image/jpeg",
}

# Attachments always reach model providers inline, never as URLs: a private
# instance's artifact URLs are unreachable from outside, and LiteLLM downloads
# URLs with a blocking client on the event loop. Anthropic caps a Messages
# request at 32 MB, the strictest of the supported providers (OpenAI accepts
# 50 MB, Gemini 100 MB of inline data), so one attachment is at most 20 MiB raw
# (about 27 MiB as base64) and one request carries at most 28 MiB of encoded
# attachment data.
MAX_INLINE_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_INLINE_REQUEST_BYTES = 28 * 1024 * 1024
# Native text documents can expand into prompt tokens after context estimation.
MAX_INLINE_TEXT_ATTACHMENT_BYTES = 50_000

# Gemini accepts at most 100 MB of inline data per request; base64 adds a third.
MAX_NATIVE_VIDEO_BYTES = 64 * 1024 * 1024
# Each admitted analysis holds the raw video, its base64 copy and the serialized
# request until inference returns; bound how many the controller holds at once.
native_video_slots = asyncio.Semaphore(2)


def normalize_mime_type(value: object) -> str | None:
    """Return a normalized MIME type, ignoring parameters."""

    if not isinstance(value, str):
        return None
    mime_type = value.split(";", 1)[0].strip().lower()
    if not mime_type:
        return None
    return _MIME_ALIASES.get(mime_type, mime_type)


def inline_text_size_error(mime_type: object, size_bytes: int) -> str | None:
    """Explain why native text must stay a reference, or return None."""
    normalized = normalize_mime_type(mime_type)
    if (
        normalized
        and normalized.startswith("text/")
        and size_bytes > MAX_INLINE_TEXT_ATTACHMENT_BYTES
    ):
        return (
            f"its {normalized} content is {size_bytes} bytes, above the "
            f"{MAX_INLINE_TEXT_ATTACHMENT_BYTES}-byte native text limit"
        )
    return None


def infer_mime_type(value: object, *, filename: object = None) -> str | None:
    """Return a normalized MIME type from explicit metadata or filename."""

    mime_type = normalize_mime_type(value)
    if mime_type is not None:
        return mime_type
    if isinstance(filename, str) and filename.strip():
        guessed, _encoding = mimetypes.guess_type(filename)
        return normalize_mime_type(guessed)
    return None


def native_image_mime_types(model_info: Any) -> frozenset[str]:
    """Return MIME types accepted for provider-native image input.

    The model capability flag says whether image input exists at all; this
    helper describes which image encodings are safe to project into native
    model message parts.  Providers may override the default with
    ``supported_image_mime_types`` when they explicitly support additional
    formats.
    """

    configured = getattr(model_info, "supported_image_mime_types", None)
    if isinstance(configured, list | tuple | set | frozenset):
        values = {
            normalized
            for item in configured
            if (normalized := normalize_mime_type(item)) is not None
        }
        if values:
            return frozenset(values)
    return DEFAULT_NATIVE_IMAGE_MIME_TYPES


def supports_native_image_input(
    model_info: Any,
    mime_type: object,
    *,
    filename: object = None,
) -> bool:
    """Return whether a model should receive this image as native input."""

    if not bool(getattr(model_info, "supports_vision", False)):
        return False
    normalized = infer_mime_type(mime_type, filename=filename)
    if normalized is None:
        return False
    return normalized in native_image_mime_types(model_info)


def supports_native_video_input(model_info: Any) -> bool:
    """Return whether a model was explicitly enabled for native video input.

    Generic file input does not imply video understanding (Claude and GPT accept
    files but not video), so only the account-verified video flag counts.
    """

    return bool(getattr(model_info, "supports_video_input", False))


def is_video_mime_type(mime_type: object) -> bool:
    """Return whether content is video, whatever artifact kind it was stored as."""

    normalized = normalize_mime_type(mime_type)
    return normalized is not None and normalized.startswith("video/")


def inline_size_error(size_bytes: int) -> str | None:
    """Return why an attachment is too large to send inline, or None when it fits."""

    if size_bytes <= MAX_INLINE_ATTACHMENT_BYTES:
        return None
    return (
        f"Attachment is {_megabytes(size_bytes)} MB; model providers receive attachments "
        f"inline, limited to {_megabytes(MAX_INLINE_ATTACHMENT_BYTES)} MB per attachment."
    )


def _megabytes(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):.1f}".removesuffix(".0")


async def inline_data_url(content: bytes, media_type: str) -> str:
    """Return ``content`` as a base64 data URL, encoded off the event loop."""

    return await asyncio.to_thread(_data_url, content, media_type)


def video_size_error(size_bytes: int) -> str | None:
    """Return why a video is too large for native analysis, or None when it fits."""

    if size_bytes <= MAX_NATIVE_VIDEO_BYTES:
        return None
    return (
        f"Video is {size_bytes // (1024 * 1024)} MB; native video analysis accepts "
        f"at most {MAX_NATIVE_VIDEO_BYTES // (1024 * 1024)} MB."
    )


async def native_video_block(content: bytes, mime_type: object) -> dict[str, Any]:
    """Return the inline media block that Gemini receives as native video input.

    The video travels inline because LiteLLM downloads remote media URLs with a
    blocking client on the event loop, which stalls the controller for large files.
    Callers hold ``native_video_slots`` from loading the bytes until inference ends.
    """

    if (error := video_size_error(len(content))) is not None:
        raise ValueError(error)
    # Gemini names QuickTime (iPhone .mov) video/mov.
    media_type = "video/mov" if mime_type == "video/quicktime" else str(mime_type or "video/mp4")
    data_url = await finish_before_cancel(asyncio.to_thread(_data_url, content, media_type))
    return {"type": "image_url", "image_url": {"url": data_url, "format": media_type}}


async def finish_before_cancel[T](awaitable: Awaitable[T]) -> T:
    """Await work whose worker thread outlives cancellation, then propagate it.

    A cancelled ``asyncio.to_thread`` keeps reading or encoding in its thread; the
    caller must keep its ``native_video_slots`` slot until that memory is released.
    """

    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # The cancellation is re-raised below; only the abandoned work's outcome is dropped.
        with contextlib.suppress(BaseException):
            await task
        raise


def _data_url(content: bytes, media_type: str) -> str:
    return f"data:{media_type};base64,{base64.b64encode(content).decode('ascii')}"
