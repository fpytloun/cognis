"""Periodic maintenance for uploaded artifacts."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from cognis.core.content_dependencies import TrashSet, content_uses
from cognis.core.content_references import references_ready
from cognis.core.maintenance_lease import run_periodic_maintenance
from cognis.logging import get_logger
from cognis.store.content_liveness import artifact_live_clause
from cognis.store.coordination import DatabaseLeaseStore
from cognis.store.document_locks import lock_content_rows
from cognis.store.models import (
    CONTENT_DELETED_STATUS,
    RECORDING_FAMILY_PURPOSES,
    ArtifactRecordRow,
    ContentReferenceRow,
    DeliverableRow,
    TtsCacheRow,
)
from cognis.store.queries import (
    claim_artifact_cleanup,
    delete_artifact_record,
    get_setting_value,
    list_expired_temporary_artifacts,
)

if TYPE_CHECKING:
    from cognis.core.recordings.service import RecordingService

logger = get_logger(__name__)


_DEFAULT_TTS_TTL_DAYS = 30
_REAP_BATCH = 600


async def release_content_storage(artifact_store: Any, row: Any) -> None:
    """Delete the bytes of one tombstoned artifact or deliverable: its object prefix.

    The one physical release point, so reference-counted storage can replace it.
    A deliverable and its mirror artifact row share one prefix; deleting it twice
    is harmless.
    """
    if isinstance(row, DeliverableRow):
        namespace = row.storage_namespace or "deliverables"
        object_id = row.storage_object_id or row.deliverable_id
    else:
        namespace, object_id = row.namespace, row.object_id
    await artifact_store.async_delete_object(namespace, object_id)


async def expire_unused_uploads(
    session: Any, rows: list[ArtifactRecordRow], *, now: datetime
) -> list[str]:
    """Tombstone expired temporary uploads nothing uses; keep the used ones.

    Rows are locked in ID order, the order every writer of a reference locks the
    files it names, and then checked with the Trash in-use check: a reference that
    committed first is seen, and one that commits later finds the upload gone. A
    used upload (documents that link to it included) becomes an attachment, like a
    file a new reference names. Returns the IDs kept.
    """
    ids = sorted(row.artifact_id for row in rows)
    await lock_content_rows(session, ArtifactRecordRow, ids)
    current = list(
        await session.scalars(
            sa.select(ArtifactRecordRow)
            .where(
                ArtifactRecordRow.artifact_id.in_(ids),
                ArtifactRecordRow.status == "temporary",
                ArtifactRecordRow.expires_at <= now,
            )
            .order_by(ArtifactRecordRow.artifact_id)
            .execution_options(populate_existing=True)
        )
    )
    if not current:
        return []
    expiring = {row.artifact_id for row in current}
    lineage = sa.func.coalesce(ArtifactRecordRow.lineage_id, ArtifactRecordRow.artifact_id)
    lineages = {row.lineage_id or row.artifact_id for row in current}
    # A document leaves as a whole only when no other live revision stays.
    staying = set(
        await session.scalars(
            sa.select(lineage).where(
                lineage.in_(lineages),
                artifact_live_clause(),
                ArtifactRecordRow.artifact_id.not_in(expiring),
            )
        )
    )
    uses = await content_uses(
        session,
        TrashSet(artifact_ids=frozenset(expiring), artifact_lineages=frozenset(lineages - staying)),
        # Chat attachments are never temporary; tool outputs carry a chat role
        # and are meant to expire.
        chat_attachments=False,
    )
    used = {use.target_id for use in uses}
    kept = [
        row.artifact_id
        for row in current
        if row.artifact_id in used or (row.lineage_id or row.artifact_id) in used
    ]
    if kept:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id.in_(kept))
            .values(status="attached", expires_at=None, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        logger.info(
            "expired uploads kept because they are in use",
            extra={"extra_data": {"kept": len(kept)}},
        )
    for row in current:
        if row.artifact_id not in kept:
            await claim_artifact_cleanup(session, row, now=now)
    return kept


# Longer than any recording writer's storage call (part PUT, chunk or transcript write).
RECORDING_WRITE_SETTLE = timedelta(minutes=30)


class ArtifactMaintenanceService:
    """Background cleanup for expired temporary artifacts and deleted tombstones.

    Artifact and deliverable tombstones (``status='deleted'``) are reaped here:
    bytes first, then the row, so a storage failure leaves the tombstone for a
    later pass.
    """

    def __init__(
        self,
        *,
        session_factory: Any,
        artifact_store: Any,
        interval_seconds: int = 300,
        lease_store: DatabaseLeaseStore | None = None,
        recordings: RecordingService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._recordings = recordings
        self._artifact_store = artifact_store
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._lease_store = lease_store

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop(), name="artifact-maintenance")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def run_once(self) -> None:
        if self._recordings is not None:
            await self._recordings.sweep()
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            from cognis.store.models import DocumentDraftRow

            await session.execute(
                sa.delete(DocumentDraftRow).where(DocumentDraftRow.expires_at <= now)
            )
            expired = await list_expired_temporary_artifacts(session, now=now)
            if expired and await references_ready(session):
                await expire_unused_uploads(session, expired, now=now)
            elif expired:
                # Until every document is indexed, a use could go unseen.
                logger.info(
                    "upload expiry waits for the reference index",
                    extra={"extra_data": {"expired": len(expired)}},
                )

            # Tombstone physical generations; cache entries remain readable only
            # while their artifact is live. New syntheses use new object IDs.
            ttl_days = await _resolve_tts_ttl_days(session)
            tts_cutoff = now - timedelta(days=ttl_days)
            tts_ids = list(
                (
                    await session.scalars(
                        sa.select(TtsCacheRow.artifact_id)
                        .where(TtsCacheRow.created_at < tts_cutoff)
                        .limit(200)
                    )
                ).all()
            )
            if tts_ids:
                await session.execute(
                    sa.update(ArtifactRecordRow)
                    .where(
                        ArtifactRecordRow.artifact_id.in_(tts_ids),
                        ArtifactRecordRow.namespace == "tts",
                    )
                    .values(status="deleted", deleted_at=now, updated_at=now)
                )
            # A replaced cache entry can leave its old immutable generation.
            # Retire such objects after the same TTL, without another sweeper.
            orphan_tts = (
                sa.select(ArtifactRecordRow.artifact_id)
                .where(
                    ArtifactRecordRow.namespace == "tts",
                    ArtifactRecordRow.status != "deleted",
                    ArtifactRecordRow.updated_at < tts_cutoff,
                    ~sa.exists(
                        sa.select(TtsCacheRow.artifact_id).where(
                            TtsCacheRow.artifact_id == ArtifactRecordRow.artifact_id
                        )
                    ),
                )
                .limit(200)
            )
            await session.execute(
                sa.update(ArtifactRecordRow)
                .where(ArtifactRecordRow.artifact_id.in_(orphan_tts))
                .values(status="deleted", deleted_at=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            pending = list(
                (
                    await session.scalars(
                        sa.select(ArtifactRecordRow)
                        .where(
                            ArtifactRecordRow.status == "deleted",
                            sa.or_(
                                ArtifactRecordRow.purpose.is_(None),
                                ArtifactRecordRow.purpose.not_in(RECORDING_FAMILY_PURPOSES),
                            ),
                        )
                        .order_by(ArtifactRecordRow.updated_at)
                        .limit(_REAP_BATCH)
                    )
                ).all()
            )
            deliverable_tombstones = list(
                (
                    await session.scalars(
                        sa.select(DeliverableRow)
                        .where(DeliverableRow.status == CONTENT_DELETED_STATUS)
                        .order_by(DeliverableRow.updated_at)
                        .limit(_REAP_BATCH)
                    )
                ).all()
            )
            recording_tombstones = list(
                (
                    await session.scalars(
                        sa.select(ArtifactRecordRow)
                        .where(
                            ArtifactRecordRow.status == "deleted",
                            ArtifactRecordRow.purpose.in_(RECORDING_FAMILY_PURPOSES),
                            # A first pass moves updated_at to its second pass's due time.
                            ArtifactRecordRow.updated_at <= now,
                        )
                        .order_by(ArtifactRecordRow.updated_at)
                        .limit(600)
                    )
                ).all()
            )
        await self._reclaim_recording_family(recording_tombstones, now=now)
        deleted = 0
        for row in pending:
            try:
                await release_content_storage(self._artifact_store, row)
            except Exception:
                logger.warning(
                    "Artifact storage cleanup failed",
                    extra={"artifact_id": row.artifact_id},
                    exc_info=True,
                )
                continue
            async with self._session_factory() as session:
                await session.execute(
                    sa.delete(TtsCacheRow).where(TtsCacheRow.artifact_id == row.artifact_id)
                )
                await delete_artifact_record(session, row.artifact_id)
                await session.commit()
            deleted += 1
        for document in deliverable_tombstones:
            try:
                await release_content_storage(self._artifact_store, document)
            except Exception:
                logger.warning(
                    "Deliverable storage cleanup failed",
                    extra={"deliverable_id": document.deliverable_id},
                    exc_info=True,
                )
                continue
            async with self._session_factory() as session:
                await session.execute(
                    sa.delete(ContentReferenceRow).where(
                        ContentReferenceRow.source_id == document.deliverable_id
                    )
                )
                await session.execute(
                    sa.delete(DeliverableRow).where(
                        DeliverableRow.deliverable_id == document.deliverable_id,
                        DeliverableRow.status == CONTENT_DELETED_STATUS,
                    )
                )
                await session.commit()
            deleted += 1
        if deleted:
            logger.info(
                "artifact maintenance completed",
                extra={
                    "extra_data": {
                        "expired_deleted": len(expired),
                        "deleted": deleted,
                    }
                },
            )

    async def _reclaim_recording_family(
        self, rows: list[ArtifactRecordRow], *, now: datetime
    ) -> None:
        """Reclaim bytes and multipart uploads at once and again after the settle period.

        A writer that was in flight at delete time, or died after its storage call,
        can still create bytes under the prefix; the tombstone stays until
        ``RECORDING_WRITE_SETTLE`` has passed so the second pass reclaims them.
        """
        for row in rows:
            try:
                await self._artifact_store.async_discard_staged_object(row.namespace, row.object_id)
            except Exception:
                logger.warning(
                    "Recording storage cleanup failed",
                    extra={"artifact_id": row.artifact_id},
                    exc_info=True,
                )
                continue
            deleted_at = row.deleted_at
            if deleted_at is not None and deleted_at.tzinfo is None:
                deleted_at = deleted_at.replace(tzinfo=UTC)
            if deleted_at is None or deleted_at > now - RECORDING_WRITE_SETTLE:
                # First pass done: park the tombstone until its second pass is due, so
                # later deletions are not starved behind it.
                async with self._session_factory() as session:
                    await session.execute(
                        sa.update(ArtifactRecordRow)
                        .where(ArtifactRecordRow.artifact_id == row.artifact_id)
                        .values(updated_at=(deleted_at or now) + RECORDING_WRITE_SETTLE)
                    )
                    await session.commit()
                continue
            async with self._session_factory() as session:
                await delete_artifact_record(session, row.artifact_id)
                await session.commit()

    async def _run_loop(self) -> None:
        await run_periodic_maintenance(
            self.run_once,
            stop=self._stop,
            interval_seconds=self._interval_seconds,
            resource_key="maintenance:artifacts",
            lease_store=self._lease_store,
        )


async def _resolve_tts_ttl_days(session: Any) -> int:
    """Read ``tts.cache_ttl_days`` setting with sane defaults."""
    raw = await get_setting_value(session, "tts.cache_ttl_days", _DEFAULT_TTS_TTL_DAYS)
    try:
        if raw is None:
            days = _DEFAULT_TTS_TTL_DAYS
        elif isinstance(raw, (str, int)):
            days = int(raw)
        else:
            return _DEFAULT_TTS_TTL_DAYS
    except (TypeError, ValueError):
        return _DEFAULT_TTS_TTL_DAYS
    return max(1, days)
