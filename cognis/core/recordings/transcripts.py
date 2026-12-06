"""Transcript revisions of a recording.

A transcript row is reserved as temporary and anchored to its recording before
its bytes are written, then promoted under the recording row lock. Deleting the
recording tombstones the reservation, so a late writer leaves nothing untracked.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.artifacts.store import ArtifactStore
from cognis.models.recordings import RecordingSpeakerName, RecordingTranscript
from cognis.store.content_liveness import artifact_row_is_live
from cognis.store.coordination import database_now
from cognis.store.models import ArtifactRecordRow, RecordingRow
from cognis.store.queries import create_artifact_record

if TYPE_CHECKING:
    from cognis.core.recordings.service import RecordingPrincipal, RecordingService

NAMESPACE = "recordings"
TRANSCRIPT_MIME = "application/json"


class TranscriptSuperseded(Exception):
    """The transcript head moved, or the recording was removed, during the write."""


async def write_transcript(
    sessions: async_sessionmaker[AsyncSession],
    artifacts: ArtifactStore,
    *,
    recording_id: str,
    owner_email: str,
    transcript: RecordingTranscript,
    supersedes: str | None,
    fence: sa.ColumnElement[bool] | None = None,
) -> str:
    """Reserve, write and promote one transcript revision; return its artifact id.

    ``fence`` is an extra predicate on the recording's current transcription that
    must still hold when the row is reserved and when it is promoted.
    """
    artifact_id = await stage_transcript(
        sessions,
        artifacts,
        recording_id=recording_id,
        owner_email=owner_email,
        transcript=transcript,
        supersedes=supersedes,
        fence=fence,
    )
    async with sessions() as db:
        from cognis.core.recordings.service import lock_recording

        recording = await lock_recording(db, recording_id)
        reserved = await db.get(ArtifactRecordRow, artifact_id)
        if (
            recording is None
            or reserved is None
            or reserved.status != "temporary"
            or recording.transcript_artifact_id != supersedes
            or (fence is not None and not await db.scalar(sa.select(fence)))
        ):
            await db.rollback()
            await discard_staged_transcript(sessions, artifact_id)
            raise TranscriptSuperseded(recording_id)
        await promote_transcript(db, recording, reserved, supersedes)
        await db.commit()
    return artifact_id


async def stage_transcript(
    sessions: async_sessionmaker[AsyncSession],
    artifacts: ArtifactStore,
    *,
    recording_id: str,
    owner_email: str,
    transcript: RecordingTranscript,
    supersedes: str | None,
    fence: sa.ColumnElement[bool] | None = None,
) -> str:
    """Reserve an anchored temporary row, then write the bytes; nothing reads it yet."""
    body = transcript.model_dump_json(by_alias=True, exclude_none=False).encode()
    artifact_id = ArtifactStore.generate_id("art")
    from cognis.core.recordings.service import lock_recording

    async with sessions() as db:
        # Under the recording lock, delete either sees this reservation and
        # tombstones it, or has already removed the recording.
        recording = await lock_recording(db, recording_id)
        if recording is None or (fence is not None and not await db.scalar(sa.select(fence))):
            raise TranscriptSuperseded(recording_id)
        parent = await db.get(ArtifactRecordRow, recording_id)
        previous = await db.get(ArtifactRecordRow, supersedes) if supersedes else None
        await create_artifact_record(
            db,
            artifact_id=artifact_id,
            namespace=NAMESPACE,
            object_id=artifact_id,
            filename="transcript.json",
            owner_email=owner_email,
            owner_agent_id=None,
            author_email=owner_email,
            purpose="recording_transcript",
            kind="file",
            mime_type=TRANSCRIPT_MIME,
            size_bytes=len(body),
            status="temporary",
            expires_at=None,
            content_hash=hashlib.sha256(body).hexdigest(),
            message_role="user",
            source_anchor=recording_id,
            lineage_id=(previous.lineage_id or previous.artifact_id) if previous else None,
            revision=previous.revision + 1 if previous else 1,
            project_id=parent.project_id if parent else None,
        )
        await db.commit()
    await artifacts.async_save(
        NAMESPACE, artifact_id, "transcript.json", body, TRANSCRIPT_MIME, owner_email=owner_email
    )
    return artifact_id


async def promote_transcript(
    db: AsyncSession, recording: RecordingRow, reserved: ArtifactRecordRow, supersedes: str | None
) -> None:
    """Make a staged revision the head; the caller holds the recording lock and commits."""
    reserved.status = "attached"
    reserved.updated_at = await database_now(db)
    if supersedes is not None:
        reserved.supersedes_artifact_id = supersedes
    recording.transcript_artifact_id = reserved.artifact_id


async def discard_staged_transcript(
    sessions: async_sessionmaker[AsyncSession], artifact_id: str
) -> None:
    """Tombstone a revision that never became the head; maintenance reclaims its bytes."""
    from cognis.store.queries import mark_artifact_deleted

    async with sessions() as cleanup:
        row = await cleanup.get(ArtifactRecordRow, artifact_id)
        if row is not None and row.status == "temporary":
            await mark_artifact_deleted(cleanup, artifact_id)
            await cleanup.commit()


async def read_transcript(artifacts: ArtifactStore, row: ArtifactRecordRow) -> RecordingTranscript:
    """Load and validate a stored transcript revision."""
    data = await artifacts.async_load(row.namespace, row.object_id, row.filename)
    if data is None:
        raise FileNotFoundError(row.artifact_id)
    return RecordingTranscript.model_validate(json.loads(data[0]))


def _clock(ms: int) -> str:
    seconds = ms // 1000
    hours, rest = divmod(seconds, 3600)
    return (
        f"{hours}:{rest // 60:02d}:{rest % 60:02d}"
        if hours
        else f"{rest // 60:02d}:{rest % 60:02d}"
    )


async def agent_text(
    sessions: async_sessionmaker[AsyncSession], artifacts: ArtifactStore, recording_id: str
) -> tuple[str, list[str]] | None:
    """The header and ``[mm:ss] Speaker: text`` lines an agent sees for a recording.

    Callers have already authorized the recording itself; only its current
    transcript head is read. Nothing here names child artifacts or playback URLs.
    """
    async with sessions() as db:
        recording = await db.get(RecordingRow, recording_id)
        head = (
            await db.get(ArtifactRecordRow, recording.transcript_artifact_id)
            if recording is not None and recording.transcript_artifact_id
            else None
        )
    if recording is None:
        return None
    transcript = (
        await read_transcript(artifacts, head)
        if head is not None and artifact_row_is_live(head)
        else None
    )
    calendar = (recording.context or {}).get("calendar_event") or {}
    attendees = [str(a.get("name") or a.get("email")) for a in calendar.get("attendees") or [] if a]
    speakers = {
        s.speaker_id: s.display_name or s.label for s in (transcript.speakers if transcript else [])
    }
    header = [
        f"Recording: {recording.title or 'Untitled recording'}",
        f"Started: {recording.started_at.isoformat()}",
        f"Duration: {_clock(recording.duration_ms)}",
        f"Transcript: {'available' if transcript else recording.status}",
    ]
    if attendees:
        header.append(f"Attendees: {', '.join(attendees)}")
    if speakers:
        header.append(f"Speakers: {', '.join(speakers.values())}")
    lines = [
        f"[{_clock(s.start_ms)}] {speakers.get(s.speaker_id or '', 'Speaker')}: {s.text}"
        for s in (transcript.segments if transcript else [])
    ]
    return "\n".join(header), lines


async def rename_speakers(
    service: RecordingService,
    principal: RecordingPrincipal,
    recording_id: str,
    names: list[RecordingSpeakerName],
) -> str:
    """Write a new transcript revision with updated speaker display names."""
    async with service.sessions() as db:
        recording = await service._owned(db, principal, recording_id, lock=False)
        head_id = recording.transcript_artifact_id
        head = await db.get(ArtifactRecordRow, head_id) if head_id else None
    if head is None or not artifact_row_is_live(head):
        from cognis.core.recordings.service import RecordingError

        raise RecordingError(409, "no_transcript", "Recording has no transcript yet")
    transcript = await read_transcript(service.artifacts, head)
    by_id = {name.speaker_id: name.display_name for name in names}
    known = {speaker.speaker_id for speaker in transcript.speakers}
    if unknown := set(by_id) - known:
        from cognis.core.recordings.service import RecordingError

        raise RecordingError(422, "unknown_speaker", f"Unknown speakers: {sorted(unknown)}")
    transcript = transcript.model_copy(
        update={
            "speakers": [
                speaker.model_copy(
                    update={"display_name": by_id.get(speaker.speaker_id, speaker.display_name)}
                )
                for speaker in transcript.speakers
            ]
        }
    )
    try:
        return await write_transcript(
            service.sessions,
            service.artifacts,
            recording_id=recording_id,
            owner_email=recording.owner_email,
            transcript=transcript,
            supersedes=head_id,
        )
    except TranscriptSuperseded as exc:
        from cognis.core.recordings.service import RecordingError

        raise RecordingError(409, "transcript_changed", "Transcript changed; reload") from exc
