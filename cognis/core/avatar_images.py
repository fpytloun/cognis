"""Owner-scoped avatar image snapshots shared by projects and users."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from cognis.core.artifact_access import artifact_authorized_for_conversation
from cognis.core.deliverable_media import _image_dimensions
from cognis.store.content_liveness import artifact_row_is_live
from cognis.store.queries import get_artifact_record

AVATAR_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})


class AvatarImageError(ValueError):
    """A safe avatar validation error with an HTTP-like status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


async def snapshot_avatar_image(
    session_factory: Any,
    store: Any,
    content_ref: str,
    *,
    actor: str,
    owner: str,
    runtime_metadata: dict[str, Any] | None = None,
) -> str:
    """Validate image bytes the actor may read and save an ``owner``-owned avatar copy.

    Without ``runtime_metadata`` only the actor's own images qualify; with it, the
    agent's conversation content scope decides.
    """
    if store is None:
        raise AvatarImageError("Artifact store is unavailable")
    async with session_factory() as session:
        row = await get_artifact_record(session, content_ref)
        if runtime_metadata is not None:
            allowed = await artifact_authorized_for_conversation(
                session,
                artifact=row,
                owner_email=actor,
                conversation_id=runtime_metadata.get("conversation_id"),
                agent_id=runtime_metadata.get("agent_id"),
                session_id=runtime_metadata.get("session_id"),
            )
        else:
            allowed = (
                row is not None
                and row.owner_email == actor
                and artifact_row_is_live(row)
                and (
                    row.expires_at is None
                    or row.expires_at.replace(tzinfo=row.expires_at.tzinfo or UTC)
                    > datetime.now(UTC)
                )
            )
        if row is not None:
            if not allowed:
                raise AvatarImageError("Image not found", 404)
            location = (row.namespace, row.object_id, row.filename)
        else:
            location = None
    if location is None:
        # Existing uploaded/generated REST avatars predate artifact records.
        # Tools may not use this owner-only path to bypass agent content scope.
        if runtime_metadata is not None:
            raise AvatarImageError("Image not found", 404)
        for namespace in ("avatars", "images"):
            meta = await store.async_load_metadata(namespace, content_ref, "image")
            if meta is not None and meta.owner_email == actor:
                location = (namespace, content_ref, "image")
                break
        if location is None:
            raise AvatarImageError("Image not found", 404)
    try:
        content, mime_type = await store.async_load(*location)
    except FileNotFoundError as exc:
        raise AvatarImageError("Image not found", 404) from exc
    if not 0 < len(content) <= 20 * 1024 * 1024 or mime_type not in AVATAR_MIME_TYPES:
        raise AvatarImageError("Avatar must be a PNG, JPEG, or WebP image up to 20 MB")
    dimensions = await asyncio.to_thread(_image_dimensions, content, mime_type)
    if dimensions is None or dimensions[0] * dimensions[1] > 16_777_216:
        raise AvatarImageError("Avatar image is invalid or exceeds the pixel limit")
    image_id = store.generate_id("img")
    await store.async_save("avatars", image_id, "image", content, mime_type, owner_email=owner)
    return str(image_id)
