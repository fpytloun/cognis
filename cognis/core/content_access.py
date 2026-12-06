"""When documents were last opened, recorded off the request path.

Read paths call :func:`note_content_access` with the exact revision they served.
The call only updates an in-memory map; :class:`ContentAccessRecorder` resolves the
revisions to their document lineage and writes ``content_access`` in one batch
outside any request transaction. A stored time is replaced only by a read at
least one granularity window newer, so a document gets at most one write per
window whichever replica flushes, and late flushes never move the time back.

The recorder is process-wide: it is built and started in the app lifespan, which
installs it as the sink of :func:`note_content_access`. Read paths across HTTP,
WebSocket and controller tools record through that one function instead of
carrying the recorder through every constructor. Without a running recorder
(tools, tests, CLI) noting is a no-op.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Any, Literal, cast

import sqlalchemy as sa
from prometheus_client import Counter, Histogram
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from cognis.store.models import ArtifactRecordRow, ContentAccessRow, DeliverableRow, Setting
from cognis.store.queries import get_setting_value

logger = logging.getLogger(__name__)

ContentKind = Literal["artifact", "deliverable"]
AccessActor = Literal["person", "agent", "public"]

ENABLED_KEY = "content.access_tracking_enabled"
GRANULARITY_KEY = "content.access_tracking_granularity_minutes"
TRACKING_STARTED_KEY = "internal.content_access_tracking_started_at"
DEFAULT_GRANULARITY_MINUTES = 60
FLUSH_INTERVAL_SECONDS = 300.0
# Pending revisions that wake the flush early; beyond twice this, new notes are dropped
# until a flush succeeds, so a failing database cannot grow the map without bound.
_PENDING_SOFT_LIMIT = 20_000
_RESOLVE_CHUNK = 500

CONTENT_ACCESS_FLUSH_ROWS = Counter(
    "cognis_content_access_flush_rows",
    "Document access records per flush outcome",
    labelnames=("outcome",),
)
CONTENT_ACCESS_FLUSH_SECONDS = Histogram(
    "cognis_content_access_flush_seconds",
    "Time to flush pending document access records",
    labelnames=("result",),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

_active: ContentAccessRecorder | None = None
_system_reads: ContextVar[bool] = ContextVar("content_access_system_reads", default=False)


@contextlib.contextmanager
def system_reads() -> Iterator[None]:
    """Run system work (schedule prechecks) whose reads through shared paths never count."""
    token = _system_reads.set(True)
    try:
        yield
    finally:
        _system_reads.reset(token)


def note_content_access(kind: ContentKind, content_id: str | None, actor: AccessActor) -> None:
    """Note that a person, agent or link holder read this exact revision; never blocks."""
    if _active is not None and content_id and not _system_reads.get():
        _active.note(kind, content_id, actor)


def note_contents_access(
    kind: ContentKind, content_ids: Iterable[str | None], actor: AccessActor
) -> None:
    """Note several revisions read together, such as the data sources of one view."""
    for content_id in content_ids:
        note_content_access(kind, content_id, actor)


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def _lineages(
    session: Any,
    batch: dict[tuple[str, str], tuple[datetime, str]],
    kind: str,
    key: Any,
    lineage: Any,
) -> dict[str, str]:
    """Map the noted revisions of one kind that still exist to their lineage."""
    ids = sorted(content_id for item_kind, content_id in batch if item_kind == kind)
    resolved: dict[str, str] = {}
    for start in range(0, len(ids), _RESOLVE_CHUNK):
        chunk = ids[start : start + _RESOLVE_CHUNK]
        result = await session.execute(
            sa.select(key, sa.func.coalesce(lineage, key)).where(key.in_(chunk))
        )
        resolved.update({str(row[0]): str(row[1]) for row in result})
    return resolved


def _as_utc(value: datetime) -> datetime:
    # SQLite returns naive datetimes for timezone-aware columns.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class ContentAccessRecorder:
    """Per-replica buffer of document reads with a periodic batch flush."""

    def __init__(
        self,
        session_factory: Any,
        *,
        clock: Callable[[], datetime] = _utcnow,
        flush_interval_seconds: float = FLUSH_INTERVAL_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock
        self._interval = flush_interval_seconds
        self._pending: dict[tuple[str, str], tuple[datetime, str]] = {}
        self._enabled = True
        self._window = timedelta(minutes=DEFAULT_GRANULARITY_MINUTES)
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._flush_lock = asyncio.Lock()

    @property
    def pending_count(self) -> int:
        """Revisions noted and not yet flushed."""
        return len(self._pending)

    def note(self, kind: str, content_id: str, actor: str) -> None:
        """Remember a read in memory, the newest per revision; the flush decides what to write."""
        if not self._enabled:
            return
        key = (kind, content_id)
        now = self._clock()
        if key not in self._pending and len(self._pending) >= 2 * _PENDING_SOFT_LIMIT:
            CONTENT_ACCESS_FLUSH_ROWS.labels(outcome="dropped").inc()
            return
        self._pending[key] = (now, actor)
        if len(self._pending) >= _PENDING_SOFT_LIMIT:
            self._wake.set()

    async def refresh_settings(self) -> None:
        """Read the tracking switch and granularity from the settings table."""
        async with self._session_factory() as session:
            enabled = await get_setting_value(session, ENABLED_KEY, True)
            minutes = await get_setting_value(session, GRANULARITY_KEY, DEFAULT_GRANULARITY_MINUTES)
        self._enabled = enabled is not False
        if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0:
            self._window = timedelta(minutes=minutes)
        else:
            self._window = timedelta(minutes=DEFAULT_GRANULARITY_MINUTES)

    async def flush(self) -> int:
        """Write pending reads; return how many documents were written."""
        async with self._flush_lock:
            await self.refresh_settings()
            if not self._enabled:
                self._pending.clear()
                return 0
            batch, self._pending = self._pending, {}
            if not batch:
                return 0
            started = perf_counter()
            try:
                written, unchanged = await self._write(batch)
            except BaseException:
                # Keep the reads for the next flush, newest time per revision first.
                for key, value in batch.items():
                    current = self._pending.get(key)
                    if current is None or current[0] < value[0]:
                        self._pending[key] = value
                CONTENT_ACCESS_FLUSH_SECONDS.labels(result="error").observe(
                    perf_counter() - started
                )
                raise
            CONTENT_ACCESS_FLUSH_SECONDS.labels(result="ok").observe(perf_counter() - started)
            CONTENT_ACCESS_FLUSH_ROWS.labels(outcome="written").inc(written)
            CONTENT_ACCESS_FLUSH_ROWS.labels(outcome="unchanged").inc(unchanged)
            return written

    async def _write(self, batch: dict[tuple[str, str], tuple[datetime, str]]) -> tuple[int, int]:
        now = self._clock()
        async with self._session_factory() as session:
            documents: dict[tuple[str, str], tuple[datetime, str]] = {}
            for kind, lineages in (
                (
                    "artifact",
                    await _lineages(
                        session,
                        batch,
                        "artifact",
                        ArtifactRecordRow.artifact_id,
                        ArtifactRecordRow.lineage_id,
                    ),
                ),
                (
                    "deliverable",
                    await _lineages(
                        session,
                        batch,
                        "deliverable",
                        DeliverableRow.deliverable_id,
                        DeliverableRow.lineage_id,
                    ),
                ),
            ):
                for content_id, lineage_id in lineages.items():
                    accessed = batch[(kind, content_id)]
                    current = documents.get((kind, lineage_id))
                    if current is None or current[0] < accessed[0]:
                        documents[(kind, lineage_id)] = accessed
            if not documents:
                return 0, 0
            await self._mark_tracking_start(session, now)
            written = 0
            rows = sorted(documents.items())
            for start in range(0, len(rows), _RESOLVE_CHUNK):
                written += await self._upsert(session, rows[start : start + _RESOLVE_CHUNK])
            await session.commit()
        return written, len(documents) - written

    async def _upsert(
        self,
        session: Any,
        rows: list[tuple[tuple[str, str], tuple[datetime, str]]],
    ) -> int:
        table = cast(sa.Table, ContentAccessRow.__table__)
        dialect = session.get_bind().dialect.name
        insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
        newest = sa.func.greatest if dialect == "postgresql" else sa.func.max
        statement = insert(table).values(
            [
                {
                    "kind": kind,
                    "lineage_id": lineage_id,
                    "last_accessed_at": accessed_at,
                    "last_actor_kind": actor,
                }
                for (kind, lineage_id), (accessed_at, actor) in rows
            ]
        )
        excluded = statement.excluded
        statement = statement.on_conflict_do_update(
            index_elements=[table.c.kind, table.c.lineage_id],
            set_={
                # greatest(): replicas flushing out of order never move the time back.
                "last_accessed_at": newest(table.c.last_accessed_at, excluded.last_accessed_at),
                "last_actor_kind": sa.case(
                    (
                        excluded.last_accessed_at > table.c.last_accessed_at,
                        excluded.last_actor_kind,
                    ),
                    else_=table.c.last_actor_kind,
                ),
            },
            # Only a read at least one window newer than the stored one writes, so a
            # document gets at most one write per window whichever replica flushes,
            # and a late batch of older reads writes nothing.
            where=(
                table.c.last_accessed_at <= excluded.last_accessed_at - self._window
                if dialect == "postgresql"
                # Milliseconds, rounded: Julian-day floats can put an exact window
                # just below it, whole seconds would admit a read 59m59.2s newer.
                else sa.func.round(
                    (
                        sa.func.julianday(excluded.last_accessed_at)
                        - sa.func.julianday(table.c.last_accessed_at)
                    )
                    * 86_400_000
                )
                >= int(self._window.total_seconds() * 1000)
            ),
        )
        result = await session.execute(statement)
        return int(result.rowcount or 0)

    @staticmethod
    async def _mark_tracking_start(session: Any, now: datetime) -> None:
        dialect = session.get_bind().dialect.name
        insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
        await session.execute(
            insert(cast(sa.Table, Setting.__table__))
            .values(
                key=TRACKING_STARTED_KEY,
                value=_as_utc(now).isoformat(),
                category="internal",
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["key"])
        )

    async def start(self) -> None:
        """Install this recorder as the process sink and start the flush loop."""
        global _active
        await self.refresh_settings()
        _active = self
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="content-access-flush")

    async def stop(self) -> None:
        """Stop noting, end the loop and write what is still pending."""
        global _active
        if _active is self:
            _active = None
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            await self._task
            self._task = None
        try:
            await self.flush()
        except Exception:
            logger.warning(
                "content_access.final_flush_failed pending=%d", len(self._pending), exc_info=True
            )

    async def _run(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                await self.flush()
            except Exception:
                logger.warning(
                    "content_access.flush_failed pending=%d", len(self._pending), exc_info=True
                )
