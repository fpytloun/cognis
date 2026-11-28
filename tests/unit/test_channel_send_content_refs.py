"""send_channel_message delivers Cognis content refs in their native form."""

from __future__ import annotations

import base64
import dataclasses
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from PIL import Image
from sqlalchemy import select

from cognis.api.authentication import AuthenticatedUser
from cognis.api.routes import app_contacts
from cognis.api.routes import deliverables as deliverable_routes
from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.bootstrap import run_schema_bootstrap
from cognis.channels.app_contact import AppContactService
from cognis.channels.delivery import ChannelDeliveryService, ChannelDeliveryStatus
from cognis.core import deliverable_pdf, deliverable_preview
from cognis.core.document_people import PersonGrantRequest, set_person
from cognis.core.events import EventBus
from cognis.models.channel import ChannelCapabilities, OutboundMessage
from cognis.models.session import EventAppendResult
from cognis.models.tool import ExecutorHandle
from cognis.rendering.deliverables import DeliverableRenderError, RenderedPdf
from cognis.store.database import create_engine, create_session_factory
from cognis.store.document_people import person_may_read_document
from cognis.store.models import (
    AppChannelDeliveryRow,
    ArtifactRecordRow,
    AuditLog,
    ChannelDeliveryOutboxRow,
    DeliverableRow,
    DocumentUserGrant,
)
from cognis.store.queries import (
    create_agent,
    create_agent_grant,
    create_artifact_record,
    create_channel_account,
    create_conversation,
    create_deliverable,
    create_managed_conversation_link,
    create_session,
    create_user,
)
from cognis.tools.builtin.artifact_tools import handle_artifact_tool
from cognis.tools.builtin.channels import build_channel_tool_handlers
from cognis.tools.registry import ToolExecutionContext

OWNER = "sender@example.com"
RECIPIENT = "recipient@example.com"
OTHER = "other@example.com"
AGENT = "agent-sender"
CONVERSATION = "conv-sender"


def _png() -> bytes:
    output = BytesIO()
    Image.new("RGB", (2, 3), color="white").save(output, format="PNG")
    return output.getvalue()


def _context() -> ToolExecutionContext:
    return ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        runtime_metadata={
            "runtime_access": {
                "user_email": OWNER,
                "conversation_id": CONVERSATION,
                "agent_id": AGENT,
            }
        },
    )


@pytest.fixture
async def env(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'cognis.db'}")
    await run_schema_bootstrap(engine)
    factory = create_session_factory(engine)
    store = ArtifactStore(
        ArtifactStoreConfig(
            path=str(tmp_path / "objects"),
            base_url="https://cognis.test",
            signing_secret=uuid4().hex,
        )
    )
    async with factory() as db:
        for email in (OWNER, RECIPIENT, OTHER):
            await create_user(db, email, email, "!")
        await create_agent(db, agent_id=AGENT, owner_email=OWNER, name="Sender", status="active")
        await create_conversation(db, OWNER, AGENT, "web", conversation_id=CONVERSATION)
        await create_channel_account(
            db,
            account_id="app-account",
            channel_type="web",
            display_name="App",
            agent_id=AGENT,
            user_email=OWNER,
        )
        main = await create_conversation(db, RECIPIENT, AGENT, "web")
        main_session = await create_session(
            db, conversation_id=main.conversation_id, user_email=RECIPIENT, agent_id=AGENT
        )
        main.active_session_id = main_session.session_id
        main_session.intaris_session_id = "intaris-recipient-main"
        await db.commit()
    recorded: list[Any] = []

    async def record(session_id, events, **_kwargs):
        recorded.append(events)
        return EventAppendResult(ok=True, count=len(events), first_seq=1, last_seq=len(events))

    scheduler = SimpleNamespace(submit_turn=AsyncMock(return_value=None), cancel_turn=AsyncMock())
    contacts = AppContactService(
        session_factory=factory,
        session_manager=SimpleNamespace(
            get_or_create_agent_direct_conversation=AsyncMock(return_value=main),
            ensure_root_session=AsyncMock(),
        ),
        providers=SimpleNamespace(
            guardrails=SimpleNamespace(record_events=AsyncMock(side_effect=record))
        ),
        event_bus=EventBus(),
        managed_channels=SimpleNamespace(),
        turn_scheduler=scheduler,
    )
    handlers = build_channel_tool_handlers(factory, application_secret="test-application-secret")
    app = FastAPI()
    app.state.session_factory = factory
    app.state.artifact_store = store

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.user = AuthenticatedUser(
            email=request.headers.get("x-test-user", RECIPIENT), role="user"
        )
        return await call_next(request)

    app.include_router(deliverable_routes.router)
    app.include_router(app_contacts.router)
    yield SimpleNamespace(
        factory=factory,
        store=store,
        contacts=contacts,
        handlers=handlers,
        app=app,
        recorded=recorded,
    )
    await engine.dispose()


async def _deliverable(
    env, *, supersedes: str | None = None, title: str = "Product comparison"
) -> DeliverableRow:
    image_id = f"att_{uuid4().hex}"
    image = _png()
    await env.store.async_save("attachments", image_id, "product.png", image, "image/png", OWNER)
    async with env.factory() as db:
        await create_artifact_record(
            db,
            artifact_id=image_id,
            namespace="attachments",
            object_id=image_id,
            filename="product.png",
            owner_email=OWNER,
            conversation_id=CONVERSATION,
            purpose="chat_input",
            kind="image",
            mime_type="image/png",
            size_bytes=len(image),
            status="attached",
        )
        await db.commit()
        row = await create_deliverable(
            db,
            conversation_id=CONVERSATION,
            content=title,
            title=title,
            format="rich",
            rich={"blocks": [{"type": "figure", "media": {"ref": image_id, "alt": "Product"}}]},
            published_owner_email=OWNER,
            supersedes_deliverable_id=supersedes,
            artifact_store=env.store,
        )
        await db.commit()
        return row


async def _image(env, *, expiring: bool = False, missing: bool = False) -> str:
    artifact_id = f"img_{uuid4().hex}"
    data = _png()
    if not missing:
        await env.store.async_save("artifacts", artifact_id, "photo.png", data, "image/png", OWNER)
    async with env.factory() as db:
        await create_artifact_record(
            db,
            artifact_id=artifact_id,
            namespace="artifacts",
            object_id=artifact_id,
            filename="photo.png",
            owner_email=OWNER,
            owner_agent_id=AGENT,
            conversation_id=CONVERSATION,
            purpose="artifact_write",
            kind="image",
            mime_type="image/png",
            size_bytes=len(data),
            status="temporary" if expiring else "attached",
            expires_at=datetime.now(UTC) + timedelta(days=1) if expiring else None,
        )
        await db.commit()
    return artifact_id


async def _app_target(env) -> str:
    found = await env.handlers["search_channel_targets"]({"query": RECIPIENT}, _context())
    return found["targets"][0]["target_ref"]


async def _send(env, refs: list[str], key: str) -> dict[str, Any]:
    return await env.handlers["send_channel_message"](
        {
            "target_ref": await _app_target(env),
            "content": "Here it is",
            "artifact_ids": refs,
            "idempotency_key": key,
        },
        _context(),
    )


async def _deliver_outbox(env, delivery_id: str) -> None:
    """Run one attempt of the real outbox worker for an app delivery."""
    delivery = ChannelDeliveryService(
        session_factory=env.factory, event_bus=EventBus(), channel_manager_ref=lambda: None
    )
    delivery.set_app_contact_service(env.contacts)
    async with env.factory() as db:
        outbox = await db.get(ChannelDeliveryOutboxRow, delivery_id)
        fallback, attachments = outbox.fallback_text, outbox.attachments_json
    await delivery._deliver_outbox(  # noqa: SLF001
        delivery_id=delivery_id,
        final_content=fallback,
        fallback_text=fallback,
        attachments=attachments,
        ignore_next_attempt=True,
    )


def _client(env) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test")


@pytest.mark.parametrize("main_chat", [False, True])
async def test_app_send_of_rich_deliverable_shares_the_lineage_with_only_the_recipient(
    env, main_chat
):
    if main_chat:
        async with env.factory() as db:
            await create_agent_grant(
                db,
                agent_id=AGENT,
                grantee_user_email=RECIPIENT,
                executor_scope="grantee_executor",
                granted_by=OWNER,
            )
            await db.commit()
    first = await _deliverable(env)
    unrelated = await _deliverable(env)
    sent = await _send(env, [first.deliverable_id], "send-deliverable")

    async with env.factory() as db:
        outbox = await db.get(ChannelDeliveryOutboxRow, sent["delivery_id"])
        assert [item["mime_type"] for item in outbox.attachments_json] == [
            "application/vnd.cognis.deliverable"
        ]
    assert sent["attachment_delivery"] == [
        {
            "artifact_id": first.deliverable_id,
            "delivery_form": "native",
            "access": "lineage_share_pending",
        }
    ]
    await _deliver_outbox(env, sent["delivery_id"])
    # A replayed publication is idempotent: no second grant, audit entry or message.
    await env.contacts.deliver(sent["delivery_id"])
    status = await env.handlers["get_channel_delivery"](
        {"delivery_id": sent["delivery_id"]}, _context()
    )
    assert status["attachment_delivery"] == [
        {"artifact_id": first.deliverable_id, "delivery_form": "native", "access": "lineage_share"}
    ]

    events = [event for batch in env.recorded for event in batch]
    if main_chat:
        # The main chat shows the normal deliverable card next to the message.
        assert [event.type for event in events] == ["assistant_message", "lifecycle"]
        assert events[0].data["attachments"] == []
        assert {
            key: events[1].data[key]
            for key in ("event", "deliverable_id", "lineage_id", "revision", "app_delivery_id")
        } == {
            "event": "assistant_deliverable",
            "deliverable_id": first.deliverable_id,
            "lineage_id": first.lineage_id,
            "revision": 1,
            "app_delivery_id": sent["delivery_id"],
        }
        assert "content" not in events[1].data
    else:
        assert events == []
        # The contact chat renders the same deliverable card from its view.
        view = await env.contacts.view(sent["delivery_id"], RECIPIENT)
        assert view.messages[0].attachments == []
        assert [item.model_dump() for item in view.messages[0].deliverables] == [
            {
                "deliverable_id": first.deliverable_id,
                "lineage_id": first.lineage_id,
                "revision": 1,
                "title": "Product comparison",
                "format": "rich",
            }
        ]

    second = await _deliverable(env, supersedes=first.deliverable_id)
    media_key = second.rich_payload["blocks"][0]["media"]["key"]
    async with _client(env) as client:
        for ref in (first.deliverable_id, second.deliverable_id):
            assert (await client.get(f"/api/v1/deliverables/{ref}")).status_code == 200
        revisions = await client.get(f"/api/v1/deliverables/{first.deliverable_id}/revisions")
        assert revisions.status_code == 200
        assert revisions.json()["latest_deliverable_id"] == second.deliverable_id
        assert {item["deliverable_id"] for item in revisions.json()["revisions"]} == {
            first.deliverable_id,
            second.deliverable_id,
        }
        media = await client.get(f"/api/v1/deliverables/{second.deliverable_id}/media/{media_key}")
        assert media.status_code == 200
        assert media.headers["content-type"] == "image/png"
        view_page = await client.get(f"/api/v1/deliverables/{second.deliverable_id}/view")
        assert view_page.status_code == 200
        # Owner controls (share links, owner feedback) stay with the owner.
        assert (
            await client.get(f"/api/v1/deliverables/{second.deliverable_id}/viewer-context")
        ).status_code == 404
        assert (
            await client.post(f"/api/v1/deliverables/{second.deliverable_id}/share-link", json={})
        ).status_code == 404
        assert (
            await client.get(f"/api/v1/deliverables/{unrelated.deliverable_id}")
        ).status_code == 404
        third_party = {"x-test-user": OTHER}
        assert (
            await client.get(f"/api/v1/deliverables/{first.deliverable_id}", headers=third_party)
        ).status_code == 404
        # The Markdown copy stored under the same ID is never offered as bytes.
        assert (
            await client.get(
                f"/api/v1/app-contacts/messages/{sent['delivery_id']}/attachments/{first.deliverable_id}"
            )
        ).status_code == 404

    async with env.factory() as db:
        grants = list(await db.scalars(select(DocumentUserGrant)))
        assert [
            (grant.kind, grant.lineage_id, grant.principal_email, grant.allow_comments)
            for grant in grants
        ] == [("deliverable", first.lineage_id, RECIPIENT, False)]
        audit = list(
            await db.scalars(select(AuditLog).where(AuditLog.event_type == "document_person_grant"))
        )
        assert [entry.details for entry in audit] == [
            {
                "source": "channel_send",
                "kind": "deliverable",
                "lineage_id": first.lineage_id,
                "content_ref": first.deliverable_id,
                "principal_email": RECIPIENT,
                "delivery_id": sent["delivery_id"],
                "result": "created",
            }
        ]
        assert audit[0].agent_id == AGENT
        # A person grant is human-only; the recipient's agents gain nothing.
        recipient_agent = f"agent-{uuid4().hex}"
        await create_agent(db, agent_id=recipient_agent, owner_email=RECIPIENT, name="Mine")
        await db.commit()
    agent_read = await handle_artifact_tool(
        "artifact_get_metadata",
        {"artifact_id": second.deliverable_id},
        llm=None,
        artifact_store=env.store,
        session_factory=env.factory,
        user_email=RECIPIENT,
        runtime_metadata={"agent_id": recipient_agent},
    )
    assert agent_read.is_error


async def test_existing_grant_permissions_are_kept_and_revocation_refuses_the_send(env):
    document = await _deliverable(env)
    async with env.factory() as db:
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=RECIPIENT, expected_version=0, allow_comments=True),
        )
    sent = await _send(env, [document.deliverable_id], "already-shared")
    await env.contacts.deliver(sent["delivery_id"])
    async with env.factory() as db:
        grant = await db.get(DocumentUserGrant, ("deliverable", document.lineage_id, RECIPIENT))
        assert (grant.allow_comments, grant.version, grant.revoked) == (True, 1, False)
        audit = await db.scalar(
            select(AuditLog).where(AuditLog.event_type == "document_person_grant")
        )
        assert audit.details["result"] == "existing"
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=RECIPIENT, expected_version=1, revoked=True),
        )
    with pytest.raises(ValueError, match="revoked this person's access"):
        await _send(env, [document.deliverable_id], "after-revocation")
    async with env.factory() as db:
        keys = list(await db.scalars(select(ChannelDeliveryOutboxRow.source_id)))
        assert keys == ["already-shared"]
        row = await db.get(DeliverableRow, document.deliverable_id)
        assert not await person_may_read_document(db, row, RECIPIENT)
    async with _client(env) as client:
        assert (
            await client.get(f"/api/v1/deliverables/{document.deliverable_id}")
        ).status_code == 404


async def test_explicit_app_recipient_is_refused_after_revocation(env):
    from cognis.channels.recipients import RecipientResolutionService
    from cognis.channels.target_refs import ChannelTargetRef, ChannelTargetRefCodec
    from cognis.core.artifact_inputs import resolve_outbound_content_refs
    from cognis.models.channel import ChannelRecipient

    document = await _deliverable(env)
    async with env.factory() as db:
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=RECIPIENT, expected_version=0),
        )
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=RECIPIENT, expected_version=1, revoked=True),
        )
    attachments = await resolve_outbound_content_refs(
        env.factory, [document.deliverable_id], user_email=OWNER, conversation_id=CONVERSATION
    )
    codec = ChannelTargetRefCodec("test-application-secret")
    resolver = RecipientResolutionService(env.factory, codec=codec)
    account_ref = codec.encode(
        ChannelTargetRef(
            kind="account", user_email=OWNER, account_id="app-account", channel_type="web"
        )
    )
    result = await resolver.send(
        user_email=OWNER,
        recipient=ChannelRecipient(
            channel_type="web",
            address_kind="cognis_user_email",
            address=RECIPIENT,
            account_ref=account_ref,
        ),
        content="Here it is",
        artifact_metadata=attachments,
        idempotency_key="recipient-revoked",
        conversation_id=CONVERSATION,
    )
    assert result.status == "blocked", result
    assert result.error.code == "recipient_access_revoked"
    async with env.factory() as db:
        assert list(await db.scalars(select(ChannelDeliveryOutboxRow))) == []


async def test_explicit_recipient_replay_reports_the_existing_delivery_after_revocation(env):
    from cognis.channels.recipients import RecipientResolutionService
    from cognis.channels.target_refs import ChannelTargetRef, ChannelTargetRefCodec
    from cognis.core.artifact_inputs import resolve_outbound_content_refs
    from cognis.models.channel import ChannelRecipient

    document = await _deliverable(env)
    attachments = await resolve_outbound_content_refs(
        env.factory, [document.deliverable_id], user_email=OWNER, conversation_id=CONVERSATION
    )
    codec = ChannelTargetRefCodec("test-application-secret")
    resolver = RecipientResolutionService(env.factory, codec=codec)
    account_ref = codec.encode(
        ChannelTargetRef(
            kind="account", user_email=OWNER, account_id="app-account", channel_type="web"
        )
    )

    async def send() -> Any:
        return await resolver.send(
            user_email=OWNER,
            recipient=ChannelRecipient(
                channel_type="web",
                address_kind="cognis_user_email",
                address=RECIPIENT,
                account_ref=account_ref,
            ),
            content="Here it is",
            artifact_metadata=attachments,
            idempotency_key="recipient-replay",
            conversation_id=CONVERSATION,
        )

    first = await send()
    assert first.status == "queued", first
    await _deliver_outbox(env, first.delivery_id)
    async with env.factory() as db:
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=RECIPIENT, expected_version=1, revoked=True),
        )
    replay = await send()
    assert (replay.status, replay.delivery_id) == ("sent", first.delivery_id)


async def test_explicit_recipient_replay_of_a_refused_delivery_reports_the_refusal(env):
    from cognis.channels.recipients import RecipientResolutionService
    from cognis.channels.target_refs import ChannelTargetRef, ChannelTargetRefCodec
    from cognis.core.artifact_inputs import resolve_outbound_content_refs
    from cognis.models.channel import ChannelRecipient

    document = await _deliverable(env)
    attachments = await resolve_outbound_content_refs(
        env.factory, [document.deliverable_id], user_email=OWNER, conversation_id=CONVERSATION
    )
    codec = ChannelTargetRefCodec("test-application-secret")
    resolver = RecipientResolutionService(env.factory, codec=codec)
    account_ref = codec.encode(
        ChannelTargetRef(
            kind="account", user_email=OWNER, account_id="app-account", channel_type="web"
        )
    )

    async def send() -> Any:
        return await resolver.send(
            user_email=OWNER,
            recipient=ChannelRecipient(
                channel_type="web",
                address_kind="cognis_user_email",
                address=RECIPIENT,
                account_ref=account_ref,
            ),
            content="Here it is",
            artifact_metadata=attachments,
            idempotency_key="recipient-refused-replay",
            conversation_id=CONVERSATION,
        )

    first = await send()
    assert first.status == "queued", first
    async with env.factory() as db:
        for version, revoked in ((0, False), (1, True)):
            await set_person(
                db,
                OWNER,
                "deliverable",
                document.deliverable_id,
                PersonGrantRequest(
                    principal_email=RECIPIENT, expected_version=version, revoked=revoked
                ),
            )
    await _deliver_outbox(env, first.delivery_id)
    replay = await send()
    assert (replay.status, replay.delivery_id, replay.error.code) == (
        "blocked",
        first.delivery_id,
        "recipient_access_revoked",
    )


@pytest.mark.parametrize("ref", ["drf_0123456789abcdef", "dlv_missing", "managed", "foreign"])
async def test_unsendable_deliverables_are_refused_before_enqueue(env, ref):
    if ref == "foreign":
        async with env.factory() as db:
            await create_agent(db, agent_id="agent-other", owner_email=OTHER, name="Other")
            conversation = await create_conversation(db, OTHER, "agent-other", "web")
            row = await create_deliverable(
                db,
                conversation_id=conversation.conversation_id,
                content="Not yours",
                published_owner_email=OTHER,
                artifact_store=env.store,
            )
            await db.commit()
            ref = row.deliverable_id
    elif ref == "managed":
        async with env.factory() as db:
            controller = await create_session(
                db, conversation_id=CONVERSATION, user_email=OWNER, agent_id=AGENT
            )
            child = await create_conversation(db, OWNER, AGENT, "agent_work")
            child_session = await create_session(
                db, conversation_id=child.conversation_id, user_email=OWNER, agent_id=AGENT
            )
            await create_managed_conversation_link(
                db,
                user_email=OWNER,
                controller_agent_id=AGENT,
                controller_conversation_id=CONVERSATION,
                controller_session_id=controller.session_id,
                target_agent_id=AGENT,
                target_conversation_id=child.conversation_id,
                target_session_id=child_session.session_id,
                title="Child",
            )
            row = await create_deliverable(
                db,
                conversation_id=child.conversation_id,
                content="Child output",
                published_owner_email=OWNER,
                artifact_store=env.store,
            )
            await db.commit()
            ref = row.deliverable_id
    with pytest.raises(ValueError, match="unavailable"):
        await _send(env, [ref], f"refused-{ref}")
    async with env.factory() as db:
        assert list(await db.scalars(select(ChannelDeliveryOutboxRow))) == []
        assert list(await db.scalars(select(DocumentUserGrant))) == []


async def test_app_image_sends_keep_their_bytes_and_share_only_library_images(env):
    library = await _image(env)
    expiring = await _image(env, expiring=True)
    sent = await _send(env, [library, expiring], "images")
    assert [item["access"] for item in sent["attachment_delivery"]] == [
        "lineage_share_pending",
        "delivery_only",
    ]
    await env.contacts.deliver(sent["delivery_id"])
    view = await env.contacts.view(sent["delivery_id"], RECIPIENT)
    assert [
        (item.artifact_id, item.kind, item.mime_type, item.filename)
        for item in view.messages[0].attachments
    ] == [
        (library, "image", "image/png", "photo.png"),
        (expiring, "image", "image/png", "photo.png"),
    ]
    assert view.messages[0].deliverables == []
    async with env.factory() as db:
        grants = list(await db.scalars(select(DocumentUserGrant)))
        assert [(grant.kind, grant.lineage_id) for grant in grants] == [("artifact", library)]
        for artifact_id, readable in ((library, True), (expiring, False)):
            row = await db.get(ArtifactRecordRow, artifact_id)
            assert await person_may_read_document(db, row, RECIPIENT) is readable


class _Adapter:
    def __init__(self, *, supports_media: bool, media_bytes: bool = True) -> None:
        self.capabilities = ChannelCapabilities(
            supports_media=supports_media, supports_media_bytes=media_bytes
        )
        self.sent: list[OutboundMessage] = []

    async def send_message(self, message: OutboundMessage) -> str:
        self.sent.append(message)
        return f"msg-{len(self.sent)}"


async def _external_send(
    env, refs: list[str], adapter: _Adapter, on_chunk_sent: Any = None
) -> ChannelDeliveryStatus:
    from cognis.core.artifact_inputs import resolve_outbound_content_refs

    attachments = await resolve_outbound_content_refs(
        env.factory, refs, user_email=OWNER, conversation_id=CONVERSATION
    )
    manager = SimpleNamespace(
        _artifact_store=env.store,
        find_adapter_for_channel=lambda _channel, _account: (adapter, object()),
    )
    service = ChannelDeliveryService(
        session_factory=env.factory, event_bus=EventBus(), channel_manager_ref=lambda: manager
    )
    return await service._send_to_route(  # noqa: SLF001
        channel_type="signal",
        account_id="signal-account",
        chat_id="+12025550123",
        thread_id=None,
        content="Here it is",
        media=attachments,
        delivery_owner_email=OWNER,
        delivery_conversation_id=CONVERSATION,
        on_chunk_sent=on_chunk_sent,
    )


async def test_external_receipt_lists_only_files_the_recipient_received(env, monkeypatch):
    pdf = await _deliverable(env, title="As PDF")
    linked = await _deliverable(env, title="As link")
    renders = 0

    async def render_first_only(_html: str) -> RenderedPdf:
        nonlocal renders
        renders += 1
        if renders > 1:
            raise DeliverableRenderError("pdf_render_failed: OSError")
        return RenderedPdf(content=b"%PDF-1.7")

    monkeypatch.setattr(deliverable_pdf, "render_pdf_bytes", render_first_only)
    receipts: list[dict[str, Any]] = []

    async def record(_done: int, _total: int, _digest: str, receipt: dict[str, Any]) -> bool:
        receipts.append(receipt)
        return True

    adapter = _Adapter(supports_media=True)
    refs = [pdf.deliverable_id, linked.deliverable_id]
    assert await _external_send(env, refs, adapter, record) == "sent"
    (message,) = adapter.sent
    assert [item.filename for item in message.media] == ["As_PDF.pdf"]
    (receipt,) = receipts
    assert receipt["attachments_delivered"] is True
    assert [item["artifact_id"] for item in receipt["attachments"]] == [pdf.deliverable_id]
    # The fallback is a link in the text the recipient received.
    assert "As link: https://cognis.test/api/v1/deliverables/s/" in receipt["content"]


async def test_repeated_deliverable_ref_is_refused_before_enqueue(env):
    document = await _deliverable(env)
    with pytest.raises(ValueError, match="more than once"):
        await _send(env, [document.deliverable_id, document.deliverable_id], "twice")
    async with env.factory() as db:
        assert list(await db.scalars(select(ChannelDeliveryOutboxRow))) == []


async def test_external_deliverable_is_a_pdf_of_the_sent_revision(env, monkeypatch):
    first = await _deliverable(env, title="Comparison draft")
    await _deliverable(env, supersedes=first.deliverable_id, title="Comparison final")
    rendered: list[str] = []

    async def render(html: str) -> RenderedPdf:
        rendered.append(html)
        return RenderedPdf(content=b"%PDF-1.7 sent revision")

    monkeypatch.setattr(deliverable_pdf, "render_pdf_bytes", render)
    image = await _image(env)
    adapter = _Adapter(supports_media=True)
    assert await _external_send(env, [first.deliverable_id, image], adapter) == "sent"
    (message,) = adapter.sent
    assert message.content == "Here it is"
    assert [(item.mime_type, item.filename) for item in message.media] == [
        ("image/png", "photo.png"),
        ("application/pdf", "Comparison_draft.pdf"),
    ]
    assert base64.b64decode(message.media[1].content_b64) == b"%PDF-1.7 sent revision"
    assert base64.b64decode(message.media[0].content_b64) == _png()
    (html,) = rendered
    assert "Comparison draft" in html and "Comparison final" not in html
    # Embedded media is part of the sent copy.
    assert "data:image/png;base64," in html
    async with env.factory() as db:
        assert list(await db.scalars(select(DocumentUserGrant))) == []


@pytest.mark.parametrize("reason", ["no_media", "url_only_media", "render_failed", "missing_media"])
async def test_external_deliverable_falls_back_to_a_signed_view_link(env, monkeypatch, reason):
    document = await _deliverable(env)

    async def render_failed(_html: str) -> RenderedPdf:
        raise DeliverableRenderError("pdf_render_failed: OSError")

    async def media_gone(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(deliverable_pdf, "render_pdf_bytes", render_failed)
    if reason == "missing_media":
        # A sent PDF never silently omits images.
        monkeypatch.setattr(deliverable_preview, "resolve_deliverable_media", media_gone)
    # Telegram and WhatsApp upload media only from a URL, never from bytes.
    adapter = _Adapter(supports_media=reason != "no_media", media_bytes=reason != "url_only_media")
    assert await _external_send(env, [document.deliverable_id], adapter) == "sent"
    (message,) = adapter.sent
    assert message.media == []
    text, link = message.content.split("\n\nProduct comparison: ")
    assert text == "Here it is"
    assert link.startswith("https://cognis.test/api/v1/deliverables/s/")
    assert ".md" not in message.content


async def test_external_deliverable_without_a_signed_link_stays_incomplete(env, monkeypatch):
    document = await _deliverable(env)
    unsigned = dataclasses.replace(env.store._config, signing_secret=None)  # noqa: SLF001
    monkeypatch.setattr(env.store, "_config", unsigned)
    adapter = _Adapter(supports_media=False)
    assert await _external_send(env, [document.deliverable_id], adapter) == "incomplete"
    assert adapter.sent == []


async def test_revocation_after_the_message_is_appended_withholds_only_that_document(env):
    async with env.factory() as db:
        await create_agent_grant(
            db,
            agent_id=AGENT,
            grantee_user_email=RECIPIENT,
            executor_scope="grantee_executor",
            granted_by=OWNER,
        )
        await db.commit()
    document = await _deliverable(env)
    image = await _image(env)
    sent = await _send(env, [document.deliverable_id, image], "revoked-mid-publication")
    record = env.contacts._providers.guardrails.record_events  # noqa: SLF001
    append = record.side_effect

    async def append_then_owner_revokes(*args: Any, **kwargs: Any) -> Any:
        result = await append(*args, **kwargs)
        async with env.factory() as db:
            for version, revoked in ((0, False), (1, True)):
                await set_person(
                    db,
                    OWNER,
                    "deliverable",
                    document.deliverable_id,
                    PersonGrantRequest(
                        principal_email=RECIPIENT, expected_version=version, revoked=revoked
                    ),
                )
        return result

    record.side_effect = append_then_owner_revokes
    await _deliver_outbox(env, sent["delivery_id"])

    async with env.factory() as db:
        outbox = await db.get(ChannelDeliveryOutboxRow, sent["delivery_id"])
        assert outbox.status == "sent"
        (receipt,) = outbox.delivery_receipts_json
        assert receipt["attachments_delivered"] is False
        assert [item["artifact_id"] for item in receipt["attachments"]] == [image]
        assert receipt["withheld_attachments"] == [
            {"artifact_id": document.deliverable_id, "reason": "recipient_access_revoked"}
        ]
        assert (
            await db.get(DocumentUserGrant, ("deliverable", document.lineage_id, RECIPIENT))
        ).revoked
        audit = list(
            await db.scalars(select(AuditLog).where(AuditLog.event_type == "document_person_grant"))
        )
        assert [entry.details["content_ref"] for entry in audit] == [image]
    status = await env.handlers["get_channel_delivery"](
        {"delivery_id": sent["delivery_id"]}, _context()
    )
    assert status["attachment_delivery"] == [
        {
            "artifact_id": document.deliverable_id,
            "delivery_form": "native",
            "access": "none",
            "reason": "recipient_access_revoked",
        },
        {"artifact_id": image, "delivery_form": "native", "access": "lineage_share"},
    ]
    async with _client(env) as client:
        assert (
            await client.get(f"/api/v1/deliverables/{document.deliverable_id}")
        ).status_code == 404


@pytest.mark.parametrize("moment", ["before_delivery", "before_append"])
async def test_revocation_before_publication_refuses_the_delivery_truthfully(env, moment):
    async with env.factory() as db:
        await create_agent_grant(
            db,
            agent_id=AGENT,
            grantee_user_email=RECIPIENT,
            executor_scope="grantee_executor",
            granted_by=OWNER,
        )
        await db.commit()
    document = await _deliverable(env)
    image = await _image(env)
    sent = await _send(env, [document.deliverable_id, image], "revoked-in-flight")

    async def owner_revokes() -> None:
        async with env.factory() as db:
            for version, revoked in ((0, False), (1, True)):
                await set_person(
                    db,
                    OWNER,
                    "deliverable",
                    document.deliverable_id,
                    PersonGrantRequest(
                        principal_email=RECIPIENT, expected_version=version, revoked=revoked
                    ),
                )

    if moment == "before_delivery":
        await owner_revokes()
    else:
        # The worker passed its admission check and is resolving the recipient's chat.
        lookup = env.contacts._session_manager.get_or_create_agent_direct_conversation  # noqa: SLF001
        main = lookup.return_value

        async def revoke_then_resolve(**_kwargs: Any) -> Any:
            await owner_revokes()
            return main

        lookup.side_effect = revoke_then_resolve
    await _deliver_outbox(env, sent["delivery_id"])

    # Nothing reached the recipient and nothing was shared, not even the image.
    assert env.recorded == []
    async with env.factory() as db:
        grant = await db.get(DocumentUserGrant, ("deliverable", document.lineage_id, RECIPIENT))
        assert grant.revoked
        assert await db.get(DocumentUserGrant, ("artifact", image, RECIPIENT)) is None
        assert (
            await db.scalar(select(AuditLog).where(AuditLog.event_type == "document_person_grant"))
            is None
        )
        projection = await db.get(AppChannelDeliveryRow, sent["delivery_id"])
        assert projection is None or projection.published_at is None
        outbox = await db.get(ChannelDeliveryOutboxRow, sent["delivery_id"])
        assert outbox.status == "suppressed"
        assert not outbox.delivery_receipts_json
    status = await env.handlers["get_channel_delivery"](
        {"delivery_id": sent["delivery_id"]}, _context()
    )
    assert status["last_error"] == "recipient_access_revoked"
    assert status["failure"]["code"] == "recipient_access_revoked"
    assert status["attachment_delivery"] == [
        {
            "artifact_id": document.deliverable_id,
            "delivery_form": "native",
            "access": "none",
            "reason": "recipient_access_revoked",
        },
        {"artifact_id": image, "delivery_form": "native", "access": "none"},
    ]
    async with _client(env) as client:
        assert (
            await client.get(f"/api/v1/deliverables/{document.deliverable_id}")
        ).status_code == 404


async def test_retry_after_an_unconfirmed_append_publishes_and_withholds_revoked(env):
    async with env.factory() as db:
        await create_agent_grant(
            db,
            agent_id=AGENT,
            grantee_user_email=RECIPIENT,
            executor_scope="grantee_executor",
            granted_by=OWNER,
        )
        await db.commit()
    document = await _deliverable(env)
    image = await _image(env)
    sent = await _send(env, [document.deliverable_id, image], "append-unconfirmed")
    record = env.contacts._providers.guardrails.record_events  # noqa: SLF001
    append = record.side_effect

    async def accepted_but_unconfirmed(*args: Any, **kwargs: Any) -> Any:
        await append(*args, **kwargs)
        raise RuntimeError("append_uncertain")

    record.side_effect = accepted_but_unconfirmed
    await _deliver_outbox(env, sent["delivery_id"])
    # The recipient may already see the message, so the revocation cannot unsend it.
    async with env.factory() as db:
        for version, revoked in ((0, False), (1, True)):
            await set_person(
                db,
                OWNER,
                "deliverable",
                document.deliverable_id,
                PersonGrantRequest(
                    principal_email=RECIPIENT, expected_version=version, revoked=revoked
                ),
            )
    record.side_effect = append
    await _deliver_outbox(env, sent["delivery_id"])

    async with env.factory() as db:
        outbox = await db.get(ChannelDeliveryOutboxRow, sent["delivery_id"])
        assert outbox.status == "sent"
        (receipt,) = outbox.delivery_receipts_json
        assert receipt["withheld_attachments"] == [
            {"artifact_id": document.deliverable_id, "reason": "recipient_access_revoked"}
        ]
        assert await db.get(DocumentUserGrant, ("artifact", image, RECIPIENT)) is not None
    status = await env.handlers["get_channel_delivery"](
        {"delivery_id": sent["delivery_id"]}, _context()
    )
    assert [item["access"] for item in status["attachment_delivery"]] == ["none", "lineage_share"]


async def test_unpublished_main_chat_message_shares_nothing_until_it_is_published(env):
    async with env.factory() as db:
        await create_agent_grant(
            db,
            agent_id=AGENT,
            grantee_user_email=RECIPIENT,
            executor_scope="grantee_executor",
            granted_by=OWNER,
        )
        await db.commit()
    document = await _deliverable(env)
    sent = await _send(env, [document.deliverable_id], "append-fails")
    record = env.contacts._providers.guardrails.record_events  # noqa: SLF001
    recorded_ok = record.side_effect
    record.side_effect = RuntimeError("event store unavailable")

    await _deliver_outbox(env, sent["delivery_id"])

    async with env.factory() as db:
        assert (await db.get(ChannelDeliveryOutboxRow, sent["delivery_id"])).status == "failed"
        assert list(await db.scalars(select(DocumentUserGrant))) == []
        audit = list(
            await db.scalars(select(AuditLog).where(AuditLog.event_type == "document_person_grant"))
        )
        assert audit == []
    async with _client(env) as client:
        assert (
            await client.get(f"/api/v1/deliverables/{document.deliverable_id}")
        ).status_code == 404
    status = await env.handlers["get_channel_delivery"](
        {"delivery_id": sent["delivery_id"]}, _context()
    )
    assert status["attachment_delivery"][0]["access"] == "lineage_share_pending"

    record.side_effect = recorded_ok
    await _deliver_outbox(env, sent["delivery_id"])

    async with env.factory() as db:
        assert (await db.get(ChannelDeliveryOutboxRow, sent["delivery_id"])).status == "sent"
        grant = await db.get(DocumentUserGrant, ("deliverable", document.lineage_id, RECIPIENT))
        assert grant is not None and not grant.revoked
    async with _client(env) as client:
        assert (
            await client.get(f"/api/v1/deliverables/{document.deliverable_id}")
        ).status_code == 200


async def test_revoked_person_cannot_receive_or_reopen_sent_images(env):
    library = await _image(env)
    sent = await _send(env, [library], "library-image")
    await env.contacts.deliver(sent["delivery_id"])
    href = f"/api/v1/app-contacts/messages/{sent['delivery_id']}/attachments/{library}"
    async with _client(env) as client:
        assert (await client.get(href)).status_code == 200
    expiring = await _image(env, expiring=True)
    async with env.factory() as db:
        await set_person(
            db,
            OWNER,
            "artifact",
            library,
            PersonGrantRequest(principal_email=RECIPIENT, expected_version=1, revoked=True),
        )
        for version, revoked in ((0, False), (1, True)):
            await set_person(
                db,
                OWNER,
                "artifact",
                expiring,
                PersonGrantRequest(
                    principal_email=RECIPIENT, expected_version=version, revoked=revoked
                ),
            )
    async with _client(env) as client:
        assert (await client.get(href)).status_code == 404
    with pytest.raises(ValueError, match="revoked this person's access"):
        await _send(env, [expiring], "expiring-after-revocation")


async def test_legacy_markdown_copy_of_a_deliverable_closes_on_revocation(env):
    document = await _deliverable(env)
    sent = await _send(env, [document.deliverable_id], "legacy-markdown")
    await env.contacts.deliver(sent["delivery_id"])
    async with env.factory() as db:
        mirror = await db.get(ArtifactRecordRow, document.deliverable_id)
        outbox = await db.get(ChannelDeliveryOutboxRow, sent["delivery_id"])
        # Deliveries made before deliverables were native stored the Markdown copy.
        outbox.attachments_json = [
            {
                "artifact_id": document.deliverable_id,
                "filename": mirror.filename,
                "kind": "file",
                "mime_type": "text/markdown",
                "size_bytes": mirror.size_bytes,
            }
        ]
        await db.commit()
    href = (
        f"/api/v1/app-contacts/messages/{sent['delivery_id']}/attachments/{document.deliverable_id}"
    )
    async with _client(env) as client:
        assert (await client.get(href)).status_code == 200
    async with env.factory() as db:
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=RECIPIENT, expected_version=1, revoked=True),
        )
    async with _client(env) as client:
        assert (await client.get(href)).status_code == 404

    # A queued pre-upgrade delivery of that copy is refused like the deliverable itself.
    from cognis.core.artifact_inputs import authorize_outbound_artifact_refs

    queued = await _send(env, [], "legacy-markdown-queued")
    legacy_attachments = await authorize_outbound_artifact_refs(
        env.factory,
        [
            {
                "artifact_id": document.deliverable_id,
                "filename": mirror.filename,
                "kind": "file",
                "mime_type": "text/markdown",
                "size_bytes": mirror.size_bytes,
            }
        ],
        user_email=OWNER,
        conversation_id=CONVERSATION,
        agent_id=AGENT,
    )
    async with env.factory() as db:
        outbox = await db.get(ChannelDeliveryOutboxRow, queued["delivery_id"])
        outbox.attachments_json = legacy_attachments
        await db.commit()
    await _deliver_outbox(env, queued["delivery_id"])
    async with env.factory() as db:
        outbox = await db.get(ChannelDeliveryOutboxRow, queued["delivery_id"])
        assert outbox.status == "suppressed"
        assert not outbox.delivery_receipts_json
