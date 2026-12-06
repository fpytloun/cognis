"""Authorization, normalization, and byte resolution for rich deliverable media."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Iterator
from copy import deepcopy
from datetime import UTC, datetime
from io import BytesIO
from typing import Any, cast

from PIL import Image, UnidentifiedImageError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cognis import json_codec as json
from cognis.core.artifact_access import artifact_authorized_for_conversation
from cognis.core.svg_sanitizer import sanitize_svg
from cognis.models.deliverable import RICH_DELIVERABLE_MAX_BYTES, RichPayloadValidationError
from cognis.models.rich_actions import ACTION_FILE_MAX_BYTES
from cognis.models.rich_data import BlockData, DeliverableDataResponse
from cognis.models.rich_genealogy import document_refs, with_granted_documents
from cognis.models.rich_live import (
    LIVE_BLOCKS,
    photo_refs,
    without_ungranted_photos,
)
from cognis.rendering.chart_colors import dominant_hue_token
from cognis.store.content_liveness import artifact_live_clause, artifact_row_is_live
from cognis.store.models import ArtifactRecordRow, DeliverableActionRun
from cognis.store.queries import get_artifact_record, mark_artifacts_attached

RICH_MEDIA_MAX_BYTES = 10 * 1024 * 1024
RICH_MEDIA_MAX_DIMENSION = 16_384
RICH_MEDIA_MAX_PIXELS = 64_000_000
SAFE_RICH_MEDIA_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
# A person profile's documents: scans as raster images or PDFs, up to the action upload size.
SAFE_RICH_DOCUMENT_MIME_TYPES = SAFE_RICH_MEDIA_MIME_TYPES | {"application/pdf"}
RICH_DOCUMENT_MAX_BYTES = ACTION_FILE_MAX_BYTES
SVG_MIME_TYPE = "image/svg+xml"
# Only the viewer identity icon may be SVG: it is sanitized on every read and
# served as an image under a sandboxing CSP, never inlined as markup.
SAFE_RICH_ICON_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", SVG_MIME_TYPE})
RICH_ICON_MAX_BYTES = 2 * 1024 * 1024
RICH_SVG_ICON_MAX_BYTES = 64 * 1024
_MEDIA_FIELDS = ("alt", "credit", "source_url", "role", "aspect_ratio", "focal_point")


def _media_error(
    path: str, expected: str, received: Any, reason: str
) -> RichPayloadValidationError:
    return RichPayloadValidationError(
        reason=reason,
        path=path,
        expected=expected,
        received=received,
    )


def _image_dimensions(content: bytes, mime_type: str) -> tuple[int, int] | None:
    try:
        with Image.open(BytesIO(content)) as image:
            detected_mime = Image.MIME.get(image.format or "")
            dimensions = image.size
            if detected_mime != mime_type:
                return None
            image.verify()
            return dimensions
    except (
        Image.DecompressionBombError,
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        ValueError,
    ):
        return None


ICON_ACCENT_SAMPLE = 32
# Decoding converts the whole image to RGBA before it is reduced, so the pixel count bounds the memory used.
ICON_ACCENT_MAX_PIXELS = 4_000_000


def icon_dominant_hue(content: bytes) -> str | None:
    """Hue token of a raster icon's dominant colour, from a bounded 32x32 sample.

    Deterministic: the same bytes always give the same token. Transparent pixels
    and near-neutral colours are ignored; None when nothing chromatic is left, and
    for an image above ``ICON_ACCENT_MAX_PIXELS`` (it is never decoded).
    """
    try:
        with Image.open(BytesIO(content)) as image:
            if image.width * image.height > ICON_ACCENT_MAX_PIXELS:
                return None
            image.draft("RGB", (ICON_ACCENT_SAMPLE * 2, ICON_ACCENT_SAMPLE * 2))
            sample = image.convert("RGBA").resize(
                (ICON_ACCENT_SAMPLE, ICON_ACCENT_SAMPLE), Image.Resampling.BOX
            )
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        return None
    raw = sample.tobytes()
    return dominant_hue_token(
        (raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 4) if raw[i + 3] >= 128
    )


async def _stored_icon_hue(
    session: AsyncSession, artifact_store: Any, entry: dict[str, Any]
) -> str | None:
    """Hue token of an already-authorized raster icon, read back from its artifact."""
    ref = entry.get("artifact_ref")
    row = await get_artifact_record(session, ref) if isinstance(ref, str) else None
    if row is None or not artifact_row_is_live(row) or _expired(row):
        return None
    if int(row.size_bytes or 0) <= 0 or int(row.size_bytes) > RICH_ICON_MAX_BYTES:
        return None
    try:
        content, _mime = await artifact_store.async_load(row.namespace, row.object_id, row.filename)
    except FileNotFoundError:
        return None
    # Fresh authorization rejects an object that no longer matches its recorded size; the read-back does too.
    if len(content) > RICH_ICON_MAX_BYTES:
        return None
    return await asyncio.to_thread(icon_dominant_hue, content)


def _document_blocks(payload: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    from cognis.rendering.rich_pages import rich_block_roots

    for blocks, path in rich_block_roots(payload):
        yield from _iter_blocks(blocks, path)


def _iter_blocks(blocks: list[Any], path: str = "$.blocks") -> Iterator[tuple[dict[str, Any], str]]:
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            continue
        block_path = f"{path}[{index}]"
        yield cast(dict[str, Any], block), f"{block_path}.media"
        if block.get("type") == "data_table":
            for column_index, column in enumerate(block.get("columns", [])):
                if isinstance(column, dict) and column.get("format") == "image":
                    images = column.get("images", [])
                    if not isinstance(images, list):
                        raise _media_error(
                            f"{block_path}.columns[{column_index}].images",
                            "array of authorized image media declarations",
                            images,
                            "invalid_rich_media",
                        )
                    for image_index, image in enumerate(images):
                        yield (
                            {"media": image},
                            (f"{block_path}.columns[{column_index}].images[{image_index}]"),
                        )
        if block.get("type") == "product_comparison":
            for product_index, product in enumerate(block.get("products", [])):
                media_list = product.get("media", []) if isinstance(product, dict) else []
                if not isinstance(media_list, list):
                    raise _media_error(
                        f"{block_path}.products[{product_index}].media",
                        "array of authorized image media declarations",
                        media_list,
                        "invalid_rich_media",
                    )
                for image_index, image in enumerate(media_list):
                    yield (
                        {"media": image},
                        f"{block_path}.products[{product_index}].media[{image_index}]",
                    )
        for key in ("blocks", "children"):
            children = block.get(key)
            if isinstance(children, list):
                yield from _iter_blocks(children, f"{block_path}.{key}")
        if block.get("type") in {"accordion", "gallery", "modal", "tabs"}:
            items = block.get("items")
            if isinstance(items, list):
                yield from _iter_blocks(items, f"{block_path}.items")


def _media_ref(media: dict[str, Any]) -> str | None:
    for key in ("ref", "artifact_id", "content_ref"):
        value = media.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _icon_media(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The viewer identity icon when it declares an image rather than an icon-set name."""
    metadata = payload.get("metadata")
    identity = metadata.get("viewer_identity") if isinstance(metadata, dict) else None
    icon = identity.get("icon") if isinstance(identity, dict) else None
    if isinstance(icon, dict) and ("ref" in icon or "key" in icon):
        return icon
    return None


def rich_payload_has_media(payload: dict[str, Any]) -> bool:
    """Return whether any authored block or the viewer identity icon declares media."""

    return _icon_media(payload) is not None or any(
        block.get("media") is not None for block, _path in _document_blocks(payload)
    )


async def authorize_rich_media(
    session: AsyncSession,
    artifact_store: Any,
    payload: dict[str, Any],
    *,
    owner_email: str,
    accessor_conversation_id: str,
    accessor_agent_id: str | None,
    retain: bool = True,
    base_revision_id: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Validate and normalize media, optionally retaining referenced artifacts."""

    if "media_manifest" in payload:
        raise _media_error(
            "$.media_manifest",
            "omitted; this field is controller-owned",
            payload["media_manifest"],
            "reserved_rich_media_manifest",
        )
    manifest: dict[str, dict[str, Any]] = {}
    base_manifest: dict[str, Any] = {}
    if base_revision_id is not None:
        from cognis.core.content_refs import authorize_supersedes_target
        from cognis.store.deliverable_storage import hydrate_deliverable_payload

        base = await authorize_supersedes_target(
            session,
            base_revision_id,
            user_email=owner_email,
            accessor_conversation_id=accessor_conversation_id,
            accessor_agent_id=accessor_agent_id,
        )
        await hydrate_deliverable_payload(base, artifact_store)
        base_manifest = (base.rich_payload or {}).get("media_manifest", {})
    retained: set[str] = set()
    targets = [(block.get("media"), path, False) for block, path in _document_blocks(payload)]
    if (icon := _icon_media(payload)) is not None:
        targets.append((icon, "$.metadata.viewer_identity.icon", True))
    for media, media_path, is_icon in targets:
        if media is None:
            continue
        allowed_mime_types = SAFE_RICH_ICON_MIME_TYPES if is_icon else SAFE_RICH_MEDIA_MIME_TYPES
        if not isinstance(media, dict):
            raise _media_error(
                media_path,
                "object containing ref and optional media metadata",
                media,
                "invalid_rich_media",
            )
        ref = _media_ref(media)
        if ref is None and isinstance(media.get("key"), str):
            key = media["key"]
            entry = base_manifest.get(key)
            if not isinstance(entry, dict):
                raise _media_error(
                    f"{media_path}.key",
                    "media key from the base revision",
                    key,
                    "unknown_rich_media_key",
                )
            # A reused key keeps the lineage's earlier authorization, but must still
            # fit this role: an SVG icon never becomes block media, nor a GIF an icon.
            reused_mime = str(entry.get("mime_type") or "")
            reused_max = (
                RICH_SVG_ICON_MAX_BYTES
                if reused_mime == SVG_MIME_TYPE
                else RICH_ICON_MAX_BYTES
                if is_icon
                else RICH_MEDIA_MAX_BYTES
            )
            reused_size = entry.get("size_bytes")
            if reused_mime not in allowed_mime_types or (
                reused_size is not None and not 0 < int(reused_size) <= reused_max
            ):
                raise _media_error(
                    f"{media_path}.key",
                    f"media of type {sorted(allowed_mime_types)} up to {reused_max} bytes",
                    key,
                    "unsupported_rich_media_type",
                )
            from copy import deepcopy

            manifest[key] = deepcopy(entry)
            if is_icon and reused_mime != SVG_MIME_TYPE and "dominant_hue" not in entry:
                # Revisions written before the accent existed carry no derived hue; derive it
                # once now, from the same bounded decode. An icon whose bytes are gone keeps none.
                hue = await _stored_icon_hue(session, artifact_store, entry)
                if hue is not None:
                    manifest[key]["dominant_hue"] = hue
            authored = {k: media[k] for k in _MEDIA_FIELDS if k in media}
            media.clear()
            media.update({"key": key, **authored})
            continue
        if ref is None:
            raise _media_error(
                f"{media_path}.ref",
                "authorized Cognis artifact-compatible ref",
                media,
                "missing_rich_media_ref",
            )
        row = await get_artifact_record(session, ref)
        if not await artifact_authorized_for_conversation(
            session,
            artifact=row,
            owner_email=owner_email,
            conversation_id=accessor_conversation_id,
            agent_id=accessor_agent_id,
        ):
            raise _media_error(
                f"{media_path}.ref",
                "existing artifact accessible from this conversation",
                ref,
                "rich_media_not_accessible",
            )
        assert row is not None
        if not artifact_row_is_live(row) or _expired(row):
            raise _media_error(
                f"{media_path}.ref",
                "active artifact",
                ref,
                "rich_media_not_found",
            )
        mime_type = str(row.mime_type).split(";", 1)[0].strip().lower()
        if mime_type not in allowed_mime_types:
            raise _media_error(
                f"{media_path}.ref",
                (
                    f"icon image MIME in {sorted(SAFE_RICH_ICON_MIME_TYPES)}"
                    if is_icon
                    else f"raster image MIME in {sorted(SAFE_RICH_MEDIA_MIME_TYPES)}; "
                    "SVG/HTML are not inline media"
                ),
                mime_type,
                "unsupported_rich_media_type",
            )
        max_bytes = (
            RICH_SVG_ICON_MAX_BYTES
            if mime_type == SVG_MIME_TYPE
            else RICH_ICON_MAX_BYTES
            if is_icon
            else RICH_MEDIA_MAX_BYTES
        )
        if int(row.size_bytes or 0) <= 0 or int(row.size_bytes) > max_bytes:
            raise _media_error(
                f"{media_path}.ref",
                f"image size 1..{max_bytes} bytes",
                row.size_bytes,
                "invalid_rich_media_size",
            )
        try:
            content, stored_mime = await artifact_store.async_load(
                row.namespace, row.object_id, row.filename
            )
        except FileNotFoundError as exc:
            raise _media_error(
                f"{media_path}.ref",
                "artifact bytes still present",
                ref,
                "rich_media_not_found",
            ) from exc
        actual_mime = str(stored_mime).split(";", 1)[0].strip().lower()
        if actual_mime != mime_type or len(content) != int(row.size_bytes):
            raise _media_error(
                f"{media_path}.ref",
                "stored bytes matching artifact MIME and size metadata",
                ref,
                "rich_media_metadata_mismatch",
            )
        if mime_type == SVG_MIME_TYPE:
            # Vector icons have no intrinsic raster size; they must parse as SVG.
            dimensions = (1, 1) if sanitize_svg(content) is not None else None
        else:
            dimensions = _image_dimensions(content, mime_type)
        if dimensions is None:
            raise _media_error(
                f"{media_path}.ref",
                "well-formed SVG document"
                if mime_type == SVG_MIME_TYPE
                else "decodable image with intrinsic dimensions",
                ref,
                "invalid_rich_media_dimensions",
            )
        width, height = dimensions
        if (
            width <= 0
            or height <= 0
            or width > RICH_MEDIA_MAX_DIMENSION
            or height > RICH_MEDIA_MAX_DIMENSION
            or width * height > RICH_MEDIA_MAX_PIXELS
        ):
            raise _media_error(
                f"{media_path}.ref",
                (
                    f"dimensions <= {RICH_MEDIA_MAX_DIMENSION}px per side and "
                    f"<= {RICH_MEDIA_MAX_PIXELS} pixels"
                ),
                dimensions,
                "invalid_rich_media_dimensions",
            )
        digest = hashlib.sha256(content).hexdigest()
        if row.content_hash and row.content_hash != digest:
            raise _media_error(
                f"{media_path}.ref",
                "stored bytes matching artifact hash metadata",
                ref,
                "rich_media_hash_mismatch",
            )
        authored = {key: media[key] for key in _MEDIA_FIELDS if key in media}
        identity = json.dumps(
            {"ref": ref, **authored}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        media_key = f"media_{hashlib.sha256(identity.encode()).hexdigest()[:24]}"
        media.clear()
        media.update({"key": media_key, **authored})
        manifest[media_key] = {
            "artifact_ref": ref,
            "mime_type": mime_type,
            "filename": row.filename,
            "size_bytes": len(content),
            **({} if mime_type == SVG_MIME_TYPE else {"width": width, "height": height}),
            "sha256": digest,
            "provenance": {
                key: authored[key] for key in ("credit", "source_url") if key in authored
            },
        }
        if is_icon and mime_type != SVG_MIME_TYPE:
            # Derived once at write time; the viewer snaps its default accent to it.
            dominant = await asyncio.to_thread(icon_dominant_hue, content)
            if dominant is not None:
                manifest[media_key]["dominant_hue"] = dominant
        retained.add(ref)
    if manifest:
        payload["media_manifest"] = manifest
        persisted_size = len(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        if persisted_size > RICH_DELIVERABLE_MAX_BYTES:
            raise _media_error(
                "$.media_manifest",
                f"final rich payload <= {RICH_DELIVERABLE_MAX_BYTES} bytes",
                persisted_size,
                "rich_payload_too_large",
            )
        # Re-home retained media to the deliverable's conversation. Managed
        # ancestor access permits a controller to reference a child artifact,
        # but leaving the artifact scoped to that child makes it orphaned when
        # the child conversation is purged while the deliverable survives.
        # Explicit deletion remains authoritative and the media resolver then
        # degrades to 404.
        if retain:
            await mark_artifacts_attached(
                session,
                sorted(retained),
                conversation_id=accessor_conversation_id,
                message_role="assistant",
            )
    return payload, sorted(retained)


async def resolve_deliverable_media(
    session: AsyncSession,
    artifact_store: Any,
    deliverable: Any,
    media_key: str,
) -> tuple[bytes, dict[str, Any], Any] | None:
    """Resolve one manifest member after deliverable authorization."""

    authorized = await authorized_media_item(session, deliverable, media_key)
    if authorized is None:
        return None
    item, row = authorized
    content = await load_media_item(artifact_store, media_key, item, row)
    return None if content is None else (content, item, row)


async def authorized_media_item(
    session: AsyncSession, deliverable: Any, media_key: str
) -> tuple[dict[str, Any], Any] | None:
    """The manifest entry and artifact row a viewer may load, without reading the bytes."""
    payload = getattr(deliverable, "rich_payload", None)
    manifest = payload.get("media_manifest") if isinstance(payload, dict) else None
    item = manifest.get(media_key) if isinstance(manifest, dict) else None
    if re.fullmatch(r"media_[0-9a-f]{32}", media_key):
        ref = "art_" + media_key.removeprefix("media_")
        item = (
            (await action_input_images(session, deliverable, {ref})).get(media_key)
            or (await purpose_images(session, deliverable, {ref})).get(media_key)
            or (await purpose_documents(session, deliverable, {ref})).get(media_key)
        )
    if not isinstance(item, dict):
        return None
    artifact_ref = item.get("artifact_ref")
    if not isinstance(artifact_ref, str):
        return None
    row = await get_artifact_record(session, artifact_ref)
    if row is None or not artifact_row_is_live(row) or _expired(row):
        return None
    if (
        row.mime_type.split(";", 1)[0].strip().lower() != item.get("mime_type")
        or row.filename != item.get("filename")
        or int(row.size_bytes) != item.get("size_bytes")
        or row.content_hash not in {None, item.get("sha256")}
    ):
        return None
    return item, row


async def load_media_item(
    artifact_store: Any, media_key: str, item: dict[str, Any], row: Any
) -> bytes | None:
    """Bytes of an authorized manifest entry, or None when they no longer match it."""
    try:
        content, stored_mime = await artifact_store.async_load(
            row.namespace, row.object_id, row.filename
        )
    except FileNotFoundError:
        return None
    if (
        len(content) != item.get("size_bytes")
        or hashlib.sha256(content).hexdigest() != item.get("sha256")
        or stored_mime.split(";", 1)[0].strip().lower() != item.get("mime_type")
    ):
        return None
    if item["mime_type"] == "application/pdf":
        # A PDF is served outside the CSP sandbox for the browser's viewer, so its bytes
        # must be a PDF, whatever MIME type the upload claimed. It is only ever rasterized
        # in the render worker.
        if not content.startswith(b"%PDF-"):
            return None
    elif len(media_key) == 38:
        # Granted images must decode.
        dimensions = await asyncio.to_thread(_image_dimensions, content, item["mime_type"])
        if dimensions is None:
            return None
    if item.get("mime_type") == SVG_MIME_TYPE:
        # Every consumer (route, exports, previews) receives only the sanitized copy.
        sanitized = await asyncio.to_thread(sanitize_svg, content)
        if sanitized is None:
            return None
        content = sanitized
    return cast(bytes, content)


async def action_input_images(
    session: AsyncSession, deliverable: Any, refs: set[str]
) -> dict[str, dict[str, Any]]:
    """Authorize only adopted file inputs recorded by this document's action runs."""
    if not refs:
        return {}
    rows = await session.execute(
        select(ArtifactRecordRow, DeliverableActionRun.run_id, DeliverableActionRun.inputs)
        .join(
            DeliverableActionRun,
            func.substr(ArtifactRecordRow.source_anchor, 1, 36) == DeliverableActionRun.run_id,
        )
        .where(
            ArtifactRecordRow.artifact_id.in_(refs),
            ArtifactRecordRow.purpose == "action_input",
            ArtifactRecordRow.status == "attached",
            ArtifactRecordRow.deleted_at.is_(None),
            ArtifactRecordRow.owner_email == deliverable.owner_email,
            DeliverableActionRun.lineage_id == deliverable.lineage_id,
        )
    )
    result = {}
    for artifact, run_id, inputs in rows:
        # Text inputs can contain arbitrary owner IDs; only admission-created
        # file-reference objects, coupled to the adopted artifact, grant media.
        if not any(
            isinstance(value, list)
            and artifact.source_anchor.startswith(f"{run_id}:")
            and any(
                isinstance(item, dict) and item.get("artifact_id") == artifact.artifact_id
                for item in value
            )
            for value in inputs.values()
        ):
            continue
        mime = artifact.mime_type.split(";", 1)[0].strip().lower()
        if not mime.startswith("image/") or _expired(artifact) or not artifact.content_hash:
            continue
        result["media_" + artifact.artifact_id.removeprefix("art_")] = {
            "artifact_ref": artifact.artifact_id,
            "mime_type": mime,
            "filename": artifact.filename,
            "size_bytes": artifact.size_bytes,
            "sha256": artifact.content_hash,
        }
    return result


def image_purposes(payload: Any) -> set[str]:
    """Image purposes a payload's image columns grant to every viewer."""
    if not isinstance(payload, dict):
        return set()
    return {
        column["image_purpose"]
        for block, _path in _document_blocks(payload)
        if block.get("type") == "data_table"
        for column in block.get("columns", [])
        if isinstance(column, dict)
        and column.get("format") == "image"
        and isinstance(column.get("image_purpose"), str)
    } | {
        block["image_purpose"]
        for block, _path in _document_blocks(payload)
        if block.get("type") in LIVE_BLOCKS and isinstance(block.get("image_purpose"), str)
    }


def document_purposes(payload: Any) -> set[str]:
    """Document purposes person profiles grant to every viewer."""
    if not isinstance(payload, dict):
        return set()
    return {
        block["document_purpose"]
        for block, _path in _document_blocks(payload)
        if block.get("type") == "person_profile" and isinstance(block.get("document_purpose"), str)
    }


async def purpose_images(
    session: AsyncSession, deliverable: Any, refs: set[str]
) -> dict[str, dict[str, Any]]:
    """Authorize owner images whose purpose an image column of this revision shares.

    The owner's `image_purpose` declaration is the grant: every viewer of this
    revision may load any of the owner's raster images of that purpose by ID,
    including ones no row names (membership would need re-evaluating sources
    under every param). Rows only decide which of them a table shows.
    """
    return await _purpose_media(
        session,
        deliverable,
        refs,
        image_purposes(getattr(deliverable, "rich_payload", None)),
        SAFE_RICH_MEDIA_MIME_TYPES,
        RICH_MEDIA_MAX_BYTES,
    )


async def purpose_documents(
    session: AsyncSession, deliverable: Any, refs: set[str]
) -> dict[str, dict[str, Any]]:
    """Authorize owner documents (PDFs, raster scans) of a profile's `document_purpose`.

    The same grant as `purpose_images`, for a person profile's documents.
    """
    return await _purpose_media(
        session,
        deliverable,
        refs,
        document_purposes(getattr(deliverable, "rich_payload", None)),
        SAFE_RICH_DOCUMENT_MIME_TYPES,
        RICH_DOCUMENT_MAX_BYTES,
    )


async def _purpose_media(
    session: AsyncSession,
    deliverable: Any,
    refs: set[str],
    purposes: set[str],
    mime_types: frozenset[str],
    max_bytes: int,
) -> dict[str, dict[str, Any]]:
    if not refs or not purposes:
        return {}
    rows = await session.execute(
        select(ArtifactRecordRow).where(
            ArtifactRecordRow.artifact_id.in_(refs),
            ArtifactRecordRow.purpose.in_(purposes),
            ArtifactRecordRow.owner_email == deliverable.owner_email,
            artifact_live_clause(),
        )
    )
    result = {}
    for (artifact,) in rows:
        mime = artifact.mime_type.split(";", 1)[0].strip().lower()
        if (
            mime not in mime_types
            or _expired(artifact)
            or not artifact.content_hash
            or not 0 < int(artifact.size_bytes or 0) <= max_bytes
        ):
            continue
        result["media_" + artifact.artifact_id.removeprefix("art_")] = {
            "artifact_ref": artifact.artifact_id,
            "mime_type": mime,
            "filename": artifact.filename,
            "size_bytes": artifact.size_bytes,
            "sha256": artifact.content_hash,
        }
    return result


async def resolve_table_images(
    session: AsyncSession, deliverable: Any, response: DeliverableDataResponse
) -> None:
    """Add transient image declarations for refs present in evaluated table rows."""
    if not isinstance(deliverable.rich_payload, dict):
        return
    tables = []
    refs: set[str] = set()
    # Genealogy photos and documents are granted only by a declared purpose, never as
    # action uploads.
    photos: set[str] = set()
    documents: set[str] = set()
    genealogy = []
    for block, media_path in _document_blocks(deliverable.rich_payload):
        path = media_path.removesuffix(".media")
        if block.get("type") in LIVE_BLOCKS:
            evaluated = response.blocks.get(path)
            if evaluated is not None:
                photos.update(photo_refs(block["type"], evaluated.fields))
                documents.update(document_refs(evaluated.fields))
                genealogy.append((block["type"], evaluated))
            continue
        if block.get("type") != "data_table":
            continue
        data = response.blocks.get(path)
        rows = data.fields.get("rows", []) if data else block.get("rows", [])
        if not isinstance(rows, list):
            continue
        columns = block.get("columns", [])
        for column in columns:
            if isinstance(column, dict) and column.get("format") == "image":
                refs.update(
                    row[column["key"]]
                    for row in rows
                    if isinstance(row, dict)
                    and isinstance(row.get(column["key"]), str)
                    and re.fullmatch(r"art_[0-9a-f]{32}", row[column["key"]])
                )
        if any(isinstance(column, dict) and column.get("format") == "image" for column in columns):
            tables.append((path, columns, rows))
    purpose = await purpose_images(session, deliverable, refs | photos)
    files = await purpose_documents(session, deliverable, documents)
    manifest = {
        **files,
        **purpose,
        **await action_input_images(session, deliverable, refs),
    }
    response.media_manifest = manifest
    # A genealogy row keeps only photos its purpose grants: a table's grant of the same
    # image (an action upload) does not make it a family photo. Documents likewise.
    granted = {item["artifact_ref"] for item in purpose.values()}
    granted_documents = {item["artifact_ref"]: item["mime_type"] for item in files.values()}
    for block_type, evaluated in genealogy:
        without_ungranted_photos(block_type, evaluated.fields, granted)
        with_granted_documents(evaluated.fields, granted_documents)
    for path, columns, rows in tables:
        columns = deepcopy(columns)
        for column in columns:
            if not isinstance(column, dict) or column.get("format") != "image":
                continue
            values = {
                row.get(column["key"])
                for row in rows
                if isinstance(row, dict) and isinstance(row.get(column["key"]), str)
            }
            column["images"] = [
                *column.get("images", []),
                *({"key": key} for key, item in manifest.items() if item["artifact_ref"] in values),
            ]
        data = response.blocks.setdefault(path, BlockData(status="fresh"))
        data.fields["columns"] = columns


def _expired(row: Any) -> bool:
    expires_at = getattr(row, "expires_at", None)
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return bool(expires_at <= datetime.now(UTC))
