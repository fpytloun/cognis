"""Recording ingest, views and removal.

Every writer follows the BinaryTransferService protocol: reserve in the DB, then
perform storage I/O, then settle with a fenced CAS; on failure the row is
re-read before anything is deleted. No DB transaction spans storage I/O.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, BinaryIO, NamedTuple

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.artifacts.store import ArtifactStore, UploadedPart
from cognis.core.events import Event, EventBus, EventType
from cognis.logging import get_logger
from cognis.models.recordings import (
    RECORDING_MIME_TYPE,
    RecordingCreate,
    RecordingFinalize,
    RecordingPatch,
    RecordingSegmentCreate,
    RecordingSegmentView,
    RecordingTranscript,
    RecordingTranscriptionView,
    RecordingUpdatedEvent,
    RecordingUploadSession,
    RecordingUploadView,
    RecordingView,
)
from cognis.store.content_liveness import artifact_live_clause, artifact_row_is_live
from cognis.store.coordination import database_now
from cognis.store.document_people import person_may_read_document
from cognis.store.models import (
    ArtifactRecordRow,
    RecordingRow,
    RecordingSegmentPartRow,
    RecordingSegmentRow,
    RecordingTranscriptionChunkRow,
    RecordingTranscriptionRow,
    User,
)
from cognis.store.queries import create_artifact_record, mark_artifact_deleted

logger = get_logger(__name__)

NAMESPACE = "recordings"
PART_SIZE = 8 * 1024 * 1024
PLAYBACK_URL_TTL_SECONDS = 300
STALE_CLAIM = timedelta(minutes=2)
PART_DEADLINE_SECONDS = 300
COMPLETION_DEADLINE = timedelta(minutes=15)
ABANDONED_AFTER = timedelta(hours=24)
_ACTIVITY_REFRESH_SECONDS = 30.0
_HEARTBEAT_SECONDS = 0.5
_IDLE_BODY_SECONDS = 60

# Self-contained audio containers accepted at segment creation (B3); decoding happens
# only in the bounded media path of the transcription worker.
SEGMENT_MIME_EXTENSIONS = {
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/aac": "m4a",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/ogg": "ogg",
    "audio/opus": "ogg",
    "audio/webm": "webm",
}


class RecordingError(Exception):
    """A content-free, client-visible rejection."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class RecordingPrincipal:
    """The caller: a human session, or an uploader key bound to its recordings."""

    email: str
    uploader_key_id: str | None = None


@dataclass(frozen=True)
class RecordingLimits:
    """Dedicated ingest limits, independent of the generic artifact maximum."""

    segment_max_bytes: int = 2048 * 1024 * 1024
    max_segments: int = 500


def _not_found() -> RecordingError:
    return RecordingError(404, "not_found", "Recording not found")


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _base_mime(mime_type: str) -> str:
    return mime_type.split(";", 1)[0].strip().lower()


def _part_count(size: int, part_size: int) -> int:
    return max(1, -(-size // part_size))


def _part_length(segment: RecordingSegmentRow, number: int) -> int:
    count = _part_count(segment.size_bytes, segment.part_size)
    if number < count:
        return segment.part_size
    return segment.size_bytes - segment.part_size * (count - 1)


# Chunk states a dispatch may still start from.
UNSENT_STATES = ("pending", "not_delivered", "refused")


class Unconfirmed(NamedTuple):
    """Audio that sending again may bill twice, and how much of it."""

    chunks: int
    audio_ms: int


async def unresolved_uncertain_chunks(
    db: AsyncSession, recording_id: str, *, exclude_transcription_id: str | None = None
) -> Unconfirmed:
    """Chunks of this recording that sending may bill twice, needing confirmation (Q5).

    Those are dispatches that may have been billed without a result, and unsent
    chunks of the latest plan that would send already transcribed audio again (a
    later attempt plans afresh). Only a later attempt that reached a transcript
    resolves uncertain dispatches; a confirmed retry that was cancelled or failed
    before finishing does not.
    """
    attempt = RecordingTranscriptionRow
    later = sa.orm.aliased(RecordingTranscriptionRow)
    chunk = RecordingTranscriptionChunkRow
    resolved = sa.exists().where(
        later.recording_id == recording_id,
        later.status == "transcribed",
        later.created_at > attempt.created_at,
    )
    uncertain = chunk.state.in_(("uncertain", "dispatching"))
    newer = sa.exists().where(
        later.recording_id == recording_id, later.created_at > attempt.created_at
    )
    rebill = sa.and_(chunk.state.in_(UNSENT_STATES), chunk.rebill_audio_ms > 0, ~newer)
    query = (
        sa.select(
            sa.func.count(),
            sa.func.coalesce(
                sa.func.sum(
                    sa.case(
                        (uncertain, sa.func.coalesce(chunk.sent_audio_ms, 0)),
                        else_=chunk.rebill_audio_ms,
                    )
                ),
                0,
            ),
        )
        .select_from(chunk)
        .join(attempt, attempt.transcription_id == chunk.transcription_id)
        .where(chunk.recording_id == recording_id, sa.or_(uncertain, rebill), ~resolved)
    )
    if exclude_transcription_id is not None:
        query = query.where(chunk.transcription_id != exclude_transcription_id)
    count, audio_ms = (await db.execute(query)).one()
    return Unconfirmed(int(count or 0), int(audio_ms or 0))


async def retire_recording(db: AsyncSession, recording: RecordingRow) -> None:
    """Tombstone a locked recording's artifact family and delete its rows; caller commits.

    Deleting the transcription and part rows fences every in-flight writer: its
    next claim-token CAS matches no row. Playback stops at once because the
    artifacts are tombstoned; maintenance reclaims the bytes later.
    """
    recording_id = recording.recording_id
    segments = (
        await db.scalars(
            sa.select(RecordingSegmentRow).where(RecordingSegmentRow.recording_id == recording_id)
        )
    ).all()
    transcription_ids = list(
        (
            await db.scalars(
                sa.select(RecordingTranscriptionRow.transcription_id).where(
                    RecordingTranscriptionRow.recording_id == recording_id
                )
            )
        ).all()
    )
    # Every derived row, including rows reserved for unfinished writes, is
    # anchored to its parent recording when it is created.
    children = (
        await db.scalars(
            sa.select(ArtifactRecordRow.artifact_id).where(
                ArtifactRecordRow.owner_email == recording.owner_email,
                ArtifactRecordRow.source_anchor == recording_id,
                ArtifactRecordRow.namespace == NAMESPACE,
                artifact_live_clause(),
            )
        )
    ).all()
    for artifact_id in sorted({recording_id, *children}):
        await mark_artifact_deleted(db, artifact_id)
    segment_ids = [s.segment_id for s in segments]
    from cognis.core.recordings.transcription import cancel_active

    # Same CAS as POST /cancel; removing the rows below fences the worker too.
    await cancel_active(db, recording)
    if transcription_ids:
        await db.execute(
            sa.delete(RecordingTranscriptionChunkRow).where(
                RecordingTranscriptionChunkRow.transcription_id.in_(transcription_ids)
            )
        )
        await db.execute(
            sa.delete(RecordingTranscriptionRow).where(
                RecordingTranscriptionRow.transcription_id.in_(transcription_ids)
            )
        )
    if segment_ids:
        await db.execute(
            sa.delete(RecordingSegmentPartRow).where(
                RecordingSegmentPartRow.segment_id.in_(segment_ids)
            )
        )
        await db.execute(
            sa.delete(RecordingSegmentRow).where(RecordingSegmentRow.segment_id.in_(segment_ids))
        )
    await db.delete(recording)
    await db.flush()


async def lock_recording(db: AsyncSession, recording_id: str) -> RecordingRow | None:
    """Serialize every recording writer on the recording row."""
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE; take its writer lock before reading.
        await db.execute(
            sa.update(RecordingRow)
            .where(RecordingRow.recording_id == recording_id)
            .values(status=RecordingRow.status)
        )
    row: RecordingRow | None = await db.scalar(
        sa.select(RecordingRow)
        .where(RecordingRow.recording_id == recording_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return row


class RecordingService:
    """Own recording rows, segment uploads, views and removal."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        artifacts: ArtifactStore,
        *,
        limits: RecordingLimits | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self.sessions = session_factory
        self.artifacts = artifacts
        self.limits = limits or RecordingLimits()
        self.event_bus = event_bus
        self._parts = asyncio.Semaphore(8)

    # ------------------------------------------------------------------
    # Access
    # ------------------------------------------------------------------

    async def _owned(
        self, db: AsyncSession, principal: RecordingPrincipal, recording_id: str, *, lock: bool
    ) -> RecordingRow:
        row = (
            await lock_recording(db, recording_id)
            if lock
            else await db.get(RecordingRow, recording_id)
        )
        if (
            row is None
            or row.owner_email != principal.email
            or (
                principal.uploader_key_id is not None
                and row.uploader_key_id != principal.uploader_key_id
            )
        ):
            raise _not_found()
        return row

    async def _readable(
        self, db: AsyncSession, principal: RecordingPrincipal, recording_id: str
    ) -> tuple[RecordingRow, ArtifactRecordRow]:
        """A current parent read check; every derived object is resolved through it."""
        if principal.uploader_key_id is not None:
            raise _not_found()
        row = await db.get(RecordingRow, recording_id)
        artifact = await db.get(ArtifactRecordRow, recording_id)
        if (
            row is None
            or artifact is None
            or not artifact_row_is_live(artifact)
            or not await person_may_read_document(db, artifact, principal.email)
        ):
            raise _not_found()
        return row, artifact

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    async def create(self, principal: RecordingPrincipal, payload: RecordingCreate) -> RecordingRow:
        """Idempotent on (owner, client_recording_id); a different payload conflicts."""
        request_digest = _digest(payload.model_dump(mode="json", by_alias=True))
        for _ in range(2):
            async with self.sessions() as db:
                existing = await db.scalar(
                    sa.select(RecordingRow).where(
                        RecordingRow.owner_email == principal.email,
                        RecordingRow.client_recording_id == payload.client_recording_id,
                    )
                )
                if existing is not None:
                    if (
                        principal.uploader_key_id is not None
                        and existing.uploader_key_id != principal.uploader_key_id
                    ):
                        raise _not_found()
                    if existing.request_digest != request_digest:
                        raise RecordingError(
                            409, "conflict", "client_recording_id was used with another payload"
                        )
                    return existing
                if payload.project_id is not None:
                    from cognis.core.content_projects import human_may_access_project_content

                    if not await human_may_access_project_content(
                        db,
                        project_id=payload.project_id,
                        user_email=principal.email,
                        access="write",
                    ):
                        raise RecordingError(403, "project_not_writable", "Project not writable")
                now = await database_now(db)
                recording_id = ArtifactStore.generate_id("art")
                await create_artifact_record(
                    db,
                    artifact_id=recording_id,
                    namespace=NAMESPACE,
                    object_id=recording_id,
                    filename="recording.json",
                    owner_email=principal.email,
                    owner_agent_id=None,
                    author_email=principal.email,
                    purpose="recording",
                    kind="recording",
                    mime_type=RECORDING_MIME_TYPE,
                    size_bytes=0,
                    status="temporary",
                    expires_at=None,
                    message_role="user",
                    project_id=payload.project_id,
                )
                row = RecordingRow(
                    recording_id=recording_id,
                    owner_email=principal.email,
                    client_recording_id=payload.client_recording_id,
                    request_digest=request_digest,
                    uploader_key_id=principal.uploader_key_id,
                    status="awaiting_audio",
                    title=payload.title,
                    title_source="client" if payload.title else "unset",
                    source_client=payload.source_client,
                    started_at=payload.started_at,
                    ended_at=payload.ended_at,
                    duration_ms=payload.duration_ms,
                    context=payload.model_dump(
                        mode="json",
                        include={
                            "timezone",
                            "language_hint",
                            "tracks",
                            "gaps",
                            "app_activity",
                            "calendar_event",
                            "location",
                        },
                    ),
                    last_activity_at=now,
                )
                db.add(row)
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    continue
                await db.refresh(row)
                return row
        raise RecordingError(409, "conflict", "Concurrent create; retry")

    # ------------------------------------------------------------------
    # Segments and parts
    # ------------------------------------------------------------------

    async def add_segment(
        self, principal: RecordingPrincipal, recording_id: str, payload: RecordingSegmentCreate
    ) -> RecordingUploadSession:
        """Reserve the segment, then create its upload generation outside the transaction."""
        mime = _base_mime(payload.mime_type)
        extension = SEGMENT_MIME_EXTENSIONS.get(mime)
        if extension is None or any(c in payload.mime_type for c in "\r\n"):
            raise RecordingError(415, "media_unsupported_container", "Unsupported audio format")
        if payload.size_bytes > self.limits.segment_max_bytes:
            raise RecordingError(413, "segment_too_large", "Segment exceeds the size limit")
        async with self.sessions() as db:
            recording = await self._owned(db, principal, recording_id, lock=True)
            segment = await db.scalar(
                sa.select(RecordingSegmentRow).where(
                    RecordingSegmentRow.recording_id == recording_id,
                    RecordingSegmentRow.sequence == payload.sequence,
                )
            )
            if segment is not None:
                if (
                    segment.mime_type,
                    segment.size_bytes,
                    segment.sha256,
                    segment.offset_ms,
                ) != (payload.mime_type, payload.size_bytes, payload.sha256, payload.offset_ms):
                    raise RecordingError(409, "conflict", "Segment sequence already declared")
                if segment.upload_state == "initiating":
                    # A replay reclaims an initiation whose creator stalled or died.
                    claimed = _aware(segment.claim_updated_at)
                    now = await database_now(db)
                    if claimed is not None and now - claimed <= STALE_CLAIM:
                        raise RecordingError(409, "upload_initiating", "Upload is being created")
                    # No part can exist before upload_id is set, so the generation is unused.
                    segment.claim_token = secrets.token_hex(16)
                    segment.claim_updated_at = now
                    segment.upload_generation += 1
            else:
                if recording.status != "awaiting_audio":
                    raise RecordingError(409, "recording_closed", "Recording is finalized")
                count = await db.scalar(
                    sa.select(sa.func.count()).where(
                        RecordingSegmentRow.recording_id == recording_id
                    )
                )
                if int(count or 0) >= self.limits.max_segments:
                    raise RecordingError(409, "too_many_segments", "Segment limit reached")
                now = await database_now(db)
                segment_id = ArtifactStore.generate_id("art")
                artifact = await db.get(ArtifactRecordRow, recording_id)
                await create_artifact_record(
                    db,
                    artifact_id=segment_id,
                    namespace=NAMESPACE,
                    object_id=segment_id,
                    filename=f"segment-{payload.sequence:04d}.{extension}",
                    owner_email=principal.email,
                    owner_agent_id=None,
                    author_email=principal.email,
                    purpose="recording_segment",
                    kind="audio",
                    mime_type=payload.mime_type,
                    size_bytes=payload.size_bytes,
                    status="temporary",
                    expires_at=None,
                    content_hash=payload.sha256,
                    message_role="user",
                    source_anchor=recording_id,
                    project_id=artifact.project_id if artifact else None,
                )
                segment = RecordingSegmentRow(
                    segment_id=segment_id,
                    recording_id=recording_id,
                    sequence=payload.sequence,
                    offset_ms=payload.offset_ms,
                    duration_ms=payload.duration_ms,
                    mime_type=payload.mime_type,
                    size_bytes=payload.size_bytes,
                    sha256=payload.sha256,
                    part_size=PART_SIZE,
                    upload_state="initiating",
                    upload_generation=1,
                    claim_token=secrets.token_hex(16),
                    claim_updated_at=now,
                )
                db.add(segment)
                recording.last_activity_at = now
            creator_token = segment.claim_token if segment.upload_state == "initiating" else None
            segment_id = segment.segment_id
            await db.commit()
        if creator_token is not None:
            # A stalled creator may have started an upload it never recorded. It is
            # not aborted here, where a newer generation could already be live:
            # finalize aborts every upload but the completed one, and the delete
            # sweep aborts them all.
            await self._create_upload(segment_id, creator_token)
        return await self.upload_session(principal, recording_id, segment_id)

    async def _create_upload(self, segment_id: str, token: str) -> None:
        """Storage upload for the claimed generation; a lost CAS leaves an empty upload
        that the recording's prefix discard reclaims."""
        async with self.sessions() as db:
            artifact = await db.get(ArtifactRecordRow, segment_id)
        assert artifact is not None
        upload_id = await self.artifacts.async_create_part_upload(
            NAMESPACE, segment_id, artifact.filename, artifact.mime_type
        )
        async with self.sessions() as db:
            await db.execute(
                sa.update(RecordingSegmentRow)
                .where(
                    RecordingSegmentRow.segment_id == segment_id,
                    RecordingSegmentRow.claim_token == token,
                    RecordingSegmentRow.upload_state == "initiating",
                )
                .values(upload_state="uploading", upload_id=upload_id, claim_token=None)
            )
            await db.commit()

    async def upload_session(
        self, principal: RecordingPrincipal, recording_id: str, segment_id: str
    ) -> RecordingUploadSession:
        """Received parts of the current generation, for resumption."""
        async with self.sessions() as db:
            await self._owned(db, principal, recording_id, lock=False)
            segment = await db.get(RecordingSegmentRow, segment_id)
            if segment is None or segment.recording_id != recording_id:
                raise _not_found()
            return await self._session_view(db, segment)

    async def _session_view(
        self, db: AsyncSession, segment: RecordingSegmentRow
    ) -> RecordingUploadSession:
        received = (
            await db.scalars(
                sa.select(RecordingSegmentPartRow.part_number)
                .where(
                    RecordingSegmentPartRow.segment_id == segment.segment_id,
                    RecordingSegmentPartRow.upload_generation == segment.upload_generation,
                    RecordingSegmentPartRow.state == "stored",
                )
                .order_by(RecordingSegmentPartRow.part_number)
            )
        ).all()
        return RecordingUploadSession(
            segment_id=segment.segment_id,
            sequence=segment.sequence,
            state=segment.upload_state,
            part_size=segment.part_size,
            part_count=_part_count(segment.size_bytes, segment.part_size),
            received_parts=list(received),
            error_code=segment.error_code,
        )

    async def put_part(
        self,
        principal: RecordingPrincipal,
        recording_id: str,
        segment_id: str,
        part_number: int,
        *,
        sha256: str,
        content_length: int | None,
        body: AsyncIterator[bytes],
    ) -> RecordingUploadSession:
        """Reserve the part hash, stream to scratch, verify, store, then settle."""
        async with self._parts:
            reservation = await self._reserve_part(
                principal, recording_id, segment_id, part_number, sha256, content_length
            )
            if reservation is None:
                return await self.upload_session(principal, recording_id, segment_id)
            generation, token, upload_id, filename, expected = reservation
            try:
                async with asyncio.timeout(PART_DEADLINE_SECONDS):
                    scratch = await asyncio.to_thread(tempfile.TemporaryFile)
                    try:
                        await self._stage_part(
                            body,
                            scratch,
                            expected,
                            sha256,
                            segment_id,
                            generation,
                            part_number,
                            token,
                            recording_id,
                        )
                        await self._check_part_claim(
                            segment_id, generation, part_number, token, recording_id
                        )
                        etag = await self.artifacts.async_put_part(
                            NAMESPACE,
                            segment_id,
                            filename,
                            upload_id,
                            part_number,
                            scratch,
                            expected,
                            sha256,
                        )
                    finally:
                        await asyncio.to_thread(scratch.close)
                async with self.sessions() as db:
                    result = await db.execute(
                        sa.update(RecordingSegmentPartRow)
                        .where(
                            RecordingSegmentPartRow.segment_id == segment_id,
                            RecordingSegmentPartRow.upload_generation == generation,
                            RecordingSegmentPartRow.part_number == part_number,
                            RecordingSegmentPartRow.claim_token == token,
                            RecordingSegmentPartRow.state == "receiving",
                        )
                        .values(state="stored", etag=etag, claim_token=None)
                    )
                    if result.rowcount != 1:  # type: ignore[attr-defined]
                        raise RecordingError(409, "part_claim_lost", "Part upload was superseded")
                    await db.commit()
            except BaseException:
                async with self.sessions() as db:
                    # Re-read before reporting failure: a lost commit acknowledgment
                    # leaves the part stored, and its bytes must stay.
                    await db.execute(
                        sa.update(RecordingSegmentPartRow)
                        .where(
                            RecordingSegmentPartRow.segment_id == segment_id,
                            RecordingSegmentPartRow.upload_generation == generation,
                            RecordingSegmentPartRow.part_number == part_number,
                            RecordingSegmentPartRow.claim_token == token,
                            RecordingSegmentPartRow.state == "receiving",
                        )
                        .values(state="failed", claim_token=None)
                    )
                    await db.commit()
                raise
        return await self.upload_session(principal, recording_id, segment_id)

    async def _reserve_part(
        self,
        principal: RecordingPrincipal,
        recording_id: str,
        segment_id: str,
        part_number: int,
        sha256: str,
        content_length: int | None,
    ) -> tuple[int, str, str, str, int] | None:
        async with self.sessions() as db:
            recording = await self._owned(db, principal, recording_id, lock=True)
            segment = await db.get(RecordingSegmentRow, segment_id, populate_existing=True)
            if segment is None or segment.recording_id != recording_id:
                raise _not_found()
            if segment.upload_state != "uploading" or segment.upload_id is None:
                if segment.upload_state in {"completing", "completed"}:
                    raise RecordingError(409, "segment_completed", "Segment is complete")
                raise RecordingError(409, "upload_not_ready", "Upload is not ready")
            if not 1 <= part_number <= _part_count(segment.size_bytes, segment.part_size):
                raise RecordingError(422, "invalid_part", "Part number out of range")
            expected = _part_length(segment, part_number)
            if content_length != expected:
                raise RecordingError(
                    422, "invalid_part_size", f"Part {part_number} must be {expected} bytes"
                )
            now = await database_now(db)
            part = await db.get(
                RecordingSegmentPartRow,
                (segment_id, segment.upload_generation, part_number),
                with_for_update=True,
                populate_existing=True,
            )
            token = secrets.token_hex(16)
            if part is not None:
                if part.sha256 != sha256:
                    raise RecordingError(
                        409, "part_conflict", "Part was reserved with another hash"
                    )
                if part.state == "stored":
                    return None
                claimed = _aware(part.claim_updated_at)
                if part.state == "receiving" and claimed and now - claimed <= STALE_CLAIM:
                    raise RecordingError(409, "part_in_progress", "Part is being received")
                part.state = "receiving"
                part.claim_token = token
                part.claim_updated_at = now
            else:
                db.add(
                    RecordingSegmentPartRow(
                        segment_id=segment_id,
                        upload_generation=segment.upload_generation,
                        part_number=part_number,
                        sha256=sha256,
                        size_bytes=expected,
                        state="receiving",
                        claim_token=token,
                        claim_updated_at=now,
                    )
                )
            recording.last_activity_at = now
            artifact = await db.get(ArtifactRecordRow, segment_id)
            generation, upload_id = segment.upload_generation, segment.upload_id
            try:
                await db.commit()
            except IntegrityError as exc:
                await db.rollback()
                raise RecordingError(409, "part_in_progress", "Part is being received") from exc
        assert artifact is not None
        return generation, token, upload_id, artifact.filename, expected

    async def _stage_part(
        self,
        body: AsyncIterator[bytes],
        scratch: BinaryIO,
        expected: int,
        sha256: str,
        segment_id: str,
        generation: int,
        part_number: int,
        token: str,
        recording_id: str,
    ) -> None:
        digest = hashlib.sha256()
        total = 0
        beat = monotonic()
        activity = monotonic()
        iterator = body.__aiter__()
        while True:
            try:
                async with asyncio.timeout(_IDLE_BODY_SECONDS):
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                break
            total += len(chunk)
            if total > expected:
                raise RecordingError(422, "invalid_part_size", "Part is larger than declared")
            digest.update(chunk)
            await asyncio.to_thread(scratch.write, chunk)
            now = monotonic()
            if now - beat >= _HEARTBEAT_SECONDS:
                touch = now - activity >= _ACTIVITY_REFRESH_SECONDS
                await self._check_part_claim(
                    segment_id, generation, part_number, token, recording_id, touch=touch
                )
                beat = now
                if touch:
                    activity = now
        if total != expected:
            raise RecordingError(422, "invalid_part_size", "Part is shorter than declared")
        if digest.hexdigest() != sha256:
            raise RecordingError(422, "part_hash_mismatch", "Part content does not match its hash")
        await asyncio.to_thread(scratch.seek, 0)

    async def _check_part_claim(
        self,
        segment_id: str,
        generation: int,
        part_number: int,
        token: str,
        recording_id: str,
        *,
        touch: bool = False,
    ) -> None:
        """Heartbeat the claim; a reclaimed, deleted or swept part stops this writer."""
        async with self.sessions() as db:
            now = await database_now(db)
            result = await db.execute(
                sa.update(RecordingSegmentPartRow)
                .where(
                    RecordingSegmentPartRow.segment_id == segment_id,
                    RecordingSegmentPartRow.upload_generation == generation,
                    RecordingSegmentPartRow.part_number == part_number,
                    RecordingSegmentPartRow.claim_token == token,
                    RecordingSegmentPartRow.state == "receiving",
                )
                .values(claim_updated_at=now)
            )
            if result.rowcount != 1:  # type: ignore[attr-defined]
                raise RecordingError(409, "part_claim_lost", "Part upload was superseded")
            if touch:
                await db.execute(
                    sa.update(RecordingRow)
                    .where(RecordingRow.recording_id == recording_id)
                    .values(last_activity_at=now)
                )
            await db.commit()

    async def complete_segment(
        self, principal: RecordingPrincipal, recording_id: str, segment_id: str
    ) -> RecordingUploadSession:
        """Claim completion, publish the parts, then reconcile against the stored object."""
        async with self.sessions() as db:
            recording = await self._owned(db, principal, recording_id, lock=True)
            segment = await db.get(RecordingSegmentRow, segment_id, populate_existing=True)
            if segment is None or segment.recording_id != recording_id:
                raise _not_found()
            now = await database_now(db)
            if segment.upload_state == "completed":
                return await self._session_view(db, segment)
            if segment.upload_state == "completing":
                claimed = _aware(segment.claim_updated_at)
                if claimed and now - claimed <= COMPLETION_DEADLINE:
                    raise RecordingError(409, "completion_in_progress", "Segment is completing")
            elif segment.upload_state == "uploading":
                parts = (
                    await db.scalars(
                        sa.select(RecordingSegmentPartRow)
                        .where(
                            RecordingSegmentPartRow.segment_id == segment_id,
                            RecordingSegmentPartRow.upload_generation == segment.upload_generation,
                            RecordingSegmentPartRow.state == "stored",
                        )
                        .order_by(RecordingSegmentPartRow.part_number)
                    )
                ).all()
                count = _part_count(segment.size_bytes, segment.part_size)
                if [p.part_number for p in parts] != list(range(1, count + 1)) or sum(
                    p.size_bytes for p in parts
                ) != segment.size_bytes:
                    raise RecordingError(409, "parts_missing", "Not all parts are stored")
                segment.parts_digest = _digest([(p.part_number, p.sha256) for p in parts])
            else:
                raise RecordingError(409, "upload_state_invalid", "Segment cannot complete")
            token = secrets.token_hex(16)
            segment.upload_state = "completing"
            segment.claim_token = token
            segment.claim_updated_at = now
            recording.last_activity_at = now
            await db.commit()
        await self._settle_completion(segment_id, token)
        return await self.upload_session(principal, recording_id, segment_id)

    async def _settle_completion(self, segment_id: str, token: str) -> None:
        async with self.sessions() as db:
            segment = await db.get(RecordingSegmentRow, segment_id)
            artifact = await db.get(ArtifactRecordRow, segment_id)
            recording = (
                await db.get(RecordingRow, segment.recording_id) if segment is not None else None
            )
            if segment is None or artifact is None or recording is None:
                return
            parts = [
                UploadedPart(number=p.part_number, etag=p.etag or "", sha256=p.sha256)
                for p in (
                    await db.scalars(
                        sa.select(RecordingSegmentPartRow)
                        .where(
                            RecordingSegmentPartRow.segment_id == segment_id,
                            RecordingSegmentPartRow.upload_generation == segment.upload_generation,
                            RecordingSegmentPartRow.state == "stored",
                        )
                        .order_by(RecordingSegmentPartRow.part_number)
                    )
                ).all()
            ]
            upload_id, expected = segment.upload_id, (segment.size_bytes, segment.sha256)
        observed = await self.artifacts.async_object_digest(
            NAMESPACE, segment_id, artifact.filename
        )
        if observed != expected and upload_id is not None:
            try:
                await self.artifacts.async_complete_part_upload(
                    NAMESPACE,
                    segment_id,
                    artifact.filename,
                    upload_id,
                    parts,
                    artifact.mime_type,
                    recording.owner_email,
                    segment.size_bytes,
                )
            except Exception as exc:
                # A lost acknowledgment is resolved by inspecting the object below.
                logger.warning(
                    "Recording segment completion call failed",
                    extra={
                        "extra_data": {
                            "segment_id": segment_id,
                            "error_type": type(exc).__name__,
                        }
                    },
                )
            observed = await self.artifacts.async_object_digest(
                NAMESPACE, segment_id, artifact.filename
            )
        if observed is None:
            # Neither the call nor the object proved completion; a later claim retries.
            return
        matches = observed == expected
        async with self.sessions() as db:
            recording = await lock_recording(db, segment.recording_id)
            result = await db.execute(
                sa.update(RecordingSegmentRow)
                .where(
                    RecordingSegmentRow.segment_id == segment_id,
                    RecordingSegmentRow.claim_token == token,
                    RecordingSegmentRow.upload_state == "completing",
                )
                .values(
                    upload_state="completed" if matches else "failed",
                    error_code=None if matches else "hash_mismatch",
                    claim_token=None,
                )
            )
            settled = result.rowcount == 1  # type: ignore[attr-defined]
            if settled and recording is not None:
                recording.last_activity_at = await database_now(db)
            await db.commit()
        if settled and not matches:
            await self.artifacts.async_delete(NAMESPACE, segment_id, artifact.filename)

    # ------------------------------------------------------------------
    # Finalize, view and patch
    # ------------------------------------------------------------------

    async def finalize(
        self, principal: RecordingPrincipal, recording_id: str, payload: RecordingFinalize
    ) -> RecordingRow:
        """Close the segment list and write the immutable manifest."""
        async with self.sessions() as db:
            recording = await self._owned(db, principal, recording_id, lock=False)
            if recording.status != "awaiting_audio":
                return recording
            segments = (
                await db.scalars(
                    sa.select(RecordingSegmentRow)
                    .where(RecordingSegmentRow.recording_id == recording_id)
                    .order_by(RecordingSegmentRow.sequence)
                )
            ).all()
            if not segments or any(s.upload_state != "completed" for s in segments):
                raise RecordingError(409, "segments_incomplete", "Upload all segments first")
            manifest = json.dumps(
                {
                    "schema": "cognis.recording.manifest/v1",
                    "recording_id": recording_id,
                    "tracks": recording.context.get("tracks", []),
                    "segments": [
                        {
                            "segment_id": s.segment_id,
                            "sequence": s.sequence,
                            "offset_ms": s.offset_ms,
                            "duration_ms": s.duration_ms,
                            "sha256": s.sha256,
                            "size_bytes": s.size_bytes,
                            "mime_type": s.mime_type,
                        }
                        for s in segments
                    ],
                },
                sort_keys=True,
            ).encode()
            segment_ids = [s.segment_id for s in segments]
            snapshot = [(s.segment_id, s.sha256) for s in segments]
            live_uploads = [(s.segment_id, s.upload_id) for s in segments]
        # A reclaimed initiation may have left an upload nothing tracks; its parts
        # would outlive a delete of the recording. Only the completed one stays.
        for segment_id, upload_id in live_uploads:
            await self.artifacts.async_abort_superseded_uploads(NAMESPACE, segment_id, upload_id)
        # The manifest is stored under its own hash, so a stale finalizer can never
        # overwrite the bytes the committed row points to; the row decides below.
        manifest_sha = hashlib.sha256(manifest).hexdigest()
        manifest_name = f"manifest-{manifest_sha[:16]}.json"
        await self.artifacts.async_save(
            NAMESPACE,
            recording_id,
            manifest_name,
            manifest,
            RECORDING_MIME_TYPE,
            owner_email=principal.email,
        )
        from cognis.core.recordings.transcripts import (
            discard_staged_transcript,
            promote_transcript,
            stage_transcript,
        )

        transcript_id = None
        if payload.transcript is not None:
            # Staged only; it becomes the head in the locked step below, or never.
            transcript_id = await stage_transcript(
                self.sessions,
                self.artifacts,
                recording_id=recording_id,
                owner_email=principal.email,
                transcript=payload.transcript,
                supersedes=None,
            )
        async with self.sessions() as db:
            locked = await lock_recording(db, recording_id)
            if locked is None:
                raise _not_found()
            recording = locked
            current = (
                await db.execute(
                    sa.select(RecordingSegmentRow.segment_id, RecordingSegmentRow.sha256)
                    .where(RecordingSegmentRow.recording_id == recording_id)
                    .order_by(RecordingSegmentRow.sequence)
                )
            ).all()
            closed = recording.status != "awaiting_audio"
            if closed or [tuple(r) for r in current] != snapshot:
                await db.rollback()
                if transcript_id is not None:
                    await discard_staged_transcript(self.sessions, transcript_id)
                if closed:
                    # Another finalize won; report its committed state.
                    return await self._owned(db, principal, recording_id, lock=False)
                # A segment was declared after the snapshot; finalize again.
                raise RecordingError(409, "segments_incomplete", "Upload all segments first")
            now = await database_now(db)
            await db.execute(
                sa.update(ArtifactRecordRow)
                .where(
                    ArtifactRecordRow.artifact_id.in_([recording_id, *segment_ids]),
                    ArtifactRecordRow.status == "temporary",
                )
                .values(status="attached", updated_at=now)
            )
            await db.execute(
                sa.update(ArtifactRecordRow)
                .where(ArtifactRecordRow.artifact_id == recording_id)
                .values(
                    filename=manifest_name,
                    size_bytes=len(manifest),
                    content_hash=manifest_sha,
                )
            )
            recording.last_activity_at = now
            staged = await db.get(ArtifactRecordRow, transcript_id) if transcript_id else None
            if staged is not None:
                recording.status = "transcribed"
                await promote_transcript(db, recording, staged, None)
            else:
                recording.status = "queued"
                db.add(
                    RecordingTranscriptionRow(
                        transcription_id=f"rtx_{secrets.token_hex(16)}",
                        recording_id=recording_id,
                        owner_email=recording.owner_email,
                        idempotency_key=f"finalize:{recording_id}",
                        request_digest=_digest({"route_role": None}),
                        status="queued",
                        route_role="recording_transcription",
                        next_attempt_at=now,
                    )
                )
            await db.commit()
            await db.refresh(recording)
        await self.publish(recording)
        return recording

    async def view(self, principal: RecordingPrincipal, recording_id: str) -> RecordingView:
        """Full view after a current parent read check; mints short-lived playback URLs."""
        async with self.sessions() as db:
            recording, artifact = await self._readable(db, principal, recording_id)
            segments = (
                await db.scalars(
                    sa.select(RecordingSegmentRow)
                    .where(RecordingSegmentRow.recording_id == recording_id)
                    .order_by(RecordingSegmentRow.sequence)
                )
            ).all()
            children = {
                row.artifact_id: row
                for row in (
                    await db.scalars(
                        sa.select(ArtifactRecordRow).where(
                            ArtifactRecordRow.artifact_id.in_(
                                [
                                    *(s.segment_id for s in segments),
                                    *(
                                        s.playback_artifact_id
                                        for s in segments
                                        if s.playback_artifact_id
                                    ),
                                ]
                            ),
                            artifact_live_clause(),
                        )
                    )
                ).all()
            }
            uploads = [await self._session_view(db, s) for s in segments]
            transcription = await db.scalar(
                sa.select(RecordingTranscriptionRow)
                .where(RecordingTranscriptionRow.recording_id == recording_id)
                .order_by(RecordingTranscriptionRow.created_at.desc())
                .limit(1)
            )
            transcription_view = (
                await self._transcription_view(db, transcription) if transcription else None
            )
        playable = recording.status != "awaiting_audio"
        expires = datetime.now(UTC) + timedelta(seconds=PLAYBACK_URL_TTL_SECONDS)
        views = []
        for segment in segments:
            source = children.get(segment.playback_artifact_id or "") or children.get(
                segment.segment_id
            )
            url = None
            if playable and source is not None and segment.upload_state == "completed":
                url = await self.artifacts.async_get_public_url(
                    source.namespace,
                    source.object_id,
                    source.filename,
                    ttl_seconds=PLAYBACK_URL_TTL_SECONDS,
                )
            views.append(
                RecordingSegmentView(
                    artifact_id=segment.segment_id,
                    audio_url=url,
                    content_type=source.mime_type if source else segment.mime_type,
                    duration_seconds=segment.duration_ms / 1000 if segment.duration_ms else None,
                    sequence=segment.sequence,
                    offset_ms=segment.offset_ms,
                    url_expires_at=expires if url else None,
                )
            )
        context = recording.context or {}
        return RecordingView(
            recording_id=recording.recording_id,
            client_recording_id=recording.client_recording_id,
            status=recording.status,
            title=recording.title,
            title_source=recording.title_source,
            source_client=recording.source_client,
            started_at=recording.started_at,
            ended_at=recording.ended_at,
            duration_ms=recording.duration_ms,
            timezone=context.get("timezone"),
            language_hint=context.get("language_hint"),
            tracks=context.get("tracks", []),
            gaps=context.get("gaps", []),
            app_activity=context.get("app_activity", []),
            calendar_event=context.get("calendar_event"),
            location=context.get("location"),
            segments=views,
            uploads=uploads,
            transcript_artifact_id=recording.transcript_artifact_id,
            transcription=transcription_view,
            error_code=recording.error_code,
            can_delete=artifact.owner_email == principal.email,
            created_at=recording.created_at,
            updated_at=recording.updated_at,
        )

    async def transcript(
        self, principal: RecordingPrincipal, recording_id: str
    ) -> RecordingTranscript:
        """The current transcript revision, resolved only through its parent."""
        from cognis.core.recordings.transcripts import read_transcript

        async with self.sessions() as db:
            recording, _ = await self._readable(db, principal, recording_id)
            head = (
                await db.get(ArtifactRecordRow, recording.transcript_artifact_id)
                if recording.transcript_artifact_id
                else None
            )
        if head is None or not artifact_row_is_live(head):
            raise RecordingError(404, "no_transcript", "Recording has no transcript yet")
        return await read_transcript(self.artifacts, head)

    async def _transcription_view(
        self, db: AsyncSession, row: RecordingTranscriptionRow
    ) -> RecordingTranscriptionView:
        counts: dict[str, int] = {
            state: int(count)
            for state, count in (
                await db.execute(
                    sa.select(RecordingTranscriptionChunkRow.state, sa.func.count())
                    .where(
                        RecordingTranscriptionChunkRow.transcription_id == row.transcription_id,
                        # Rows of a superseded plan stay as dispatch history only.
                        RecordingTranscriptionChunkRow.plan_digest == row.plan_digest,
                    )
                    .group_by(RecordingTranscriptionChunkRow.state)
                )
            ).all()
        }
        unconfirmed = await unresolved_uncertain_chunks(
            db,
            row.recording_id,
            # The active attempt's own in-flight dispatch is not uncertain yet.
            exclude_transcription_id=(
                row.transcription_id if row.status in {"queued", "transcribing"} else None
            ),
        )
        return RecordingTranscriptionView(
            transcription_id=row.transcription_id,
            status=row.status,
            error_code=row.error_code,
            route_role=row.route_role,
            provider_id=row.provider_id,
            model=row.model,
            total_chunks=row.total_chunks,
            completed_chunks=int(counts.get("succeeded", 0)),
            uncertain_chunks=unconfirmed.chunks,
            uncertain_audio_ms=unconfirmed.audio_ms,
            created_at=row.created_at,
        )

    async def upload_view(
        self, principal: RecordingPrincipal, recording_id: str
    ) -> RecordingUploadView:
        """Upload-only fields for an uploader key (D13a)."""
        async with self.sessions() as db:
            recording = await self._owned(db, principal, recording_id, lock=False)
            segments = (
                await db.scalars(
                    sa.select(RecordingSegmentRow)
                    .where(RecordingSegmentRow.recording_id == recording_id)
                    .order_by(RecordingSegmentRow.sequence)
                )
            ).all()
            return RecordingUploadView(
                recording_id=recording.recording_id,
                client_recording_id=recording.client_recording_id,
                status=recording.status,
                uploads=[await self._session_view(db, s) for s in segments],
            )

    async def patch(
        self, principal: RecordingPrincipal, recording_id: str, payload: RecordingPatch
    ) -> RecordingRow:
        """A user title always wins over client or generated titles."""
        if payload.speakers is not None:
            from cognis.core.recordings.transcripts import rename_speakers

            await rename_speakers(self, principal, recording_id, payload.speakers)
        async with self.sessions() as db:
            recording = await self._owned(db, principal, recording_id, lock=True)
            if payload.title is not None:
                recording.title = payload.title.strip()
                recording.title_source = "user"
            await db.commit()
            await db.refresh(recording)
        await self.publish(recording)
        return recording

    # ------------------------------------------------------------------
    # Removal and sweep
    # ------------------------------------------------------------------

    async def delete(self, principal: RecordingPrincipal, recording_id: str) -> None:
        """Owner-only delete: 403 for a reader, 404 for anyone else or a repeat."""
        async with self.sessions() as db:
            recording = await db.get(RecordingRow, recording_id)
            artifact = await db.get(ArtifactRecordRow, recording_id)
            if recording is None or artifact is None or not artifact_row_is_live(artifact):
                raise _not_found()
            if recording.owner_email != principal.email:
                if await person_may_read_document(db, artifact, principal.email):
                    raise RecordingError(403, "forbidden", "Only the owner can delete a recording")
                raise _not_found()
        if not await self.remove(recording_id):
            raise _not_found()

    async def remove(self, recording_id: str, *, abandoned_before: datetime | None = None) -> bool:
        """Tombstone the whole family and remove its rows in one transaction.

        Deleting the transcription and part rows fences every in-flight writer: its
        next claim-token CAS matches no row. Bytes are reclaimed by maintenance,
        which keeps the tombstones until writes have settled.
        """
        async with self.sessions() as db:
            recording = await lock_recording(db, recording_id)
            if recording is None:
                return False
            if abandoned_before is not None:
                owner_exists = await db.scalar(
                    sa.select(User.email).where(User.email == recording.owner_email)
                )
                activity = _aware(recording.last_activity_at)
                if owner_exists and (
                    recording.status != "awaiting_audio"
                    or activity is None
                    or activity >= abandoned_before
                ):
                    return False
            owner = recording.owner_email
            await retire_recording(db, recording)
            await db.commit()
        await self._publish(
            owner,
            RecordingUpdatedEvent(
                recording_id=recording_id,
                status=None,
                title=None,
                updated_at=datetime.now(UTC),
                deleted=True,
            ),
        )
        return True

    async def sweep(self, *, limit: int = 50) -> int:
        """Own aggregate expiry: abandoned uploads and recordings of removed owners."""
        async with self.sessions() as db:
            now = await database_now(db)
            cutoff = now - ABANDONED_AFTER
            candidates = (
                await db.scalars(
                    sa.select(RecordingRow.recording_id)
                    .where(
                        sa.or_(
                            sa.and_(
                                RecordingRow.status == "awaiting_audio",
                                RecordingRow.last_activity_at < cutoff,
                            ),
                            ~sa.exists(
                                sa.select(User.email).where(User.email == RecordingRow.owner_email)
                            ),
                        )
                    )
                    .limit(limit)
                )
            ).all()
            stale_completions = (
                await db.execute(
                    sa.select(RecordingSegmentRow.segment_id, RecordingSegmentRow.recording_id)
                    .where(
                        RecordingSegmentRow.upload_state == "completing",
                        RecordingSegmentRow.claim_updated_at < now - COMPLETION_DEADLINE,
                    )
                    .limit(limit)
                )
            ).all()
        removed = 0
        for recording_id in candidates:
            if await self.remove(recording_id, abandoned_before=cutoff):
                removed += 1
        for segment_id, recording_id in stale_completions:
            await self._reclaim_completion(segment_id, recording_id)
        return removed

    async def _reclaim_completion(self, segment_id: str, recording_id: str) -> None:
        async with self.sessions() as db:
            await lock_recording(db, recording_id)
            now = await database_now(db)
            token = secrets.token_hex(16)
            result = await db.execute(
                sa.update(RecordingSegmentRow)
                .where(
                    RecordingSegmentRow.segment_id == segment_id,
                    RecordingSegmentRow.upload_state == "completing",
                    RecordingSegmentRow.claim_updated_at < now - COMPLETION_DEADLINE,
                )
                .values(claim_token=token, claim_updated_at=now)
            )
            await db.commit()
        if result.rowcount == 1:  # type: ignore[attr-defined]
            await self._settle_completion(segment_id, token)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    async def publish(self, recording: RecordingRow) -> None:
        """Content-free status for the owner's live clients."""
        await self._publish(
            recording.owner_email,
            RecordingUpdatedEvent(
                recording_id=recording.recording_id,
                status=recording.status,
                title=recording.title,
                updated_at=recording.updated_at,
            ),
        )

    async def _publish(self, owner_email: str, event: RecordingUpdatedEvent) -> None:
        if self.event_bus is None:
            return
        await self.event_bus.publish(
            Event(
                type=EventType.RECORDING_UPDATED,
                data={"user_email": owner_email, "recording": event.model_dump(mode="json")},
            )
        )
