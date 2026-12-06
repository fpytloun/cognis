"""Commit, rollback and cross-controller delivery on the real transaction owner."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cognis.core.cluster_signals import CHANNEL, ClusterSignal, ClusterSignalService
from cognis.core.document_watches import DocumentWatches
from cognis.core.events import Event, EventBus, EventType
from cognis.core.lineage_events import LineageEvents
from cognis.models.rich_data import WatchDocument
from cognis.store.models import Agent, ArtifactRecordRow, Base, User
from cognis.store.queries import create_conversation


@pytest.fixture(params=["sqlite", "postgresql"])
async def lineage_db(request, tmp_path):
    url = "sqlite+aiosqlite:///" + str(tmp_path / "lineage.db")
    if request.param == "postgresql":
        url = os.getenv("COGNIS_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(lambda c: ArtifactRecordRow.__table__.create(c, checkfirst=True))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory, url
    finally:
        await engine.dispose()


@pytest.mark.parametrize("inner_commit", [False, True])
@pytest.mark.parametrize("outer_commit", [False, True])
async def test_savepoints_publish_only_outer_committed_changes(
    lineage_db, inner_commit, outer_commit
) -> None:
    factory, _url = lineage_db
    bus = EventBus()
    publisher = LineageEvents(bus, "savepoint-test-controller")
    factory.configure(info={"lineage_events": publisher})
    observed: list[str] = []

    async def receive(event: Event) -> None:
        observed.append(event.data["scope"]["lineage_id"])

    bus.subscribe(EventType.CLUSTER_SCOPE_INVALIDATED, receive)
    identifiers = ["art_" + uuid4().hex for _ in range(2)]
    records = [
        ArtifactRecordRow(
            artifact_id=identifier,
            lineage_id=identifier,
            revision=1,
            owner_email="owner@example.com",
            namespace="tests",
            object_id=uuid4().hex,
            filename="state.json",
            mime_type="application/json",
            size_bytes=1,
            kind="file",
            status="attached",
        )
        for identifier in identifiers
    ]
    async with factory() as session:
        session.add(records[0])
        await session.flush()
        savepoint = await session.begin_nested()
        session.add(records[1])
        await session.flush()
        if inner_commit:
            await savepoint.commit()
        else:
            await savepoint.rollback()
        await publisher.close()
        assert observed == []
        if outer_commit:
            await session.commit()
        else:
            await session.rollback()
    await publisher.close()
    expected = set(identifiers[: 2 if inner_commit else 1]) if outer_commit else set()
    assert set(observed) == expected
    async with factory() as session:
        committed = await session.scalars(
            select(ArtifactRecordRow.artifact_id).where(
                ArtifactRecordRow.artifact_id.in_(identifiers)
            )
        )
        assert set(committed) == expected


async def test_commit_publishes_locally_and_postgres_notifies_only_on_commit(lineage_db) -> None:
    factory, url = lineage_db
    bus = EventBus()
    publisher = LineageEvents(bus, "lineage-test-controller")
    factory.configure(info={"lineage_events": publisher})
    events: asyncio.Queue[Event] = asyncio.Queue()
    remote: asyncio.Queue[ClusterSignal] = asyncio.Queue()
    listener = None
    if url.startswith("postgresql"):
        import asyncpg

        listener = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
        await listener.add_listener(
            CHANNEL,
            lambda _c, _pid, _ch, body: remote.put_nowait(ClusterSignal.model_validate_json(body)),
        )

    async def receive(event: Event) -> None:
        events.put_nowait(event)

    bus.subscribe(EventType.CLUSTER_SCOPE_INVALIDATED, receive)
    identifier = "art_" + uuid4().hex
    try:
        async with factory() as session:
            session.add(
                ArtifactRecordRow(
                    artifact_id=identifier,
                    lineage_id=identifier,
                    revision=1,
                    owner_email="owner@example.com",
                    namespace="tests",
                    object_id=uuid4().hex,
                    filename="state.json",
                    mime_type="application/json",
                    size_bytes=1,
                    kind="file",
                )
            )
            await session.flush()
            assert events.empty() and remote.empty()
            await session.rollback()
        assert events.empty() and remote.empty()
        async with factory() as session:
            session.add(
                ArtifactRecordRow(
                    artifact_id=identifier,
                    lineage_id=identifier,
                    revision=1,
                    owner_email="owner@example.com",
                    namespace="tests",
                    object_id=uuid4().hex,
                    filename="state.json",
                    mime_type="application/json",
                    size_bytes=1,
                    kind="file",
                )
            )
            await session.commit()
        event = await asyncio.wait_for(events.get(), 2)
        assert event.data == {
            "kind": "lineage_changed",
            "scope": {"lineage_id": identifier},
            "revision": identifier,
            "committed_here": True,
        }
        if listener:
            signal = await asyncio.wait_for(remote.get(), 2)
            assert signal.scope.lineage_id == identifier
            assert signal.revision == identifier
        assert events.empty() and remote.empty()
    finally:
        if listener:
            await listener.close()
        await publisher.close()


async def test_non_document_artifact_records_commit_without_lineage_events(lineage_db) -> None:
    factory, url = lineage_db
    bus = EventBus()
    publisher = LineageEvents(bus, "tool-output-controller")
    factory.configure(info={"lineage_events": publisher})
    events: asyncio.Queue[Event] = asyncio.Queue()
    remote: asyncio.Queue[ClusterSignal] = asyncio.Queue()
    listener = None
    if url.startswith("postgresql"):
        import asyncpg

        listener = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
        await listener.add_listener(
            CHANNEL,
            lambda _c, _pid, _ch, body: remote.put_nowait(ClusterSignal.model_validate_json(body)),
        )

    async def receive(event: Event) -> None:
        events.put_nowait(event)

    bus.subscribe(EventType.CLUSTER_SCOPE_INVALIDATED, receive)
    tool_output = "toolout_" + uuid4().hex
    document = "art_" + uuid4().hex

    def record(identifier: str, lineage_id: str | None) -> ArtifactRecordRow:
        return ArtifactRecordRow(
            artifact_id=identifier,
            lineage_id=lineage_id,
            revision=1,
            owner_email="owner@example.com",
            namespace="tests",
            object_id=uuid4().hex,
            filename="output.txt",
            mime_type="text/plain",
            size_bytes=1,
            kind="file",
            status="temporary",
        )

    try:
        async with factory() as session:
            session.add(record(tool_output, None))
            session.add(record(document, document))
            await session.commit()
        async with factory() as session:
            stored = await session.get(ArtifactRecordRow, tool_output)
            assert stored is not None
            stored.status = "deleted"
            await session.commit()
        event = await asyncio.wait_for(events.get(), 2)
        assert event.data["scope"] == {"lineage_id": document}
        if listener:
            signal = await asyncio.wait_for(remote.get(), 2)
            assert signal.scope.lineage_id == document
        await publisher.close()
        assert events.empty() and remote.empty()
    finally:
        if listener:
            await listener.close()
        await publisher.close()


async def test_postgres_refreshes_a_watch_on_another_controller(lineage_db) -> None:
    factory, url = lineage_db
    if not url.startswith("postgresql"):
        pytest.skip("requires the disposable PostgreSQL database")
    async with factory.kw["bind"].begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    publisher = LineageEvents(EventBus(), "controller-a")
    factory.configure(info={"lineage_events": publisher})
    identifier = "art_" + uuid4().hex
    agent_id = "agent_" + uuid4().hex
    async with factory() as session:
        session.add(User(email="owner@example.com", name="Owner"))
        await session.flush()
        session.add(Agent(agent_id=agent_id, owner_email="owner@example.com", name="Author"))
        await session.flush()
        conversation = await create_conversation(
            session, "owner@example.com", agent_id, "agent_direct"
        )
        session.add(
            ArtifactRecordRow(
                artifact_id=identifier,
                lineage_id=identifier,
                revision=1,
                owner_email="owner@example.com",
                status="attached",
                owner_agent_id=agent_id,
                conversation_id=conversation.conversation_id,
                namespace="tests",
                object_id=uuid4().hex,
                filename="state.json",
                mime_type="application/json",
                size_bytes=1,
                kind="file",
            )
        )
        await session.commit()
    await publisher.close()
    remote_bus, ready = EventBus(), asyncio.Event()

    async def listener_ready(_event):
        ready.set()

    remote_bus.subscribe(EventType.DOCUMENT_RECONCILE, listener_ready)
    receiver = ClusterSignalService(
        database_url=url,
        controller_id="controller-b",
        session_factory=factory,
        event_bus=remote_bus,
        scope_provider=lambda: [],
    )
    watches = DocumentWatches(factory, remote_bus, None)
    messages: asyncio.Queue[dict] = asyncio.Queue()
    document_id = "dlv_" + uuid4().hex

    async def resolve():
        return SimpleNamespace(
            deliverable_id=document_id,
            lineage_id=document_id,
            owner_email="owner@example.com",
            author_email="owner@example.com",
            author_agent_id=agent_id,
            owner_agent_id=agent_id,
            conversation_id=conversation.conversation_id,
            rich_payload={"data_sources": {"state": {"artifact": identifier}}},
        )

    async def send(value):
        messages.put_nowait(value)

    await receiver.start()
    try:
        await asyncio.wait_for(ready.wait(), 3)
        await watches.watch(
            "remote-reader",
            WatchDocument(
                view_id="coffee",
                deliverable_id=document_id,
                mode="follow",
            ),
            resolve,
            send,
        )
        assert (await messages.get())["heads"][identifier] == identifier
        revised = "art_" + uuid4().hex
        async with factory() as session:
            session.add(
                ArtifactRecordRow(
                    artifact_id=revised,
                    lineage_id=identifier,
                    revision=2,
                    owner_email="owner@example.com",
                    status="attached",
                    owner_agent_id=agent_id,
                    conversation_id=conversation.conversation_id,
                    namespace="tests",
                    object_id=uuid4().hex,
                    filename="state.json",
                    mime_type="application/json",
                    size_bytes=1,
                    kind="file",
                )
            )
            await session.commit()
        changed = await asyncio.wait_for(messages.get(), 3)
        assert changed["heads"][identifier] == revised
    finally:
        watches.unwatch("remote-reader")
        await receiver.stop()
        await publisher.close()
