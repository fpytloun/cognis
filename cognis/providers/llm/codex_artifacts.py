"""Inline authorized Cognis attachments at the model-provider boundary.

Context assembly references artifacts by URL plus ``cognis_artifact`` metadata;
no provider ever receives such a URL. Images and files become data URLs here,
and any other remote media URL is replaced with a notice, so LiteLLM never
downloads a URL synchronously on the event loop.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import logging
import threading
import warnings
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any, Literal

from PIL import Image, ImageOps, JpegImagePlugin, UnidentifiedImageError

from cognis.core.artifact_access import artifact_authorized_for_conversation
from cognis.core.attachment_compat import (
    MAX_INLINE_ATTACHMENT_BYTES,
    MAX_INLINE_REQUEST_BYTES,
    inline_data_url,
    inline_size_error,
    inline_text_size_error,
)
from cognis.models.artifact import ArtifactKind
from cognis.providers.llm.errors import MidStreamErrorCategory
from cognis.store.content_liveness import artifact_row_is_live
from cognis.store.queries import get_artifact_records

logger = logging.getLogger(__name__)

MAX_CODEX_IMAGE_DIMENSION = 2048
DEFAULT_CODEX_IMAGE_CACHE_BYTES = 64 * 1024 * 1024
MAX_CODEX_IMAGE_PIXELS = 16 * 1024 * 1024
# JPEG can reduce its decode dimensions in the codec before allocating pixels.
# Keep a separate source ceiling; other formats still use the full-decode budget.
MAX_CODEX_JPEG_SOURCE_PIXELS = 64 * 1024 * 1024
# The native worker owns this slot, including after its asyncio waiter is cancelled.
_decode_slot = threading.Lock()
# Still-image formats direct Codex accepts on the wire. Anything else that
# Pillow can decode is converted to _CONVERSION_FORMAT instead of rejected.
_SUPPORTED_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
_CONVERSION_FORMAT = "PNG"
_PNG_SAFE_MODES = frozenset({"1", "L", "LA", "P", "RGB", "RGBA"})
_FORMAT_MIME_TYPES = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}


class CodexArtifactError(ValueError):
    """An image artifact cannot be safely sent to direct Codex.

    Per-artifact problems are handled by degrading that attachment, so this
    error only escapes materialization for a deterministic request-level
    precondition. Replaying the identical request cannot fix it.
    """

    def to_payload(self) -> dict[str, Any]:
        """Return a safe, non-retryable failure payload for agent-loop recovery."""

        return {
            "category": MidStreamErrorCategory.INVALID_REQUEST.value,
            "code": type(self).__name__,
            "message": str(self),
        }


class CodexImageNormalizationCache:
    """Bound normalized image bytes without caching artifact authorization."""

    def __init__(self, *, max_bytes: int = DEFAULT_CODEX_IMAGE_CACHE_BYTES) -> None:
        self._max_bytes = max(0, max_bytes)
        self._size_bytes = 0
        self._entries: OrderedDict[str, str] = OrderedDict()
        self._lock = asyncio.Lock()

    async def data_url(self, content: bytes, *, artifact_id: str) -> str:
        """Return cached normalization after the caller reauthorizes and reloads the artifact."""

        cache_key = await asyncio.to_thread(_image_content_hash, content)
        async with self._lock:
            cached = self._entries.get(cache_key)
            if cached is not None:
                self._entries.move_to_end(cache_key)
                return cached

        # Serialize misses so concurrent requests recheck the cache after the
        # first normalization. Authorization remains the caller's responsibility.
        async with self._lock:
            cached = self._entries.get(cache_key)
            if cached is not None:
                self._entries.move_to_end(cache_key)
                return cached
            data_url = await asyncio.to_thread(
                _normalize_data_url, content, artifact_id=artifact_id
            )
            if self._max_bytes > 0 and len(data_url) <= self._max_bytes:
                self._entries[cache_key] = data_url
                self._size_bytes += len(data_url)
                while self._size_bytes > self._max_bytes:
                    _, removed = self._entries.popitem(last=False)
                    self._size_bytes -= len(removed)
            return data_url

    def clear(self) -> None:
        """Remove retained normalized image content."""

        self._entries.clear()
        self._size_bytes = 0


# (input kind, artifact_id); an image and a file reference to one artifact are
# encoded differently, so each is materialized separately.
_ArtifactInput = tuple[Literal["image", "file"], str]

_REMOTE_URL_PREFIXES = ("http://", "https://")


async def materialize_artifact_inputs(
    messages: list[dict[str, Any]],
    *,
    session_factory: Any,
    artifact_store: Any | None,
    owner_email: str | None,
    conversation_id: str | None,
    agent_id: str | None,
    session_id: str | None = None,
    llm_request_id: str | None = None,
    normalization_cache: CodexImageNormalizationCache | None = None,
) -> list[dict[str, Any]]:
    """Return a deep copy whose media parts are inline and hold no remote URL.

    Authorized artifact images become normalized image data URLs and artifact
    files become ``file_data`` data URLs. Undeliverable artifacts and every other
    remote image or file URL become a model-facing notice instead.
    """

    reference_counts = _artifact_reference_counts(messages)
    data_urls: dict[_ArtifactInput, str] = {}
    # Inputs that cannot be sent, mapped to a short model-facing reason.
    # Materialization degrades per artifact: one unreadable attachment must not
    # fail a whole request, because the identical retry would fail again.
    undeliverable: dict[_ArtifactInput, str] = {}
    if reference_counts and (not owner_email or not conversation_id):
        # Artifact access is authorized per conversation; without one nothing is sent.
        for key in reference_counts:
            undeliverable[key] = "the request has no conversation to authorize it"
        logger.warning(
            "Native attachment materialization rejected",
            extra={
                "extra_data": {
                    "count": len(reference_counts),
                    "session_id": session_id,
                    "llm_request_id": llm_request_id,
                    "category": "missing_conversation_identity",
                }
            },
        )
    elif reference_counts and owner_email and conversation_id:
        await _load_artifact_inputs(
            reference_counts,
            data_urls=data_urls,
            undeliverable=undeliverable,
            session_factory=session_factory,
            artifact_store=artifact_store,
            owner_email=owner_email,
            conversation_id=conversation_id,
            agent_id=agent_id,
            session_id=session_id,
            llm_request_id=llm_request_id,
            normalization_cache=normalization_cache,
        )

    materialized = copy.deepcopy(messages)
    rejected_remote = 0
    for message in materialized:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        message["content"], rejected = _rewrite_media_parts(
            content,
            data_urls=data_urls,
            undeliverable=undeliverable,
        )
        rejected_remote += rejected
    if rejected_remote:
        logger.warning(
            "Remote media URLs withheld from model request",
            extra={
                "extra_data": {
                    "count": rejected_remote,
                    "conversation_id": conversation_id,
                    "session_id": session_id,
                    "llm_request_id": llm_request_id,
                }
            },
        )
    return materialized


async def _load_artifact_inputs(
    reference_counts: dict[_ArtifactInput, int],
    *,
    data_urls: dict[_ArtifactInput, str],
    undeliverable: dict[_ArtifactInput, str],
    session_factory: Any,
    artifact_store: Any | None,
    owner_email: str,
    conversation_id: str,
    agent_id: str | None,
    session_id: str | None,
    llm_request_id: str | None,
    normalization_cache: CodexImageNormalizationCache | None,
) -> None:
    artifact_ids = sorted({artifact_id for _kind, artifact_id in reference_counts})
    records: dict[str, Any] = {}
    rejection_categories: dict[_ArtifactInput, str] = {}
    record_rejections: dict[str, str] = {}
    exception_types: dict[_ArtifactInput, str] = {}
    now = datetime.now(UTC)
    async with session_factory() as session:
        for record in await get_artifact_records(session, artifact_ids):
            if not _record_is_available(record, now=now):
                record_rejections[record.artifact_id] = "record_unavailable"
            elif await artifact_authorized_for_conversation(
                session,
                artifact=record,
                owner_email=owner_email,
                conversation_id=conversation_id,
                agent_id=agent_id,
                session_id=session_id,
            ):
                records[record.artifact_id] = record
            else:
                record_rejections[record.artifact_id] = "unauthorized"

    encoded_total = 0
    for key in sorted(reference_counts):
        input_kind, artifact_id = key
        selected_record: Any | None = records.get(artifact_id)
        if not _record_is_available(selected_record, now=now):
            undeliverable[key] = "it is unavailable"
            rejection_categories[key] = record_rejections.get(artifact_id, "record_missing")
            continue
        assert selected_record is not None
        if input_kind == "image" and selected_record.kind != ArtifactKind.IMAGE:
            undeliverable[key] = "it is not an image"
            rejection_categories[key] = "not_image"
            continue
        if (size_error := inline_size_error(int(selected_record.size_bytes or 0))) is not None:
            undeliverable[key] = f"it is too large ({size_error})"
            rejection_categories[key] = "source_byte_limit"
            continue
        if artifact_store is None:
            undeliverable[key] = "artifact storage is unavailable"
            rejection_categories[key] = "storage_unavailable"
            continue
        try:
            content, _stored_type = await artifact_store.async_load(
                selected_record.namespace,
                selected_record.object_id,
                selected_record.filename,
            )
        except Exception as exc:
            undeliverable[key] = "it is unavailable"
            rejection_categories[key] = "storage_load_failed"
            exception_types[key] = type(exc).__name__
            continue
        if input_kind == "file" and (size_error := inline_size_error(len(content))) is not None:
            undeliverable[key] = f"it is too large ({size_error})"
            rejection_categories[key] = "source_byte_limit"
            continue
        if input_kind == "file" and (
            reason := inline_text_size_error(_file_media_type(selected_record), len(content))
        ):
            undeliverable[key] = reason
            rejection_categories[key] = "native_text_byte_limit"
            continue
        try:
            if input_kind == "file":
                data_url = await inline_data_url(content, _file_media_type(selected_record))
            elif normalization_cache is None:
                data_url = await asyncio.to_thread(
                    _normalize_data_url,
                    content,
                    artifact_id=artifact_id,
                )
            else:
                data_url = await normalization_cache.data_url(
                    content,
                    artifact_id=artifact_id,
                )
        except CodexArtifactError as exc:
            undeliverable[key] = f"safe image normalization failed: {exc}"
            rejection_categories[key] = "normalization_failed"
            exception_types[key] = type(exc).__name__
            continue
        projected_total = encoded_total + len(data_url) * reference_counts[key]
        if projected_total > MAX_INLINE_REQUEST_BYTES:
            undeliverable[key] = (
                f"the request reached its {MAX_INLINE_REQUEST_BYTES // (1024 * 1024)} MB "
                "inline attachment limit"
            )
            rejection_categories[key] = "request_byte_limit"
            continue
        encoded_total = projected_total
        data_urls[key] = data_url

    for input_kind, artifact_id in sorted(undeliverable):
        logger.warning(
            "Native attachment materialization rejected",
            extra={
                "extra_data": {
                    "artifact_id": artifact_id,
                    "input_kind": input_kind,
                    "conversation_id": conversation_id,
                    "session_id": session_id,
                    "llm_request_id": llm_request_id,
                    "category": rejection_categories[(input_kind, artifact_id)],
                    "exception_type": exception_types.get((input_kind, artifact_id)),
                }
            },
        )


def _file_media_type(record: Any) -> str:
    mime_type = str(getattr(record, "mime_type", "") or "").split(";", 1)[0].strip().lower()
    return mime_type or "application/octet-stream"


def _rewrite_media_parts(
    content: list[Any],
    *,
    data_urls: dict[_ArtifactInput, str],
    undeliverable: dict[_ArtifactInput, str],
) -> tuple[list[Any], int]:
    """Inline artifact parts and withhold remote URLs; return the withheld count."""

    rewritten: list[Any] = []
    rejected_remote = 0
    for part in content:
        part_type = part.get("type") if isinstance(part, dict) else None
        if part_type == "image_url":
            image_url = part.get("image_url")
            metadata = (
                image_url.pop("cognis_artifact", None) if isinstance(image_url, dict) else None
            )
            artifact_id = _metadata_artifact_id(metadata)
            if artifact_id is not None and isinstance(image_url, dict):
                key: _ArtifactInput = ("image", artifact_id)
                if key in data_urls:
                    image_url["url"] = data_urls[key]
                    rewritten.append(part)
                else:
                    rewritten.append(
                        _undeliverable_notice("Image", metadata, artifact_id, undeliverable[key])
                    )
                continue
            url = image_url.get("url") if isinstance(image_url, dict) else image_url
            if _is_remote_url(url):
                rejected_remote += 1
                rewritten.append(_remote_url_notice("image"))
                continue
        elif part_type == "file":
            file_part = part.get("file")
            metadata = (
                file_part.pop("cognis_artifact", None) if isinstance(file_part, dict) else None
            )
            artifact_id = _metadata_artifact_id(metadata)
            if artifact_id is not None and isinstance(file_part, dict):
                file_key: _ArtifactInput = ("file", artifact_id)
                if file_key in data_urls:
                    filename = file_part.get("filename") or _metadata_label(metadata, artifact_id)
                    part["file"] = {"file_data": data_urls[file_key], "filename": filename}
                    rewritten.append(part)
                else:
                    rewritten.append(
                        _undeliverable_notice(
                            "File", metadata, artifact_id, undeliverable[file_key]
                        )
                    )
                continue
            if not isinstance(file_part, dict) or _file_reference_is_remote(file_part):
                rejected_remote += 1
                rewritten.append(_remote_url_notice("file"))
                continue
        elif part_type == "input_image" and _is_remote_url(part.get("image_url")):
            rejected_remote += 1
            rewritten.append(_remote_url_notice("image"))
            continue
        elif part_type == "input_file" and _file_reference_is_remote(part):
            rejected_remote += 1
            rewritten.append(_remote_url_notice("file"))
            continue
        elif part_type in {"image", "document"} and _native_source_is_remote(part):
            rejected_remote += 1
            rewritten.append(_remote_url_notice("image" if part_type == "image" else "file"))
            continue
        rewritten.append(part)
    return rewritten, rejected_remote


def _is_remote_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(_REMOTE_URL_PREFIXES)


def _file_reference_is_remote(file_part: dict[str, Any]) -> bool:
    # ``file_url`` always asks the provider (or LiteLLM) to download the file.
    return bool(file_part.get("file_url")) or any(
        _is_remote_url(file_part.get(field)) for field in ("file_data", "file_id")
    )


def _native_source_is_remote(part: dict[str, Any]) -> bool:
    # Anthropic-native blocks name a URL source as ``{"type": "url", "url": ...}``.
    source = part.get("source")
    return isinstance(source, dict) and (
        source.get("type") == "url" or _is_remote_url(source.get("url"))
    )


def _metadata_artifact_id(metadata: Any) -> str | None:
    artifact_id = metadata.get("artifact_id") if isinstance(metadata, dict) else None
    return artifact_id if isinstance(artifact_id, str) and artifact_id else None


def _metadata_label(metadata: Any, artifact_id: str) -> str:
    filename = metadata.get("filename") if isinstance(metadata, dict) else None
    return filename if isinstance(filename, str) and filename else artifact_id


def _undeliverable_notice(
    noun: str, metadata: Any, artifact_id: str, reason: str
) -> dict[str, Any]:
    label = _metadata_label(metadata, artifact_id)
    return {
        "type": "text",
        "text": (
            f'[{noun} "{label}" (artifact_id="{artifact_id}") was not sent to the '
            f"model because {reason}. Use artifact_read with that artifact_id if "
            "its content matters.]"
        ),
    }


def _remote_url_notice(noun: str) -> dict[str, Any]:
    return {
        "type": "text",
        "text": (
            f"[A remote {noun} URL was not sent to the model: Cognis sends attachments to "
            "model providers only as inline content. Save it as an artifact and use "
            "artifact_read if its content matters.]"
        ),
    }


def strip_cognis_artifact_metadata(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return provider-safe messages without Cognis-private attachment metadata."""

    projected = copy.deepcopy(messages)
    for message in projected:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            for field in ("image_url", "file"):
                value = part.get(field)
                if isinstance(value, dict):
                    value.pop("cognis_artifact", None)
    return projected


def _artifact_reference_counts(messages: list[dict[str, Any]]) -> dict[_ArtifactInput, int]:
    counts: dict[_ArtifactInput, int] = {}
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            key: _ArtifactInput
            if part.get("type") == "image_url" and isinstance(part.get("image_url"), dict):
                artifact_id = _metadata_artifact_id(part["image_url"].get("cognis_artifact"))
                if artifact_id is None:
                    continue
                key = ("image", artifact_id)
            elif part.get("type") == "file" and isinstance(part.get("file"), dict):
                artifact_id = _metadata_artifact_id(part["file"].get("cognis_artifact"))
                if artifact_id is None:
                    continue
                key = ("file", artifact_id)
            else:
                continue
            counts[key] = counts.get(key, 0) + 1
    return counts


def _record_is_available(record: Any | None, *, now: datetime) -> bool:
    if record is None or not artifact_row_is_live(record):
        return False
    raw_expires_at = getattr(record, "expires_at", None)
    if raw_expires_at is None:
        return True
    if not isinstance(raw_expires_at, datetime):
        return False
    expires_at = raw_expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at.astimezone(UTC) > now


def _normalize_image(content: bytes, *, artifact_id: str) -> tuple[bytes, str]:
    if len(content) > MAX_INLINE_ATTACHMENT_BYTES:
        raise CodexArtifactError(f"Image artifact is too large: {artifact_id}")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as image:
                source_pixel_limit = (
                    MAX_CODEX_JPEG_SOURCE_PIXELS
                    if isinstance(image, JpegImagePlugin.JpegImageFile)
                    else MAX_CODEX_IMAGE_PIXELS
                )
                if image.width * image.height > source_pixel_limit:
                    raise CodexArtifactError(f"Image exceeds source pixel budget: {artifact_id}")
                image.verify()
            with Image.open(io.BytesIO(content)) as image:
                source_format = str(image.format or "")
                animated = (
                    bool(getattr(image, "is_animated", False))
                    or int(getattr(image, "n_frames", 1)) != 1
                )
                original_size = image.size
                jpeg_backed = isinstance(image, JpegImagePlugin.JpegImageFile)
                if jpeg_backed:
                    image.draft("RGB", (MAX_CODEX_IMAGE_DIMENSION, MAX_CODEX_IMAGE_DIMENSION))
                # draft() is advisory. Check the actual decoder size before load(),
                # including for aspect ratios the JPEG codec cannot shrink enough.
                if image.width * image.height > MAX_CODEX_IMAGE_PIXELS:
                    raise CodexArtifactError(f"Image exceeds decode pixel budget: {artifact_id}")
                image.load()
                # Direct Codex accepts a narrow set of still formats. Convert
                # anything else, including the first frame of an animation,
                # rather than refusing an image the model could otherwise read.
                needs_conversion = animated or source_format not in _SUPPORTED_FORMATS
                # MPO phone photos use the JPEG decoder but contain auxiliary
                # frames. Flatten the primary frame to JPEG, never replay MPO.
                target_format = (
                    "JPEG"
                    if jpeg_backed
                    else _CONVERSION_FORMAT
                    if needs_conversion
                    else source_format
                )
                oversized = max(image.size) > MAX_CODEX_IMAGE_DIMENSION
                orientation = image.getexif().get(274, 1)
                if (
                    not needs_conversion
                    and not oversized
                    and image.size == original_size
                    and orientation == 1
                ):
                    return content, _FORMAT_MIME_TYPES[target_format]
                # Resaving strips EXIF. Apply orientation first so phone photos
                # do not become sideways when their normalized bytes are cached.
                normalized_image = ImageOps.exif_transpose(image)
                if oversized:
                    normalized_image.thumbnail(
                        (MAX_CODEX_IMAGE_DIMENSION, MAX_CODEX_IMAGE_DIMENSION),
                        Image.Resampling.LANCZOS,
                    )
                if target_format == "JPEG" and normalized_image.mode not in {"RGB", "L"}:
                    normalized_image = normalized_image.convert("RGB")
                elif target_format == "PNG" and normalized_image.mode not in _PNG_SAFE_MODES:
                    normalized_image = normalized_image.convert("RGBA")
                output = io.BytesIO()
                normalized_image.save(output, format=target_format)
                return output.getvalue(), _FORMAT_MIME_TYPES[target_format]
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise CodexArtifactError(f"Image exceeds safe dimensions: {artifact_id}") from exc
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        if isinstance(exc, CodexArtifactError):
            raise
        raise CodexArtifactError(f"Invalid image artifact: {artifact_id}") from exc


def _image_content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _normalize_data_url(content: bytes, *, artifact_id: str) -> str:
    with _decode_slot:
        encoded, mime_type = _normalize_image(content, artifact_id=artifact_id)
        return f"data:{mime_type};base64,{base64.b64encode(encoded).decode('ascii')}"
