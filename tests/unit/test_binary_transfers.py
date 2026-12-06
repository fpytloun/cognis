"""Native data-plane behavior through authorization, HTTP, storage and publication."""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import BigInteger, inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.api.routes.artifacts import router as artifacts_router
from cognis.api.routes.transfers import router as transfers_router
from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.binary_transfers import BinaryTransferService, TransferRejected
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import ArtifactRecordRow, Base, BinaryTransferRow
from cognis.store.queries import create_agent, create_conversation, create_session, create_user
from cognis.transfers.client import BinaryTransferClient
from cognis.transfers.models import DownloadDescriptor, UploadRequest

OWNER = "binary-transfer-owner@example.com"
AGENT = "binary-transfer-agent"
CONVERSATION = "binary-transfer-conversation"
SESSION = "binary-transfer-session"
CALL = "binary-transfer-call"


@pytest.mark.parametrize("recovery", ["replay", "maintenance"])
async def test_draft_staging_retirement_recovers_after_commit_failure(
    env, tmp_path, monkeypatch, recovery
):
    from unittest.mock import Mock

    from cognis.core.tool_router import ToolRouter
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolResult
    from cognis.store.models import DocumentDraftRow

    factory, store, service, _, client, scope_id = env
    source = tmp_path / "private.md"
    source.write_text("Private content must not survive draft retention")
    receipt = await client.upload_file(source, mime_type="text/markdown")
    await service.close_scope(scope_id)
    router = ToolRouter(guardrails=Mock(), session_factory=factory, artifact_store=store)
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )
    uploaded = ToolResult(
        output="uploaded",
        attachments=[
            {
                "transfer_receipt": receipt.model_dump(),
                "filename": source.name,
                "mime_type": "text/markdown",
            }
        ],
    )
    discard = store.async_discard_staged_object

    async def fail_delete(*args):
        raise OSError("Storage unavailable after the copy committed")

    monkeypatch.setattr(store, "async_discard_staged_object", fail_delete)
    with pytest.raises(OSError, match="Storage unavailable"):
        await router._materialize_inline_attachments(
            uploaded,
            session,
            "artifact_publish",
            arguments={"draft": True},
            call_id=CALL,
        )
    async with factory() as db:
        transfer = await db.get(BinaryTransferRow, receipt.transfer_id)
        assert transfer.state == "copied"
        drafts = (await db.scalars(select(DocumentDraftRow))).all()
        assert len(drafts) == 1
        draft_id = drafts[0].draft_id
        assert drafts[0].version == 1
    assert await store.async_exists(transfer.namespace, transfer.artifact_id, transfer.filename)
    monkeypatch.setattr(store, "async_discard_staged_object", discard)
    if recovery == "maintenance":
        await service.cleanup(scope_id=scope_id)
    replay = await router._materialize_inline_attachments(
        uploaded,
        session,
        "artifact_publish",
        arguments={"draft": True},
        call_id=CALL,
    )
    assert not replay.is_error, replay.output
    assert replay.metadata["artifact_id"] == draft_id
    assert replay.metadata["draft_version"] == 1
    assert not await store.async_exists(transfer.namespace, transfer.artifact_id, transfer.filename)
    async with factory() as db:
        assert (await db.get(BinaryTransferRow, receipt.transfer_id)).state == "retired"


async def test_draft_upload_execution_fence_and_replay(env, tmp_path):
    from unittest.mock import Mock

    from cognis.core.tool_router import ToolRouter
    from cognis.models.deliverable import ArtifactRevisionError
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolResult
    from cognis.store.models import ArtifactRecordRow, DocumentDraftRow
    from cognis.tools.builtin.artifact_tools import handle_artifact_tool

    factory, store, service, _, client, scope_id = env
    source = tmp_path / "My report.md"
    source.write_text("Private working content")
    receipt = await client.upload_file(source, mime_type="text/markdown")
    await service.close_scope(scope_id)
    router = ToolRouter(guardrails=Mock(), session_factory=factory, artifact_store=store)
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )
    uploaded = ToolResult(
        output="uploaded",
        attachments=[
            {
                "transfer_receipt": receipt.model_dump(),
                "filename": source.name,
                "mime_type": "text/markdown",
            }
        ],
    )

    async def fence(db, result_id, created):
        raise ArtifactRevisionError("execution_superseded", "Attempt no longer owns this write.")

    rejected = await router._materialize_inline_attachments(
        uploaded,
        session,
        "artifact_publish",
        arguments={"draft": True},
        call_id=CALL,
        write_participant=fence,
    )
    assert rejected.is_error
    async with factory() as db:
        assert (await db.get(BinaryTransferRow, receipt.transfer_id)).state == "uploaded"
        assert (await db.scalars(select(DocumentDraftRow))).all() == []
        assert (await db.scalars(select(ArtifactRecordRow))).all() == []
    made = await router._materialize_inline_attachments(
        uploaded,
        session,
        "artifact_publish",
        arguments={"draft": True},
        call_id=CALL,
    )
    assert not made.is_error, made.output
    assert made.metadata["filename"] == "My_report.md"
    draft = made.metadata["artifact_id"]
    staged = await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
    assert not await store.async_exists(staged.namespace, staged.artifact_id, staged.filename)
    replay = await router._materialize_inline_attachments(
        uploaded,
        session,
        "artifact_publish",
        arguments={"draft": True},
        call_id=CALL,
    )
    assert not replay.is_error, replay.output
    assert replay.metadata["artifact_id"] == draft
    assert replay.metadata["draft_version"] == 1
    published = await handle_artifact_tool(
        "artifact_write",
        {"supersedes": draft, "publish": True},
        llm=None,
        artifact_store=store,
        session_factory=factory,
        user_email=OWNER,
        runtime_metadata={"agent_id": AGENT, "conversation_id": CONVERSATION},
    )
    assert not published.is_error, published.output
    assert published.metadata["revision"] == 1


@pytest.fixture
async def env(tmp_path: Path):
    postgres = os.environ.get("COGNIS_BINARY_TEST_POSTGRES_URL")
    admin = None
    schema = "binary_" + uuid.uuid4().hex
    if postgres:
        admin = create_engine(postgres)
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(
            postgres, connect_args={"server_settings": {"search_path": schema}}
        )
    else:
        engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/transfers.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    async with factory() as db:
        await create_user(db, email=OWNER, name="Transfer owner", password_hash="test-hash")
        await create_agent(
            db, agent_id=AGENT, owner_email=OWNER, name="Transfer agent", status="active"
        )
        await create_conversation(
            db,
            user_email=OWNER,
            agent_id=AGENT,
            context_type="web",
            conversation_id=CONVERSATION,
        )
        await create_session(db, CONVERSATION, OWNER, AGENT, session_id=SESSION)
        await db.commit()
    store = ArtifactStore(
        ArtifactStoreConfig(
            path=str(tmp_path / "objects"),
            base_url="http://transfer.test",
            signing_secret="binary-transfer-test-signing-secret",
        )
    )
    service = BinaryTransferService(factory, store)
    app = FastAPI()
    app.state.session_factory = factory
    app.state.artifact_store = store
    app.state.binary_transfers = service
    app.include_router(transfers_router)
    app.include_router(artifacts_router)
    scope_id, grant = await service.issue(
        owner_email=OWNER,
        agent_id=AGENT,
        session_id=SESSION,
        conversation_id=CONVERSATION,
        call_id=CALL,
        tool_name="artifact_publish",
        executor_id="binary-transfer-executor",
    )
    client = BinaryTransferClient(grant, transport=httpx.ASGITransport(app=app))
    try:
        yield factory, store, service, app, client, scope_id
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


@pytest.mark.parametrize("uncertain", [False, True])
async def test_rich_publish_replay_and_source_download(
    env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    uncertain: bool,
) -> None:
    import json
    from unittest.mock import Mock

    from sqlalchemy.ext.asyncio import AsyncSession

    from cognis.core.deliverable_writes import DeliverablePersistenceError
    from cognis.core.tool_router import ToolRouter
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolCall
    from cognis.store.models import DeliverableRow

    factory, store, service, _, client, scope_id = env
    actor = ContentActor(OWNER, AGENT, CONVERSATION, SESSION)
    payload = {
        "type": "report",
        "title": "Round trip",
        "blocks": [{"type": "markdown", "content": "First version"}],
    }
    first, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=store,
        actor=actor,
        content=json.dumps(payload).encode(),
        filename="source.rich.json",
        mime_type="application/vnd.cognis.rich+json",
        kind="file",
        purpose="artifact_write",
    )
    source = tmp_path / "source.rich.json"
    source.write_text(json.dumps({**payload, "title": "Second version"}))
    receipt = await client.upload_file(source, mime_type="application/vnd.cognis.rich+json")
    await service.close_scope(scope_id)
    staged = await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)

    async def publish():
        return await write_artifact_document(
            session_factory=factory,
            artifact_store=store,
            actor=actor,
            staged=staged,
            filename=staged.filename,
            mime_type=staged.mime_type,
            kind="file",
            purpose="artifact_publish",
            supersedes=first.artifact_id,
        )

    original = AsyncSession.commit
    injected = False

    async def commit(db):
        nonlocal injected
        await original(db)
        if not injected:
            injected = True
            raise OSError("Database commit acknowledgement lost")

    if uncertain:
        monkeypatch.setattr(AsyncSession, "commit", commit)
        with pytest.raises(DeliverablePersistenceError, match="acknowledgement"):
            await publish()
    published, view = await publish()
    assert view.revision == 2
    replay, _ = await publish()
    assert replay.artifact_id == published.artifact_id
    assert replay.artifact_id.startswith("dlv_")
    async with factory() as db:
        rows = list((await db.scalars(select(DeliverableRow))).all())
        assert len(rows) == 2
        transfer = await db.get(BinaryTransferRow, receipt.transfer_id)
        assert transfer.state == "consumed"
        assert transfer.artifact_id.startswith("art_")
    router = ToolRouter(guardrails=Mock(), session_factory=factory, artifact_store=store)
    descriptor = await router._binary_download_descriptor(
        published.artifact_id,
        SessionModel(
            session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
        ),
        ToolCall(
            call_id=CALL,
            name="artifact_save",
            arguments={"source_artifact_id": published.artifact_id},
        ),
    )
    assert descriptor["mime_type"] == "application/vnd.cognis.rich+json"
    destination = tmp_path / "downloaded.rich.json"
    await client.download_file(DownloadDescriptor(**descriptor), destination)
    downloaded = json.loads(destination.read_text())
    assert downloaded["title"] == "Second version"
    assert downloaded["type"] == "report"
    assert "media_manifest" not in downloaded


@pytest.mark.parametrize("size", [0, 17, 2 * 1024 * 1024 + 11])
async def test_native_round_trip_and_revision_adoption(env, tmp_path: Path, size: int) -> None:
    factory, store, service, app, client, scope_id = env
    content = os.urandom(size)
    source = tmp_path / "source.bin"
    source.write_bytes(content)
    receipt = await client.upload_file(source)
    assert receipt.size_bytes == size
    assert receipt.sha256 == hashlib.sha256(content).hexdigest()
    await service.close_scope(scope_id)
    staged = await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
    actor = ContentActor(
        user_email=OWNER,
        agent_id=AGENT,
        conversation_id=CONVERSATION,
        session_id=SESSION,
    )
    row, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=store,
        actor=actor,
        staged=staged,
        filename=staged.filename,
        mime_type=staged.mime_type,
        kind="file",
        purpose="artifact_publish",
    )
    url = await store.async_get_public_url(row.namespace, row.object_id, row.filename)
    destination = tmp_path / "downloaded.bin"
    await client.download_file(
        DownloadDescriptor(
            url=url,
            filename=row.filename,
            size_bytes=size,
            sha256=row.content_hash,
        ),
        destination,
    )
    assert destination.read_bytes() == content
    async with factory() as db:
        uploaded = await db.get(BinaryTransferRow, receipt.transfer_id)
        assert uploaded.state == "consumed"
    # Recovered duplicate results adopt the existing artifact rather than another revision.
    again = await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
    replay, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=store,
        actor=actor,
        staged=again,
        filename=again.filename,
        mime_type=again.mime_type,
        kind="file",
        purpose="artifact_publish",
    )
    assert replay.artifact_id == row.artifact_id


async def test_scope_and_receipt_cannot_cross_calls_or_users(env, tmp_path: Path) -> None:
    _, _, service, app, client, scope_id = env
    source = tmp_path / "source.bin"
    source.write_bytes(b"native binary")
    receipt = await client.upload_file(source)
    for owner, session_id, call in (
        ("other-owner@example.com", SESSION, CALL),
        (OWNER, "other-session", CALL),
        (OWNER, SESSION, "other-call"),
    ):
        with pytest.raises(TransferRejected):
            await service.claim(receipt, owner_email=owner, session_id=session_id, call_id=call)
    with pytest.raises(TransferRejected):
        await service.claim(
            receipt.model_copy(update={"sha256": "0" * 64}),
            owner_email=OWNER,
            session_id=SESSION,
            call_id=CALL,
        )
    await service.close_scope(scope_id, cancelled=True)
    with pytest.raises(TransferRejected):
        await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
    with pytest.raises(
        httpx.HTTPStatusError, match="Transfer authorization is unavailable"
    ) as error:
        await client.upload_file(source)
    assert error.value.response.status_code == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
        response = await http.post(
            "http://transfer.test/api/v1/transfers",
            json=UploadRequest(slot=1, filename="f.bin", size_bytes=1).model_dump(),
        )
        assert response.status_code == 401


@pytest.mark.parametrize("actual", [b"x", b"xxx"])
async def test_truncated_or_oversized_body_is_not_completed(env, actual: bytes) -> None:
    factory, store, service, _, client, _ = env
    descriptor = await service.reserve(
        client.grant.token, UploadRequest(slot=0, filename="f.bin", size_bytes=2)
    )

    async def body():
        yield actual

    with pytest.raises(ValueError):
        await service.receive(client.grant.token, descriptor.transfer_id, body())
    async with factory() as db:
        row = await db.get(BinaryTransferRow, descriptor.transfer_id)
        assert row.state == "failed"
        assert not await store.async_exists(row.namespace, row.artifact_id, row.filename)


async def test_cancelled_receive_joins_cleanup_and_revokes_late_publication(env) -> None:
    factory, store, service, _, client, scope_id = env
    descriptor = await service.reserve(
        client.grant.token, UploadRequest(slot=0, filename="f.bin", size_bytes=2)
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def body():
        yield b"x"
        started.set()
        await release.wait()
        yield b"x"

    upload = asyncio.create_task(
        service.receive(client.grant.token, descriptor.transfer_id, body())
    )
    await started.wait()
    await service.close_scope(scope_id, cancelled=True)
    release.set()
    with pytest.raises(TransferRejected):
        await upload
    async with factory() as db:
        row = await db.get(BinaryTransferRow, descriptor.transfer_id)
        assert row.state == "failed"
        assert not await store.async_exists(row.namespace, row.artifact_id, row.filename)


async def test_receiving_and_consuming_can_use_different_controller_instances(
    env, tmp_path: Path
) -> None:
    factory, store, service, app, client, _ = env
    app.state.binary_transfers = BinaryTransferService(factory, store)
    source = tmp_path / "shared.bin"
    source.write_bytes(b"shared across controllers")
    receipt = await client.upload_file(source)
    third_controller = BinaryTransferService(factory, store)
    staged = await third_controller.claim(
        receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL
    )
    assert await store.async_load(staged.namespace, staged.artifact_id, staged.filename) == (
        b"shared across controllers",
        "application/octet-stream",
    )


async def test_new_attempt_fences_old_unpublished_receipts(env, tmp_path: Path) -> None:
    _, _, service, _, client, _ = env
    source = tmp_path / "attempt.bin"
    source.write_bytes(b"old attempt")
    receipt = await client.upload_file(source)
    await service.issue(
        owner_email=OWNER,
        agent_id=AGENT,
        session_id=SESSION,
        conversation_id=CONVERSATION,
        call_id=CALL,
        tool_name="artifact_publish",
        executor_id="binary-transfer-executor",
    )
    with pytest.raises(TransferRejected):
        await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)


@pytest.mark.parametrize("superseding", [False, True])
async def test_concurrent_receipt_publication_is_atomic_and_recoverable(
    env, tmp_path: Path, superseding: bool
) -> None:
    factory, store, service, _, client, _ = env
    source = tmp_path / "claim.bin"
    source.write_bytes(b"one publication owner")
    supersedes = None
    receipt = await client.upload_file(source)
    claims = await asyncio.gather(
        *(
            service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
            for _ in range(2)
        ),
    )
    async with factory() as db:
        assert (await db.get(BinaryTransferRow, receipt.transfer_id)).state == "uploaded"

    async def publish(staged):
        return await write_artifact_document(
            session_factory=factory,
            artifact_store=store,
            actor=ContentActor(OWNER, AGENT, CONVERSATION, SESSION),
            staged=staged,
            filename=staged.filename,
            mime_type=staged.mime_type,
            kind="file",
            purpose="artifact_publish",
            supersedes=supersedes,
        )

    if superseding:
        root, _ = await publish(claims[0])
        supersedes = root.artifact_id
        receipt = await client.upload_file(source)
        claims = await asyncio.gather(
            *(
                service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
                for _ in range(2)
            )
        )
        # Both detached receipts precede the commit that makes supersedes stale.
        first, recovered = await publish(claims[0]), await publish(claims[1])
    else:
        first, recovered = await asyncio.gather(*(publish(staged) for staged in claims))
    assert first[0].artifact_id == recovered[0].artifact_id
    assert first[0].revision == recovered[0].revision == (2 if superseding else 1)


async def test_json_publication_validation_is_streamed(env, tmp_path: Path) -> None:
    factory, store, _, _, client, _ = env
    source = tmp_path / "invalid.json"
    source.write_bytes(b'{"large": [1,2,]}')
    with pytest.raises(httpx.HTTPStatusError):
        await client.upload_file(source, mime_type="application/json")
    async with factory() as db:
        row = await db.scalar(select(BinaryTransferRow))
        assert row.state == "failed"
        assert not await store.async_exists(row.namespace, row.artifact_id, row.filename)


async def test_unreachable_controller_local_storage_cannot_publish(env, tmp_path: Path) -> None:
    factory, _, _, _, client, _ = env
    source = tmp_path / "not-shared.bin"
    source.write_bytes(b"must not become a broken public artifact")
    receipt = await client.upload_file(source)
    isolated = ArtifactStore(ArtifactStoreConfig(path=str(tmp_path / "other-controller")))
    consumer = BinaryTransferService(factory, isolated)
    with pytest.raises(TransferRejected, match="shared storage"):
        await consumer.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
    async with factory() as db:
        row = await db.get(BinaryTransferRow, receipt.transfer_id)
        assert row.state == "uploaded"


async def test_lost_upload_response_reconciles_without_resending(env, tmp_path: Path) -> None:
    _, _, _, app, original_client, _ = env

    class LostAcknowledgement(httpx.AsyncBaseTransport):
        def __init__(self):
            self.inner = httpx.ASGITransport(app=app)
            self.puts = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            response = await self.inner.handle_async_request(request)
            if request.method == "PUT":
                self.puts += 1
                await response.aclose()
                raise httpx.ReadError("Lost upload acknowledgement", request=request)
            return response

    transport = LostAcknowledgement()
    client = BinaryTransferClient(original_client.grant, transport=transport)
    source = tmp_path / "ack.bin"
    source.write_bytes(os.urandom(3 * 1024 * 1024))
    receipt = await client.upload_file(source)
    assert receipt.sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    assert transport.puts == 1


@pytest.mark.parametrize("changes", [False, True])
async def test_data_sql_acknowledgement_loss_recovers_batch(env, monkeypatch, changes):
    import json
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from cognis.core.evaluation_runtime import EvaluationRuntime
    from cognis.core.rich_data import RichDataService
    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolCall
    from cognis.store.queries import get_artifact_lineage_head
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL
    from cognis.tools.registry import RegisteredTool, ToolRegistry

    factory, store, transfers, _, _, _ = env
    actor = ContentActor(OWNER, AGENT, CONVERSATION, SESSION)
    roots = {}
    for alias in ("a", "b"):
        row, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=store,
            actor=actor,
            content=b"sku\n001\n",
            filename=f"{alias}.csv",
            mime_type="text/csv",
            kind="file",
            purpose="artifact_write",
        )
        roots[alias] = row.artifact_id
    runtime = EvaluationRuntime()
    service = RichDataService(factory, store, runtime)
    factory.configure(info={"rich_data_service": service})
    router = ToolRouter(guardrails=SimpleNamespace(), session_factory=factory, artifact_store=store)
    agent = AgentDefinition(
        agent_id=AGENT,
        owner_email=OWNER,
        name="SQL agent",
        permissions=AgentPermissions(tool_permissions={"*": "allow"}),
    )
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    sql = (
        "INSERT INTO a VALUES ('002'); INSERT INTO b VALUES ('003');"
        if changes
        else "DELETE FROM a WHERE false; DELETE FROM b WHERE false;"
    )
    call = ToolCall(
        name="data_sql",
        call_id="lost-sql-ack",
        arguments={"sources": roots, "sql": sql, "commit": "Stock", "rebase": True},
    )
    commit = AsyncSession.commit

    async def lose_ack(db):
        await commit(db)
        raise ConnectionError("commit acknowledgement lost")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "commit", lose_ack)
            with pytest.raises(ConnectionError, match="acknowledgement lost"):
                await router.execute(call, session, agent, registry, executor=None)
        async with factory() as db:
            heads = {
                alias: await get_artifact_lineage_head(db, root) for alias, root in roots.items()
            }
        await transfers.cleanup()
        from cognis.store.models import BinaryTransferScopeRow

        async with factory() as db:
            state = await db.scalar(
                select(BinaryTransferScopeRow.state).where(
                    BinaryTransferScopeRow.call_id == call.call_id
                )
            )
        assert state == ("sql_published" if changes else "sql_unchanged")
        retry = await router.execute(call, session, agent, registry, executor=None)
        assert not retry.is_error, retry.output
        value = json.loads((retry.metadata or {}).get("_raw_output", retry.output))
        revisions = value["revisions"]
        for alias, head in heads.items():
            assert head is not None
            if changes:
                assert head.revision == 2 and revisions[alias]["artifact_id"] == head.artifact_id
                assert await store.async_exists(head.namespace, head.object_id, head.filename)
            else:
                assert head.artifact_id == roots[alias] and revisions == {}
        mismatched = call.model_copy(
            update={"arguments": {**call.arguments, "sql": "DELETE FROM a"}}
        )
        rejected = await router.execute(mismatched, session, agent, registry, executor=None)
        assert rejected.is_error and (rejected.metadata or {})["code"] == "sql_retry_mismatch"
    finally:
        await runtime.close()
        await service.close()


@pytest.mark.parametrize("race", [False, True])
async def test_data_sql_executor_commit_replays_once(env, monkeypatch, tmp_path, race):
    import json
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions
    from cognis.models.session import SessionModel
    from cognis.models.tool import ExecutorHandle, ToolCall, ToolResult
    from cognis.providers.executor.delivery import ExecutorDeliveryError
    from cognis.store.queries import get_artifact_lineage_head
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL
    from cognis.tools.executor.data_sql import handle_data_sql
    from cognis.tools.registry import RegisteredTool, ToolExecutionContext, ToolRegistry

    factory, store, _, app, _, _ = env
    monkeypatch.setattr(
        BinaryTransferClient,
        "_http",
        lambda self: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=None),
    )
    actor = ContentActor(OWNER, AGENT, CONVERSATION, SESSION)

    async def publish(value, base=None):
        row, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=store,
            actor=actor,
            content=value,
            filename="stock.csv",
            mime_type="text/csv",
            kind="file",
            purpose="artifact_write",
            supersedes=base,
        )
        return row.artifact_id

    root = await publish(b"sku\n001\n")
    lineage = root
    original_other = await publish(b"sku\n100\n")
    first = second = None
    lose_before_cas = not race

    async def transport(call, **_):
        nonlocal second, lose_before_cas
        if call.call_id == "busy-before-reconcile":
            return ToolResult(
                output=json.dumps({"code": "session_busy"}),
                is_error=True,
                metadata={"code": "session_busy"},
            )
        if call.call_id == "save-not-sent":
            raise ExecutorDeliveryError("Not delivered", "not_sent")
        context = ToolExecutionContext(
            executor_handle=ExecutorHandle(executor_id="sql-test", executor_type="in_process"),
            runtime_metadata=call.runtime_metadata,
            execution_scope_id=call.execution_scope_id,
        )
        result = await handle_data_sql(call.arguments, context)
        if call.call_id in {"retry-before-cas", "commit.sql-rebase"}:
            assert not result.is_error, result.output
            error, blocked = await run(
                "overlap-" + call.call_id,
                session=sid,
                sql="INSERT INTO stock VALUES ('999')",
            )
            assert error and blocked["code"] == "session_commit_pending"
            error, blocked = await run(
                "overlap-commit-" + call.call_id, session=sid, commit="Overlap"
            )
            assert error and blocked["code"] == "session_commit_pending"
            error, preview = await run(
                "overlap-read-" + call.call_id, session=sid, sql="SELECT * FROM stock ORDER BY sku"
            )
            assert not error, preview
            assert [row["sku"] for row in preview["rows"]] == (
                ["001", "004", "007"]
                if call.call_id == "commit.sql-rebase" and not race
                else ["001", "004"]
            )
        if lose_before_cas and call.call_id == "lost-before-cas":
            lose_before_cas = False
            assert not result.is_error and result.attachments
            raise ExecutorDeliveryError("Executor reply unavailable")
        if call.call_id == "save-reply-lost":
            assert not result.is_error and result.attachments
            raise ExecutorDeliveryError("Executor reply unavailable")
        if race and call.call_id == "commit.sql-rebase":
            assert first is not None
            second = await publish(b"sku\n001\n002\n003\n", first)
        return result

    executor = SimpleNamespace(
        capabilities=SimpleNamespace(binary_transfers=True),
        executor_id="sql-test",
        tool_execute=transport,
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    router = ToolRouter(guardrails=SimpleNamespace(), session_factory=factory, artifact_store=store)
    agent = AgentDefinition(
        agent_id=AGENT,
        owner_email=OWNER,
        name="SQL agent",
        permissions=AgentPermissions(tool_permissions={"*": "allow"}),
    )
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )

    async def run(call_id, **arguments):
        result = await router.execute(
            ToolCall(name="data_sql", call_id=call_id, arguments=arguments),
            session,
            agent,
            registry,
            executor,
        )
        return result.is_error, json.loads(
            (result.metadata or {}).get("_raw_output", result.output)
        )

    error, opened = await run("open", open={"stock": root, "other": original_other})
    assert not error, opened
    sid = opened["session"]
    try:
        error, value = await run("insert", session=sid, sql="INSERT INTO stock VALUES ('004')")
        assert not error, value
        if not race:
            error, outcome = await run("lost-before-cas", session=sid, commit="Before CAS")
            assert error and outcome["code"] == "sql_commit_not_published"
            error, busy = await run("busy-before-reconcile", session=sid, commit="Busy")
            assert error and busy["code"] == "session_busy"
            async with factory() as db:
                unchanged = await get_artifact_lineage_head(db, root)
            assert unchanged is not None and unchanged.artifact_id == root
            error, retried = await run("retry-before-cas", session=sid, commit="Retry")
            assert not error and retried["revisions"]["stock"]["revision"] == 2
            root = retried["revisions"]["stock"]["artifact_id"]
            error, value = await run(
                "insert-after-retry", session=sid, sql="INSERT INTO stock VALUES ('007')"
            )
            assert not error, value
        first = await publish(b"sku\n001\n002\n", root)
        fresh_other = await publish(b"sku\n200\n", original_other) if not race else original_other
        error, conflict = await run("conflict", session=sid, commit="Stock")
        assert error and conflict["code"] == "conflict"
        assert conflict["heads"] == (
            {"stock": first} if race else {"stock": first, "other": fresh_other}
        )
        args = {"session": sid, "commit": "Stock", "rebase": True}
        error, value = await run("commit", **args)
        if race:
            assert error and value["code"] == "conflict" and value["heads"] == {"stock": second}
            expected_head, expected_rows = second, ["001", "004"]
        else:
            assert not error, value
            expected_head = value["revisions"]["stock"]["artifact_id"]
            _, receipt = await run("commit", **args)
            assert receipt["revisions"] == value["revisions"]
            expected_rows = ["001", "002", "007"]
        async with factory() as db:
            head = await get_artifact_lineage_head(db, lineage)
        assert head is not None and head.artifact_id == expected_head
        assert head.revision == (3 if race else 4)
        error, state = await run("state", session=sid, sql="SELECT * FROM stock ORDER BY sku")
        assert not error, state
        assert [row["sku"] for row in state["rows"]] == expected_rows
        if not race:
            error, other = await run("other-after-rebase", session=sid, sql="SELECT * FROM other")
            assert not error and other["rows"] == [{"sku": "200"}]
            commit_db = AsyncSession.commit

            async def lose_after_cas(db):
                from cognis.store.models import BinaryTransferScopeRow

                receipt = await db.scalar(
                    select(BinaryTransferScopeRow).where(
                        BinaryTransferScopeRow.call_id.in_(["lost-after-cas", "dataset"]),
                        BinaryTransferScopeRow.state == "sql_published",
                    )
                )
                await commit_db(db)
                if receipt is not None:
                    raise ConnectionError("CAS reply unavailable")

            args = {
                "session": sid,
                "commit": "Increment",
                "sql": "INSERT INTO stock VALUES ('005')",
                "expected": {"other": fresh_other},
            }
            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", lose_after_cas)
                with pytest.raises(ConnectionError, match="CAS reply unavailable"):
                    await run("lost-after-cas", **args)
            error, recovered = await run("lost-after-cas", **args)
            assert not error and recovered["revisions"]["stock"]["revision"] == 5
            error, latest = await run(
                "next-commit",
                session=sid,
                commit="Increment",
                sql="INSERT INTO stock VALUES ('006')",
            )
            assert not error and latest["revisions"]["stock"]["revision"] == 6
            expected_head = latest["revisions"]["stock"]["artifact_id"]
            error, current = await run(
                "next-read", session=sid, sql="SELECT * FROM stock ORDER BY sku"
            )
            assert not error and [row["sku"] for row in current["rows"]] == [
                "001",
                "002",
                "005",
                "006",
                "007",
            ]
            local = tmp_path / "prices.csv"
            local.write_text("sku,price\n007,05\n")
            save_args = {
                "sources": {"prices": str(local), "stock": expected_head},
                "sql": "SELECT stock.sku, price FROM stock JOIN prices USING (sku)",
                "save_as": {"format": "duckdb"},
            }
            for call_id, text in (
                ("save-not-sent", "The call was not run."),
                ("save-reply-lost", "Nothing was published."),
            ):
                error, failed = await run(call_id, **save_args)
                assert error and failed["code"] == "sql_commit_not_published"
                assert text in failed["message"]
            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", lose_after_cas)
                with pytest.raises(ConnectionError, match="CAS reply unavailable"):
                    await run("dataset", **save_args)
            error, saved = await run("dataset", **save_args)
            assert not error, saved
            error, replayed = await run("dataset", **save_args)
            assert not error and replayed["artifact_id"] == saved["artifact_id"]
            async with factory() as db:
                dataset = await db.get(ArtifactRecordRow, saved["artifact_id"])
            assert dataset is not None and dataset.filename == "dataset.duckdb"
            content, _ = await store.async_load(
                dataset.namespace, dataset.object_id, dataset.filename
            )
            path = tmp_path / "published.duckdb"
            path.write_bytes(content)
            import duckdb

            with duckdb.connect(str(path), read_only=True) as connection:
                assert connection.execute("SELECT * FROM data").fetchall() == [("007", "05")]

            original = tmp_path / "native.duckdb"
            with duckdb.connect(str(original)) as connection:
                connection.execute('CREATE TABLE "Živiny"(amount INTEGER)')
            native, _ = await write_artifact_document(
                session_factory=factory,
                artifact_store=store,
                actor=actor,
                content=original.read_bytes(),
                filename=original.name,
                mime_type="application/x-duckdb",
                kind="file",
                purpose="artifact_write",
            )
            error, opened = await run("native-open", open={"native": native.artifact_id})
            assert not error, opened
            try:
                error, updated = await run(
                    "native-update",
                    session=opened["session"],
                    commit="Add amount",
                    sql='INSERT INTO native."Živiny" VALUES (8)',
                )
                assert not error, updated
                async with factory() as db:
                    revision = await db.get(
                        ArtifactRecordRow, updated["revisions"]["native"]["artifact_id"]
                    )
                assert revision is not None
                content, _ = await store.async_load(
                    revision.namespace, revision.object_id, revision.filename
                )
                path.write_bytes(content)
                with duckdb.connect(str(path), read_only=True) as connection:
                    assert connection.execute('SELECT * FROM "Živiny"').fetchall() == [(8,)]
            finally:
                await run("native-close", session=opened["session"], close=True)
            error, scratch = await run(
                "commit-working-table",
                session=sid,
                sql="CREATE TABLE scratch AS SELECT 17 AS value",
                commit="Keep working table",
            )
            assert not error and scratch["revisions"] == {}
            error, checkpoint = await run("checkpoint-working-table", session=sid, checkpoint=True)
            assert not error, checkpoint
            with duckdb.connect(checkpoint["db_path"], read_only=True) as connection:
                assert connection.execute("SELECT * FROM scratch").fetchall() == [(17,)]
            await publish(b"sku\n101\n", expected_head)
            error, rejected = await run(
                "rebase-working-table",
                session=sid,
                rebase=True,
                commit="Rebase",
                sql="INSERT INTO stock VALUES ('102')",
            )
            assert error and rejected["code"] == "sql_rebase_working_schema"
            error, scratch = await run(
                "kept-working-table", session=sid, sql="SELECT * FROM scratch"
            )
            assert not error and scratch["rows"] == [{"value": 17}]
            async with factory() as db:
                staged = await db.get(ArtifactRecordRow, expected_head)
                staged.status = "deleted"
                await db.commit()
            error, revoked = await run("revoked", session=sid, sql="SELECT * FROM stock")
            assert error and revoked["code"] == "not_found"
            error, lost = await run("revoked-close", session=sid, close=True)
            assert error and lost["code"] == "session_lost"
    finally:
        await run("close", session=sid, close=True)


@pytest.mark.parametrize("where", ["call", "session"])
async def test_data_sql_creates_a_duckdb_artifact_from_its_tables(
    env, monkeypatch, tmp_path, where
):
    import json
    from types import SimpleNamespace

    import duckdb

    from cognis.core.evaluation_runtime import EvaluationRuntime
    from cognis.core.rich_data import RichDataService
    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions
    from cognis.models.session import SessionModel
    from cognis.models.tool import ExecutorHandle, ToolCall
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL
    from cognis.tools.executor.data_sql import handle_data_sql
    from cognis.tools.registry import RegisteredTool, ToolExecutionContext, ToolRegistry

    factory, store, _, app, _, _ = env
    monkeypatch.setattr(
        BinaryTransferClient,
        "_http",
        lambda self: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=None),
    )
    runtime = EvaluationRuntime()
    service = RichDataService(factory, store, runtime)
    factory.configure(info={"rich_data_service": service})

    async def transport(call, **_):
        context = ToolExecutionContext(
            executor_handle=ExecutorHandle(executor_id="sql-test", executor_type="in_process"),
            runtime_metadata=call.runtime_metadata,
            execution_scope_id=call.execution_scope_id,
        )
        return await handle_data_sql(call.arguments, context)

    executor = SimpleNamespace(
        capabilities=SimpleNamespace(binary_transfers=True),
        executor_id="sql-test",
        tool_execute=transport,
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    router = ToolRouter(guardrails=SimpleNamespace(), session_factory=factory, artifact_store=store)
    agent = AgentDefinition(
        agent_id=AGENT,
        owner_email=OWNER,
        name="SQL agent",
        permissions=AgentPermissions(tool_permissions={"*": "allow"}),
    )
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )

    async def run(call_id, **arguments):
        result = await router.execute(
            ToolCall(name="data_sql", call_id=call_id, arguments=arguments),
            session,
            agent,
            registry,
            executor,
        )
        return result.is_error, json.loads(
            (result.metadata or {}).get("_raw_output", result.output)
        )

    tables = [
        "CREATE TABLE items (id INTEGER PRIMARY KEY, title VARCHAR NOT NULL)",
        "CREATE TABLE notes (item_id INTEGER, body VARCHAR)",
        "INSERT INTO items VALUES (1, 'Zaplatit nájem'), (2, 'Zavolat Janovi')",
        "INSERT INTO notes VALUES (2, 'po páté')",
    ]
    try:
        if where == "call":
            error, created = await run(
                "create",
                sql=[*tables, "CREATE TEMP TABLE scratch AS SELECT 1 AS n"],
                save_as={"format": "duckdb"},
            )
        else:
            error, opened = await run("open", open={})
            assert not error, opened
            try:
                # Session writes and the publication are separate calls; nothing ran here.
                error, refused = await run(
                    "combined", session=opened["session"], sql=tables, save_as={"format": "duckdb"}
                )
                assert error and refused["code"] == "sql_invalid_arguments"
                assert refused["argument"] == "save_as"
                error, value = await run("tables", session=opened["session"], sql=tables)
                assert not error, value
                error, created = await run(
                    "create", session=opened["session"], save_as={"format": "duckdb"}
                )
            finally:
                await run("close", session=opened["session"], close=True)
        assert not error, created
        artifact_id = created["artifact_id"]

        error, items = await run(
            "read-items",
            sources={"journal": artifact_id},
            sql="SELECT id, title FROM journal.items ORDER BY id",
        )
        assert not error, items
        assert items["rows"] == [
            {"id": 1, "title": "Zaplatit nájem"},
            {"id": 2, "title": "Zavolat Janovi"},
        ]
        error, notes = await run(
            "read-notes", sources={"journal": artifact_id}, sql="SELECT * FROM journal.notes"
        )
        assert not error and notes["rows"] == [{"item_id": 2, "body": "po páté"}]

        async with factory() as db:
            row = await db.get(ArtifactRecordRow, artifact_id)
        assert row is not None and row.mime_type == "application/x-duckdb"
        content, _ = await store.async_load(row.namespace, row.object_id, row.filename)
        path = tmp_path / "journal.duckdb"
        path.write_bytes(content)
        with duckdb.connect(str(path)) as connection:
            # Only the created tables, with their constraints; never temporary tables.
            assert connection.execute(
                "SELECT table_name FROM duckdb_tables() ORDER BY table_name"
            ).fetchall() == [("items",), ("notes",)]
            with pytest.raises(duckdb.ConstraintException):
                connection.execute("INSERT INTO items VALUES (1, 'Duplicate')")
    finally:
        await runtime.close()
        await service.close()


async def test_an_executor_without_guards_cannot_publish_a_write(env, monkeypatch):
    import json
    from types import SimpleNamespace

    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions
    from cognis.models.session import SessionModel
    from cognis.models.tool import ExecutorHandle, ToolCall
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL
    from cognis.tools.executor.data_sql import handle_data_sql
    from cognis.tools.registry import RegisteredTool, ToolExecutionContext, ToolRegistry

    factory, store, _, app, _, _ = env
    monkeypatch.setattr(
        BinaryTransferClient,
        "_http",
        lambda self: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=None),
    )
    from cognis.core.evaluation_runtime import EvaluationRuntime
    from cognis.core.rich_data import RichDataService

    runtime = EvaluationRuntime()
    service = RichDataService(factory, store, runtime)
    factory.configure(info={"rich_data_service": service})
    older = False

    async def transport(call, **_):
        context = ToolExecutionContext(
            executor_handle=ExecutorHandle(executor_id="sql-test", executor_type="in_process"),
            runtime_metadata=call.runtime_metadata,
            execution_scope_id=call.execution_scope_id,
        )
        result = await handle_data_sql(call.arguments, context)
        if older and result.metadata:
            # What an executor from before current_actor() and cognis_guard returns.
            result.metadata.pop("sql_guards", None)
        return result

    executor = SimpleNamespace(
        capabilities=SimpleNamespace(binary_transfers=True),
        executor_id="sql-test",
        tool_execute=transport,
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    router = ToolRouter(guardrails=SimpleNamespace(), session_factory=factory, artifact_store=store)
    agent = AgentDefinition(
        agent_id=AGENT,
        owner_email=OWNER,
        name="SQL agent",
        permissions=AgentPermissions(tool_permissions={"*": "allow"}),
    )
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )

    async def run(call_id, **arguments):
        result = await router.execute(
            ToolCall(name="data_sql", call_id=call_id, arguments=arguments),
            session,
            agent,
            registry,
            executor,
        )
        return result.is_error, json.loads(
            (result.metadata or {}).get("_raw_output", result.output)
        )

    try:
        error, created = await run(
            "create", sql="CREATE TABLE items (id VARCHAR)", save_as={"format": "duckdb"}
        )
        assert not error, created
        journal = created["artifact_id"]
        error, opened = await run("open", open={"j": journal})
        assert not error, opened
        sid = opened["session"]
        try:
            error, value = await run("insert", session=sid, sql="INSERT INTO j.items VALUES ('a')")
            assert not error, value
            older = True
            error, refused = await run("older", session=sid, commit="Add a")
            assert error and refused["code"] == "executor_sql_unavailable"
            error, value = await run(
                "snapshot", session=sid, sql="CREATE TABLE snap AS SELECT * FROM j.items"
            )
            assert not error, value
            error, refused = await run(
                "older-save", session=sid, save_as={"format": "duckdb", "table": "snap"}
            )
            assert error and refused["code"] == "executor_sql_unavailable"
            older = False
            error, read = await run("read", sources={"j": journal}, sql="SELECT * FROM j.items")
            assert not error and read["rows"] == []
        finally:
            await run("close", session=sid, close=True)
    finally:
        await runtime.close()
        await service.close()


@pytest.mark.parametrize("where", ["controller", "session"])
async def test_data_sql_migrates_a_journal_and_creates_its_guard(env, monkeypatch, where):
    import json
    from types import SimpleNamespace

    from cognis.core.evaluation_runtime import EvaluationRuntime
    from cognis.core.rich_data import RichDataService
    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions
    from cognis.models.session import SessionModel
    from cognis.models.tool import ExecutorHandle, ToolCall
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL
    from cognis.tools.executor.data_sql import handle_data_sql
    from cognis.tools.registry import RegisteredTool, ToolExecutionContext, ToolRegistry

    factory, store, _, app, _, _ = env
    monkeypatch.setattr(
        BinaryTransferClient,
        "_http",
        lambda self: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=None),
    )
    runtime = EvaluationRuntime()
    service = RichDataService(factory, store, runtime)
    factory.configure(info={"rich_data_service": service})

    async def transport(call, **_):
        context = ToolExecutionContext(
            executor_handle=ExecutorHandle(executor_id="sql-test", executor_type="in_process"),
            runtime_metadata=call.runtime_metadata,
            execution_scope_id=call.execution_scope_id,
        )
        return await handle_data_sql(call.arguments, context)

    executor = SimpleNamespace(
        capabilities=SimpleNamespace(binary_transfers=True),
        executor_id="sql-test",
        tool_execute=transport,
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    router = ToolRouter(guardrails=SimpleNamespace(), session_factory=factory, artifact_store=store)
    agent = AgentDefinition(
        agent_id=AGENT,
        owner_email=OWNER,
        name="SQL agent",
        permissions=AgentPermissions(tool_permissions={"*": "allow"}),
    )
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )

    async def run(call_id, **arguments):
        result = await router.execute(
            ToolCall(name="data_sql", call_id=call_id, arguments=arguments),
            session,
            agent,
            registry,
            executor,
        )
        return result.is_error, json.loads(
            (result.metadata or {}).get("_raw_output", result.output)
        )

    async def write(call_id, journal, sql, message):
        if where == "controller":
            return await run(call_id, sources={"j": journal}, sql=sql, commit=message)
        error, opened = await run(call_id + "-open", open={"j": journal})
        assert not error, opened
        try:
            error, value = await run(call_id + "-sql", session=opened["session"], sql=sql)
            if error:
                return error, value
            return await run(call_id, session=opened["session"], commit=message)
        finally:
            await run(call_id + "-close", session=opened["session"], close=True)

    async def revisions(journal):
        async with factory() as db:
            rows = (
                await db.execute(
                    select(ArtifactRecordRow).where(ArtifactRecordRow.lineage_id == journal)
                )
            ).scalars()
            return sorted(row.revision for row in rows)

    try:
        error, created = await run(
            "create",
            sql=[
                "CREATE TABLE entries (id INTEGER, txt VARCHAR, owner VARCHAR)",
                "INSERT INTO entries VALUES (1, 'Pay rent', 'a'), (2, 'Call Jan', 'b')",
            ],
            save_as={"format": "duckdb"},
        )
        assert not error, created
        journal = created["artifact_id"]

        # v1 -> v2 in one batch: new table, copied rows, old table dropped, column renamed.
        error, migrated = await write(
            "migrate",
            journal,
            [
                "CREATE TABLE j.items AS SELECT id, txt, owner FROM j.entries",
                "DROP TABLE j.entries",
                "ALTER TABLE j.items RENAME COLUMN txt TO title",
                "ALTER TABLE j.items DROP COLUMN owner",
                "CREATE VIEW j.open_items AS SELECT title FROM items",
            ],
            "Migrate to v2",
        )
        assert not error, migrated
        assert await revisions(journal) == [1, 2]
        error, read = await run(
            "read", sources={"j": journal}, sql="SELECT * FROM j.open_items ORDER BY title"
        )
        assert not error and read["rows"] == [{"title": "Call Jan"}, {"title": "Pay rent"}]

        error, guarded = await write(
            "guard",
            journal,
            "CREATE VIEW j.cognis_guard AS SELECT 'Item ' || id || ' needs a title.' AS problem "
            "FROM items WHERE coalesce(title, '') = ''",
            "Add guard",
        )
        assert not error, guarded
        assert await revisions(journal) == [1, 2, 3]
        error, refused = await write(
            "violate", journal, "INSERT INTO j.items VALUES (3, '')", "Add an empty item"
        )
        assert error and refused == {
            "code": "sql_user_error",
            "message": "Item 3 needs a title.",
        }
        assert await revisions(journal) == [1, 2, 3]
    finally:
        await runtime.close()
        await service.close()


async def test_data_sql_joins_an_artifact_with_a_local_csv(env, monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    from cognis.core.evaluation_runtime import EvaluationRuntime
    from cognis.core.rich_data import RichDataService
    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions
    from cognis.models.session import SessionModel
    from cognis.models.tool import ExecutorHandle, ToolCall
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL
    from cognis.tools.executor.data_sql import handle_data_sql
    from cognis.tools.registry import RegisteredTool, ToolExecutionContext, ToolRegistry

    factory, store, _, app, _, _ = env
    monkeypatch.setattr(
        BinaryTransferClient,
        "_http",
        lambda self: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=None),
    )
    runtime = EvaluationRuntime()
    service = RichDataService(factory, store, runtime)
    factory.configure(info={"rich_data_service": service})

    async def transport(call, **_):
        context = ToolExecutionContext(
            executor_handle=ExecutorHandle(executor_id="sql-test", executor_type="in_process"),
            runtime_metadata=call.runtime_metadata,
            execution_scope_id=call.execution_scope_id,
        )
        return await handle_data_sql(call.arguments, context)

    executor = SimpleNamespace(
        capabilities=SimpleNamespace(binary_transfers=True),
        executor_id="sql-test",
        tool_execute=transport,
    )
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    router = ToolRouter(guardrails=SimpleNamespace(), session_factory=factory, artifact_store=store)
    agent = AgentDefinition(
        agent_id=AGENT,
        owner_email=OWNER,
        name="SQL agent",
        permissions=AgentPermissions(tool_permissions={"*": "allow"}),
    )
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )

    async def run(call_id, **arguments):
        result = await router.execute(
            ToolCall(name="data_sql", call_id=call_id, arguments=arguments),
            session,
            agent,
            registry,
            executor,
        )
        return result.is_error, json.loads(
            (result.metadata or {}).get("_raw_output", result.output)
        )

    index = tmp_path / "media-index.csv"
    index.write_text("person,file,size\n1,a.jpg,10\n1,b.jpg,20\n2,c.jpg,30\n")
    index.chmod(0o600)
    try:
        error, created = await run(
            "create",
            sql="CREATE TABLE people (id INTEGER, name VARCHAR); "
            "INSERT INTO people VALUES (1, 'Anna'), (2, 'Bedřich')",
            save_as={"format": "duckdb"},
        )
        assert not error, created
        join = (
            "SELECT p.name, count(*) AS files FROM db.people p "
            "JOIN idx ON idx.person = CAST(p.id AS VARCHAR) GROUP BY p.name ORDER BY p.name"
        )
        error, value = await run(
            "plan", sources={"db": created["artifact_id"], "idx": str(index)}, sql=join
        )
        assert not error, value
        assert value["rows"] == [{"name": "Anna", "files": 2}, {"name": "Bedřich", "files": 1}]

        error, missing = await run(
            "missing",
            sources={"db": created["artifact_id"], "idx": str(tmp_path / "gone.csv")},
            sql=join,
        )
        assert error
        assert missing == {
            "code": "sql_invalid_source",
            "message": "File not found.",
            "argument": "sources",
            "source": "idx",
        }
    finally:
        await runtime.close()
        await service.close()


@pytest.mark.parametrize("rich", [False, True])
async def test_call_scoped_router_publish_and_save_are_metadata_only(
    env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rich: bool,
) -> None:
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock

    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition
    from cognis.models.session import SessionModel
    from cognis.models.tool import ExecutorCapabilities, ExecutorHandle, ToolCall
    from cognis.tools.executor.document import ARTIFACT_PUBLISH_TOOL, handle_artifact_publish
    from cognis.tools.registry import RegisteredTool

    factory, store, _, app, _, _ = env
    monkeypatch.setattr(
        BinaryTransferClient,
        "_http",
        lambda self: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=None),
    )
    router = ToolRouter(guardrails=Mock(), session_factory=factory, artifact_store=store)
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )
    executor = SimpleNamespace(
        handle=ExecutorHandle(
            executor_id="binary-transfer-executor",
            executor_type="in_process",
            capabilities=ExecutorCapabilities(binary_transfers=True),
        )
    )
    source = tmp_path / ("routed.rich.json" if rich else "routed.bin")
    if rich:
        source.write_text(
            json.dumps(
                {
                    "type": "report",
                    "title": "Composition feedback",
                    "blocks": [
                        {"type": "markdown", "content": "Unbroken narrative. " * 130},
                    ],
                }
            )
        )
    else:
        source.write_bytes(os.urandom(2 * 1024 * 1024))
    arguments = {"path": str(source)}
    if rich:
        arguments["mime_type"] = "application/vnd.cognis.rich+json"
    call = ToolCall(call_id=CALL, name="artifact_publish", arguments=arguments)
    result = await router._execute_binary_capable_tool(
        call,
        session=session,
        executor=executor,
        local_handler=True,
        registered_tool=RegisteredTool(
            definition=ARTIFACT_PUBLISH_TOOL, handler=handle_artifact_publish
        ),
    )
    assert "content_b64" not in result.model_dump_json()
    assert len(result.model_dump_json()) < 4096
    published = await router._materialize_inline_attachments(
        result, session, call.name, arguments=call.arguments, call_id=CALL
    )
    artifact_id = published.attachments[0]["artifact_id"]
    if rich:
        import ast

        assert artifact_id.startswith("dlv_")
        model_visible = ast.literal_eval(published.output)
        assert "markdown_dominant" in {hint["code"] for hint in model_visible["composition_hints"]}
    prepared = await router._prepare_local_tool_call(
        ToolCall(
            call_id="save-native",
            name="artifact_save",
            arguments={
                "source_artifact_id": artifact_id,
                "file_path": str(tmp_path / "saved.bin"),
            },
        ),
        session,
        AgentDefinition(agent_id=AGENT, name="Binary transfer agent", owner_email=OWNER),
        binary_transfers=True,
    )
    assert "source_artifact_content_b64" not in prepared.arguments
    if rich:
        assert (
            prepared.arguments["source_artifact_download"]["mime_type"]
            == "application/vnd.cognis.rich+json"
        )
    else:
        assert prepared.arguments["source_artifact_download"]["size_bytes"] == source.stat().st_size


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("base_mime", ["application/json", "image/svg+xml"])
async def test_publish_revision_inherits_base_metadata(
    env, tmp_path, monkeypatch, streamed, override, base_mime
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions, Permission
    from cognis.models.session import SessionModel
    from cognis.models.tool import ExecutorCapabilities, ExecutorHandle, ToolCall
    from cognis.store.models import ArtifactRecordRow
    from cognis.tools.executor.document import ARTIFACT_PUBLISH_TOOL, handle_artifact_publish
    from cognis.tools.registry import RegisteredTool, ToolRegistry

    factory, store, _, app, _, _ = env
    monkeypatch.setattr(
        BinaryTransferClient,
        "_http",
        lambda self: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=None),
    )
    original = b'{"value":1}' if base_mime == "application/json" else b"<svg />"
    updated = b'{"value":2}' if base_mime == "application/json" else b"<svg><!--updated--></svg>"
    base, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=store,
        actor=ContentActor(OWNER, AGENT, CONVERSATION, SESSION),
        content=original,
        filename="metrics",
        mime_type=base_mime,
        kind="file",
        purpose="artifact_write",
    )
    guardrails = SimpleNamespace(
        evaluate=AsyncMock(
            return_value=SimpleNamespace(
                decision="approve", reasoning=None, risk=None, path=None, latency_ms=0, call_id=CALL
            )
        )
    )
    router = ToolRouter(guardrails=guardrails, session_factory=factory, artifact_store=store)
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )
    executor = SimpleNamespace(
        handle=ExecutorHandle(
            executor_id="binary-transfer-executor",
            executor_type="in_process",
            capabilities=ExecutorCapabilities(binary_transfers=streamed),
        )
    )
    registry = ToolRegistry()
    registry.register(
        RegisteredTool(definition=ARTIFACT_PUBLISH_TOOL, handler=handle_artifact_publish)
    )
    source = tmp_path / "temporary.txt"
    source.write_bytes(updated)
    args = {"path": str(source), "supersedes": base.artifact_id}
    if override:
        args.update(filename="renamed.txt", mime_type="text/plain")
    result = await router.execute(
        ToolCall(call_id=CALL, name="artifact_publish", arguments=args),
        session,
        AgentDefinition(
            agent_id=AGENT,
            owner_email=OWNER,
            name="Publisher",
            permissions=AgentPermissions(tool_permissions={"*": Permission.ALLOW}),
        ),
        registry,
        executor,
    )
    assert not result.is_error, result.output
    artifact_id = result.attachments[0]["artifact_id"]
    async with factory() as db:
        row = await db.get(ArtifactRecordRow, artifact_id)
        assert row.filename == ("renamed.txt" if override else "metrics")
        assert row.mime_type == ("text/plain" if override else base_mime)
        assert row.kind == "file"
        content, mime = await store.async_load(row.namespace, row.object_id, row.filename)
        assert content == updated
        assert mime == row.mime_type


async def test_transfer_schema_bootstrap_and_large_sizes(env) -> None:
    from cognis.store.binary_transfer_schema import ensure_binary_transfer_schema
    from cognis.store.models import ArtifactRecordRow

    factory, _, _, _, _, _ = env
    async with factory() as db:
        engine = db.bind
    async with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            await connection.execute(
                text("ALTER TABLE artifacts ALTER COLUMN size_bytes TYPE INTEGER")
            )
        await connection.run_sync(ensure_binary_transfer_schema)
        await connection.run_sync(ensure_binary_transfer_schema)
        if connection.dialect.name == "postgresql":
            columns = await connection.run_sync(lambda sync: inspect(sync).get_columns("artifacts"))
            assert isinstance(
                next(c for c in columns if c["name"] == "size_bytes")["type"], BigInteger
            )
    async with factory() as db:
        row = ArtifactRecordRow(
            artifact_id="art_" + uuid.uuid4().hex,
            owner_email=OWNER,
            namespace="artifacts",
            object_id="large-metadata-record",
            filename="large.bin",
            mime_type="application/octet-stream",
            kind="file",
            purpose="transfer-validation",
            size_bytes=3 * 1024 * 1024 * 1024,
        )
        db.add(row)
        await db.commit()
        assert (await db.get(ArtifactRecordRow, row.artifact_id)).size_bytes > 2**31
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import update

    migration = import_module("cognis.store.migrations.versions.174_native_binary_transfers")

    def migrate(connection):
        with Operations.context(MigrationContext.configure(connection)):
            if connection.dialect.name == "postgresql":
                with pytest.raises(RuntimeError, match="exceed 2 GiB"):
                    migration.downgrade()
                assert inspect(connection).has_table("binary_transfers")
                connection.execute(
                    update(ArtifactRecordRow)
                    .where(ArtifactRecordRow.artifact_id == row.artifact_id)
                    .values(size_bytes=1024)
                )
            migration.downgrade()
            assert not inspect(connection).has_table("binary_transfers")
            migration.upgrade()
            migration.upgrade()
            assert inspect(connection).has_table("binary_transfers")
            assert inspect(connection).has_table("binary_transfer_scopes")

    async with engine.begin() as connection:
        await connection.run_sync(migrate)


@pytest.mark.parametrize("phase", ["upload", "publication"])
async def test_lost_database_commit_acknowledgement_preserves_bytes(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    factory, store, service, _, client, scope_id = env
    assert client.grant is not None
    content = os.urandom(1024 * 1024 + 7)
    path = tmp_path / "uncertain.bin"
    path.write_bytes(content)
    descriptor = await service.reserve(
        client.grant.token, UploadRequest(slot=0, filename=path.name, size_bytes=len(content))
    )
    if phase == "publication":
        receipt = await client.upload_file(path)
        await service.close_scope(scope_id)
        staged = await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
    original = AsyncSession.commit
    injected = False

    async def uncertain_commit(db: AsyncSession) -> None:
        nonlocal injected
        await db.flush()
        state = await db.scalar(
            select(BinaryTransferRow.state).where(
                BinaryTransferRow.transfer_id == descriptor.transfer_id
            )
        )
        await original(db)
        if state == ("uploaded" if phase == "upload" else "consumed") and not injected:
            injected = True
            raise OSError("Database commit acknowledgement lost")

    monkeypatch.setattr(AsyncSession, "commit", uncertain_commit)

    async def chunks():
        yield content

    async def publish(staged):
        return await write_artifact_document(
            session_factory=factory,
            artifact_store=store,
            actor=ContentActor(
                user_email=OWNER,
                agent_id=AGENT,
                conversation_id=CONVERSATION,
                session_id=SESSION,
            ),
            staged=staged,
            filename=staged.filename,
            mime_type=staged.mime_type,
            kind="file",
            purpose="artifact_publish",
        )

    with pytest.raises(OSError, match="acknowledgement"):
        if phase == "upload":
            await service.receive(client.grant.token, descriptor.transfer_id, chunks())
        else:
            await publish(staged)
    assert injected
    async with factory() as db:
        row = await db.get(BinaryTransferRow, descriptor.transfer_id)
        assert row is not None
    assert (await store.async_load(row.namespace, row.artifact_id, row.filename))[0] == content
    if phase == "upload":
        reconciled = await service.status(client.grant.token, descriptor.transfer_id)
        assert reconciled.receipt is not None
    else:
        replay = await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
        published, _ = await publish(replay)
        assert published.artifact_id == row.artifact_id


async def test_native_revision_conflict_returns_latest_head(env, tmp_path: Path) -> None:
    from unittest.mock import Mock

    from cognis.core.tool_router import ToolRouter
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolResult

    factory, store, _, _, client, _ = env
    router = ToolRouter(guardrails=Mock(), session_factory=factory, artifact_store=store)
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )
    source = tmp_path / "revised.bin"
    source.write_bytes(b"revision bytes")

    async def publish(supersedes=None):
        receipt = await client.upload_file(source)
        return await router._materialize_inline_attachments(
            ToolResult(output="", attachments=[{"transfer_receipt": receipt.model_dump()}]),
            session,
            "artifact_publish",
            call_id=CALL,
            arguments={"supersedes": supersedes} if supersedes else {},
        )

    first = await publish()
    first_id = first.attachments[0]["artifact_id"]
    second = await publish(first_id)
    rejected = await publish(first_id)
    assert rejected.is_error
    assert rejected.metadata["reason"] == "supersedes_not_latest"
    assert rejected.metadata["latest_artifact_id"] == second.attachments[0]["artifact_id"]


async def test_native_attachment_preserves_revocable_conversation_scope(
    env, tmp_path: Path
) -> None:
    from unittest.mock import Mock

    from cognis.core.content_projects import move_conversation_documents
    from cognis.core.tool_router import ToolRouter
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolResult
    from cognis.store.models import ArtifactRecordRow, Conversation
    from cognis.store.queries import create_project

    factory, store, _, _, client, _ = env
    project_id = "proj_" + uuid.uuid4().hex
    async with factory() as db:
        await create_project(db, owner_email=OWNER, name="Transfer sharing", project_id=project_id)
        conversation = await db.get(Conversation, CONVERSATION)
        conversation.project_id, conversation.visibility = project_id, "project"
        await db.commit()
    source = tmp_path / "capture.bin"
    source.write_bytes(b"private screenshot bytes")
    receipt = await client.upload_file(source)
    router = ToolRouter(guardrails=Mock(), session_factory=factory, artifact_store=store)
    session = SessionModel(
        session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
    )
    result = await router._materialize_inline_attachments(
        ToolResult(output="", attachments=[{"transfer_receipt": receipt.model_dump()}]),
        session,
        "browser_screenshot",
        call_id=CALL,
    )
    artifact_id = result.attachments[0]["artifact_id"]
    async with factory() as db:
        record = await db.get(ArtifactRecordRow, artifact_id)
        assert record.project_id is None
        assert record.purpose == "browser_screenshot"
        conversation = await db.get(Conversation, CONVERSATION)
        conversation.visibility = "private"
        await move_conversation_documents(db, CONVERSATION, old_scope=project_id, new_scope=None)
        await db.commit()
    async with factory() as db:
        record = await db.get(ArtifactRecordRow, artifact_id)
        assert record.project_id is None
        upload = await db.get(BinaryTransferRow, receipt.transfer_id)
        assert upload.state == "consumed"
    replay = await router._materialize_inline_attachments(
        ToolResult(output="", attachments=[{"transfer_receipt": receipt.model_dump()}]),
        session,
        "browser_screenshot",
        call_id=CALL,
    )
    assert replay.attachments[0]["artifact_id"] == artifact_id


async def test_native_document_asset_bypasses_unrelated_remote_url_limit(
    env, tmp_path: Path
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolCall
    from cognis.tools.executor.document import _load_asset_bytes

    factory, store, service, _, client, _ = env
    source = tmp_path / "large-asset.png"
    content = os.urandom(11 * 1024 * 1024)
    source.write_bytes(content)
    receipt = await client.upload_file(source, mime_type="image/png")
    staged = await service.claim(receipt, owner_email=OWNER, session_id=SESSION, call_id=CALL)
    row, _ = await write_artifact_document(
        session_factory=factory,
        artifact_store=store,
        actor=ContentActor(OWNER, AGENT, CONVERSATION, SESSION),
        staged=staged,
        filename=staged.filename,
        mime_type=staged.mime_type,
        kind="image",
        purpose="artifact_publish",
    )
    router = ToolRouter(guardrails=Mock(), session_factory=factory, artifact_store=store)
    prepared = await router._prepare_local_tool_call(
        ToolCall(
            call_id=uuid.uuid4().hex,
            name="document_generate",
            arguments={
                "content": "Asset",
                "assets": [{"name": "image", "artifact_id": row.artifact_id}],
            },
        ),
        SessionModel(
            session_id=SESSION, user_email=OWNER, agent_id=AGENT, conversation_id=CONVERSATION
        ),
        AgentDefinition(agent_id=AGENT, name="Transfer agent", owner_email=OWNER),
        binary_transfers=True,
    )
    asset = prepared.arguments["assets"][0]
    assert "artifact_download" in asset and "url" not in asset and "content_b64" not in asset
    downloaded, mime_type, _ = await _load_asset_bytes(
        asset, SimpleNamespace(binary_transfers=client)
    )
    assert downloaded == content and mime_type == "image/png"
