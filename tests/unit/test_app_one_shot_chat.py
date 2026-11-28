from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import func, select

from cognis.channels.delivery import ChannelDeliveryService
from cognis.models.tool import ExecutorHandle
from cognis.store import queries
from cognis.store.models import AppChannelDeliveryRow, Conversation, ManagedChannelBinding
from cognis.tools.builtin.channels import build_channel_tool_handlers
from cognis.tools.registry import ToolExecutionContext
from tests.unit.test_app_contact import OWNER, RECIPIENT
from tests.unit.test_app_contact import contact_env as contact_env


@pytest.mark.parametrize("addressing", ["observed", "explicit"])
@pytest.mark.parametrize("shared", [False, True])
async def test_one_shot_publishes_all_attachments_once_and_reports_recipient_chat(
    contact_env, addressing, shared
):
    env = contact_env
    artifact_ids = [f"img_{uuid.uuid4().hex}" for _ in range(4)]
    async with env.factory() as db:
        if shared:
            await queries.create_agent_grant(
                db,
                agent_id="contact-agent",
                grantee_user_email=RECIPIENT,
                executor_scope="grantee_executor",
                granted_by=OWNER,
            )
        for index, artifact_id in enumerate(artifact_ids):
            await queries.create_artifact_record(
                db,
                artifact_id=artifact_id,
                namespace="one-shot-test",
                object_id=uuid.uuid4().hex,
                filename=f"design-{index}.png",
                owner_email=OWNER,
                purpose="attachment",
                kind="image",
                mime_type="image/png",
                size_bytes=3_000_000,
                status="attached",
                conversation_id=env.source.conversation_id,
            )
        await db.commit()
    context = ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="in_process"),
        runtime_metadata={
            "runtime_access": {
                "user_email": OWNER,
                "conversation_id": env.source.conversation_id,
                "agent_id": "contact-agent",
            }
        },
    )
    handlers = build_channel_tool_handlers(
        env.factory, application_secret="one-shot-test-signing-secret"
    )
    accounts = await handlers["list_channel_accounts"]({}, context)
    account_ref = next(
        account["account_ref"] for account in accounts if account["agent_id"] == "contact-agent"
    )
    targets = await handlers["search_channel_targets"](
        {"query": RECIPIENT, "account_ref": account_ref}, context
    )
    target_ref = targets["targets"][0]["target_ref"]
    arguments = {
        "content": "Čtyři návrhy koupelny.",
        "artifact_ids": artifact_ids,
        "idempotency_key": "four-designs",
        **(
            {"target_ref": target_ref}
            if addressing == "observed"
            else {
                "recipient": {
                    "channel_type": "web",
                    "address_kind": "cognis_user_email",
                    "address": RECIPIENT,
                    "account_ref": account_ref,
                }
            }
        ),
    }
    first = await handlers["send_channel_message"](arguments, context)
    assert isinstance(first, dict), first
    assert first["destination_mode"] == "unpublished"
    again = await handlers["send_channel_message"](arguments, context)
    assert again["delivery_id"] == first["delivery_id"]

    delivery = ChannelDeliveryService(
        session_factory=env.factory, event_bus=env.bus, channel_manager_ref=lambda: None
    )
    delivery.set_app_contact_service(env.service)
    await delivery.recover_pending_deliveries()
    await delivery.recover_pending_deliveries()
    await env.service.deliver(first["delivery_id"])
    view = await env.service.view(first["delivery_id"], RECIPIENT)
    expected_mode = "main_chat" if shared else "contact_chat"
    assert view.conversation_id
    assert view.main_conversation_id == (env.main.conversation_id if shared else None)
    assert not view.can_reply
    assert [
        (message.content, [item.artifact_id for item in message.attachments])
        for message in view.messages
    ] == [("Čtyři návrhy koupelny.", artifact_ids)]
    if shared:
        event = env.recorded[0][2][0]
        assert [item["artifact_id"] for item in event.data["attachments"]] == artifact_ids
        assert {item["app_delivery_id"] for item in event.data["attachments"]} == {
            first["delivery_id"]
        }
        assert "View attachments" not in event.data["content"]
        from cognis.core.attachment_utils import hydrate_attachment_refs

        hydrated = await hydrate_attachment_refs(
            env.factory, object(), event.data["attachments"], owner_email=RECIPIENT
        )
        assert [item["artifact_id"] for item in hydrated] == artifact_ids
        assert all(item["app_delivery_id"] == first["delivery_id"] for item in hydrated)
        assert all("url" not in item for item in hydrated)
        assert (
            await hydrate_attachment_refs(
                env.factory, object(), event.data["attachments"], owner_email="other@example.com"
            )
            == []
        )
    with pytest.raises(ValueError, match="no longer accepts replies"):
        await env.service.reply(first["delivery_id"], RECIPIENT, "Reply", "no-route")
    async with env.factory() as db:
        contact = await db.get(Conversation, view.conversation_id)
        assert contact.last_read_at is None
        assert contact.last_message_at is not None
        assert contact.active_session_id == (env.main.active_session_id if shared else None)
        grant = await queries.get_active_agent_grant(db, "contact-agent", RECIPIENT)
        assert (grant is not None) == shared
        assert await db.scalar(select(func.count()).select_from(AppChannelDeliveryRow)) == 1
        assert await db.scalar(select(func.count()).select_from(ManagedChannelBinding)) == 0

    result = await handlers["get_channel_delivery"]({"delivery_id": first["delivery_id"]}, context)
    assert result["status"] == "sent"
    assert result["destination_mode"] == expected_mode
    assert result["destination_conversation_id"] == view.conversation_id
    repeated = await handlers["send_channel_message"](arguments, context)
    assert repeated["destination_mode"] == expected_mode
    assert repeated["destination_conversation_id"] == view.conversation_id
    for filters in ({}, {"status": "sent"}):
        readback = await handlers["read_channel_messages"](
            {"target_ref": target_ref, **filters}, context
        )
        messages = json.loads(readback.output)["messages"]
        assert len(messages) == 1
        assert messages[0]["destination_mode"] == expected_mode
        assert messages[0]["destination_conversation_id"] == view.conversation_id
        assert [item["artifact_id"] for item in messages[0]["attachments"]] == artifact_ids
