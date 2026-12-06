"""Document last-access recording: buffering, coalesced flushes and replicas.

Runs on SQLite and, with ``COGNIS_TEST_POSTGRES_URL``, on PostgreSQL. Times come
from a fake clock; expected values are written by hand.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy import schema as sa_schema
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.core.content_access import (
    TRACKING_STARTED_KEY,
    ContentAccessRecorder,
    note_content_access,
    system_reads,
)
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import (
    ArtifactRecordRow,
    Base,
    ContentAccessRow,
    DeliverableRow,
    Setting,
)
from cognis.store.queries import create_user

OWNER = "alice@example.com"
T0 = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


class Clock:
    """A settable clock shared by a recorder and its test."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def _artifact(artifact_id: str, *, lineage: str | None = None, revision: int = 1):
    return ArtifactRecordRow(
        artifact_id=artifact_id,
        namespace="artifacts",
        object_id=artifact_id,
        filename=f"{artifact_id}.md",
        owner_email=OWNER,
        purpose="artifact_write",
        kind="file",
        mime_type="text/markdown",
        size_bytes=10,
        status="attached",
        lineage_id=lineage,
        revision=revision,
        created_at=T0 - timedelta(days=30),
        updated_at=T0 - timedelta(days=30),
    )


def _deliverable(deliverable_id: str, *, lineage: str | None = None, revision: int = 1):
    return DeliverableRow(
        deliverable_id=deliverable_id,
        owner_email=OWNER,
        lineage_id=lineage,
        revision=revision,
        storage_object_id=deliverable_id,
        content_mime="text/markdown",
        content_size=10,
        content_hash="0" * 64,
        format="markdown",
        title="Plan",
        status="delivered",
        created_at=T0 - timedelta(days=30),
        updated_at=T0 - timedelta(days=30),
    )


async def _engines(request, tmp_path, count: int):
    """``count`` engines on one database, as separate replicas would have."""
    if request.param == "sqlite":
        url = f"sqlite+aiosqlite:///{tmp_path}/access.db"
        return [create_engine(url) for _ in range(count)], None, None
    database_url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
    url = make_url(database_url).set(drivername="postgresql+asyncpg")
    schema = f"access_{uuid.uuid4().hex}"
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(sa_schema.CreateSchema(schema))
    engines = [
        create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        for _ in range(count)
    ]
    return engines, admin, schema


@pytest.fixture(params=["sqlite", "postgresql"])
async def replicas(request, tmp_path):
    engines, admin, schema = await _engines(request, tmp_path, 2)
    try:
        async with engines[0].begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factories = [create_session_factory(engine) for engine in engines]
        async with factories[0]() as session:
            await create_user(session, email=OWNER, name="Alice", password_hash="test")
            session.add_all(
                [
                    _artifact("art_notes"),
                    _artifact("art_notes_2", lineage="art_notes", revision=2),
                    _artifact("art_other"),
                    _deliverable("dlv_plan"),
                    _deliverable("dlv_plan_2", lineage="dlv_plan", revision=2),
                ]
            )
            await session.commit()
        yield factories
    finally:
        for engine in engines:
            await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(sa_schema.DropSchema(schema, cascade=True))
            await admin.dispose()


async def _stored(factory) -> dict[tuple[str, str], tuple[datetime, str]]:
    async with factory() as session:
        rows = (await session.execute(sa.select(ContentAccessRow))).scalars().all()
    return {
        (row.kind, row.lineage_id): (
            row.last_accessed_at.replace(tzinfo=UTC)
            if row.last_accessed_at.tzinfo is None
            else row.last_accessed_at.astimezone(UTC),
            row.last_actor_kind,
        )
        for row in rows
    }


async def _set(factory, key: str, value) -> None:
    async with factory() as session:
        session.add(Setting(key=key, value=value, category="content"))
        await session.commit()


async def test_any_revision_counts_for_its_document_after_one_flush(replicas):
    clock = Clock()
    recorder = ContentAccessRecorder(replicas[0], clock=clock)
    recorder.note("artifact", "art_notes_2", "person")
    clock.advance(minutes=1)
    recorder.note("deliverable", "dlv_plan", "public")
    recorder.note("deliverable", "dlv_missing", "agent")
    assert await _stored(replicas[0]) == {}

    assert await recorder.flush() == 2

    assert await _stored(replicas[0]) == {
        ("artifact", "art_notes"): (T0, "person"),
        ("deliverable", "dlv_plan"): (T0 + timedelta(minutes=1), "public"),
    }
    assert recorder.pending_count == 0


async def test_reads_within_the_window_are_written_once(replicas):
    clock = Clock()
    recorder = ContentAccessRecorder(replicas[0], clock=clock)
    recorder.note("artifact", "art_other", "person")
    await recorder.flush()

    clock.advance(minutes=30)
    recorder.note("artifact", "art_other", "agent")
    assert await recorder.flush() == 0

    clock.advance(minutes=31)
    recorder.note("artifact", "art_other", "agent")
    assert await recorder.flush() == 1
    assert await _stored(replicas[0]) == {
        ("artifact", "art_other"): (T0 + timedelta(minutes=61), "agent")
    }


async def test_granularity_setting_sets_the_window(replicas):
    await _set(replicas[0], "content.access_tracking_granularity_minutes", 5)
    clock = Clock()
    recorder = ContentAccessRecorder(replicas[0], clock=clock)
    await recorder.refresh_settings()
    recorder.note("artifact", "art_other", "person")
    await recorder.flush()
    clock.advance(minutes=6)
    recorder.note("artifact", "art_other", "person")
    assert await recorder.flush() == 1
    assert (await _stored(replicas[0]))[("artifact", "art_other")][0] == T0 + timedelta(minutes=6)


async def test_disabled_tracking_writes_nothing(replicas):
    await _set(replicas[0], "content.access_tracking_enabled", False)
    recorder = ContentAccessRecorder(replicas[0], clock=Clock())
    recorder.note("artifact", "art_other", "person")
    assert await recorder.flush() == 0
    recorder.note("artifact", "art_other", "person")
    assert recorder.pending_count == 0
    assert await _stored(replicas[0]) == {}


async def test_tracking_start_is_recorded_once(replicas):
    clock = Clock()
    recorder = ContentAccessRecorder(replicas[0], clock=clock)
    recorder.note("artifact", "art_other", "person")
    await recorder.flush()
    clock.advance(days=2)
    recorder.note("artifact", "art_notes", "person")
    await recorder.flush()
    async with replicas[0]() as session:
        started = await session.scalar(
            sa.select(Setting.value).where(Setting.key == TRACKING_STARTED_KEY)
        )
    assert datetime.fromisoformat(started) == T0


async def test_noting_never_touches_the_database_and_needs_a_running_recorder(replicas):
    recorder = ContentAccessRecorder(replicas[0], clock=Clock(), flush_interval_seconds=3600)
    note_content_access("artifact", "art_other", "person")
    assert recorder.pending_count == 0
    await recorder.start()
    try:
        note_content_access("artifact", "art_other", "person")
        assert recorder.pending_count == 1
        assert await _stored(replicas[0]) == {}
    finally:
        await recorder.stop()
    # Stopping writes what was pending.
    assert set(await _stored(replicas[0])) == {("artifact", "art_other")}
    note_content_access("artifact", "art_notes", "person")
    assert recorder.pending_count == 0


async def test_reads_made_by_system_work_never_count(replicas):
    recorder = ContentAccessRecorder(replicas[0], clock=Clock(), flush_interval_seconds=3600)
    await recorder.start()
    try:

        async def precheck_step() -> None:
            note_content_access("artifact", "art_notes", "agent")

        with system_reads():
            # Also for work the system task starts on its own.
            await asyncio.create_task(precheck_step())
        note_content_access("artifact", "art_other", "agent")
    finally:
        await recorder.stop()
    assert set(await _stored(replicas[0])) == {("artifact", "art_other")}


async def test_two_replicas_write_a_document_once_per_window(replicas):
    first_clock, second_clock = Clock(), Clock(T0 + timedelta(seconds=10))
    first = ContentAccessRecorder(replicas[0], clock=first_clock)
    second = ContentAccessRecorder(replicas[1], clock=second_clock)
    first.note("deliverable", "dlv_plan", "person")
    second.note("deliverable", "dlv_plan_2", "agent")

    written = await asyncio.gather(first.flush(), second.flush())

    assert sorted(written) == [0, 1]
    stored = await _stored(replicas[0])
    assert stored[("deliverable", "dlv_plan")][0] in {T0, T0 + timedelta(seconds=10)}

    # Later reads on both replicas inside one window still produce one write.
    first_clock.advance(minutes=90)
    second_clock.advance(minutes=90)
    first.note("deliverable", "dlv_plan", "person")
    second.note("deliverable", "dlv_plan", "agent")
    written = await asyncio.gather(first.flush(), second.flush())
    assert sorted(written) == [0, 1]


async def test_reads_less_than_a_window_apart_write_once_whenever_they_flush(replicas):
    first_clock, second_clock = Clock(), Clock()
    first = ContentAccessRecorder(replicas[0], clock=first_clock)
    second = ContentAccessRecorder(replicas[1], clock=second_clock)
    first.note("artifact", "art_other", "person")  # 09:00
    first_clock.advance(minutes=4)
    assert await first.flush() == 1  # 09:04
    second_clock.advance(minutes=58)
    second.note("artifact", "art_other", "agent")  # 09:58
    second_clock.advance(minutes=3)

    assert await second.flush() == 0  # 10:01, more than a window after the first write
    assert await _stored(replicas[0]) == {("artifact", "art_other"): (T0, "person")}

    # Sub-second precision: 0.8 s short of a window still writes nothing.
    second_clock.now = T0 + timedelta(hours=1) - timedelta(milliseconds=800)
    second.note("artifact", "art_other", "agent")
    assert await second.flush() == 0

    # A read exactly one window after the stored one counts, on the replica whose
    # earlier read was refused.
    second_clock.now = T0 + timedelta(hours=1)
    second.note("artifact", "art_other", "agent")
    assert await second.flush() == 1
    assert await _stored(replicas[0]) == {
        ("artifact", "art_other"): (T0 + timedelta(hours=1), "agent")
    }


async def test_a_late_flush_of_an_older_read_never_moves_the_time_back(replicas):
    early, late = Clock(), Clock()
    lagging = ContentAccessRecorder(replicas[1], clock=early)
    current = ContentAccessRecorder(replicas[0], clock=late)
    # The lagging replica saw a read at T0 + 2h but flushes only at T0 + 5h.
    early.advance(hours=2)
    lagging.note("artifact", "art_other", "agent")
    late.advance(hours=3)
    current.note("artifact", "art_other", "person")
    await current.flush()
    early.advance(hours=3)

    await lagging.flush()

    assert await _stored(replicas[0]) == {
        ("artifact", "art_other"): (T0 + timedelta(hours=3), "person")
    }


async def test_a_failed_flush_keeps_the_reads_for_the_next_one(replicas, monkeypatch):
    recorder = ContentAccessRecorder(replicas[0], clock=Clock())
    recorder.note("artifact", "art_other", "person")

    async def broken(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(recorder, "_write", broken)
    with pytest.raises(RuntimeError):
        await recorder.flush()
    assert recorder.pending_count == 1
    monkeypatch.undo()
    assert await recorder.flush() == 1
