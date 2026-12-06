"""Background transcription of recordings with a durable dispatch ledger.

Owned state: the claiming worker owns the ``recording_transcriptions`` row status,
its ``claim_token`` and ``heartbeat_at``; ``recordings.status`` mirrors every
transition in the same transaction. Chunk rows are written only while the claim
token and ``status=transcribing`` still hold (``_Fence``).

Side effects: provider calls, which may be billed, and artifact writes. Every
call is preceded by a committed dispatch reservation (D19) and every artifact
write by a reserved row anchored to the recording (D9). No DB transaction stays
open across storage I/O, ffmpeg or inference.

Cancellation: ``cancel`` and recording delete clear the claim token; the next
fenced write fails and the worker stops. On ``CancelledError`` an in-flight
dispatch becomes uncertain and the job interrupted. A lost worker's job becomes
interrupted after ``STALE_HEARTBEAT`` and is never requeued automatically.

Cost evidence: each dispatch's usage record (request id = dispatch id) names the
recording, target, and measured duration and hash of the bytes sent. Usage is
written asynchronously, so a controller that dies before its usage batch commits
leaves the dispatch only in this ledger; with usage capture disabled the ledger
is the only cost record.

Retry: only ``not_delivered`` and 429 outcomes are retried automatically (D11).
An uncertain dispatch is resent only through an explicit request with
``resend_uncertain`` (Q5).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.artifacts.store import ArtifactStore
from cognis.audio.media_process import MediaProcessError
from cognis.core.media_jobs import provider_status
from cognis.core.recordings import media
from cognis.core.recordings.service import (
    NAMESPACE,
    UNSENT_STATES,
    RecordingError,
    RecordingPrincipal,
    RecordingService,
    lock_recording,
    unresolved_uncertain_chunks,
)
from cognis.core.recordings.transcripts import TranscriptSuperseded, write_transcript
from cognis.logging import get_logger
from cognis.models.recordings import (
    RecordingTranscript,
    RecordingTranscriptionCreate,
    TranscriptProvenance,
    TranscriptSegment,
    TranscriptSpeaker,
)
from cognis.models.usage import UsageInputMedia
from cognis.providers.llm.stt_segments import (
    SpeechCapabilityMissing,
    SpeechNotDelivered,
    stt_capabilities,
)
from cognis.providers.llm.usage_attribution import controller_request
from cognis.store.content_liveness import artifact_live_clause, artifact_row_is_live
from cognis.store.coordination import database_now
from cognis.store.models import (
    ArtifactRecordRow,
    LLMProvider,
    RecordingRow,
    RecordingSegmentRow,
    RecordingTranscriptionChunkRow,
    RecordingTranscriptionRow,
)
from cognis.store.queries import create_artifact_record, mark_artifact_deleted

logger = get_logger(__name__)

STALE_HEARTBEAT = timedelta(minutes=10)
HEARTBEAT_SECONDS = 15.0
RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=10))
SPLIT_OVERLAP_MS = 5000
CHUNK_MARGIN_MS = 30_000
# A target without timestamps turns a chunk into one transcript line (D8).
UNTIMED_CHUNK_SPAN_MS = 60_000
REJECTED_STATUSES = {400, 401, 403, 404, 413, 415, 422}
ACTIVE = ("queued", "transcribing")
PLAN_VERSION = 1


class _Superseded(Exception):
    """The claim was lost: cancelled, deleted or reclaimed."""


class _Stop(Exception):
    """End the job with a terminal status and content-free code."""

    def __init__(self, status: str, code: str | None, *, retry: bool = False) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry = retry


@dataclass
class Piece:
    """One speech interval of a chunk in segment time, and the part it owns."""

    start_ms: int
    end_ms: int
    owned_start_ms: int
    owned_end_ms: int


@dataclass
class ChunkPlan:
    """A chunk: speech pieces of one track of one segment, sent as one file."""

    key: str
    segment_id: str
    segment_offset_ms: int
    track_id: str
    channel_index: int | None
    pieces: list[Piece] = field(default_factory=list)

    @property
    def speech_ms(self) -> int:
        return sum(p.end_ms - p.start_ms for p in self.pieces)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _overlap_ms(chunk: ChunkPlan, spans: list[tuple[int, int]]) -> int:
    """Audio ``chunk`` sends inside already transcribed ``spans`` (recording time).

    The encoder selects the union of a chunk's pieces, so overlaps count once.
    """
    offset = chunk.segment_offset_ms
    sent = _union([(offset + p.start_ms, offset + p.end_ms) for p in chunk.pieces])
    done = _union(spans)
    return sum(max(0, min(e1, e2) - max(s1, s2)) for s1, e1 in sent for s2, e2 in done)


def _union(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


async def _clear_scratch(scratch: Path) -> None:
    def clear() -> None:
        for entry in scratch.iterdir():
            if entry.is_file():
                entry.unlink()

    await asyncio.to_thread(clear)


def dispatch_id_for(transcription_id: str, chunk_key: str, attempt: int) -> str:
    """Dispatch id of one attempt; also the usage logical request id of that call.

    The chunk row keeps only the latest attempt; earlier attempts of a chunk are
    found in usage by recomputing their ids for attempts 1..dispatch_attempt.
    """
    return "rdp_" + _digest([transcription_id, chunk_key, attempt])[:24]


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def classify_dispatch(exc: BaseException) -> tuple[str, str]:
    """(outcome, code) from evidence only; anything unproven is uncertain."""
    chain: list[BaseException] = []
    cause: BaseException | None = exc
    while cause is not None and len(chain) < 12:
        chain.append(cause)
        cause = cause.__cause__ or cause.__context__
    for item in chain:
        if isinstance(item, SpeechCapabilityMissing):
            return "rejected", "executor_capability_missing"
        if isinstance(item, SpeechNotDelivered):
            return "not_delivered", "provider_unavailable"
        if isinstance(item, httpx.ConnectError | httpx.ConnectTimeout):
            return "not_delivered", "provider_unavailable"
        payload = getattr(item, "payload", None)
        details = payload.get("details") if isinstance(payload, dict) else None
        if isinstance(details, dict):
            if details.get("delivery") == "not_sent":
                return "not_delivered", "provider_unavailable"
            if details.get("status_code") == 429:
                return "refused", "provider_rate_limited"
            if details.get("status_code") in REJECTED_STATUSES:
                return "rejected", "provider_request_rejected"
    status = provider_status(exc)
    if status == 429:
        return "refused", "provider_rate_limited"
    if status in REJECTED_STATUSES:
        return "rejected", (
            "provider_access_denied" if status in {401, 403} else "provider_request_rejected"
        )
    # Admission refused before any attempt: the recovery engine raises its own
    # unavailability without a provider cause.
    if type(exc).__name__ == "InferenceUnavailable" and exc.__cause__ is None:
        return "not_delivered", "provider_unavailable"
    return "uncertain", "dispatch_outcome_unknown"


def plan_chunks(
    segment_id: str,
    sequence: int,
    offset_ms: int,
    regions: dict[str, list[tuple[int, int]]],
    levels: dict[str, list[float]],
    channels: dict[str, int | None],
    *,
    max_speech_ms: int,
    max_span_ms: int | None = None,
) -> list[ChunkPlan]:
    """Group speech regions into chunks under the model limit; split long regions.

    ``max_span_ms`` bounds the elapsed recording time one chunk covers, for targets
    without timestamps whose whole answer becomes one line over that span. Only
    speech is sent either way, so it adds chunks, not billed audio.
    """
    chunks: list[ChunkPlan] = []
    for track_id, track_regions in regions.items():
        count = 0
        pieces: list[Piece] = []
        for start, end in track_regions:
            if end - start <= max_speech_ms:
                pieces.append(Piece(start, end, start, end))
                continue
            # Split at the quietest window; neighbours overlap by 5 s and own [t0, t1).
            # With its leading overlap the last piece must still fit the limit.
            bounds = [start]
            cursor = start
            while end - cursor > max_speech_ms - SPLIT_OVERLAP_MS:
                limit = cursor + max_speech_ms - 2 * SPLIT_OVERLAP_MS
                split = media.quietest_split(levels[track_id], cursor, limit)
                split = min(max(split, cursor + SPLIT_OVERLAP_MS), limit)
                bounds.append(split)
                cursor = split
            bounds.append(end)
            for i in range(len(bounds) - 1):
                owned_start, owned_end = bounds[i], bounds[i + 1]
                pieces.append(
                    Piece(
                        max(start, owned_start - SPLIT_OVERLAP_MS),
                        min(end, owned_end + SPLIT_OVERLAP_MS),
                        owned_start,
                        owned_end,
                    )
                )
        current: ChunkPlan | None = None
        for piece in pieces:
            length = piece.end_ms - piece.start_ms
            if (
                current is None
                or current.speech_ms + length > max_speech_ms
                or (
                    max_span_ms is not None
                    and piece.end_ms - current.pieces[0].start_ms > max_span_ms
                )
            ):
                current = ChunkPlan(
                    key=f"{sequence:04d}-{track_id}-{count:04d}",
                    segment_id=segment_id,
                    segment_offset_ms=offset_ms,
                    track_id=track_id,
                    channel_index=channels[track_id],
                )
                chunks.append(current)
                count += 1
            current.pieces.append(piece)
    # The key names the exact audio a chunk sends, so a plan that changes between
    # claims (another route, other limits) never matches an earlier chunk's ledger row.
    for chunk in chunks:
        sent = [(p.start_ms, p.end_ms, p.owned_start_ms, p.owned_end_ms) for p in chunk.pieces]
        chunk.key += "-" + _digest(sent)[:12]
    return chunks


def merge_chunk(chunk: ChunkPlan, result: dict[str, Any]) -> list[tuple[int, int, str | None, str]]:
    """Map chunk-time segments back to recording time; keep owned midpoints only."""
    timeline = []
    cursor = 0
    for piece in chunk.pieces:
        timeline.append((cursor, piece))
        cursor += piece.end_ms - piece.start_ms

    def to_source(t: int) -> tuple[int, Piece]:
        for chunk_start, piece in reversed(timeline):
            if t >= chunk_start:
                return piece.start_ms + min(t - chunk_start, piece.end_ms - piece.start_ms), piece
        return chunk.pieces[0].start_ms, chunk.pieces[0]

    merged = []
    for segment in result.get("segments") or []:
        text = str(segment.get("text") or "").strip()
        if not text:
            continue
        start, _ = to_source(int(segment["start_ms"]))
        end, _ = to_source(max(int(segment["end_ms"]), int(segment["start_ms"])))
        middle, piece = to_source((int(segment["start_ms"]) + int(segment["end_ms"])) // 2)
        if not piece.owned_start_ms <= middle < piece.owned_end_ms:
            continue
        merged.append(
            (
                chunk.segment_offset_ms + start,
                chunk.segment_offset_ms + max(end, start),
                segment.get("speaker"),
                text,
            )
        )
    if not result.get("segments") and str(result.get("text") or "").strip():
        first, last = chunk.pieces[0], chunk.pieces[-1]
        merged.append(
            (
                chunk.segment_offset_ms + first.owned_start_ms,
                chunk.segment_offset_ms + last.owned_end_ms,
                None,
                str(result["text"]).strip(),
            )
        )
    return merged


class RecordingTranscriptionService:
    """Claim, run, cancel and retry recording transcriptions."""

    def __init__(
        self,
        recordings: RecordingService,
        llm: Any,
        *,
        max_duration_ms: int,
        max_total_duration_ms: int,
        scratch_max_bytes: int,
        on_transcribed: Callable[[str], Awaitable[object]] | None = None,
    ) -> None:
        self.recordings = recordings
        self.sessions: async_sessionmaker[AsyncSession] = recordings.sessions
        self.artifacts: ArtifactStore = recordings.artifacts
        self.llm = llm
        self.max_duration_ms = max_duration_ms
        self.max_total_duration_ms = max_total_duration_ms
        self.scratch_max_bytes = scratch_max_bytes
        self.on_transcribed = on_transcribed

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    async def request(
        self,
        principal: RecordingPrincipal,
        recording_id: str,
        payload: RecordingTranscriptionCreate,
    ) -> RecordingTranscriptionRow:
        """Explicit (re-)transcription, idempotent on (owner, idempotency_key)."""
        request_digest = _digest(
            {
                "recording_id": recording_id,
                "route_role": payload.route_role,
                "resend_uncertain": payload.resend_uncertain,
                "confirmed_audio_ms": payload.confirmed_audio_ms,
            }
        )
        async with self.sessions() as db:
            recording = await self.recordings._owned(db, principal, recording_id, lock=True)
            existing = await db.scalar(
                sa.select(RecordingTranscriptionRow).where(
                    RecordingTranscriptionRow.owner_email == principal.email,
                    RecordingTranscriptionRow.idempotency_key == payload.idempotency_key,
                )
            )
            if existing is not None:
                if existing.request_digest != request_digest:
                    raise RecordingError(409, "conflict", "Idempotency key reused")
                return existing
            if recording.status in {"awaiting_audio", *ACTIVE}:
                raise RecordingError(409, "transcription_active", "Recording is not ready")
            uncertain = await unresolved_uncertain_chunks(db, recording_id)
            # A confirmation given for less audio than is now at risk (a stale dialog)
            # does not cover the rest.
            if uncertain.chunks and (
                not payload.resend_uncertain
                or (
                    payload.confirmed_audio_ms is not None
                    and payload.confirmed_audio_ms < uncertain.audio_ms
                )
            ):
                raise RecordingError(
                    409,
                    "uncertain_dispatch_requires_confirmation",
                    "Some audio may already have been billed; confirm to send it again",
                )
            now = await database_now(db)
            row = RecordingTranscriptionRow(
                transcription_id=f"rtx_{secrets.token_hex(16)}",
                recording_id=recording_id,
                owner_email=principal.email,
                idempotency_key=payload.idempotency_key,
                request_digest=request_digest,
                status="queued",
                route_role=payload.route_role or "recording_transcription",
                resend_uncertain=payload.resend_uncertain,
                consented_audio_ms=(
                    (
                        uncertain.audio_ms
                        if payload.confirmed_audio_ms is None
                        else payload.confirmed_audio_ms
                    )
                    if payload.resend_uncertain
                    else None
                ),
                next_attempt_at=now,
            )
            db.add(row)
            recording.status = "queued"
            recording.error_code = None
            await db.commit()
            await db.refresh(recording)
            await db.refresh(row)
        await self.recordings.publish(recording)
        return row

    async def cancel(self, principal: RecordingPrincipal, recording_id: str) -> bool:
        """Cancel active processing; the worker's next fenced write fails."""
        async with self.sessions() as db:
            recording = await self.recordings._owned(db, principal, recording_id, lock=True)
            cancelled = await cancel_active(db, recording)
            await db.commit()
            await db.refresh(recording)
        if cancelled:
            await self.recordings.publish(recording)
        return cancelled

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------

    async def tick(self) -> None:
        """Interrupt lost jobs, then claim and run at most one job."""
        await self._interrupt_stale()
        claimed = await self._claim()
        if claimed is not None:
            await self._run(*claimed)

    async def _interrupt_stale(self) -> None:
        async with self.sessions() as db:
            now = await database_now(db)
            stale = (
                await db.scalars(
                    sa.select(RecordingTranscriptionRow).where(
                        RecordingTranscriptionRow.status == "transcribing",
                        RecordingTranscriptionRow.heartbeat_at < now - STALE_HEARTBEAT,
                    )
                )
            ).all()
            ids = [(row.transcription_id, row.recording_id, row.claim_token) for row in stale]
        for transcription_id, recording_id, token in ids:
            if token is not None:
                await self._finish(
                    transcription_id, recording_id, token, "interrupted", "worker_lost"
                )

    async def _claim(self) -> tuple[str, str, str] | None:
        async with self.sessions() as db:
            now = await database_now(db)
            candidate = await db.scalar(
                sa.select(RecordingTranscriptionRow)
                .where(
                    RecordingTranscriptionRow.status == "queued",
                    RecordingTranscriptionRow.next_attempt_at <= now,
                )
                .order_by(RecordingTranscriptionRow.next_attempt_at)
                .limit(1)
            )
            if candidate is None:
                return None
            transcription_id, recording_id = candidate.transcription_id, candidate.recording_id
        async with self.sessions() as db:
            recording = await lock_recording(db, recording_id)
            if recording is None:
                return None
            token = secrets.token_hex(16)
            now = await database_now(db)
            result = await db.execute(
                sa.update(RecordingTranscriptionRow)
                .where(
                    RecordingTranscriptionRow.transcription_id == transcription_id,
                    RecordingTranscriptionRow.status == "queued",
                )
                .values(status="transcribing", claim_token=token, heartbeat_at=now)
            )
            if result.rowcount != 1:  # type: ignore[attr-defined]
                await db.rollback()
                return None
            recording.status = "transcribing"
            await db.commit()
            await db.refresh(recording)
        await self.recordings.publish(recording)
        return transcription_id, recording_id, token

    async def _run(self, transcription_id: str, recording_id: str, token: str) -> None:
        fence = _Fence(self.sessions, transcription_id, recording_id, token)
        scratch = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="cognis_rec_"))
        # The job runs in its own task so a lost claim cancels only the job.
        work = asyncio.create_task(self._transcribe(fence, scratch))
        heartbeat = asyncio.create_task(self._heartbeat(fence, work))
        current = asyncio.current_task()
        status, code, retry = "transcribed", None, False
        try:
            await work
        except _Stop as stop:
            status, code, retry = stop.status, stop.code, stop.retry
        except _Superseded:
            return
        except MediaProcessError as exc:
            status, code = "failed", exc.code
        except asyncio.CancelledError:
            if fence.lost and current is not None and not current.cancelling():
                return
            # Shielded: the in-flight dispatch must be recorded before cancellation ends.
            await asyncio.shield(fence.settle_inflight("uncertain"))
            await asyncio.shield(
                self._finish(transcription_id, recording_id, token, "interrupted", "cancelled")
            )
            raise
        except Exception:
            logger.exception(
                "Recording transcription failed",
                extra={"extra_data": {"recording_id": recording_id}},
            )
            await fence.settle_inflight("uncertain")
            status, code = "failed", "generation_failed"
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            # Scratch removal must finish even during shutdown.
            await asyncio.shield(asyncio.to_thread(shutil.rmtree, scratch, True))
        if retry:
            await self._defer(fence)
            return
        await self._finish(transcription_id, recording_id, token, status, code)
        if status == "transcribed" and self.on_transcribed is not None:
            await self.on_transcribed(recording_id)

    async def _heartbeat(self, fence: _Fence, job: asyncio.Task[Any]) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if not await fence.beat():
                fence.lost = True
                job.cancel()
                return

    async def _finish(
        self, transcription_id: str, recording_id: str, token: str, status: str, code: str | None
    ) -> None:
        async with self.sessions() as db:
            recording = await lock_recording(db, recording_id)
            result = await db.execute(
                sa.update(RecordingTranscriptionRow)
                .where(
                    RecordingTranscriptionRow.transcription_id == transcription_id,
                    RecordingTranscriptionRow.claim_token == token,
                    RecordingTranscriptionRow.status == "transcribing",
                )
                .values(status=status, error_code=code, claim_token=None)
            )
            if recording is None or result.rowcount != 1:  # type: ignore[attr-defined]
                await db.rollback()
                return
            if status == "interrupted":
                await db.execute(
                    sa.update(RecordingTranscriptionChunkRow)
                    .where(
                        RecordingTranscriptionChunkRow.transcription_id == transcription_id,
                        RecordingTranscriptionChunkRow.state == "dispatching",
                    )
                    .values(state="uncertain", error_code="dispatch_outcome_unknown")
                )
            recording.status = status
            recording.error_code = code
            await db.commit()
            await db.refresh(recording)
        logger.info(
            "Recording transcription finished",
            extra={"extra_data": {"recording_id": recording_id, "status": status, "code": code}},
        )
        await self.recordings.publish(recording)

    async def _defer(self, fence: _Fence) -> None:
        """Back off after not_delivered or 429 evidence; give up after three tries."""
        async with self.sessions() as db:
            recording = await lock_recording(db, fence.recording_id)
            row = await fence.row(db)
            if recording is None or row is None:
                await db.rollback()
                return
            if row.auto_retries >= len(RETRY_DELAYS):
                code = "provider_rate_limited" if fence.refused else "provider_unavailable"
                await db.rollback()
                await self._finish(
                    fence.transcription_id, fence.recording_id, fence.token, "failed", code
                )
                return
            now = await database_now(db)
            row.next_attempt_at = now + RETRY_DELAYS[row.auto_retries]
            row.auto_retries += 1
            row.status = "queued"
            row.claim_token = None
            recording.status = "queued"
            await db.commit()
            await db.refresh(recording)
        await self.recordings.publish(recording)

    # ------------------------------------------------------------------
    # Pipeline
    # ------------------------------------------------------------------

    async def _transcribe(self, fence: _Fence, scratch: Path) -> None:
        async with self.sessions() as db:
            row = await fence.require(db)
            recording = await db.get(RecordingRow, fence.recording_id)
            assert recording is not None
            segments = (
                await db.scalars(
                    sa.select(RecordingSegmentRow)
                    .where(RecordingSegmentRow.recording_id == fence.recording_id)
                    .order_by(RecordingSegmentRow.sequence)
                )
            ).all()
            sources = {
                artifact.artifact_id: artifact
                for artifact in (
                    await db.scalars(
                        sa.select(ArtifactRecordRow).where(
                            ArtifactRecordRow.artifact_id.in_([s.segment_id for s in segments]),
                            artifact_live_clause(),
                        )
                    )
                ).all()
            }
            route_role = row.route_role
            resend_uncertain = row.resend_uncertain
            owner = recording.owner_email
            tracks = list((recording.context or {}).get("tracks") or [])
            language = (recording.context or {}).get("language_hint")
        if not segments or any(s.segment_id not in sources for s in segments):
            raise _Stop("failed", "media_missing")
        # One budget for the whole recording, checked before any decode or dispatch.
        if sum(s.duration_ms or 0 for s in segments) > self.max_total_duration_ms:
            raise MediaProcessError("media_too_long")
        plan = await self.llm.inference_plan(task_type=route_role, acting_user_email=owner)
        candidates = [c.target for c in sorted(plan.candidates, key=lambda c: c.target.priority)]
        presets = await self._presets([c.provider_id for c in candidates])
        # Every candidate, fallbacks included, must be able to take every chunk.
        caps = [stt_capabilities(c.model, presets.get(c.provider_id)) for c in candidates]
        max_speech_ms = max(60_000, min(c.max_seconds for c in caps) * 1000 - CHUNK_MARGIN_MS)
        max_span_ms = None
        if not all(c.segments for c in caps):
            max_speech_ms = max_span_ms = UNTIMED_CHUNK_SPAN_MS

        # Scratch holds one segment at a time: plan each one, then restage only
        # the segments that still have chunks to send.
        probes: dict[str, media.Probe] = {}
        chunks: list[ChunkPlan] = []
        total_ms = 0
        for segment in segments:
            path = await self._stage(sources[segment.segment_id], scratch, segment.sequence)
            try:
                info = await media.probe(
                    path,
                    max_duration_ms=self.max_duration_ms,
                    declared_duration_ms=segment.duration_ms,
                    log_id=fence.recording_id,
                )
                total_ms += info.duration_ms
                if total_ms > self.max_total_duration_ms:
                    raise MediaProcessError("media_too_long")
                probes[segment.segment_id] = info
                channels = _track_channels(tracks, info)
                levels = {
                    track_id: await media.window_levels(
                        path, info, channel, scratch=scratch, log_id=fence.recording_id
                    )
                    for track_id, channel in channels.items()
                }
                regions = media.speech_regions(levels)
                chunks += plan_chunks(
                    segment.segment_id,
                    segment.sequence,
                    segment.offset_ms,
                    regions,
                    levels,
                    channels,
                    max_speech_ms=max_speech_ms,
                    max_span_ms=max_span_ms,
                )
                await self._playback_copy(fence, segment, path, info, scratch)
            finally:
                await _clear_scratch(scratch)
        plan_digest = _digest(
            {
                "v": PLAN_VERSION,
                "segments": [(s.segment_id, s.sha256) for s in segments],
                "chunks": [
                    (c.key, c.track_id, [(p.start_ms, p.end_ms) for p in c.pieces]) for c in chunks
                ],
            }
        )
        rows = await fence.plan(chunks, plan_digest, resend_uncertain=resend_uncertain)
        results: dict[str, dict[str, Any]] = {}
        for chunk in chunks:
            chunk_row = rows[chunk.key]
            if chunk_row.state == "succeeded" and chunk_row.result_artifact_id:
                results[chunk.key] = await self._load_result(chunk_row.result_artifact_id)
        for segment in segments:
            pending = [
                c for c in chunks if c.segment_id == segment.segment_id and c.key not in results
            ]
            if not pending:
                continue
            path = await self._stage(sources[segment.segment_id], scratch, segment.sequence)
            try:
                for chunk in pending:
                    results[chunk.key] = await self._dispatch(
                        fence,
                        chunk,
                        rows[chunk.key],
                        path,
                        probes[segment.segment_id],
                        scratch,
                        candidates=candidates,
                        presets=presets,
                        route_role=route_role,
                        owner=owner,
                        language=language,
                    )
            finally:
                await _clear_scratch(scratch)
        await self._publish_transcript(fence, chunks, results, tracks, route_role, owner)

    async def _presets(self, provider_ids: list[str]) -> dict[str, str | None]:
        async with self.sessions() as db:
            rows = (
                await db.scalars(
                    sa.select(LLMProvider).where(LLMProvider.provider_id.in_(provider_ids))
                )
            ).all()
        return {row.provider_id: (row.config or {}).get("preset") for row in rows}

    async def _stage(self, source: ArtifactRecordRow, scratch: Path, sequence: int) -> Path:
        """Copy one segment into (empty) scratch after checking both scratch limits."""
        free = (await asyncio.to_thread(shutil.disk_usage, scratch)).free
        if source.size_bytes > self.scratch_max_bytes or source.size_bytes * 2 > free:
            raise MediaProcessError("media_scratch_exceeded")
        path = scratch / f"seg-{sequence:04d}"
        handle = await asyncio.to_thread(os.open, path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            async for block in self.artifacts.async_read_range(
                source.namespace, source.object_id, source.filename, 0, source.size_bytes - 1
            ):
                await asyncio.to_thread(os.write, handle, block)
        finally:
            await asyncio.to_thread(os.close, handle)
        return path

    async def _scratch_check(self, scratch: Path, staged_bytes: int) -> int:
        def used() -> int:
            return sum(p.stat().st_size for p in scratch.iterdir() if p.is_file())

        remaining = self.scratch_max_bytes - (await asyncio.to_thread(used) - staged_bytes)
        if remaining <= 0:
            raise MediaProcessError("media_scratch_exceeded")
        return remaining

    async def _dispatch(
        self,
        fence: _Fence,
        chunk: ChunkPlan,
        chunk_row: RecordingTranscriptionChunkRow,
        path: Path,
        info: media.Probe,
        scratch: Path,
        *,
        candidates: list[Any],
        presets: dict[str, str | None],
        route_role: str,
        owner: str,
        language: str | None,
    ) -> dict[str, Any]:
        output = scratch / f"chunk-{chunk.key}.mp3"
        staged_bytes = await asyncio.to_thread(
            lambda: sum(p.stat().st_size for p in scratch.glob("seg-*"))
        )
        budget = await self._scratch_check(scratch, staged_bytes)
        # A refused chunk keeps its pinned target; others start with the first candidate.
        order = candidates
        if chunk_row.state == "refused":
            order = [
                c
                for c in candidates
                if (c.provider_id, c.model) == (chunk_row.provider_id, chunk_row.model)
            ]
            if not order:
                # The pinned target left the route; a new attempt plans afresh.
                raise _Stop("failed", "route_changed")
        caps = stt_capabilities(order[0].model, presets.get(order[0].provider_id))
        await media.encode_chunk(
            path,
            info,
            chunk.channel_index,
            [(p.start_ms, p.end_ms) for p in chunk.pieces],
            output=output,
            max_bytes=min(budget, caps.max_bytes),
            log_id=fence.recording_id,
        )
        sent_ms = await media.encoded_duration_ms(output, log_id=fence.recording_id)
        body = await asyncio.to_thread(output.read_bytes)
        encoded_sha = hashlib.sha256(body).hexdigest()
        for target in order:
            dispatch_id = await fence.reserve(chunk.key, target, sent_ms, encoded_sha)
            fence.inflight = chunk.key
            # The usage record is the durable dispatch history (B2): its request id
            # is the dispatch id, and from its start it records the recording, the
            # pinned target and the measured duration and hash of the bytes sent.
            usage_request = controller_request(
                self.llm.usage_capture,
                actor=owner,
                purpose=route_role,
                model=target.model,
                kwargs={"cognis_llm_request_id": dispatch_id},
                parent_operation_id=fence.recording_id,
                input_media=UsageInputMedia(sha256=encoded_sha, duration_ms=sent_ms),
            )
            try:
                result = await self.llm.transcribe(
                    body,
                    mime_type="audio/mpeg",
                    filename="chunk.mp3",
                    model=target.model,
                    provider_id=target.provider_id,
                    task_type=route_role,
                    language=language,
                    acting_user_email=owner,
                    timeout=min(1800.0, 60.0 + sent_ms / 1000),
                    max_retries=0,
                    segments=True,
                    input_audio_ms=sent_ms,
                    _cognis_usage_request=usage_request,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                outcome, code = classify_dispatch(exc)
                fence.inflight = None
                await fence.settle(chunk.key, dispatch_id, outcome, code)
                logger.info(
                    "Recording chunk dispatch failed",
                    extra={
                        "extra_data": {
                            "recording_id": fence.recording_id,
                            "dispatch_id": dispatch_id,
                            "outcome": outcome,
                            "code": code,
                            "error_type": type(exc).__name__,
                            "provider_code": (getattr(exc, "payload", None) or {}).get("code"),
                            "provider_id": target.provider_id,
                            "model": target.model,
                        }
                    },
                )
                if outcome == "not_delivered":
                    continue
                if outcome == "refused":
                    fence.refused = True
                    raise _Stop("queued", code, retry=True) from exc
                # Rejected and uncertain both end the job; uncertain is never resent here.
                raise _Stop("failed", code) from exc
            payload: dict[str, Any] = result.model_dump(mode="json")
            artifact_id = await self._store_result(fence, chunk.key, dispatch_id, payload)
            fence.inflight = None
            await fence.settle(chunk.key, dispatch_id, "succeeded", None, artifact_id)
            await fence.record_target(target)
            return payload
        raise _Stop("queued", "provider_unavailable", retry=True)

    async def _store_result(
        self, fence: _Fence, chunk_key: str, dispatch_id: str, payload: dict[str, Any]
    ) -> str:
        body = json.dumps(payload, sort_keys=True).encode()
        artifact_id = ArtifactStore.generate_id("art")
        await fence.reserve_artifact(
            artifact_id,
            filename=f"chunk-{chunk_key}.json",
            purpose="recording_transcript_chunk",
            kind="file",
            mime_type="application/json",
            size_bytes=len(body),
            content_hash=hashlib.sha256(body).hexdigest(),
        )
        await self.artifacts.async_save(
            NAMESPACE,
            artifact_id,
            f"chunk-{chunk_key}.json",
            body,
            "application/json",
            owner_email=fence.owner_email,
        )
        return artifact_id

    async def _load_result(self, artifact_id: str) -> dict[str, Any]:
        async with self.sessions() as db:
            row = await db.get(ArtifactRecordRow, artifact_id)
        if row is None or not artifact_row_is_live(row):
            raise _Stop("failed", "media_missing")
        content, _ = await self.artifacts.async_load(row.namespace, row.object_id, row.filename)
        data: dict[str, Any] = json.loads(content)
        return data

    async def _playback_copy(
        self,
        fence: _Fence,
        segment: RecordingSegmentRow,
        path: Path,
        info: media.Probe,
        scratch: Path,
    ) -> None:
        """Safari cannot play WebM or Ogg; give those segments an AAC copy once."""
        if segment.playback_artifact_id or info.format not in {"matroska", "ogg"}:
            return
        output = scratch / f"play-{segment.sequence:04d}.m4a"
        try:
            # The copy shares the scratch budget with the staged segment.
            budget = await self._scratch_check(scratch, 0)
            await media.playback_copy(
                path,
                info,
                output=output,
                max_bytes=min(budget, segment.size_bytes * 4 + 16 * 1024 * 1024),
                log_id=fence.recording_id,
            )
        except MediaProcessError as exc:
            # Playback in other browsers still works; transcription does not depend on it.
            logger.warning(
                "Recording playback copy failed",
                extra={"extra_data": {"recording_id": fence.recording_id, "code": exc.code}},
            )
            return
        size = (await asyncio.to_thread(output.stat)).st_size
        artifact_id = ArtifactStore.generate_id("art")
        await fence.reserve_artifact(
            artifact_id,
            filename=f"playback-{segment.sequence:04d}.m4a",
            purpose="recording_playback",
            kind="audio",
            mime_type="audio/mp4",
            size_bytes=size,
            content_hash=None,
        )

        async def stream() -> Any:
            handle = await asyncio.to_thread(output.open, "rb")
            try:
                while block := await asyncio.to_thread(handle.read, 1024 * 1024):
                    yield block
            finally:
                await asyncio.to_thread(handle.close)

        await self.artifacts.async_save_stream(
            NAMESPACE,
            artifact_id,
            f"playback-{segment.sequence:04d}.m4a",
            stream(),
            "audio/mp4",
            fence.owner_email,
            max_bytes=size,
        )
        await fence.promote_playback(segment.segment_id, artifact_id)
        await asyncio.to_thread(output.unlink)

    async def _publish_transcript(
        self,
        fence: _Fence,
        chunks: list[ChunkPlan],
        results: dict[str, dict[str, Any]],
        tracks: list[dict[str, Any]],
        route_role: str,
        owner: str,
    ) -> None:
        kinds = {t.get("track_id"): t.get("kind") for t in tracks}
        speakers: dict[str, TranscriptSpeaker] = {}
        lines: list[tuple[int, int, str, str, str]] = []
        language = None
        for chunk in chunks:
            result = results[chunk.key]
            language = language or result.get("language")
            local = kinds.get(chunk.track_id) == "microphone"
            for start, end, label, text in merge_chunk(chunk, result):
                if local:
                    speaker_id = f"{chunk.track_id}-me"
                    speakers.setdefault(
                        speaker_id,
                        TranscriptSpeaker(
                            speaker_id=speaker_id,
                            label="Me",
                            track_id=chunk.track_id,
                            is_local_user=True,
                        ),
                    )
                else:
                    # Diarization labels are per chunk; no identity claim across chunks.
                    raw = str(label) if label is not None else "speaker"
                    speaker_id = _speaker_id(chunk.key, raw)
                    speakers.setdefault(
                        speaker_id,
                        TranscriptSpeaker(
                            speaker_id=speaker_id,
                            label=f"Speaker {len(speakers) + 1}",
                            track_id=chunk.track_id,
                        ),
                    )
                lines.append((start, end, speaker_id, chunk.track_id, text))
        lines.sort()
        async with self.sessions() as db:
            row = await fence.require(db)
            recording = await db.get(RecordingRow, fence.recording_id)
            assert recording is not None
            supersedes = recording.transcript_artifact_id
            provenance = TranscriptProvenance(
                producer="cognis",
                provider_id=row.provider_id,
                model=row.model,
                route_role=route_role,
                executor_id=row.executor_id,
                created_at=datetime.now(UTC),
            )
        transcript = RecordingTranscript(
            language=language if isinstance(language, str) else None,
            provenance=provenance,
            speakers=list(speakers.values()),
            segments=[
                TranscriptSegment(
                    segment_id=f"s{i:05d}",
                    start_ms=start,
                    end_ms=end,
                    speaker_id=speaker_id,
                    track_id=track_id,
                    text=text[:20_000],
                )
                for i, (start, end, speaker_id, track_id, text) in enumerate(lines)
            ],
        )
        try:
            await write_transcript(
                self.sessions,
                self.artifacts,
                recording_id=fence.recording_id,
                owner_email=owner,
                transcript=transcript,
                supersedes=supersedes,
                fence=fence.predicate(),
            )
        except TranscriptSuperseded as exc:
            raise _Superseded() from exc


def _speaker_id(chunk_key: str, label: str) -> str:
    return "c" + hashlib.sha256(f"{chunk_key}:{label}".encode()).hexdigest()[:16]


def _track_channels(tracks: list[dict[str, Any]], info: media.Probe) -> dict[str, int | None]:
    """Track to channel index; a single file or mixed track is downmixed."""
    channels: dict[str, int | None] = {}
    total = sum(s.channels for s in info.streams)
    for track in tracks:
        if track.get("kind") in {"file", "mixed"} or len(tracks) == 1:
            channels[str(track["track_id"])] = None
        else:
            index = int(track.get("channel_index") or 0)
            if index >= total:
                raise MediaProcessError("media_unsupported_streams")
            channels[str(track["track_id"])] = index
    return channels or {"main": None}


async def cancel_active(db: AsyncSession, recording: RecordingRow) -> bool:
    """The one cancel CAS, used by POST /cancel and DELETE under the recording lock."""
    result = await db.execute(
        sa.update(RecordingTranscriptionRow)
        .where(
            RecordingTranscriptionRow.recording_id == recording.recording_id,
            RecordingTranscriptionRow.status.in_(ACTIVE),
        )
        .values(status="cancelled", claim_token=None, error_code=None)
    )
    if result.rowcount:  # type: ignore[attr-defined]
        await db.execute(
            sa.update(RecordingTranscriptionChunkRow)
            .where(
                RecordingTranscriptionChunkRow.recording_id == recording.recording_id,
                RecordingTranscriptionChunkRow.state == "dispatching",
            )
            .values(state="uncertain", error_code="dispatch_outcome_unknown")
        )
        recording.status = "cancelled"
        recording.error_code = None
        return True
    return False


class _Fence:
    """Writes that hold only while this worker still owns the claim."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        transcription_id: str,
        recording_id: str,
        token: str,
    ) -> None:
        self.sessions = sessions
        self.transcription_id = transcription_id
        self.recording_id = recording_id
        self.token = token
        self.owner_email = ""
        self.inflight: str | None = None
        self.lost = False
        self.refused = False

    def predicate(self) -> sa.ColumnElement[bool]:
        return sa.exists().where(
            RecordingTranscriptionRow.transcription_id == self.transcription_id,
            RecordingTranscriptionRow.claim_token == self.token,
            RecordingTranscriptionRow.status == "transcribing",
        )

    async def row(self, db: AsyncSession) -> RecordingTranscriptionRow | None:
        row: RecordingTranscriptionRow | None = await db.scalar(
            sa.select(RecordingTranscriptionRow)
            .where(
                RecordingTranscriptionRow.transcription_id == self.transcription_id,
                RecordingTranscriptionRow.claim_token == self.token,
                RecordingTranscriptionRow.status == "transcribing",
            )
            .execution_options(populate_existing=True)
        )
        return row

    async def require(self, db: AsyncSession, *, lock: bool = False) -> RecordingTranscriptionRow:
        if lock and await lock_recording(db, self.recording_id) is None:
            raise _Superseded()
        row = await self.row(db)
        if row is None:
            raise _Superseded()
        self.owner_email = row.owner_email
        return row

    async def beat(self) -> bool:
        async with self.sessions() as db:
            now = await database_now(db)
            result = await db.execute(
                sa.update(RecordingTranscriptionRow)
                .where(
                    RecordingTranscriptionRow.transcription_id == self.transcription_id,
                    RecordingTranscriptionRow.claim_token == self.token,
                    RecordingTranscriptionRow.status == "transcribing",
                )
                .values(heartbeat_at=now)
            )
            await db.commit()
        return bool(result.rowcount == 1)  # type: ignore[attr-defined]

    async def plan(
        self, chunks: list[ChunkPlan], plan_digest: str, *, resend_uncertain: bool
    ) -> dict[str, RecordingTranscriptionChunkRow]:
        """Create chunk rows; reuse stored results; refuse unconfirmed uncertain work."""
        async with self.sessions() as db:
            row = await self.require(db, lock=True)
            # An automatic retry continues one plan. Another plan (the route or its
            # limits changed in backoff) would send already-billed audio again.
            if row.plan_digest is not None and row.plan_digest != plan_digest:
                raise _Stop("failed", "route_changed")
            # Any earlier unresolved uncertainty blocks, whatever this attempt's plan is.
            if (
                not resend_uncertain
                and (
                    await unresolved_uncertain_chunks(
                        db, self.recording_id, exclude_transcription_id=self.transcription_id
                    )
                ).chunks
            ):
                raise _Stop("failed", "uncertain_dispatch_requires_confirmation")
            existing = {
                c.chunk_key: c
                for c in (
                    await db.scalars(
                        sa.select(RecordingTranscriptionChunkRow).where(
                            RecordingTranscriptionChunkRow.transcription_id == self.transcription_id
                        )
                    )
                ).all()
            }
            prior = (
                await db.scalars(
                    sa.select(RecordingTranscriptionChunkRow).where(
                        RecordingTranscriptionChunkRow.recording_id == self.recording_id,
                        RecordingTranscriptionChunkRow.transcription_id != self.transcription_id,
                    )
                )
            ).all()
            # A chunk key names the exact audio it sends, so its result is reusable in
            # any later plan (another split elsewhere, another route) and whichever
            # target, a fallback included, produced it.
            stored = await _live_results(db, prior)
            # Audio an earlier attempt already sent and got transcribed, per track, in
            # recording time. Only speech is sent, and both plans detect the same.
            transcribed: dict[str, list[tuple[int, int]]] = {}
            for p in prior:
                if p.state == "succeeded":
                    transcribed.setdefault(p.track_id, []).append((p.sent_start_ms, p.sent_end_ms))
            for chunk in chunks:
                if chunk.key in existing:
                    continue
                reuse = stored.get(chunk.key)
                rebill = 0 if reuse else _overlap_ms(chunk, transcribed.get(chunk.track_id, []))
                chunk_row = RecordingTranscriptionChunkRow(
                    transcription_id=self.transcription_id,
                    chunk_key=chunk.key,
                    recording_id=self.recording_id,
                    plan_digest=plan_digest,
                    track_id=chunk.track_id,
                    owned_start_ms=chunk.segment_offset_ms + chunk.pieces[0].owned_start_ms,
                    owned_end_ms=chunk.segment_offset_ms + chunk.pieces[-1].owned_end_ms,
                    sent_start_ms=chunk.segment_offset_ms + chunk.pieces[0].start_ms,
                    sent_end_ms=chunk.segment_offset_ms + max(p.end_ms for p in chunk.pieces),
                    state="succeeded" if reuse else "pending",
                    rebill_audio_ms=rebill or None,
                    provider_id=reuse.provider_id if reuse else None,
                    model=reuse.model if reuse else None,
                    result_artifact_id=reuse.result_artifact_id if reuse else None,
                )
                db.add(chunk_row)
                existing[chunk.key] = chunk_row
            row.plan_digest = plan_digest
            row.total_chunks = len(chunks)
            await db.commit()
            # A plan that cannot reuse transcribed audio (the route or its limits
            # changed) would bill it again. The rows stay, so the view shows how much
            # and the next retry needs the same confirmation as uncertain audio. A
            # confirmation covers only the audio shown when it was given; a plan that
            # puts more at risk (the route changed again) asks again.
            rebill = sum(
                r.rebill_audio_ms or 0 for r in existing.values() if r.state in UNSENT_STATES
            )
            if rebill and not resend_uncertain:
                raise _Stop("failed", "uncertain_dispatch_requires_confirmation")
            if rebill:
                uncertain = await unresolved_uncertain_chunks(
                    db, self.recording_id, exclude_transcription_id=self.transcription_id
                )
                if uncertain.audio_ms + rebill > (row.consented_audio_ms or 0):
                    raise _Stop("failed", "uncertain_dispatch_requires_confirmation")
            for chunk_row in existing.values():
                await db.refresh(chunk_row)
            return existing

    async def reserve(self, chunk_key: str, target: Any, sent_ms: int, encoded_sha: str) -> str:
        """The ledger entry is committed before the bytes leave (D19)."""
        chunk = RecordingTranscriptionChunkRow
        async with self.sessions() as db:
            await self.require(db, lock=True)
            now = await database_now(db)
            attempt = await db.scalar(
                sa.select(chunk.dispatch_attempt).where(
                    chunk.transcription_id == self.transcription_id,
                    chunk.chunk_key == chunk_key,
                )
            )
            if attempt is None:
                raise _Superseded()
            dispatch_id = dispatch_id_for(self.transcription_id, chunk_key, attempt + 1)
            result = await db.execute(
                sa.update(chunk)
                .where(
                    chunk.transcription_id == self.transcription_id,
                    chunk.chunk_key == chunk_key,
                    chunk.dispatch_attempt == attempt,
                    chunk.state.in_(UNSENT_STATES),
                )
                .values(
                    state="dispatching",
                    dispatch_id=dispatch_id,
                    dispatch_attempt=attempt + 1,
                    provider_id=target.provider_id,
                    model=target.model,
                    sent_audio_ms=sent_ms,
                    encoded_sha256=encoded_sha,
                    dispatched_at=now,
                    error_code=None,
                )
            )
            if result.rowcount != 1:  # type: ignore[attr-defined]
                raise _Superseded()
            await db.commit()
        return dispatch_id

    async def settle(
        self,
        chunk_key: str,
        dispatch_id: str,
        state: str,
        code: str | None,
        artifact_id: str | None = None,
    ) -> None:
        async with self.sessions() as db:
            await self.require(db, lock=True)
            result = await db.execute(
                sa.update(RecordingTranscriptionChunkRow)
                .where(
                    RecordingTranscriptionChunkRow.transcription_id == self.transcription_id,
                    RecordingTranscriptionChunkRow.chunk_key == chunk_key,
                    RecordingTranscriptionChunkRow.dispatch_id == dispatch_id,
                    RecordingTranscriptionChunkRow.state == "dispatching",
                )
                .values(state=state, error_code=code, result_artifact_id=artifact_id)
            )
            if result.rowcount != 1:  # type: ignore[attr-defined]
                raise _Superseded()
            if artifact_id is not None:
                await db.execute(
                    sa.update(ArtifactRecordRow)
                    .where(
                        ArtifactRecordRow.artifact_id == artifact_id,
                        ArtifactRecordRow.status == "temporary",
                    )
                    .values(status="attached")
                )
            await db.commit()

    async def settle_inflight(self, state: str) -> None:
        """Record a dispatch interrupted mid-call; it may have been billed."""
        if self.inflight is None:
            return
        async with self.sessions() as db:
            await db.execute(
                sa.update(RecordingTranscriptionChunkRow)
                .where(
                    RecordingTranscriptionChunkRow.transcription_id == self.transcription_id,
                    RecordingTranscriptionChunkRow.chunk_key == self.inflight,
                    RecordingTranscriptionChunkRow.state == "dispatching",
                )
                .values(state=state, error_code="dispatch_outcome_unknown")
            )
            await db.commit()
        self.inflight = None

    async def record_target(self, target: Any) -> None:
        async with self.sessions() as db:
            row = await self.require(db, lock=True)
            row.provider_id, row.model = target.provider_id, target.model
            await db.commit()

    async def reserve_artifact(self, artifact_id: str, **fields: Any) -> None:
        """Anchor the row to the recording before bytes are written (D9)."""
        async with self.sessions() as db:
            await self.require(db, lock=True)
            parent = await db.get(ArtifactRecordRow, self.recording_id)
            await create_artifact_record(
                db,
                artifact_id=artifact_id,
                namespace=NAMESPACE,
                object_id=artifact_id,
                owner_email=self.owner_email,
                owner_agent_id=None,
                author_email=self.owner_email,
                status="temporary",
                expires_at=None,
                message_role="user",
                source_anchor=self.recording_id,
                project_id=parent.project_id if parent else None,
                **fields,
            )
            await db.commit()

    async def promote_playback(self, segment_id: str, artifact_id: str) -> None:
        async with self.sessions() as db:
            await self.require(db, lock=True)
            segment = await db.get(RecordingSegmentRow, segment_id)
            if segment is None:
                raise _Superseded()
            if segment.playback_artifact_id is not None:
                await mark_artifact_deleted(db, artifact_id)
            else:
                segment.playback_artifact_id = artifact_id
                await db.execute(
                    sa.update(ArtifactRecordRow)
                    .where(ArtifactRecordRow.artifact_id == artifact_id)
                    .values(status="attached")
                )
            await db.commit()


async def _live_results(db: AsyncSession, prior: Any) -> dict[str, RecordingTranscriptionChunkRow]:
    """Stored results that a retry may reuse instead of paying again."""
    candidates = [p for p in prior if p.state == "succeeded" and p.result_artifact_id]
    if not candidates:
        return {}
    live = set(
        (
            await db.scalars(
                sa.select(ArtifactRecordRow.artifact_id).where(
                    ArtifactRecordRow.artifact_id.in_([p.result_artifact_id for p in candidates]),
                    artifact_live_clause(),
                )
            )
        ).all()
    )
    return {p.chunk_key: p for p in candidates if p.result_artifact_id in live}
