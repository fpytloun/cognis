"""Operator backfill that compresses stored artifact objects written raw.

Candidates come from the ``artifacts`` and ``deliverables`` tables, largest
first. Each object is converted by ``ArtifactStore.async_recompress``, which
keeps a valid stored form at every step, so a run can be interrupted and
repeated. Recorded sizes and hashes stay those of the original bytes.

Safety relies on one property of the stores: an object that an artifact record
or a deliverable references is never written again under the same key (new
revisions, staged uploads and payload migrations use new IDs or new
filenames). The only other actors on a candidate are readers, deletion, and
other backfill runs, which the conversion protocol tolerates. A deletion that
listed the files before the encoded copy existed is handled by the ownership
recheck below; if the backfill process is killed inside that window, the
encoded copy of the deleted record remains as an orphan object (no live data
is lost).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.artifacts import encoding as codec
from cognis.artifacts.store import ArtifactStore, Recompression
from cognis.logging import get_logger
from cognis.store.content_liveness import artifact_live_clause
from cognis.store.models import ArtifactRecordRow, DeliverableRow

logger = get_logger(__name__)

DELIVERABLE_PURPOSE = "deliverable"
# Part uploads (recordings) are read back in raw form to reconcile lost acknowledgments.
EXCLUDED_NAMESPACES = frozenset({"recordings"})
PROBE_CONCURRENCY = 8
# Superseded deliverables keep their row, but their payload is deleted.
SUPERSEDED = "superseded"
# Staged attachments commit their record before streaming the bytes and expire
# within a day, so they are never candidates; attaching them changes the status
# only after the upload completed.
STAGED = "temporary"
# Margin for any other record committed shortly before its bytes.
MIN_AGE_FLOOR = timedelta(hours=1)


@dataclass(frozen=True)
class Candidate:
    """One stored file that the current policy would compress."""

    namespace: str
    object_id: str
    filename: str
    content_type: str
    size: int
    purpose: str
    ref: str

    @property
    def key(self) -> str:
        """Logical storage key."""
        return f"{self.namespace}/{self.object_id}/{self.filename}"


@dataclass(frozen=True)
class CandidateFilter:
    """Operator selection of candidates."""

    min_size: int = codec.MIN_COMPRESS_BYTES
    namespaces: frozenset[str] = frozenset()
    purposes: frozenset[str] = frozenset()
    min_age: timedelta = timedelta(hours=1)
    limit: int | None = None


@dataclass
class Totals:
    """Outcome counts and byte totals of a run."""

    outcomes: Counter[str] = field(default_factory=Counter)
    original: int = 0
    stored: int = 0
    failed: int = 0

    def add(self, result: Recompression) -> None:
        """Count one object's outcome."""
        self.outcomes[result.outcome] += 1
        if result.outcome in {"compressed", "would_compress"}:
            self.original += result.original
            self.stored += result.stored


def _deliverable_files(row: Any) -> list[tuple[str, str, int]]:
    files = [(row.content_key, row.content_mime, row.content_size)]
    if row.rich_key:
        files.append((row.rich_key, "application/json", row.rich_size or 0))
    if row.outputs_key:
        files.append(
            (row.outputs_key, row.outputs_mime or "application/json", row.outputs_size or 0)
        )
    return files


def _wanted(candidate: Candidate, selection: CandidateFilter) -> bool:
    return (
        candidate.size >= max(selection.min_size, codec.MIN_COMPRESS_BYTES)
        and candidate.namespace not in EXCLUDED_NAMESPACES
        and (not selection.namespaces or candidate.namespace in selection.namespaces)
        and (not selection.purposes or candidate.purpose in selection.purposes)
        and not codec.is_compressed_type(candidate.content_type)
        and codec.has_encoded_form(candidate.namespace, candidate.object_id, candidate.filename)
    )


async def list_candidates(
    session_factory: async_sessionmaker[AsyncSession],
    selection: CandidateFilter,
    *,
    now: datetime | None = None,
) -> list[Candidate]:
    """Files of live records the policy would compress, largest first."""
    cutoff = (now or datetime.now(UTC)) - selection.min_age
    min_size = max(selection.min_size, codec.MIN_COMPRESS_BYTES)
    candidates: list[Candidate] = []
    async with session_factory() as session:
        artifacts = await session.execute(
            sa.select(
                ArtifactRecordRow.artifact_id,
                ArtifactRecordRow.namespace,
                ArtifactRecordRow.object_id,
                ArtifactRecordRow.filename,
                ArtifactRecordRow.mime_type,
                ArtifactRecordRow.size_bytes,
                ArtifactRecordRow.purpose,
            ).where(
                artifact_live_clause(),
                ArtifactRecordRow.status != STAGED,
                ArtifactRecordRow.size_bytes >= min_size,
                ArtifactRecordRow.updated_at <= cutoff,
            )
        )
        for row in artifacts:
            candidates.append(
                Candidate(
                    namespace=row.namespace,
                    object_id=row.object_id,
                    filename=row.filename,
                    content_type=row.mime_type,
                    size=int(row.size_bytes),
                    purpose=row.purpose,
                    ref=row.artifact_id,
                )
            )
        if not selection.purposes or DELIVERABLE_PURPOSE in selection.purposes:
            deliverables = await session.execute(
                sa.select(
                    DeliverableRow.deliverable_id,
                    DeliverableRow.storage_namespace,
                    DeliverableRow.storage_object_id,
                    DeliverableRow.content_key,
                    DeliverableRow.content_mime,
                    DeliverableRow.content_size,
                    DeliverableRow.rich_key,
                    DeliverableRow.rich_size,
                    DeliverableRow.outputs_key,
                    DeliverableRow.outputs_mime,
                    DeliverableRow.outputs_size,
                ).where(
                    DeliverableRow.updated_at <= cutoff,
                    DeliverableRow.status != SUPERSEDED,
                )
            )
            for deliverable in deliverables:
                for filename, content_type, size in _deliverable_files(deliverable):
                    candidates.append(
                        Candidate(
                            namespace=deliverable.storage_namespace,
                            object_id=deliverable.storage_object_id,
                            filename=filename,
                            content_type=content_type,
                            size=int(size),
                            purpose=DELIVERABLE_PURPOSE,
                            ref=deliverable.deliverable_id,
                        )
                    )
    # One stored file can be referenced by several records.
    unique = {candidate.key: candidate for candidate in candidates if _wanted(candidate, selection)}
    ordered = sorted(unique.values(), key=lambda candidate: (-candidate.size, candidate.key))
    return ordered[: selection.limit] if selection.limit is not None else ordered


async def pending_raw(
    store: ArtifactStore, candidates: Sequence[Candidate]
) -> list[tuple[Candidate, int]]:
    """Candidates whose raw form still exists, with its stored size."""
    gate = asyncio.Semaphore(PROBE_CONCURRENCY)

    async def probe(candidate: Candidate) -> int | None:
        async with gate:
            return await store.async_raw_size(
                candidate.namespace, candidate.object_id, candidate.filename
            )

    sizes = await asyncio.gather(*(probe(candidate) for candidate in candidates))
    return [
        (candidate, size)
        for candidate, size in zip(candidates, sizes, strict=True)
        if size is not None
    ]


def spread_sample[T](items: Sequence[T], count: int) -> list[T]:
    """Up to ``count`` items evenly spaced over ``items``, so a sample spans all sizes."""
    if count <= 0 or not items:
        return []
    if count >= len(items):
        return list(items)
    step = len(items) / count
    return [items[int(index * step)] for index in range(count)]


async def is_referenced(
    session_factory: async_sessionmaker[AsyncSession], candidate: Candidate
) -> bool:
    """Whether a live artifact record or a deliverable still references the stored file."""
    async with session_factory() as session:
        artifact = await session.scalar(
            sa.select(ArtifactRecordRow.artifact_id)
            .where(
                artifact_live_clause(),
                ArtifactRecordRow.namespace == candidate.namespace,
                ArtifactRecordRow.object_id == candidate.object_id,
                ArtifactRecordRow.filename == candidate.filename,
            )
            .limit(1)
        )
        if artifact is not None:
            return True
        deliverable = await session.scalar(
            sa.select(DeliverableRow.deliverable_id)
            .where(
                DeliverableRow.storage_namespace == candidate.namespace,
                DeliverableRow.storage_object_id == candidate.object_id,
                DeliverableRow.status != SUPERSEDED,
                sa.or_(
                    DeliverableRow.content_key == candidate.filename,
                    DeliverableRow.rich_key == candidate.filename,
                    DeliverableRow.outputs_key == candidate.filename,
                ),
            )
            .limit(1)
        )
        return deliverable is not None


async def _convert(
    session_factory: async_sessionmaker[AsyncSession],
    store: ArtifactStore,
    candidate: Candidate,
    *,
    publish: bool,
) -> Recompression:
    result = await store.async_recompress(
        candidate.namespace, candidate.object_id, candidate.filename, publish=publish
    )
    if result.token is None:
        return result
    # Deletion (and payload migration, for its old file) changes the record
    # before it deletes storage. A deletion that listed the files before the
    # encoded copy existed misses it, so withdraw the copy once no record
    # references the file. A deletion recorded after this check lists the
    # files later and finds the copy itself.
    if await is_referenced(session_factory, candidate):
        return result
    await store.async_withdraw_encoded(
        candidate.namespace, candidate.object_id, candidate.filename, result.token
    )
    return Recompression("deleted", candidate.size)


async def recompress_all(
    session_factory: async_sessionmaker[AsyncSession],
    store: ArtifactStore,
    candidates: Sequence[Candidate],
    *,
    publish: bool,
    report: Callable[[int, Candidate, Recompression | None, Exception | None], None],
) -> Totals:
    """Convert (or, without ``publish``, measure) candidates one at a time."""
    totals = Totals()
    for index, candidate in enumerate(candidates, start=1):
        try:
            result = await _convert(session_factory, store, candidate, publish=publish)
        except Exception as exc:
            # One unreadable or failing object must not stop the batch; its stored
            # forms are left as they were and the run reports it.
            totals.failed += 1
            logger.warning(
                "artifact recompression failed",
                extra={
                    "extra_data": {
                        "key": candidate.key,
                        "ref": candidate.ref,
                        "error_type": type(exc).__name__,
                    }
                },
            )
            report(index, candidate, None, exc)
            continue
        totals.add(result)
        report(index, candidate, result, None)
    return totals
