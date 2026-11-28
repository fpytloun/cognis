"""Temporary attachment staging shared by chat and deliverable actions."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from cognis.artifacts.store import ArtifactStore
from cognis.store.models import ArtifactRecordRow
from cognis.store.queries import create_artifact_record


async def stage_attachment(
    *,
    factory: async_sessionmaker[Any],
    store: ArtifactStore,
    artifact_id: str,
    filename: str,
    mime_type: str,
    kind: str,
    size_bytes: int,
    chunks: AsyncIterator[bytes],
    owner_email: str,
    purpose: str,
    binding: str | None = None,
    author_email: str | None = None,
    validate: Callable[[ArtifactRecordRow], Awaitable[None]] | None = None,
) -> ArtifactRecordRow:
    """Stage private bytes with expiring metadata, never granting execution access."""
    async with factory() as db:
        row = await create_artifact_record(
            db,
            artifact_id=artifact_id,
            namespace="attachments",
            object_id=artifact_id,
            filename=filename,
            owner_email=owner_email,
            purpose=purpose,
            kind=kind,
            mime_type=mime_type,
            size_bytes=size_bytes,
            status="temporary",
            expires_at=datetime.now(UTC) + timedelta(hours=24),
            source_anchor=binding,
            author_email=author_email,
        )
        await db.commit()
    try:
        actual_size, content_hash = await store.async_receive_stream(
            "attachments",
            artifact_id,
            filename,
            chunks,
            mime_type,
            owner_email=owner_email,
            expected_size=size_bytes,
        )
        if validate is not None:
            await validate(row)
        async with factory() as db:
            await db.execute(
                update(ArtifactRecordRow)
                .where(ArtifactRecordRow.artifact_id == artifact_id)
                .values(content_hash=content_hash, size_bytes=actual_size)
            )
            await db.commit()
    except BaseException:
        async with factory() as db:
            published = await db.scalar(
                select(ArtifactRecordRow.content_hash).where(
                    ArtifactRecordRow.artifact_id == artifact_id
                )
            )
        if published is not None:
            raise
        # Keep the expiring record until byte deletion succeeds. An interrupted
        # cleanup is unavailable, never an adoptable or reusable partial upload.
        await store.async_delete_object("attachments", artifact_id)
        async with factory() as db:
            await db.execute(
                delete(ArtifactRecordRow).where(
                    ArtifactRecordRow.artifact_id == artifact_id,
                    ArtifactRecordRow.content_hash.is_(None),
                )
            )
            await db.commit()
        raise
    row.content_hash, row.size_bytes = content_hash, actual_size
    return row
