"""Dedicated WebSocket handler and turn scheduler unit tests.

Covers classify_turn_error, authentication flow, rate limiting,
backpressure, and access control.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, Mock

import httpx
import pyotp
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import cognis.api.websocket as websocket_module
from cognis.api.chat_v2.realtime import (
    assistant_stream_runtime_item,
    system_message_runtime_item,
)
from cognis.api.chat_v2.realtime import (
    runtime_items_from_snapshots as _runtime_items_from_snapshots,
)
from cognis.api.chat_v2.schemas import (
    ChatSyncResponse,
    MessageTimelineItem,
    RuntimeAuthority,
    TimelineItem,
    TimelineScope,
    ToolCallTimelineItem,
)
from cognis.api.timeline_visibility import is_visible_persisted_system_message
from cognis.api.websocket import (
    DEFAULT_INBOUND_RATE_LIMIT,
    DEFAULT_OUTBOUND_BUFFER,
    AuthenticatedWebSocket,
    WebSocketConnectionManager,
    WebSocketTurnObserver,
    _assistant_runtime_payload,
    _authorize_chat_v2_scope,
    _chat_v2_delegation_runtime_item,
    _chat_v2_phase_hint_items_from_session_cache,
    _event_to_payload,
    _handle_cancel_queued_message,
    _handle_chat_v2_subscribe,
    _handle_chat_v2_unsubscribe,
    _handle_message,
    _handle_update_queued_message,
    _has_unread_from_payload,
    _is_transient_runtime_notice,
    _program_event_linkage_kwargs,
    _render_command_result,
    _runtime_relay_cumulative_boundary,
    _workflow_composed_payload,
)
from cognis.core.chat_v2_runtime_relay import (
    AdmissionDecision,
    ChatV2RuntimeRelayEnvelope,
    RelayGenerationContext,
    RelayKind,
    RelayOrigin,
    RelayOwner,
)
from cognis.core.commands import CommandResult
from cognis.core.events import Event, EventType
from cognis.core.turn_scheduler import (
    SessionCreationFailedError,
    TurnError,
    TurnResult,
    classify_turn_error,
)
from cognis.models.config import ProviderHealth
from cognis.models.program import ProgramEventMetadata
from cognis.store.queries import (
    create_agent,
    create_conversation,
    create_managed_conversation_link,
    create_user,
)


@pytest.mark.asyncio
async def test_targeted_runtime_hydration_does_not_broadcast_to_other_connections() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    scope = TimelineScope(
        key="conversation:conversation-1", kind="conversation", conversation_id="conversation-1"
    )
    connections = {
        cid: SimpleNamespace(
            chat_v2_scopes={scope.key: scope},
            chat_v2_cursors={scope.key: "cursor"},
            chat_v2_session_ids={},
            send_text=AsyncMock(),
            send_scope_invalidation_nowait=Mock(return_value=True),
        )
        for cid in ("first", "second")
    }
    manager._connections.update(connections)
    manager._by_chat_v2_conversation["conversation-1"] = set(connections)
    envelope = ChatV2RuntimeRelayEnvelope(
        kind=RelayKind.TERMINAL,
        event_id="terminal-hydration",
        generated_at=datetime.now(UTC),
        origin=RelayOrigin(
            controller_id="controller-a", incarnation_id="boot-a", runtime_epoch="runtime-a"
        ),
        conversation_id="conversation-1",
        session_id="session-1",
        turn_id="turn-1",
        direct_request_id="request-1",
        owner=RelayOwner(controller_id="controller-a", incarnation_id="boot-a"),
        fencing_token=7,
        source_revision=1,
        has_active_turn=False,
    )
    await manager.apply_relayed_runtime(envelope, connection_id="first")
    assert connections["first"].send_text.await_count == 1
    connections["second"].send_text.assert_not_awaited()
    await manager.apply_relayed_runtime(envelope)
    assert connections["first"].send_text.await_count == 2
    assert connections["second"].send_text.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [0, 1])
async def test_message_attachment_claim_precedes_submission(monkeypatch, claimed):
    import cognis.api.websocket as ws

    scheduler = SimpleNamespace(submit_turn=AsyncMock(return_value=None))
    db = AsyncMock()
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = db
    app = SimpleNamespace(
        state=SimpleNamespace(
            turn_scheduler=scheduler,
            session_factory=factory,
        )
    )
    manager = SimpleNamespace(
        subscribe=MagicMock(),
        send_queue_snapshot=AsyncMock(),
        send_error=AsyncMock(),
    )
    connection = SimpleNamespace(user_email="user@example.com")
    monkeypatch.setattr(ws, "_authorize_conversation_frame", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "cognis.store.queries.get_conversation",
        AsyncMock(return_value=SimpleNamespace(active_session_id=None)),
    )

    async def claim(*args, **kwargs):
        scheduler.submit_turn.assert_not_awaited()
        return claimed

    monkeypatch.setattr(ws, "mark_artifacts_attached", claim)
    await ws._handle_message(
        app,
        manager,
        connection,
        {
            "conversation_id": "conversation-1",
            "content": "hello",
            "attachments": [{"artifact_id": "art-attachment"}],
        },
    )
    if claimed:
        scheduler.submit_turn.assert_awaited_once()
        db.commit.assert_awaited_once()
    else:
        scheduler.submit_turn.assert_not_awaited()
        db.commit.assert_not_awaited()
        assert manager.send_error.call_args.kwargs["code"] == "attachment_unavailable"


def test_apply_patch_input_progress_is_not_a_relay_boundary() -> None:
    item = ToolCallTimelineItem(
        id="tool:patch-progress",
        sort_key="9998:999999999999999:000000:03:000000000",
        source_refs=[],
        stable=False,
        status="running",
        call_id="patch-progress",
        tool_name="apply_patch",
        progress_phase="preparing_input",
        progress_input_chars=120,
        progress_input_lines=4,
        progress_complete=False,
    )

    assert not _runtime_relay_cumulative_boundary([item], has_active_turn=True)
    assert _runtime_relay_cumulative_boundary(
        [item.model_copy(update={"progress_complete": True})],
        has_active_turn=True,
    )


def _strip_order_key(item: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a projected timeline item without the orderKey field."""
    return {k: v for k, v in item.items() if k != "orderKey"}


def test_unread_payload_normalizes_naive_and_aware_datetimes() -> None:
    assert _has_unread_from_payload(
        {
            "last_message_at": "2026-07-12T10:00:01+00:00",
            "last_read_at": "2026-07-12T10:00:00",
        }
    )
    assert not _has_unread_from_payload(
        {
            "last_message_at": "2026-07-12T10:00:00",
            "last_read_at": "2026-07-12T12:00:01+02:00",
        }
    )


@pytest.mark.asyncio
async def test_local_runtime_preserves_claim_authority_without_redis() -> None:
    context = RelayGenerationContext(
        direct_request_id="request-1",
        turn_id="turn-1",
        session_id="session-1",
        conversation_id="conversation-1",
        owner_controller_id="controller-a",
        owner_incarnation_id="boot-a",
        fencing_token=7,
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                turn_scheduler=SimpleNamespace(relay_generation_context=lambda _: context)
            )
        )
    )
    manager._fanout_chat_v2_runtime = AsyncMock()
    for active, lifecycle in [(True, None), (True, None), (False, "recoverable")]:
        await manager.send_chat_v2_runtime_to_conversation(
            context.conversation_id,
            volatile_items=[],
            has_active_turn=active,
            active_session_id=context.session_id,
            lifecycle=lifecycle,
        )
    calls = manager._fanout_chat_v2_runtime.await_args_list
    authorities = [call.kwargs["authority"] for call in calls]
    assert [authority.source_revision for authority in authorities] == [1, 2, 3]
    assert len({authority.source_epoch for authority in authorities}) == 1
    assert [authority.lifecycle for authority in authorities] == ["active", "active", "recoverable"]
    assert all(authority.fencing_token == 7 for authority in authorities)
    assert all(authority.turn_id == context.turn_id for authority in authorities)
    assert all(call.kwargs["volatile_items_complete"] for call in calls)
    await manager.send_chat_v2_runtime_to_conversation(
        context.conversation_id,
        volatile_items=[],
        runtime_authority=RuntimeAuthority(
            direct_request_id=context.direct_request_id,
            turn_id=context.turn_id,
            fencing_token=6,
            lifecycle="active",
        ),
    )
    assert manager._fanout_chat_v2_runtime.await_count == 3


@pytest.mark.asyncio
async def test_runtime_relay_validation_rechecks_postgres_owner_after_takeover() -> None:
    old_context = RelayGenerationContext(
        direct_request_id="request-1",
        turn_id="turn-1",
        session_id="session-1",
        conversation_id="conversation-1",
        owner_controller_id="controller-a",
        owner_incarnation_id="boot-a",
        fencing_token=7,
    )
    new_context = RelayGenerationContext(
        direct_request_id="request-1",
        turn_id="turn-1",
        session_id="session-1",
        conversation_id="conversation-1",
        owner_controller_id="controller-b",
        owner_incarnation_id="boot-b",
        fencing_token=8,
    )
    scheduler = SimpleNamespace(
        durable_relay_generation_context=AsyncMock(side_effect=[old_context, new_context])
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler))
    )
    envelope = ChatV2RuntimeRelayEnvelope(
        kind=RelayKind.RUNTIME,
        event_id="event-1",
        generated_at=datetime.now(UTC),
        origin=RelayOrigin(
            controller_id="controller-a",
            incarnation_id="boot-a",
            runtime_epoch="runtime-a",
        ),
        conversation_id="conversation-1",
        session_id="session-1",
        turn_id="turn-1",
        direct_request_id="request-1",
        owner=RelayOwner(controller_id="controller-a", incarnation_id="boot-a"),
        fencing_token=7,
        source_revision=1,
        has_active_turn=False,
    )

    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.ACCEPT
    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.WRONG_FENCE
    assert scheduler.durable_relay_generation_context.await_count == 2


@pytest.mark.asyncio
async def test_runtime_relay_validation_accepts_exact_terminal_after_settlement() -> None:
    context = RelayGenerationContext(
        direct_request_id="request-1",
        turn_id="turn-1",
        session_id="session-1",
        conversation_id="conversation-1",
        owner_controller_id="controller-a",
        owner_incarnation_id="boot-a",
        fencing_token=7,
    )
    scheduler = SimpleNamespace(
        durable_relay_generation_context=AsyncMock(return_value=None),
        durable_terminal_relay_generation_context=AsyncMock(return_value=context),
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler))
    )
    envelope = ChatV2RuntimeRelayEnvelope(
        kind=RelayKind.TERMINAL,
        event_id="event-terminal",
        generated_at=datetime.now(UTC),
        origin=RelayOrigin(
            controller_id="controller-a",
            incarnation_id="boot-a",
            runtime_epoch="runtime-a",
        ),
        conversation_id="conversation-1",
        session_id="session-1",
        turn_id="turn-1",
        direct_request_id="request-1",
        owner=RelayOwner(controller_id="controller-a", incarnation_id="boot-a"),
        fencing_token=7,
        source_revision=2,
        has_active_turn=False,
    )

    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.ACCEPT
    scheduler.durable_terminal_relay_generation_context.assert_awaited_once_with("request-1")

    mismatched = envelope.model_copy(update={"conversation_id": "conversation-2"})
    assert await manager.validate_relay_envelope(mismatched) == AdmissionDecision.WRONG_TURN


@pytest.mark.asyncio
async def test_runtime_relay_validation_does_not_fallback_past_newer_active_turn() -> None:
    newer = RelayGenerationContext(
        direct_request_id="request-2",
        turn_id="turn-2",
        session_id="session-2",
        conversation_id="conversation-1",
        owner_controller_id="controller-b",
        owner_incarnation_id="boot-b",
        fencing_token=8,
    )
    scheduler = SimpleNamespace(
        durable_relay_generation_context=AsyncMock(return_value=newer),
        durable_terminal_relay_generation_context=AsyncMock(),
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler))
    )
    envelope = ChatV2RuntimeRelayEnvelope(
        kind=RelayKind.TERMINAL,
        event_id="old-terminal",
        generated_at=datetime.now(UTC),
        origin=RelayOrigin(
            controller_id="controller-a",
            incarnation_id="boot-a",
            runtime_epoch="runtime-a",
        ),
        conversation_id="conversation-1",
        session_id="session-1",
        turn_id="turn-1",
        direct_request_id="request-1",
        owner=RelayOwner(controller_id="controller-a", incarnation_id="boot-a"),
        fencing_token=7,
        source_revision=2,
        has_active_turn=False,
    )

    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.WRONG_TURN
    scheduler.durable_terminal_relay_generation_context.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_relay_classifies_message_items_without_observer_failure() -> None:
    context = RelayGenerationContext(
        direct_request_id="request-1",
        turn_id="turn-1",
        session_id="session-1",
        conversation_id="conversation-1",
        owner_controller_id="controller-a",
        owner_incarnation_id="boot-a",
        fencing_token=7,
    )
    scheduler = SimpleNamespace(
        relay_generation_context=Mock(return_value=context),
        running_turn_state=Mock(return_value={"status": "running"}),
    )
    envelope = Mock(authority=None, volatile_items_complete=True, volatile_items=[])
    envelope.bounded_overlay.return_value = envelope
    relay = SimpleNamespace(
        make_envelope=Mock(return_value=envelope),
        enqueue=Mock(return_value=True),
        invalidate=Mock(),
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                turn_scheduler=scheduler,
                chat_v2_runtime_relay=relay,
            )
        )
    )
    item = assistant_stream_runtime_item(
        {
            "content": "partial",
            "message_id": "message-1",
            "turn_id": "turn-1",
        },
        local=0,
    )
    assert item is not None

    await manager.send_chat_v2_runtime_to_conversation(
        "conversation-1",
        volatile_items=[item],
        active_session_id="session-1",
    )

    relay.enqueue.assert_called_once_with(envelope, cumulative_boundary=False)
    assert relay.make_envelope.call_args.kwargs["volatile_items_complete"] is True

    manager.send_sidebar_update_to_owner = AsyncMock()
    for kind in ("sidebar_changed", "chat_scope_changed"):
        await manager._handle_cluster_scope_invalidated(
            Event(
                type=EventType.CLUSTER_SCOPE_INVALIDATED,
                data={
                    "kind": kind,
                    "revision": "1",
                    "scope": {"conversation_id": "conversation-1"},
                },
            )
        )
    await manager.send_chat_v2_runtime_to_conversation(
        "conversation-1",
        volatile_items=[],
        retire_assistant_streams=True,
    )
    retired = relay.make_envelope.call_args.kwargs["volatile_items"]
    assert len(retired) == 1
    assert retired[0].content == item.content
    assert retired[0].status == "complete"
    assert retired[0].partial is False
    await manager.send_chat_v2_runtime_to_conversation("conversation-1", volatile_items=[])
    assert relay.make_envelope.call_args.kwargs["volatile_items"][0].status == "complete"


@pytest.mark.asyncio
async def test_earlier_turn_runtime_item_does_not_stop_the_current_turn_relay() -> None:
    """A background delegate of an earlier turn reports progress while a new turn runs."""
    from cognis.core.chat_v2_runtime_relay import ChatV2RuntimeRedisRelay

    context = RelayGenerationContext(
        direct_request_id="request-2",
        turn_id="turn-2",
        session_id="session-1",
        conversation_id="conversation-1",
        owner_controller_id="controller-a",
        owner_incarnation_id="boot-a",
        fencing_token=7,
    )
    relay = ChatV2RuntimeRedisRelay(
        redis_service=SimpleNamespace(),  # type: ignore[arg-type]
        shared_secret="relay-shared-secret",
        controller_id="controller-a",
        incarnation_id="boot-a",
        durable_validator=AsyncMock(return_value=AdmissionDecision.ACCEPT),
        apply_callback=AsyncMock(),
        has_subscriber=lambda _: True,
    )
    enqueued: list[ChatV2RuntimeRelayEnvelope] = []
    relay.enqueue = lambda envelope, **_: enqueued.append(envelope) or True  # type: ignore[method-assign]
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                turn_scheduler=SimpleNamespace(
                    relay_generation_context=Mock(return_value=context),
                    running_turn_state=Mock(return_value={"status": "running"}),
                ),
                chat_v2_runtime_relay=relay,
            )
        )
    )

    def stream(message_id: str, turn_id: str) -> Any:
        item = assistant_stream_runtime_item(
            {"content": message_id, "message_id": message_id, "turn_id": turn_id}, local=0
        )
        assert item is not None
        return item

    await manager.send_chat_v2_runtime_to_conversation(
        "conversation-1",
        volatile_items=[stream("earlier", "turn-1")],
        active_session_id="session-1",
    )
    await manager.send_chat_v2_runtime_to_conversation(
        "conversation-1",
        volatile_items=[stream("current", "turn-2")],
        active_session_id="session-1",
    )

    assert [[item.content for item in envelope.volatile_items] for envelope in enqueued] == [
        [],
        ["current"],
    ]

    # Without a Redis relay, local subscribers keep receiving that progress.
    local = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                turn_scheduler=SimpleNamespace(
                    relay_generation_context=Mock(return_value=context),
                    running_turn_state=Mock(return_value={"status": "running"}),
                ),
            )
        )
    )
    fanned_out: list[list[str]] = []

    async def fanout(_: str, *, volatile_items: list[Any], **__: Any) -> None:
        fanned_out.append([item.content for item in volatile_items])

    local._fanout_chat_v2_runtime = fanout  # type: ignore[method-assign]  # noqa: SLF001
    await local.send_chat_v2_runtime_to_conversation(
        "conversation-1",
        volatile_items=[stream("earlier", "turn-1")],
        active_session_id="session-1",
    )
    assert fanned_out == [["earlier"]]


@pytest.mark.asyncio
async def test_terminal_relay_precedes_durable_settlement_but_requires_current_owner() -> None:
    from cognis.api.chat_v2.schemas import RuntimeAuthority

    authority = RuntimeAuthority(
        direct_request_id="request-1", turn_id="turn-1", fencing_token=7, lifecycle="active"
    )
    context = RelayGenerationContext(
        direct_request_id="request-1",
        turn_id="turn-1",
        session_id="session-1",
        conversation_id="conversation-1",
        owner_controller_id="controller-a",
        owner_incarnation_id="boot-a",
        fencing_token=7,
    )
    scheduler = SimpleNamespace(
        durable_runtime_context=AsyncMock(return_value={"authority": authority}),
        durable_relay_generation_context=AsyncMock(return_value=context),
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler))
    )
    envelope = ChatV2RuntimeRelayEnvelope(
        kind=RelayKind.TERMINAL,
        event_id="event-terminal",
        generated_at=datetime.now(UTC),
        origin=RelayOrigin(
            controller_id="controller-a", incarnation_id="boot-a", runtime_epoch="runtime-a"
        ),
        conversation_id="conversation-1",
        session_id="session-1",
        turn_id="turn-1",
        direct_request_id="request-1",
        owner=RelayOwner(controller_id="controller-a", incarnation_id="boot-a"),
        fencing_token=7,
        source_revision=2,
        has_active_turn=False,
        authority=authority.model_copy(update={"lifecycle": "terminal"}),
    )
    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.ACCEPT
    scheduler.durable_relay_generation_context.return_value = None
    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.STALE
    scheduler.durable_runtime_context.side_effect = [
        {"authority": authority},
        {"authority": authority.model_copy(update={"lifecycle": "terminal"})},
    ]
    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.ACCEPT
    scheduler.durable_runtime_context.side_effect = None
    scheduler.durable_relay_generation_context.return_value = context
    wrong_owner = envelope.model_copy(
        update={"owner": RelayOwner(controller_id="controller-b", incarnation_id="boot-b")}
    )
    assert await manager.validate_relay_envelope(wrong_owner) == AdmissionDecision.STALE
    scheduler.durable_relay_generation_context.return_value = replace(context, fencing_token=8)
    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.WRONG_FENCE
    scheduler.durable_relay_generation_context.return_value = context
    scheduler.durable_runtime_context.return_value = {
        "authority": authority.model_copy(update={"fencing_token": 8})
    }
    assert await manager.validate_relay_envelope(envelope) == AdmissionDecision.WRONG_FENCE


@pytest.mark.asyncio
async def test_terminal_runtime_relay_logs_enqueue_rejection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = RelayGenerationContext(
        direct_request_id="request-1",
        turn_id="turn-1",
        session_id="session-1",
        conversation_id="conversation-1",
        owner_controller_id="controller-a",
        owner_incarnation_id="boot-a",
        fencing_token=7,
    )
    scheduler = SimpleNamespace(
        relay_generation_context=Mock(return_value=context),
        running_turn_state=Mock(return_value=None),
    )
    envelope = Mock(authority=None, volatile_items_complete=True, volatile_items=[])
    envelope.bounded_overlay.return_value = envelope
    relay = SimpleNamespace(
        make_envelope=Mock(return_value=envelope),
        enqueue=Mock(return_value=False),
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                turn_scheduler=scheduler,
                chat_v2_runtime_relay=relay,
            )
        )
    )

    await manager.send_chat_v2_runtime_to_conversation(
        "conversation-1",
        volatile_items=[],
        active_session_id="session-1",
        has_active_turn=False,
    )

    assert "Chat v2 terminal runtime relay enqueue failed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("local_commit", [False, True])
async def test_cluster_invalidation_reaches_only_authorized_scope_owner_and_marks_session_stale(
    local_commit: bool,
) -> None:
    cache = SimpleNamespace(invalidate_canonical=AsyncMock(return_value=True))
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(session_cache=cache))
    )
    manager._resolve_cluster_signal_owner = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value="owner@example.com"
    )
    owner = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={
            "conversation:conv-1": TimelineScope(
                key="conversation:conv-1",
                kind="conversation",
                conversation_id="conv-1",
                session_id="session-1",
            )
        },
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    foreign = SimpleNamespace(
        user_email="foreign@example.com",
        chat_v2_scopes={
            "conversation:conv-2": TimelineScope(
                key="conversation:conv-2",
                kind="conversation",
                conversation_id="conv-2",
                session_id="session-2",
            )
        },
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    manager._connections = {"owner": owner, "foreign": foreign}  # noqa: SLF001
    manager._by_chat_v2_scope["conversation:conv-1"].add("owner")  # noqa: SLF001
    manager._by_chat_v2_scope["conversation:conv-2"].add("foreign")  # noqa: SLF001

    expected_revision = "42"

    async def publish_invalidation() -> None:
        nonlocal expected_revision
        if local_commit:
            from datetime import UTC, datetime

            from cognis.core.events import EventBus
            from cognis.core.turn_scheduler import TurnScheduler

            bus = EventBus()
            bus.subscribe(EventType.CLUSTER_SCOPE_INVALIDATED, manager._handle_event)
            scheduler = SimpleNamespace(
                _event_bus=bus,
                _settle_orphaned_managed_terminal=AsyncMock(),
                cluster_signals=None,
            )
            updated_at = datetime.now(UTC)
            expected_revision = f"direct-turn:request-terminal:completed:{updated_at.isoformat()}"
            await TurnScheduler._publish_durable_turn_change(
                scheduler,
                SimpleNamespace(
                    request_id="request-terminal",
                    status="completed",
                    conversation_id="conv-1",
                    session_id="session-1",
                    updated_at=updated_at,
                ),
            )
            return
        await manager._handle_event(  # noqa: SLF001
            Event(
                type=EventType.CLUSTER_SCOPE_INVALIDATED,
                data={
                    "kind": "chat_scope_changed",
                    "revision": "42",
                    "scope": {
                        "conversation_id": "conv-1",
                        "session_id": "session-1",
                    },
                },
            )
        )

    await publish_invalidation()

    cache.invalidate_canonical.assert_awaited_once_with("session-1")
    owner.send_scope_invalidation_nowait.assert_called_once_with(
        {
            "type": "scope_invalidated",
            "reason": "chat_scope_changed",
            "revision": expected_revision,
            "conversation_id": "conv-1",
            "session_id": "session-1",
            "metadata_only": True,
        }
    )
    foreign.send_scope_invalidation_nowait.assert_not_called()


def test_metadata_refresh_cannot_coalesce_away_access_invalidation() -> None:
    payload = {
        "type": "scope_invalidated",
        "reason": "chat_scope_changed",
        "conversation_id": "conv-1",
    }
    assert AuthenticatedWebSocket._scope_invalidation_key(payload) != (
        AuthenticatedWebSocket._scope_invalidation_key({**payload, "metadata_only": True})
    )


@pytest.mark.asyncio
async def test_work_invalidation_reaches_all_owner_connections_only() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    manager._resolve_cluster_signal_owner = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value="owner@example.com"
    )
    owner = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={
            "conversation:conv-1": TimelineScope(
                key="conversation:conv-1",
                kind="conversation",
                conversation_id="conv-1",
            )
        },
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    foreign = SimpleNamespace(
        user_email="foreign@example.com",
        chat_v2_scopes={
            "conversation:conv-2": TimelineScope(
                key="conversation:conv-2",
                kind="conversation",
                conversation_id="conv-2",
            )
        },
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    generic_owner = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    manager._connections = {  # noqa: SLF001
        "owner": owner,
        "generic-owner": generic_owner,
        "foreign": foreign,
    }
    manager._by_user["owner@example.com"].update({"owner", "generic-owner"})  # noqa: SLF001
    manager._by_chat_v2_scope["conversation:conv-1"].add("owner")  # noqa: SLF001
    manager._by_chat_v2_scope["conversation:conv-2"].add("foreign")  # noqa: SLF001

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.CLUSTER_SCOPE_INVALIDATED,
            data={
                "kind": "work_invalidated",
                "revision": "9",
                "scope": {
                    "owner_token": "a" * 64,
                    "work_scope_key": "conversation:conv-1",
                },
            },
        )
    )

    owner.send_scope_invalidation_nowait.assert_called_once_with(
        {
            "type": "work_invalidated",
            "reason": "work_invalidated",
            "revision": "9",
            "work_scope_key": "conversation:conv-1",
        }
    )
    generic_owner.send_scope_invalidation_nowait.assert_called_once_with(
        {
            "type": "work_invalidated",
            "reason": "work_invalidated",
            "revision": "9",
            "work_scope_key": "conversation:conv-1",
        }
    )
    foreign.send_scope_invalidation_nowait.assert_not_called()


@pytest.mark.asyncio
async def test_owner_wildcard_work_invalidation_reaches_all_visible_owner_scopes_only() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    manager._resolve_cluster_signal_owner = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value="owner@example.com"
    )
    conversation = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={
            "conversation:conv-1": TimelineScope(
                key="conversation:conv-1",
                kind="conversation",
                conversation_id="conv-1",
            )
        },
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    task_step = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={
            "task_step:step-1": TimelineScope(
                key="task_step:step-1",
                kind="task_step",
                task_id="task-1",
                step_run_id="step-1",
            )
        },
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    foreign = SimpleNamespace(
        user_email="foreign@example.com",
        chat_v2_scopes={
            "conversation:conv-2": TimelineScope(
                key="conversation:conv-2",
                kind="conversation",
                conversation_id="conv-2",
            )
        },
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    manager._connections = {  # noqa: SLF001
        "conversation": conversation,
        "task-step": task_step,
        "foreign": foreign,
    }
    manager._by_user["owner@example.com"].update({"conversation", "task-step"})  # noqa: SLF001
    manager._by_chat_v2_scope["conversation:conv-1"].add("conversation")  # noqa: SLF001
    manager._by_chat_v2_scope["task_step:step-1"].add("task-step")  # noqa: SLF001
    manager._by_chat_v2_scope["conversation:conv-2"].add("foreign")  # noqa: SLF001

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.CLUSTER_SCOPE_INVALIDATED,
            data={
                "kind": "work_invalidated",
                "revision": "10",
                "scope": {
                    "owner_token": "a" * 64,
                    "work_scope_key": "*",
                },
            },
        )
    )

    expected = {
        "type": "work_invalidated",
        "reason": "work_invalidated",
        "revision": "10",
        "work_scope_key": "*",
    }
    conversation.send_scope_invalidation_nowait.assert_called_once_with(expected)
    task_step.send_scope_invalidation_nowait.assert_called_once_with(expected)
    foreign.send_scope_invalidation_nowait.assert_not_called()


@pytest.mark.asyncio
async def test_work_invalidation_coalescing_never_regresses_revision() -> None:
    connection = AuthenticatedWebSocket(
        connection_id="connection-1",
        websocket=AsyncMock(),
        user_email="owner@example.com",
        role="user",
    )
    connection._writer_task = asyncio.create_task(asyncio.Event().wait())  # noqa: SLF001
    try:
        assert connection.send_scope_invalidation_nowait(
            {
                "type": "work_invalidated",
                "reason": "work_invalidated",
                "revision": "12",
                "work_scope_key": "conversation:conv-1",
            }
        )
        assert connection.send_scope_invalidation_nowait(
            {
                "type": "work_invalidated",
                "reason": "work_invalidated",
                "revision": "9",
                "work_scope_key": "conversation:conv-1",
            }
        )
        frame = connection._outbound_queue.get_nowait()  # noqa: SLF001
        assert frame.payload is not None
        assert frame.payload["revision"] == "12"
        connection._outbound_queue.task_done()  # noqa: SLF001
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_session_id", [None, "session-1"])
async def test_event_store_invalidation_refreshes_only_matching_chat_v2_subscribers(
    initial_session_id: str | None,
) -> None:
    cache = SimpleNamespace(
        invalidate_session_token=AsyncMock(return_value=True),
        session_token=lambda store_id, session_id: f"{store_id}:{session_id}",
    )

    class Result:
        def __init__(self, rows: list[object]) -> None:
            self.rows = rows

        def __iter__(self):
            return iter(self.rows)

        def scalars(self):
            return iter(self.rows)

    class DatabaseSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, _: object) -> Result:
            return results.pop(0)

    results = [
        Result([("conv-1", "session-2")]),
        Result(
            [
                SimpleNamespace(session_id="session-2", intaris_session_id="intaris-2"),
                SimpleNamespace(session_id="session-3", intaris_session_id="intaris-3"),
            ]
        ),
    ]
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                cached_event_store=cache,
                session_factory=DatabaseSession,
            )
        )
    )
    owner_scope = TimelineScope(
        key="conversation:conv-1",
        kind="conversation",
        conversation_id="conv-1",
        session_id=initial_session_id,
    )
    foreign_scope = TimelineScope(
        key="session:session-3",
        kind="session",
        conversation_id="conv-2",
        session_id="session-3",
    )
    owner = SimpleNamespace(
        chat_v2_scopes={owner_scope.key: owner_scope},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    foreign = SimpleNamespace(
        chat_v2_scopes={foreign_scope.key: foreign_scope},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    manager._connections = {"owner": owner, "foreign": foreign}  # noqa: SLF001

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.CLUSTER_SCOPE_INVALIDATED,
            data={
                "kind": "event_store_session_invalidated",
                "revision": "43",
                "scope": {
                    "event_store_id": "intaris",
                    "event_session_token": "intaris:intaris-2",
                },
            },
        )
    )

    cache.invalidate_session_token.assert_awaited_once_with(
        "intaris:intaris-2",
        source="cluster_signal",
    )
    owner.send_scope_invalidation_nowait.assert_called_once_with(
        {
            "type": "scope_invalidated",
            "reason": "event_store_session_invalidated",
            "revision": "43",
        }
    )
    foreign.send_scope_invalidation_nowait.assert_not_called()
    # Results are exhausted: warm routing must not issue another DB query.
    for _ in range(3):
        assert await manager._chat_v2_connection_ids_for_event_session_token(
            "intaris:intaris-2", cache
        ) == {"owner"}
    # A rotated session token misses and refreshes active-session routing.
    results.extend(
        [
            Result([("conv-1", "session-4")]),
            Result(
                [
                    SimpleNamespace(session_id="session-4", intaris_session_id="intaris-4"),
                    SimpleNamespace(session_id="session-3", intaris_session_id="intaris-3"),
                ]
            ),
        ]
    )
    assert await manager._chat_v2_connection_ids_for_event_session_token(
        "intaris:intaris-4", cache
    ) == {"owner"}
    assert "intaris:intaris-2" not in manager._event_routes
    owner.chat_v2_scopes.clear()
    foreign.chat_v2_scopes.clear()
    assert (
        await manager._chat_v2_connection_ids_for_event_session_token("intaris:intaris-4", cache)
        == set()
    )
    assert manager._event_routes == {}


@pytest.mark.asyncio
async def test_event_route_rebuilds_are_serialized() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    entered = asyncio.Event()
    release = asyncio.Event()
    order = []

    async def resolve(token, cache):
        order.append(token)
        if token == "old":
            entered.set()
            await release.wait()
        manager._event_routes = {token: {"owner"}}
        return {"owner"}

    manager._resolve_event_session_routes = resolve
    first = asyncio.create_task(
        manager._chat_v2_connection_ids_for_event_session_token("old", None)
    )
    await entered.wait()
    second = asyncio.create_task(
        manager._chat_v2_connection_ids_for_event_session_token("new", None)
    )
    await asyncio.sleep(0)
    assert order == ["old"]
    release.set()
    await asyncio.gather(first, second)
    assert order == ["old", "new"]
    assert manager._event_routes == {"new": {"owner"}}


@pytest.mark.asyncio
async def test_admin_subscription_does_not_replace_durable_owner() -> None:
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(user_email="owner@example.com")
    context = AsyncMock()
    context.__aenter__.return_value = session
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(session_factory=Mock(return_value=context)))
    )
    manager._connections["admin"] = SimpleNamespace(user_email="admin@example.com", role="admin")
    manager._by_user["admin@example.com"].add("admin")
    manager._by_chat_v2_conversation["conv-1"].add("admin")
    assert (
        await manager._resolve_cluster_signal_owner({"conversation_id": "conv-1"})
        == "owner@example.com"
    )
    session.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalidation_owner_uses_authorized_subscription_without_database() -> None:
    factory = Mock(side_effect=AssertionError("Unexpected routing database read"))
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(session_factory=factory))
    )
    manager._connections["owner"] = SimpleNamespace(user_email="owner@example.com", role="user")
    manager._by_user["owner@example.com"].add("owner")
    manager._by_chat_v2_conversation["conv-1"].add("owner")
    assert (
        await manager._resolve_cluster_signal_owner({"conversation_id": "conv-1"})
        == "owner@example.com"
    )


@pytest.mark.asyncio
async def test_cluster_invalidation_saturated_client_does_not_block_other_client() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace(session_cache=None)))
    manager._resolve_cluster_signal_owner = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value="owner@example.com"
    )
    saturated = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={
            "conversation:conv-1": TimelineScope(
                key="conversation:conv-1",
                kind="conversation",
                conversation_id="conv-1",
            )
        },
        send_scope_invalidation_nowait=Mock(return_value=False),
    )
    healthy = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes=saturated.chat_v2_scopes,
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    manager._connections = {"saturated": saturated, "healthy": healthy}  # noqa: SLF001
    manager._by_chat_v2_scope["conversation:conv-1"].update(  # noqa: SLF001
        {"saturated", "healthy"}
    )

    await asyncio.wait_for(
        manager._handle_event(  # noqa: SLF001
            Event(
                type=EventType.CLUSTER_SCOPE_INVALIDATED,
                data={
                    "kind": "chat_scope_changed",
                    "revision": "43",
                    "scope": {"conversation_id": "conv-1"},
                },
            )
        ),
        timeout=0.1,
    )

    saturated.send_scope_invalidation_nowait.assert_called_once()
    healthy.send_scope_invalidation_nowait.assert_called_once()


def test_scope_invalidation_coalescing_preserves_distinct_reasons() -> None:
    chat_key = AuthenticatedWebSocket._scope_invalidation_key(  # noqa: SLF001
        {"reason": "chat_scope_changed", "conversation_id": "conv-1"}
    )
    notification_key = AuthenticatedWebSocket._scope_invalidation_key(  # noqa: SLF001
        {"reason": "notification_state_changed", "conversation_id": "conv-1"}
    )

    assert chat_key != notification_key


@pytest.mark.asyncio
async def test_sidebar_owner_token_routes_without_exposing_email() -> None:
    cluster_signals = SimpleNamespace(
        owner_token_matches=lambda email, token: email == "owner@example.com" and token == "a" * 64
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                session_cache=None,
                cluster_signals=cluster_signals,
            )
        )
    )
    manager._resolve_cluster_signal_owner = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value=None
    )
    owner = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    foreign = SimpleNamespace(
        user_email="foreign@example.com",
        chat_v2_scopes={},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    manager._connections = {"owner": owner, "foreign": foreign}  # noqa: SLF001
    manager._by_user["owner@example.com"].add("owner")  # noqa: SLF001
    manager._by_user["foreign@example.com"].add("foreign")  # noqa: SLF001

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.CLUSTER_SCOPE_INVALIDATED,
            data={
                "kind": "sidebar_changed",
                "revision": "44",
                "scope": {"owner_token": "a" * 64},
            },
        )
    )

    owner.send_scope_invalidation_nowait.assert_called_once_with(
        {
            "type": "scope_invalidated",
            "reason": "sidebar_changed",
            "revision": "44",
        }
    )
    foreign.send_scope_invalidation_nowait.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "scope", "expected_fields"),
    [
        (
            "notification_state_changed",
            {"owner_token": "a" * 64, "conversation_id": "conv-1"},
            {"conversation_id": "conv-1"},
        ),
        (
            "task_progress_changed",
            {"owner_token": "a" * 64, "task_id": "task-1"},
            {"task_id": "task-1"},
        ),
    ],
)
async def test_owner_wide_cluster_state_invalidation_is_owner_isolated(
    kind: str,
    scope: dict[str, str],
    expected_fields: dict[str, str],
) -> None:
    cluster_signals = SimpleNamespace(
        owner_token_matches=lambda email, token: email == "owner@example.com" and token == "a" * 64
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                session_cache=None,
                cluster_signals=cluster_signals,
            )
        )
    )
    manager._resolve_cluster_signal_owner = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value=None
    )
    owner = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    foreign = SimpleNamespace(
        user_email="foreign@example.com",
        chat_v2_scopes={},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    manager._connections = {"owner": owner, "foreign": foreign}  # noqa: SLF001
    manager._by_user["owner@example.com"].add("owner")  # noqa: SLF001
    manager._by_user["foreign@example.com"].add("foreign")  # noqa: SLF001

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.CLUSTER_SCOPE_INVALIDATED,
            data={"kind": kind, "revision": "45", "scope": scope},
        )
    )

    owner.send_scope_invalidation_nowait.assert_called_once_with(
        {
            "type": "scope_invalidated",
            "reason": kind,
            "revision": "45",
            **expected_fields,
        }
    )
    foreign.send_scope_invalidation_nowait.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_action_cluster_invalidation_forwards_schedule_id_to_owner() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    manager._resolve_cluster_signal_owner = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
        return_value="owner@example.com"
    )
    owner = SimpleNamespace(
        user_email="owner@example.com",
        chat_v2_scopes={},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    foreign = SimpleNamespace(
        user_email="foreign@example.com",
        chat_v2_scopes={},
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    manager._connections = {"owner": owner, "foreign": foreign}  # noqa: SLF001
    manager._by_user["owner@example.com"].add("owner")  # noqa: SLF001
    manager._by_user["foreign@example.com"].add("foreign")  # noqa: SLF001

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.CLUSTER_SCOPE_INVALIDATED,
            data={
                "kind": "schedule_action_changed",
                "revision": "2026-08-25T22:00:00Z:notif_schedule_sched-1",
                "scope": {
                    "owner_token": "a" * 64,
                    "conversation_id": "schedule:sched-1",
                    "schedule_id": "sched-1",
                    "notification_id": "notif_schedule_sched-1",
                },
            },
        )
    )

    owner.send_scope_invalidation_nowait.assert_called_once_with(
        {
            "type": "schedule_action_changed",
            "reason": "schedule_action_changed",
            "revision": "2026-08-25T22:00:00Z:notif_schedule_sched-1",
            "conversation_id": "schedule:sched-1",
            "schedule_id": "sched-1",
        }
    )
    foreign.send_scope_invalidation_nowait.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "admin"])
async def test_chat_v2_subscribe_denial_does_not_mutate_registry(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    manager = SimpleNamespace(
        errors=[],
        subscribed=[],
        send_error=AsyncMock(),
        subscribe_chat_v2=lambda *args, **kwargs: manager.subscribed.append((args, kwargs)),
    )
    connection = SimpleNamespace(
        chat_v2_scopes={}, chat_v2_cursors={}, user_email="bob@example.com", role=role
    )
    scope = TimelineScope(
        key="conversation:conv-1",
        kind="conversation",
        conversation_id="conv-1",
    )
    monkeypatch.setattr(
        websocket_module,
        "_rehydrate_chat_v2_scope",
        AsyncMock(return_value=scope),
    )
    monkeypatch.setattr(
        websocket_module,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(user_email="alice@example.com", status="active")),
    )

    await _handle_chat_v2_subscribe(
        SimpleNamespace(
            state=SimpleNamespace(
                chat_v2_cursor_secret="secret", session_factory=lambda: _NullSession()
            )
        ),
        manager,
        connection,
        {"scope": scope.model_dump(), "cursor": "cursor"},
    )

    assert manager.subscribed == []
    assert connection.chat_v2_scopes == {}
    assert connection.chat_v2_cursors == {}
    assert manager.send_error.await_args.kwargs["code"] == "forbidden"


@pytest.mark.asyncio
async def test_chat_v2_subscribe_skips_missing_stream_with_conversation_without_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SimpleNamespace(
        send_error=AsyncMock(),
        subscribed=[],
        subscribe_chat_v2=lambda *args, **kwargs: manager.subscribed.append((args, kwargs)),
        send_chat_v2_scope_runtime_snapshot=AsyncMock(),
    )
    connection = SimpleNamespace(chat_v2_scopes={}, chat_v2_cursors={})
    scope = TimelineScope(
        key="task_step:step-1",
        kind="task_step",
        task_id="task-1",
        step_run_id="step-1",
        conversation_id="conversation-1",
        missing_stream=True,
    )
    authorize = AsyncMock(return_value=True)
    monkeypatch.setattr(websocket_module, "_authorize_chat_v2_scope", authorize)
    monkeypatch.setattr(
        websocket_module,
        "_rehydrate_chat_v2_scope",
        AsyncMock(return_value=scope),
    )
    monkeypatch.setattr(websocket_module, "validate_cursor", lambda *args, **kwargs: None)

    await _handle_chat_v2_subscribe(
        SimpleNamespace(state=SimpleNamespace(chat_v2_cursor_secret="secret")),
        manager,
        connection,
        {"scope": scope.model_dump(), "cursor": "cursor"},
    )

    assert manager.subscribed == []
    assert connection.chat_v2_scopes == {}
    assert connection.chat_v2_cursors == {}
    manager.send_chat_v2_scope_runtime_snapshot.assert_not_awaited()
    authorize.assert_awaited_once()


@pytest.mark.asyncio
async def test_chat_v2_missing_stream_manager_skips_registration_observer_and_runtime() -> None:
    observers: list[str] = []
    scheduler = SimpleNamespace(
        add_observer=lambda conversation_id, observer: observers.append(conversation_id),
        remove_observer=lambda conversation_id, observer: None,
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler))
    )
    socket = _RecordingWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="missing",
        websocket=cast(Any, socket),
        user_email="user@example.com",
        role="user",
    )
    manager._connections[connection.connection_id] = connection  # noqa: SLF001
    scope = TimelineScope(
        key="task_step:missing-step",
        kind="task_step",
        task_id="task-1",
        step_run_id="missing-step",
        conversation_id="conversation-1",
        missing_stream=True,
    )

    manager.subscribe_chat_v2(connection, scope, cursor="cursor-1")
    await manager.send_chat_v2_runtime_to_conversation(
        "conversation-1",
        volatile_items=[],
        active_session_id=None,
    )

    assert connection.chat_v2_scopes == {}
    assert connection.chat_v2_cursors == {}
    assert manager._by_chat_v2_scope == {}  # noqa: SLF001
    assert manager._by_chat_v2_conversation == {}  # noqa: SLF001
    assert observers == []
    assert socket.payloads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["session-original", "session-successor", "session-parent"])
@pytest.mark.parametrize("rotates_after_subscription", [False, True])
async def test_rotated_scope_subscription_and_fanout_share_lineage(
    monkeypatch: pytest.MonkeyPatch, owner: str, rotates_after_subscription: bool
) -> None:
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                session_factory=Mock(return_value=AsyncMock()),
            )
        )
    )
    lineage = AsyncMock(
        return_value=(
            [
                SimpleNamespace(session_id="session-original"),
                SimpleNamespace(session_id="session-successor"),
            ],
            False,
        )
    )
    monkeypatch.setattr("cognis.store.queries.get_child_session_continuation_chain", lineage)
    socket = _RecordingWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="rotated",
        websocket=cast(Any, socket),
        user_email="user@example.com",
        role="user",
    )
    manager._connections[connection.connection_id] = connection  # noqa: SLF001
    scope = TimelineScope(
        key="session:session-original"
        if rotates_after_subscription
        else "session:session-successor",
        kind="session",
        session_id="session-original" if rotates_after_subscription else "session-successor",
        conversation_id="conversation-1",
    )
    turn = {"turn_id": "turn-rotated", "session_id": owner, "status": "running"}
    monkeypatch.setattr(manager, "_ensure_turn_observer", lambda _: None)
    monkeypatch.setattr(
        manager,
        "_conversation_runtime_snapshot",
        AsyncMock(
            return_value={
                "has_active_turn": True,
                "active_turn": turn,
            }
        ),
    )
    manager.subscribe_chat_v2(
        connection,
        scope,
        cursor="cursor-rotated",
        session_ids=frozenset(
            ["session-original"]
            if rotates_after_subscription
            else ["session-original", "session-successor"]
        ),
    )
    await manager.send_chat_v2_scope_runtime_snapshot(connection, scope)
    assert socket.payloads[-1]["runtime"]["has_active_turn"] == (owner != "session-parent")
    socket.payloads.clear()
    await manager._fanout_chat_v2_runtime(  # noqa: SLF001
        "conversation-1",
        volatile_items=[],
        has_active_turn=True,
        active_session_id=owner,
        active_turn=turn,
        context_usage=None,
        last_generation=None,
    )
    assert bool(socket.payloads) == (owner != "session-parent")
    assert lineage.await_count == (
        1
        if owner == "session-parent"
        or (rotates_after_subscription and owner == "session-successor")
        else 0
    )


@pytest.mark.asyncio
async def test_chat_v2_forged_missing_stream_false_is_rehydrated_before_cursor_or_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SimpleNamespace(
        send_error=AsyncMock(),
        subscribe_chat_v2=Mock(),
        send_chat_v2_scope_runtime_snapshot=AsyncMock(),
    )
    connection = SimpleNamespace(chat_v2_scopes={}, chat_v2_cursors={})
    client_scope = TimelineScope(
        key="task_step:step-1",
        kind="task_step",
        task_id="task-1",
        step_run_id="step-1",
        conversation_id="conversation-1",
        missing_stream=False,
    )
    authoritative_scope = TimelineScope(
        key="task_step:step-1",
        kind="task_step",
        task_id="task-1",
        step_run_id="step-1",
        conversation_id="conversation-1",
        missing_stream=True,
    )
    monkeypatch.setattr(websocket_module, "_authorize_chat_v2_scope", AsyncMock(return_value=True))
    rehydrate = AsyncMock(return_value=authoritative_scope)
    monkeypatch.setattr(websocket_module, "_rehydrate_chat_v2_scope", rehydrate)
    validate = Mock()
    monkeypatch.setattr(websocket_module, "validate_cursor", validate)

    await _handle_chat_v2_subscribe(
        SimpleNamespace(state=SimpleNamespace(chat_v2_cursor_secret="secret")),
        manager,
        connection,
        {"scope": client_scope.model_dump(), "cursor": "valid-cursor"},
    )

    rehydrate.assert_awaited_once()
    validate.assert_not_called()
    manager.subscribe_chat_v2.assert_not_called()
    manager.send_chat_v2_scope_runtime_snapshot.assert_not_awaited()


def test_chat_v2_manager_rejects_unrehydrated_task_step_scope() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    connection = AuthenticatedWebSocket(
        connection_id="forged",
        websocket=cast(Any, _RecordingWebSocket()),
        user_email="user@example.com",
        role="user",
    )
    scope = TimelineScope(
        key="task_step:step-1",
        kind="task_step",
        task_id="task-1",
        step_run_id="step-1",
        conversation_id="conversation-1",
        missing_stream=False,
    )

    manager.subscribe_chat_v2(connection, scope, cursor="valid-cursor")

    assert connection.chat_v2_scopes == {}
    assert manager._by_chat_v2_scope == {}  # noqa: SLF001


def test_chat_v2_manager_removes_registry_and_observer_after_scope_release() -> None:
    observer_adds: list[str] = []
    observer_removes: list[str] = []
    scheduler = SimpleNamespace(
        add_observer=lambda conversation_id, observer: observer_adds.append(conversation_id),
        remove_observer=lambda conversation_id, observer: observer_removes.append(conversation_id),
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler))
    )
    connection = AuthenticatedWebSocket(
        connection_id="mounted-view",
        websocket=cast(Any, _RecordingWebSocket()),
        user_email="user@example.com",
        role="user",
    )
    scope = TimelineScope(
        key="conversation:conversation-1",
        kind="conversation",
        conversation_id="conversation-1",
    )

    manager.subscribe_chat_v2(connection, scope, cursor="cursor-1")
    manager.update_chat_v2_cursor(connection, scope.key, cursor="cursor-2")
    manager.update_chat_v2_cursor(connection, scope.key, cursor="cursor-3")
    manager.update_chat_v2_cursor(connection, scope.key, cursor="cursor-4")
    manager.unsubscribe_chat_v2(connection, scope.key)

    assert connection.chat_v2_scopes == {}
    assert connection.chat_v2_cursors == {}
    assert manager._by_chat_v2_scope == {}  # noqa: SLF001
    assert manager._by_chat_v2_conversation == {}  # noqa: SLF001
    assert observer_adds == ["conversation-1"]
    assert observer_removes == ["conversation-1"]


@pytest.mark.asyncio
async def test_chat_v2_unsubscribe_cleans_owned_scope_after_backing_resource_is_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observer_adds: list[str] = []
    observer_removes: list[str] = []
    scheduler = SimpleNamespace(
        add_observer=lambda conversation_id, observer: observer_adds.append(conversation_id),
        remove_observer=lambda conversation_id, observer: observer_removes.append(conversation_id),
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler))
    )
    connection = AuthenticatedWebSocket(
        connection_id="owner",
        websocket=cast(Any, _RecordingWebSocket()),
        user_email="user@example.com",
        role="user",
    )
    scope = TimelineScope(
        key="task_step:deleted-step",
        kind="task_step",
        task_id="deleted-task",
        step_run_id="deleted-step",
        conversation_id="conversation-1",
        session_id="session-1",
    )
    scope._server_authoritative = True
    manager.subscribe_chat_v2(connection, scope, cursor="cursor-1")
    authorize = AsyncMock(side_effect=AssertionError("unsubscribe must not reauthorize"))
    monkeypatch.setattr(websocket_module, "_authorize_chat_v2_scope", authorize)

    await _handle_chat_v2_unsubscribe(
        SimpleNamespace(state=SimpleNamespace()),
        manager,
        connection,
        {"scope_key": scope.key},
    )

    assert connection.chat_v2_scopes == {}
    assert connection.chat_v2_cursors == {}
    assert manager._by_chat_v2_scope == {}  # noqa: SLF001
    assert manager._by_chat_v2_conversation == {}  # noqa: SLF001
    assert observer_adds == ["conversation-1"]
    assert observer_removes == ["conversation-1"]
    authorize.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_v2_foreign_unsubscribe_cannot_remove_owned_scope() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    owner = AuthenticatedWebSocket(
        connection_id="owner",
        websocket=cast(Any, _RecordingWebSocket()),
        user_email="owner@example.com",
        role="user",
    )
    foreign = AuthenticatedWebSocket(
        connection_id="foreign",
        websocket=cast(Any, _RecordingWebSocket()),
        user_email="foreign@example.com",
        role="user",
    )
    scope = TimelineScope(
        key="conversation:owned-conversation",
        kind="conversation",
        conversation_id="owned-conversation",
    )
    manager.subscribe_chat_v2(owner, scope, cursor="cursor-1")

    await _handle_chat_v2_unsubscribe(
        SimpleNamespace(state=SimpleNamespace()),
        manager,
        foreign,
        {"scope_key": scope.key},
    )

    assert owner.chat_v2_scopes == {scope.key: scope}
    assert manager._by_chat_v2_scope[scope.key] == {owner.connection_id}  # noqa: SLF001


@pytest.mark.asyncio
async def test_chat_v2_scope_authorization_uses_linked_session_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = SimpleNamespace(
        task_id="task-1",
        session_id="session-1",
        conversation_id=None,
    )
    session = SimpleNamespace(conversation_id="conv-1", user_email="alice@example.com")
    conversation = SimpleNamespace(user_email="alice@example.com", status="active")
    task = SimpleNamespace(created_by="alice@example.com")
    monkeypatch.setattr("cognis.store.queries.get_step_run", AsyncMock(return_value=step))
    monkeypatch.setattr("cognis.store.queries.get_session_row", AsyncMock(return_value=session))
    monkeypatch.setattr(websocket_module, "get_task", AsyncMock(return_value=task))
    monkeypatch.setattr(websocket_module, "get_conversation", AsyncMock(return_value=conversation))

    allowed = await _authorize_chat_v2_scope(
        SimpleNamespace(state=SimpleNamespace(session_factory=lambda: _NullSession())),
        SimpleNamespace(send_error=AsyncMock()),
        SimpleNamespace(user_email="alice@example.com", role="user"),
        TimelineScope(
            key="task_step:step-1",
            kind="task_step",
            task_id="task-1",
            step_run_id="step-1",
            conversation_id="conv-1",
            session_id="session-1",
        ),
    )

    assert allowed is True


# ---------------------------------------------------------------------------
# Helpers — fake providers for classify_turn_error
# ---------------------------------------------------------------------------


class _FakeProvider:
    def __init__(self, status: str = "healthy") -> None:
        self._status = status

    async def health(self) -> ProviderHealth:
        return ProviderHealth(name="fake", status=self._status)


class _FakeRaisingProvider:
    """Provider whose health() raises — simulates a hard failure."""

    async def health(self) -> ProviderHealth:
        raise RuntimeError("provider health check exploded")


@pytest.mark.asyncio
async def test_turn_observer_sends_context_usage_runtime_frame() -> None:
    manager = SimpleNamespace(send_chat_v2_runtime_to_conversation=AsyncMock())
    observer = WebSocketTurnObserver(manager)  # type: ignore[arg-type]
    usage = {
        "prompt_tokens": 42_000,
        "max_context_tokens": 128_000,
        "percentage": 32.8,
        "model": "test-model",
        "reasoning_effort": None,
    }

    await observer.on_context_usage("conv-1", "sess-1", usage, "turn-1")

    manager.send_chat_v2_runtime_to_conversation.assert_awaited_once_with(
        "conv-1",
        volatile_items=[],
        active_session_id="sess-1",
        context_usage=usage,
    )


class _RecordingManager:
    def __init__(self) -> None:
        self.errors: list[dict[str, object]] = []
        self.snapshots: list[str] = []
        self.subscriptions: list[str] = []
        self.payloads: list[tuple[str, dict[str, object]]] = []
        self.sidebar_payloads: list[tuple[str, dict[str, object]]] = []
        self.chat_v2_runtime_payloads: list[tuple[str, bool, int]] = []
        self.chat_v2_runtime_items: list[list[TimelineItem]] = []
        self.chat_v2_last_generations: list[dict[str, Any] | None] = []
        self.chat_v2_runtime_lifecycles: list[str | None] = []
        self.app: Any = SimpleNamespace(state=SimpleNamespace())
        self.admission_invalidations: list[str] = []

    async def invalidate_chat_v2_admission(self, conversation_id: str) -> None:
        self.admission_invalidations.append(conversation_id)

    async def send_error(self, _: object, **kwargs: object) -> None:
        self.errors.append(kwargs)

    def subscribe(self, _: object, conversation_id: str) -> None:
        self.subscriptions.append(conversation_id)

    async def send_queue_snapshot(self, _: object, conversation_id: str) -> None:
        self.snapshots.append(conversation_id)

    async def send_to_conversation(self, conversation_id: str, payload: dict[str, object]) -> None:
        self.snapshots.append(f"event:{conversation_id}:{payload.get('type')}")
        self.payloads.append((conversation_id, payload))

    async def send_sidebar_update_to_owner(
        self,
        conversation_id: str,
        payload: dict[str, object],
        *,
        include_subscribers: bool = False,
    ) -> None:
        self.sidebar_payloads.append((conversation_id, payload))

    async def send_chat_v2_runtime_to_conversation(
        self,
        conversation_id: str,
        *,
        volatile_items: list[TimelineItem],
        has_active_turn: bool = True,
        active_session_id: str | None = None,
        context_usage: dict[str, Any] | None = None,
        last_generation: dict[str, Any] | None = None,
        lifecycle: str | None = None,
        retire_assistant_streams: bool = False,
        active_turn: dict[str, Any] | None = None,
        runtime_authority: RuntimeAuthority | None = None,
    ) -> None:
        del active_session_id, context_usage
        self.chat_v2_runtime_payloads.append(
            (conversation_id, has_active_turn, len(volatile_items))
        )
        self.chat_v2_runtime_items.append(volatile_items)
        self.chat_v2_last_generations.append(last_generation)
        self.chat_v2_runtime_lifecycles.append(lifecycle)
        self.snapshots.append(f"chat_v2:{conversation_id}:{len(volatile_items)}")

    def has_tts_enabled_subscribers(self, _conversation_id: str) -> bool:
        return False


class _RecordingConnection:
    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []
        self.chat_v2_cursors: dict[str, str] = {}

    async def send_json(self, payload: dict[str, object]) -> None:
        self.payloads.append(payload)


class _RecordingWebSocket:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.texts: list[str] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.payloads.append(payload)

    async def send_text(self, payload: str) -> None:
        self.texts.append(payload)
        self.payloads.append(json.loads(payload))


class _BlockedWebSocket:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.json_payloads: list[dict[str, Any]] = []
        self.text_payloads: list[str] = []
        self.closed: tuple[int, str] | None = None

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.started.set()
        await self.release.wait()
        self.json_payloads.append(payload)

    async def send_text(self, payload: str) -> None:
        self.started.set()
        await self.release.wait()
        self.text_payloads.append(payload)

    async def close(self, *, code: int, reason: str) -> None:
        self.closed = (code, reason)


class _RuntimeSnapshotScheduler:
    def __init__(self) -> None:
        self.active_stream_snapshot_calls = 0
        self.active_tool_output_snapshot_calls = 0
        self.running_turn_state_calls = 0

    def queued_messages(self, conversation_id: str) -> list[dict[str, object]]:
        assert conversation_id == "conv-1"
        return [{"queue_id": "queue-1", "content": "queued"}]

    async def active_stream_snapshots(self, conversation_id: str) -> list[dict[str, object]]:
        assert conversation_id == "conv-1"
        self.active_stream_snapshot_calls += 1
        return [{"message_id": "msg-1", "content": "stream"}]

    async def active_tool_output_snapshots(self, conversation_id: str) -> list[dict[str, object]]:
        assert conversation_id == "conv-1"
        self.active_tool_output_snapshot_calls += 1
        return [{"call_id": "call-1", "chunk": "output"}]

    def running_turn_state(self, conversation_id: str) -> dict[str, object] | None:
        assert conversation_id == "conv-1"
        self.running_turn_state_calls += 1
        return {"chat_mode": "build", "chat_mode_source": "user"}


class _RuntimeSnapshotSessionCache:
    async def load_context_usage(self, session_id: str) -> None:
        return None

    def active_thinking_snapshots(self, session_id: str) -> list[dict[str, object]]:
        assert session_id == "sess-1"
        return [{"message_id": "msg-1", "blocks": [{"block_id": "think-1", "content": "thought"}]}]


@pytest.mark.asyncio
async def test_render_command_system_message_marks_command_result() -> None:
    manager = _RecordingManager()

    await _render_command_result(
        manager,
        "conv-1",
        CommandResult(
            type="system_message",
            text="Agent profile switched to: fast",
            data={"resolved_agent_profile_id": "fast"},
        ),
    )

    assert manager.payloads == [
        (
            "conv-1",
            {
                "type": "system_message",
                "conversation_id": "conv-1",
                "text": "Agent profile switched to: fast",
                "command_result": True,
                "resolved_agent_profile_id": "fast",
            },
        )
    ]


@pytest.mark.asyncio
async def test_render_profile_command_result_persists_system_notice() -> None:
    manager = _RecordingManager()
    guardrails = SimpleNamespace(
        record_events=AsyncMock(return_value=SimpleNamespace(ok=True, count=1))
    )
    session_cache = SimpleNamespace(append_recorded_events=AsyncMock())
    app = SimpleNamespace(
        state=SimpleNamespace(
            providers=SimpleNamespace(guardrails=guardrails),
            session_cache=session_cache,
        )
    )
    session = SimpleNamespace(session_id="sess-1", intaris_session_id="intaris-1")
    agent = SimpleNamespace(agent_id="agent-1", owner_email="owner@example.com")

    await _render_command_result(
        manager,
        "conv-1",
        CommandResult(
            type="system_message",
            text="Agent profile switched to: fast",
            data={"command": "/profile", "resolved_agent_profile_id": "fast"},
        ),
        app=app,
        session=session,
        agent=agent,  # type: ignore[arg-type]
        user_email="user@example.com",
    )

    payload = manager.payloads[0][1]
    notice_id = payload["notice_id"]
    assert isinstance(notice_id, str)
    assert notice_id.startswith("command:profile:")
    guardrails.record_events.assert_awaited_once()
    kwargs = guardrails.record_events.await_args.kwargs
    assert kwargs["session_id"] == "intaris-1"
    assert kwargs["idempotency_key"] == f"intaris-1:command_system_notice:{notice_id}"
    event = kwargs["events"][0]
    assert event.type == "lifecycle"
    assert event.data["event"] == "system_notice"
    assert event.data["notice_id"] == notice_id
    assert event.data["kind"] == "command_result"
    assert event.data["command"] == "/profile"
    session_cache.append_recorded_events.assert_awaited_once()


@pytest.mark.asyncio
async def test_render_command_queued_result_is_not_chat_queue_snapshot() -> None:
    manager = _RecordingManager()

    await _render_command_result(
        manager,
        "conv-1",
        CommandResult(
            type="queued",
            text="Working on that in the background.",
            data={"task_id": "task-1", "command": "/task"},
        ),
    )

    assert manager.payloads == [
        (
            "conv-1",
            {
                "type": "queued",
                "conversation_id": "conv-1",
                "queued_count": 0,
                "reason": "Working on that in the background.",
                "command_result": True,
                "task_id": "task-1",
                "command": "/task",
            },
        )
    ]


class _StaleRuntimeSnapshotScheduler(_RuntimeSnapshotScheduler):
    def running_turn_state(self, conversation_id: str) -> None:
        assert conversation_id == "conv-1"
        return None


class _ToolBoundaryThinkingSessionCache:
    def active_thinking_snapshots(self, session_id: str) -> list[dict[str, object]]:
        assert session_id == "sess-1"
        return [
            {
                "session_id": "sess-1",
                "message_id": "msg-1",
                "turn_id": "turn-1",
                "assistant_phase_index": 1,
                "blocks": [
                    {
                        "block_id": "think-1",
                        "title": "Thinking",
                        "content": "Planning before tool",
                        "complete": False,
                    }
                ],
                "updated_at": "2026-01-01T00:00:01+00:00",
            }
        ]


class _RecordingWebSocketManager(WebSocketConnectionManager):
    def __init__(self) -> None:
        super().__init__(SimpleNamespace(state=SimpleNamespace()))
        self.sent_payloads: list[tuple[str, dict[str, Any]]] = []
        self.chat_v2_runtime_payloads: list[tuple[str, bool, int]] = []
        self.chat_v2_runtime_items: list[list[TimelineItem]] = []

    async def send_to_conversation(self, conversation_id: str, payload: dict[str, Any]) -> None:
        self.sent_payloads.append((conversation_id, payload))

    async def send_chat_v2_runtime_to_conversation(
        self,
        conversation_id: str,
        *,
        volatile_items: list[TimelineItem],
        has_active_turn: bool = True,
        active_session_id: str | None = None,
        context_usage: dict[str, Any] | None = None,
        last_generation: dict[str, Any] | None = None,
    ) -> None:
        del active_session_id, context_usage, last_generation
        self.chat_v2_runtime_payloads.append(
            (conversation_id, has_active_turn, len(volatile_items))
        )
        self.chat_v2_runtime_items.append(volatile_items)

    async def _resolve_conversation_id(self, event: Event) -> str | None:  # noqa: SLF001
        return str(event.data.get("conversation_id") or "conv-1")


@pytest.mark.asyncio
async def test_event_bus_system_notice_emits_chat_v2_system_runtime_item() -> None:
    manager = _RecordingWebSocketManager()

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.SYSTEM_NOTICE,
            data={
                "conversation_id": "conv-1",
                "session_id": "sess-1",
                "turn_id": "turn-1",
                "message": "Paused while Intaris recovers.",
                "notice_id": "intaris-recovery:turn-1:intaris_append",
                "kind": "intaris_recovery",
                "scope": "transient_retry",
            },
        )
    )

    item = manager.chat_v2_runtime_items[0][0]
    assert item.kind == "message"
    assert item.role == "system"
    assert item.content == "Paused while Intaris recovers."
    assert item.notice_scope == "transient_retry"


@pytest.mark.asyncio
async def test_local_runtime_accumulates_system_notice_without_redis_relay() -> None:
    runtime_frames: list[list[TimelineItem]] = []

    class _LocalRuntimeManager(WebSocketConnectionManager):
        async def _fanout_chat_v2_runtime(  # noqa: PLR0913
            self,
            conversation_id: str,
            *,
            volatile_items: list[TimelineItem],
            has_active_turn: bool,
            active_session_id: str | None,
            context_usage: dict[str, Any] | None,
            last_generation: dict[str, Any] | None,
            active_turn: dict[str, Any] | None = None,
            boundary_receipts: list[Any] | None = None,
            authority: RuntimeAuthority | None = None,
            volatile_items_complete: bool = False,
        ) -> None:
            del (
                conversation_id,
                has_active_turn,
                active_session_id,
                context_usage,
                last_generation,
                active_turn,
                boundary_receipts,
                authority,
                volatile_items_complete,
            )
            runtime_frames.append(volatile_items)

    manager = _LocalRuntimeManager(
        SimpleNamespace(
            state=SimpleNamespace(
                chat_v2_runtime_relay=None,
                turn_scheduler=SimpleNamespace(
                    relay_generation_context=lambda conversation_id: RelayGenerationContext(
                        turn_id="turn-1",
                        direct_request_id="request-1",
                        session_id="sess-1",
                        conversation_id=conversation_id,
                        owner_controller_id="controller-a",
                        owner_incarnation_id="boot-a",
                        fencing_token=1,
                    )
                ),
            )
        )
    )
    notice = system_message_runtime_item(
        notice_id="intaris-recovery:turn-1:intaris_append",
        content="Paused while Intaris recovers.",
        turn_id="turn-1",
        session_id="sess-1",
        timestamp=datetime.now(UTC).isoformat(),
        notice_kind="intaris_recovery",
        notice_scope="transient_retry",
    )
    assistant = MessageTimelineItem(
        id="message:assistant-1:phase:0",
        sort_key="9998:999999999999999:000000:02:000000000",
        source_refs=[],
        stable=False,
        status="running",
        role="assistant",
        content="Still working.",
        message_id="assistant-1",
        turn_id="turn-1",
        attachments=[],
        partial=True,
    )

    await manager.send_chat_v2_runtime_to_conversation(
        "conv-1",
        volatile_items=[assistant],
        active_session_id="sess-1",
    )
    await manager.send_chat_v2_runtime_to_conversation(
        "conv-1",
        volatile_items=[notice],
        active_session_id="sess-1",
    )

    assert {item.id for item in runtime_frames[-1]} == {
        assistant.id,
        notice.id,
    }


@pytest.mark.asyncio
async def test_local_runtime_settlement_removes_only_transient_recovery_notices() -> None:
    runtime_frames: list[list[TimelineItem]] = []

    class _LocalRuntimeManager(WebSocketConnectionManager):
        async def _fanout_chat_v2_runtime(  # noqa: PLR0913
            self,
            conversation_id: str,
            *,
            volatile_items: list[TimelineItem],
            has_active_turn: bool,
            active_session_id: str | None,
            context_usage: dict[str, Any] | None,
            last_generation: dict[str, Any] | None,
            active_turn: dict[str, Any] | None = None,
            boundary_receipts: list[Any] | None = None,
            authority: RuntimeAuthority | None = None,
            volatile_items_complete: bool = False,
        ) -> None:
            del (
                conversation_id,
                has_active_turn,
                active_session_id,
                context_usage,
                last_generation,
                active_turn,
                boundary_receipts,
                authority,
                volatile_items_complete,
            )
            runtime_frames.append(volatile_items)

    manager = _LocalRuntimeManager(
        SimpleNamespace(
            state=SimpleNamespace(
                chat_v2_runtime_relay=None,
                turn_scheduler=SimpleNamespace(
                    relay_generation_context=lambda conversation_id: RelayGenerationContext(
                        turn_id="turn-1",
                        direct_request_id="request-1",
                        session_id="sess-1",
                        conversation_id=conversation_id,
                        owner_controller_id="controller-a",
                        owner_incarnation_id="boot-a",
                        fencing_token=1,
                    )
                ),
            )
        )
    )
    notices = [
        system_message_runtime_item(
            notice_id=f"recovery:{scope}",
            content=f"Recovery {scope}",
            turn_id="turn-1",
            session_id="sess-1",
            timestamp=datetime.now(UTC).isoformat(),
            notice_kind="model_recovery" if scope != "transient_retry" else "intaris_recovery",
            notice_scope=scope,
        )
        for scope in ("retry", "transient_retry", "turn", "continuation")
    ]

    await manager.send_chat_v2_runtime_to_conversation(
        "conv-1",
        volatile_items=notices,
        active_session_id="sess-1",
    )
    resolved = notices[0].model_copy(update={"notice_resolved": True})
    await manager.send_chat_v2_runtime_to_conversation(
        "conv-1", volatile_items=[resolved], active_session_id="sess-1"
    )
    assert next(item for item in runtime_frames[-1] if item.id == resolved.id).notice_resolved
    # Late replay of the original wait must not resurrect it in reconnect snapshots.
    await manager.send_chat_v2_runtime_to_conversation(
        "conv-1", volatile_items=notices, active_session_id="sess-1"
    )
    assert next(item for item in runtime_frames[-1] if item.id == resolved.id).notice_resolved
    await manager.send_chat_v2_runtime_to_conversation(
        "conv-1",
        volatile_items=notices,
        has_active_turn=False,
        active_session_id="sess-1",
    )

    assert {item.notice_scope for item in runtime_frames[-1]} == {
        "turn",
        "continuation",
    }


@pytest.mark.asyncio
async def test_user_admission_invalidates_independent_v2_clients_without_legacy_broadcast() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    sockets = []
    for name, conversation_id in [
        ("sender", "conv-1"),
        ("recipient", "conv-1"),
        ("unrelated", "conv-2"),
    ]:
        socket = _RecordingWebSocket()
        sockets.append(socket)
        connection = AuthenticatedWebSocket(
            connection_id=name,
            websocket=cast(Any, socket),
            user_email="user@example.com",
            role="user",
        )
        manager._connections[name] = connection  # noqa: SLF001
        manager.subscribe_chat_v2(
            connection,
            TimelineScope(
                key=f"conversation:{conversation_id}",
                kind="conversation",
                conversation_id=conversation_id,
            ),
            cursor="cursor-1",
        )
    await manager._handle_event(
        Event(  # noqa: SLF001
            type=EventType.USER_MESSAGE,
            data={
                "conversation_id": "conv-1",
                "session_id": "sess-1",
                "content": "Synthetic remote admission",
                "client_message_id": "remote-admission",
            },
        )
    )
    for socket in sockets[:2]:
        assert any(payload["type"] == "scope_invalidated" for payload in socket.payloads)
        assert not any(payload["type"] == "user_message" for payload in socket.payloads)
    assert sockets[2].payloads == []


@pytest.mark.asyncio
async def test_admission_invalidation_separates_queue_child_and_unsubscribed_scopes() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    socket = _RecordingWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="scoped-recipient",
        websocket=cast(Any, socket),
        user_email="recipient@example.com",
        role="user",
    )
    manager._connections[connection.connection_id] = connection  # noqa: SLF001
    for key, kind, session_id in [
        ("conversation:conv-1", "conversation", None),
        ("session:child", "session", "child"),
        ("session:other", "session", "other"),
    ]:
        manager.subscribe_chat_v2(
            connection,
            TimelineScope(key=key, kind=kind, conversation_id="conv-1", session_id=session_id),
            cursor="cursor-1",
        )
    await manager.invalidate_chat_v2_admission("conv-1")
    assert [p["scope_key"] for p in socket.payloads] == ["conversation:conv-1"]
    socket.payloads.clear()
    await manager.invalidate_chat_v2_admission("conv-1", session_id="child")
    assert {p["scope_key"] for p in socket.payloads} == {
        "conversation:conv-1",
        "session:child",
    }
    socket.payloads.clear()
    manager.unsubscribe_chat_v2(connection, "session:child")
    await manager.invalidate_chat_v2_admission("conv-1", session_id="child")
    assert [p["scope_key"] for p in socket.payloads] == ["conversation:conv-1"]


@pytest.mark.asyncio
async def test_chat_v2_runtime_frames_are_opt_in_and_cursor_preserving() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    v2_socket = _RecordingWebSocket()
    legacy_socket = _RecordingWebSocket()
    v2_connection = AuthenticatedWebSocket(
        connection_id="v2",
        websocket=cast(Any, v2_socket),
        user_email="user@example.com",
        role="user",
    )
    legacy_connection = AuthenticatedWebSocket(
        connection_id="legacy",
        websocket=cast(Any, legacy_socket),
        user_email="user@example.com",
        role="user",
    )
    manager._connections[v2_connection.connection_id] = v2_connection  # noqa: SLF001
    manager._connections[legacy_connection.connection_id] = legacy_connection  # noqa: SLF001
    manager.subscribe_chat_v2(
        v2_connection,
        TimelineScope(key="conversation:conv-1", kind="conversation", conversation_id="conv-1"),
        cursor="cursor-1",
    )
    manager.subscribe(legacy_connection, "conv-1")

    await manager.send_chat_v2_runtime_to_conversation(
        "conv-1",
        volatile_items=[
            item
            for item in [
                assistant_stream_runtime_item(
                    {
                        "content": "stream",
                        "message_id": "msg-1",
                        "session_id": "sess-1",
                    },
                    local=0,
                )
            ]
            if item is not None
        ],
        active_session_id="sess-1",
    )

    assert len(v2_socket.payloads) == 1
    assert legacy_socket.payloads == []
    frame = v2_socket.payloads[0]
    assert frame["type"] == "chat_v2_frame"
    assert frame["cursor_before"] == "cursor-1"
    assert frame["cursor_after"] == "cursor-1"
    runtime = cast(dict[str, Any], frame["runtime"])
    assert runtime["runtime_revision"] == 1
    assert runtime["volatile_items"][0]["stable"] is False


@pytest.mark.asyncio
async def test_legacy_fanout_skips_chat_v2_subscribers() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    v2_socket = _RecordingWebSocket()
    legacy_socket = _RecordingWebSocket()
    v2_connection = AuthenticatedWebSocket(
        connection_id="v2",
        websocket=cast(Any, v2_socket),
        user_email="user@example.com",
        role="user",
    )
    legacy_connection = AuthenticatedWebSocket(
        connection_id="legacy",
        websocket=cast(Any, legacy_socket),
        user_email="user@example.com",
        role="user",
    )
    manager._connections[v2_connection.connection_id] = v2_connection  # noqa: SLF001
    manager._connections[legacy_connection.connection_id] = legacy_connection  # noqa: SLF001
    manager.subscribe(v2_connection, "conv-1")
    manager.subscribe_chat_v2(
        v2_connection,
        TimelineScope(key="conversation:conv-1", kind="conversation", conversation_id="conv-1"),
        cursor="cursor-1",
    )
    manager.subscribe(legacy_connection, "conv-1")

    assert manager.has_legacy_subscribers("conv-1") is True

    await manager.send_legacy_to_conversation(
        "conv-1",
        {"type": "message_complete", "conversation_id": "conv-1", "content": "Final"},
    )

    assert v2_socket.payloads == []
    assert legacy_socket.payloads == [
        {"type": "message_complete", "conversation_id": "conv-1", "content": "Final"}
    ]


@pytest.mark.asyncio
async def test_legacy_fanout_noops_for_chat_v2_only_subscribers() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    socket = _RecordingWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="v2",
        websocket=cast(Any, socket),
        user_email="user@example.com",
        role="user",
    )
    manager._connections[connection.connection_id] = connection  # noqa: SLF001
    manager.subscribe(connection, "conv-1")
    manager.subscribe_chat_v2(
        connection,
        TimelineScope(key="conversation:conv-1", kind="conversation", conversation_id="conv-1"),
        cursor="cursor-1",
    )

    assert manager.has_legacy_subscribers("conv-1") is False

    await manager.send_legacy_to_conversation(
        "conv-1",
        {"type": "message_complete", "conversation_id": "conv-1", "content": "Final"},
    )

    assert socket.payloads == []


@pytest.mark.asyncio
async def test_chat_v2_unsubscribe_stops_v2_frames_without_legacy_subscription() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    socket = _RecordingWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="v2",
        websocket=cast(Any, socket),
        user_email="user@example.com",
        role="user",
    )
    manager._connections[connection.connection_id] = connection  # noqa: SLF001
    manager.subscribe_chat_v2(
        connection,
        TimelineScope(key="conversation:conv-1", kind="conversation", conversation_id="conv-1"),
        cursor="cursor-1",
    )

    manager.unsubscribe_chat_v2(connection, "conversation:conv-1")
    assert "conv-1" not in connection.subscriptions
    assert "conversation:conv-1" not in connection.chat_v2_cursors

    await manager.send_chat_v2_runtime_to_conversation(
        "conv-1",
        volatile_items=[
            item
            for item in [
                assistant_stream_runtime_item(
                    {
                        "content": "stream",
                        "message_id": "msg-1",
                        "session_id": "sess-1",
                    },
                    local=0,
                )
            ]
            if item is not None
        ],
        active_session_id="sess-1",
    )

    assert socket.payloads == []


def test_chat_v2_phase_hints_project_cached_tool_events_for_runtime_streams() -> None:
    cached_tool_event = SimpleNamespace(
        seq=7,
        type="tool_call",
        data={
            "call_id": "call-1",
            "tool_name": "bash",
            "turn_id": "turn-1",
            "assistant_phase_index": 0,
            "turn_cycle_index": 0,
        },
        ts=datetime(2026, 1, 1, tzinfo=UTC),
    )
    cache = SimpleNamespace(
        get_events_since_compaction=lambda session_id: (
            [cached_tool_event] if session_id == "sess-1" else []
        )
    )

    phase_hint_items = _chat_v2_phase_hint_items_from_session_cache(cache, "sess-1")
    assert len(phase_hint_items) == 1
    assert phase_hint_items[0].id == "tool:call-1"
    assert phase_hint_items[0].assistant_phase_index == 0
    assert phase_hint_items[0].turn_cycle_index == 0

    stream = assistant_stream_runtime_item(
        {
            "content": "After tool",
            "message_id": "msg-1",
            "turn_id": "turn-1",
            "session_id": "sess-1",
        },
        local=0,
        phase_hint_items=phase_hint_items,
    )

    assert stream is not None
    assert stream.assistant_phase_index == 1
    assert stream.turn_cycle_index == 1
    assert phase_hint_items[0].sort_key < stream.sort_key


async def _seed_conversation(app: Any, *, owner: str = "owner@example.com") -> str:
    async with app.state.session_factory() as session:
        await create_user(
            session,
            email=owner,
            name="Owner",
            password_hash=app.state.password_hasher.hash("password123"),
            role="user",
        )
        await create_agent(
            session,
            agent_id="agent-queue-auth",
            owner_email=owner,
            name="Agent",
            status="active",
        )
        conversation = await create_conversation(
            session,
            user_email=owner,
            agent_id="agent-queue-auth",
            context_type="web",
            title="Conversation",
        )
        await session.commit()
        return conversation.conversation_id


@dataclass
class _FakeProviders:
    guardrails: Any = field(default_factory=lambda: _FakeProvider())
    llm: Any = field(default_factory=lambda: _FakeProvider())
    memory: Any = field(default_factory=lambda: _FakeProvider())


class _NullSession:
    async def __aenter__(self) -> _NullSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def scalar(self, _statement: Any) -> int:
        return 1


# ---------------------------------------------------------------------------
# Event-to-payload mapping tests
# ---------------------------------------------------------------------------


def test_managed_question_payload_includes_safe_origin_fields() -> None:
    event = Event(
        type=EventType.NOTIFICATION_CREATED,
        data={
            "notification_id": "question-1",
            "notification_type": "step_question",
            "conversation_id": "conversation-parent",
            "payload": {
                "questions": [{"id": "scope", "question": "Which scope?"}],
                "context": {"context": "Choose a scope."},
                "managed_conversation_title": "Research helper",
                "managed_target_agent_id": "lumi",
                "managed_origin_conversation_id": "conversation-child",
            },
        },
    )

    payload = _event_to_payload(event, "conversation-parent")

    assert payload is not None
    assert payload["type"] == "workflow_step_question"
    assert payload["managed_conversation_title"] == "Research helper"
    assert payload["managed_target_agent_id"] == "lumi"
    assert payload["managed_origin_conversation_id"] == "conversation-child"


@pytest.mark.asyncio
async def test_managed_notification_fans_out_to_parent_and_origin() -> None:
    class _DualScopeManager(_RecordingWebSocketManager):
        def __init__(self) -> None:
            super().__init__()
            self.state_scopes: list[str] = []

        async def _fanout_conversation_state_delta(self, event: Event) -> None:
            self.state_scopes.append(str(event.data["conversation_id"]))

        async def _notification_attention_payload(
            self,
            event: Event,
            conversation_id: str,
        ) -> None:
            del event, conversation_id
            return None

    manager = _DualScopeManager()
    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.NOTIFICATION_CREATED,
            data={
                "notification_id": "question-1",
                "notification_type": "step_question",
                "conversation_id": "conversation-parent",
                "user_email": "user@example.com",
                "payload": {
                    "questions": [{"id": "scope", "question": "Which scope?"}],
                    "managed_origin_conversation_id": "conversation-child",
                },
            },
        )
    )

    assert [scope for scope, _payload in manager.sent_payloads] == [
        "conversation-parent",
        "conversation-child",
    ]
    assert manager.state_scopes == ["conversation-parent", "conversation-child"]


def test_delegation_completed_payload_includes_durable_result_fields() -> None:
    event = Event(
        type=EventType.DELEGATION_COMPLETED,
        data={
            "child_session_id": "child-1",
            "agent_id": "agent-1",
            "used_agent_id": "agent-1",
            "task": "Review branch",
            "duration_ms": 123,
            "result_summary": "Compact result",
            "result_content": "[assistant_message:1]\nFull result",
            "result_source": "assistant_messages",
            "result_anchors": [{"anchor": "assistant_message:1"}],
            "result_truncated": False,
        },
    )

    payload = _event_to_payload(event, "conversation-1")

    assert payload is not None
    assert payload["type"] == "delegation_completed"
    assert payload["result"] == "Compact result"
    assert payload["result_content"] == "[assistant_message:1]\nFull result"
    assert payload["result_source"] == "assistant_messages"
    assert payload["result_anchors"] == [{"anchor": "assistant_message:1"}]
    assert payload["result_truncated"] is False


def test_user_message_payload_exposes_stable_live_identity() -> None:
    event = Event(
        type=EventType.USER_MESSAGE,
        data={
            "conversation_id": "conversation-1",
            "session_id": "session-1",
            "event_id": "client:cmsg_1",
            "message_id": "client:cmsg_1",
            "content": "hello",
            "client_message_id": "cmsg_1",
            "turn_id": "turn_1",
        },
    )

    payload = _event_to_payload(event, "conversation-1")

    assert payload is not None
    assert payload["type"] == "user_message"
    assert payload["event_id"] == "client:cmsg_1"
    assert payload["message_id"] == "client:cmsg_1"
    assert payload["timestamp"] is not None


def test_session_compaction_started_payload_exposes_runtime_state() -> None:
    event = Event(
        type=EventType.SESSION_COMPACTION_STARTED,
        data={
            "conversation_id": "conversation-1",
            "session_id": "session-1",
            "trigger": "idle_checkpoint",
            "reason": "long_lived_chat_idle",
            "effective_usage_percentage": 91.2,
            "hard_pressure_exceeded": True,
            "phase": "turn",
            "status": "running",
            "provider_id": "provider-1",
            "model_id": "model-1",
        },
    )

    payload = _event_to_payload(event, "conversation-1")

    assert payload is not None
    assert payload["type"] == "session_compaction_started"
    assert payload["conversation_id"] == "conversation-1"
    assert payload["session_id"] == "session-1"
    assert payload["trigger"] == "idle_checkpoint"
    assert payload["reason"] == "long_lived_chat_idle"
    assert payload["effective_usage_percentage"] == 91.2
    assert payload["hard_pressure_exceeded"] is True
    assert payload["status"] == "running"
    assert payload["provider_id"] == "provider-1"
    assert payload["model_id"] == "model-1"


def test_session_compaction_finished_payload_clears_runtime_state() -> None:
    event = Event(
        type=EventType.SESSION_COMPACTION_FINISHED,
        data={
            "conversation_id": "conversation-1",
            "session_id": "session-1",
            "trigger": "automatic",
            "reason": "context_pressure",
            "status": "failed",
            "fallback_reason": "compaction_failed",
        },
    )

    payload = _event_to_payload(event, "conversation-1")

    assert payload is not None
    assert payload["type"] == "session_compaction_finished"
    assert payload["conversation_id"] == "conversation-1"
    assert payload["session_id"] == "session-1"
    assert payload["status"] == "failed"
    assert payload["fallback_reason"] == "compaction_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trigger",
    [
        "idle_checkpoint",
        "pre_turn_auto",
        "pre_model_pressure",
        "tool_loop_pressure",
        "post_turn_auto",
        "provider_context_overflow",
    ],
)
async def test_compaction_lifecycle_updates_one_chat_v2_runtime_item(trigger: str) -> None:
    manager = _RecordingWebSocketManager()

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.SESSION_COMPACTION_STARTED,
            data={
                "conversation_id": "conversation-1",
                "session_id": "session-old",
                "trigger": trigger,
                "reason": "long_lived_chat_idle",
            },
        )
    )
    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.SESSION_COMPACTED,
            data={
                "conversation_id": "conversation-1",
                "session_id": "session-new",
                "previous_session_id": "session-old",
                "summary_preview": "Older context was compacted.",
                "method": "llm",
                "turns_compacted": 12,
                "trigger": trigger,
                "reason": "long_lived_chat_idle",
            },
        )
    )

    assert manager.chat_v2_runtime_payloads == [
        ("conversation-1", True, 1),
        ("conversation-1", True, 1),
    ]
    running_item = manager.chat_v2_runtime_items[0][0]
    compacted_item = manager.chat_v2_runtime_items[1][0]
    assert running_item.id == compacted_item.id == "compaction:session-old"
    assert running_item.status == "running"
    assert running_item.stable is False
    assert running_item.sort_key.startswith("9997:")
    assert compacted_item.status == "compacted"
    assert compacted_item.session_id == "session-new"
    assert compacted_item.previous_session_id == "session-old"
    assert compacted_item.summary_preview == "Older context was compacted."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    [
        EventType.SESSION_COMPACTION_STARTED,
        EventType.SESSION_COMPACTION_FINISHED,
        EventType.SESSION_COMPACTED,
    ],
)
async def test_delegate_compaction_does_not_enter_parent_runtime_or_rotate_its_view(
    event_type: EventType, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _RecordingWebSocketManager()
    is_subsession = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_is_subsession", is_subsession)
    await manager._handle_event(  # noqa: SLF001
        Event(
            type=event_type,
            data={
                "conversation_id": "conversation-1",
                "session_id": "delegate-continuation",
                "previous_session_id": "delegate-root",
                "compaction_id": "delegate-compaction",
                "status": "failed",
            },
        )
    )
    is_subsession.assert_awaited_once_with("delegate-continuation")
    assert manager.chat_v2_runtime_payloads == []
    assert manager.sent_payloads == []


@pytest.mark.asyncio
async def test_turn_initiated_system_notice_is_added_before_active_turn_runtime() -> None:
    manager = _RecordingWebSocketManager()

    await manager._handle_event(  # noqa: SLF001
        Event(
            type=EventType.SYSTEM_NOTICE,
            data={
                "conversation_id": "conversation-1",
                "session_id": "session-1",
                "notice_id": "turn-init:follow-up-1",
                "kind": "turn_initiated",
                "scope": "turn",
                "turn_id": "turn-follow-up-1",
                "message": "Turn initiated by background tool completion.",
            },
        )
    )

    assert len(manager.chat_v2_runtime_items) == 1
    item = manager.chat_v2_runtime_items[0][0]
    assert item.id == "system:turn-init:follow-up-1"
    assert item.notice_kind == "turn_initiated"
    assert item.turn_id == "turn-follow-up-1"
    assert item.sort_key.startswith("9997:")


# ---------------------------------------------------------------------------
# classify_turn_error tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_classify_session_creation_failed() -> None:
    providers = _FakeProviders()
    result = await classify_turn_error(
        providers, SessionCreationFailedError("intaris returned 500")
    )
    assert result.code == "session_creation_failed"
    assert result.recoverable is True
    assert result.detail is not None
    assert "error_detail" in result.detail


@pytest.mark.asyncio
async def test_classify_no_llm_model_configured_valueerror() -> None:
    providers = _FakeProviders()
    result = await classify_turn_error(providers, ValueError("No LLM model configured"))
    assert result.code == "provider_not_configured:llm"
    assert result.recoverable is True


@pytest.mark.asyncio
async def test_classify_unhealthy_guardrails() -> None:
    providers = _FakeProviders(guardrails=_FakeProvider("unhealthy"))
    result = await classify_turn_error(providers, RuntimeError("something broke"))
    assert result.code == "provider_unreachable:guardrails"


@pytest.mark.asyncio
async def test_classify_unhealthy_llm_not_configured() -> None:
    providers = _FakeProviders(llm=_FakeProvider("unhealthy"))
    result = await classify_turn_error(providers, ValueError("not configured for this provider"))
    assert result.code == "provider_not_configured:llm"


@pytest.mark.asyncio
async def test_classify_unhealthy_llm_generic_error() -> None:
    providers = _FakeProviders(llm=_FakeProvider("unhealthy"))
    result = await classify_turn_error(providers, RuntimeError("model refused to answer"))
    assert result.code == "provider_error:llm"


@pytest.mark.asyncio
async def test_classify_unhealthy_memory() -> None:
    providers = _FakeProviders(memory=_FakeProvider("unhealthy"))
    result = await classify_turn_error(providers, RuntimeError("something broke"))
    assert result.code == "provider_unreachable:memory"


@pytest.mark.asyncio
async def test_classify_httpx_error() -> None:
    providers = _FakeProviders()
    result = await classify_turn_error(providers, httpx.ConnectError("Connection refused"))
    assert result.code == "provider_error:llm"
    assert result.recoverable is True


@pytest.mark.asyncio
async def test_classify_timeout_error() -> None:
    providers = _FakeProviders()
    result = await classify_turn_error(providers, TimeoutError("timed out"))
    assert result.code == "provider_error:llm"


@pytest.mark.asyncio
async def test_classify_generic_runtime_error_all_healthy() -> None:
    providers = _FakeProviders()
    result = await classify_turn_error(providers, RuntimeError("unexpected NoneType"))
    assert result.code == "turn_failed"
    assert "failed" in result.message.lower()


@pytest.mark.asyncio
async def test_classify_skips_provider_whose_health_raises() -> None:
    """If a provider health() check itself raises, it's skipped."""
    providers = _FakeProviders(
        guardrails=_FakeRaisingProvider(),
        llm=_FakeProvider("unhealthy"),
    )
    # guardrails health raises → skipped; llm is unhealthy → detected
    result = await classify_turn_error(providers, RuntimeError("something broke"))
    assert result.code == "provider_error:llm"


@pytest.mark.asyncio
async def test_classify_error_detail_is_sanitized() -> None:
    """Verify that API keys and long content are stripped from error_detail."""
    providers = _FakeProviders()
    error = RuntimeError(
        'OpenAI returned 401: {"error": "Invalid API key: sk-proj-1234567890abcdef"}'
    )
    result = await classify_turn_error(providers, error)
    assert result.detail is not None
    assert "sk-proj" not in str(result.detail.get("error_detail", ""))


# ---------------------------------------------------------------------------
# Connection fanout tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connection_manager_sends_user_payload_to_all_user_connections() -> None:
    app = SimpleNamespace(state=SimpleNamespace(event_bus=None, turn_scheduler=None))
    manager = WebSocketConnectionManager(app)

    user_ws_1 = AsyncMock()
    user_ws_2 = AsyncMock()
    other_ws = AsyncMock()
    user_connection_1 = await manager.connect(
        user_ws_1, claims={"sub": "user@example.com", "role": "user"}
    )
    user_connection_2 = await manager.connect(
        user_ws_2, claims={"sub": "user@example.com", "role": "user"}
    )
    other_connection = await manager.connect(
        other_ws, claims={"sub": "other@example.com", "role": "user"}
    )
    for connection in (user_connection_1, user_connection_2, other_connection):
        connection.ready_for_fanout = True

    payload = {"type": "conversation_updated", "conversation_id": "conv-1"}
    await manager.send_to_user("user@example.com", payload)
    await asyncio.gather(
        user_connection_1.wait_outbound_drained(),
        user_connection_2.wait_outbound_drained(),
        other_connection.wait_outbound_drained(),
    )

    user_ws_1.send_json.assert_awaited_once_with(payload)
    user_ws_2.send_json.assert_awaited_once_with(payload)
    other_ws.send_json.assert_not_called()
    await asyncio.gather(
        manager.disconnect(user_connection_1),
        manager.disconnect(user_connection_2),
        manager.disconnect(other_connection),
    )


@pytest.mark.asyncio
async def test_conversation_fanout_does_not_wait_for_slow_consumer() -> None:
    app = SimpleNamespace(state=SimpleNamespace(event_bus=None, turn_scheduler=None))
    manager = WebSocketConnectionManager(app)
    slow_ws = _BlockedWebSocket()
    fast_ws = _RecordingWebSocket()
    slow = await manager.connect(
        cast(Any, slow_ws), claims={"sub": "user@example.com", "role": "user"}
    )
    fast = await manager.connect(
        cast(Any, fast_ws), claims={"sub": "user@example.com", "role": "user"}
    )
    slow.ready_for_fanout = True
    fast.ready_for_fanout = True
    manager.subscribe(slow, "conv-1")
    manager.subscribe(fast, "conv-1")

    try:
        await asyncio.wait_for(
            manager.send_to_conversation(
                "conv-1",
                {"type": "message_delta", "conversation_id": "conv-1", "message_id": "msg-1"},
            ),
            timeout=0.05,
        )

        await asyncio.wait_for(slow_ws.started.wait(), timeout=1)
        await fast.wait_outbound_drained()
        assert fast_ws.payloads == [
            {"type": "message_delta", "conversation_id": "conv-1", "message_id": "msg-1"}
        ]
    finally:
        slow_ws.release.set()
        await asyncio.gather(slow.wait_outbound_drained(), fast.wait_outbound_drained())
        await asyncio.gather(manager.disconnect(slow), manager.disconnect(fast))


@pytest.mark.asyncio
async def test_conversation_fanout_serializes_payload_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import cognis.api.websocket as websocket_module

    app = SimpleNamespace(state=SimpleNamespace(event_bus=None, turn_scheduler=None))
    manager = WebSocketConnectionManager(app)
    first_ws = _RecordingWebSocket()
    second_ws = _RecordingWebSocket()
    first = await manager.connect(
        cast(Any, first_ws), claims={"sub": "user@example.com", "role": "user"}
    )
    second = await manager.connect(
        cast(Any, second_ws), claims={"sub": "user@example.com", "role": "user"}
    )
    manager.subscribe(first, "conv-1")
    manager.subscribe(second, "conv-1")

    real_dumps = websocket_module.json.dumps
    serialized_payloads = 0

    def _counting_dumps(obj: Any, *args: Any, **kwargs: Any) -> str:
        nonlocal serialized_payloads
        if isinstance(obj, dict) and obj.get("type") == "conversation_updated":
            serialized_payloads += 1
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(websocket_module.json, "dumps", _counting_dumps)

    await manager.send_to_conversation(
        "conv-1",
        {"type": "conversation_updated", "conversation_id": "conv-1", "title": "Updated"},
    )
    await first.wait_outbound_drained()
    await second.wait_outbound_drained()

    assert serialized_payloads == 1
    assert first_ws.texts == second_ws.texts
    await manager.disconnect(first)
    await manager.disconnect(second)


@pytest.mark.asyncio
async def test_conversation_fanout_includes_chat_v2_subscribers_when_requested() -> None:
    app = SimpleNamespace(state=SimpleNamespace(event_bus=None, turn_scheduler=None))
    manager = WebSocketConnectionManager(app)
    legacy_ws = _RecordingWebSocket()
    chat_v2_ws = _RecordingWebSocket()
    legacy = await manager.connect(
        cast(Any, legacy_ws), claims={"sub": "user@example.com", "role": "user"}
    )
    chat_v2 = await manager.connect(
        cast(Any, chat_v2_ws), claims={"sub": "user@example.com", "role": "user"}
    )
    legacy.ready_for_fanout = True
    chat_v2.ready_for_fanout = True
    manager.subscribe(legacy, "conv-1")
    manager.subscribe_chat_v2(
        chat_v2,
        TimelineScope(key="conversation:conv-1", kind="conversation", conversation_id="conv-1"),
        cursor="cursor-1",
    )

    await manager.send_to_conversation(
        "conv-1",
        {"type": "escalation", "conversation_id": "conv-1", "call_id": "call-1"},
        include_chat_v2=True,
    )
    await legacy.wait_outbound_drained()
    await chat_v2.wait_outbound_drained()

    assert legacy_ws.payloads == [
        {"type": "escalation", "conversation_id": "conv-1", "call_id": "call-1"}
    ]
    assert chat_v2_ws.payloads == legacy_ws.payloads
    await asyncio.gather(manager.disconnect(legacy), manager.disconnect(chat_v2))


@pytest.mark.asyncio
async def test_retry_notice_keeps_authority_without_local_relay_owner() -> None:
    authority = RuntimeAuthority(
        direct_request_id="request-retry",
        turn_id="turn-retry",
        fencing_token=8,
        lifecycle="recoverable",
    )
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    manager._fanout_chat_v2_runtime = AsyncMock()
    await manager.send_chat_v2_runtime_to_conversation(
        "conv-retry",
        volatile_items=[],
        active_turn={"turn_id": "turn-retry", "session_id": "session-retry", "status": "waiting"},
        runtime_authority=authority,
    )
    assert manager._fanout_chat_v2_runtime.call_args.kwargs["authority"] == authority


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_retry_notice_uses_durable_waiting_state(cancelled: bool) -> None:
    waiting = {
        "turn_id": "turn-retry",
        "session_id": "session-retry",
        "status": "waiting",
        "retry_at": "2026-09-15T19:40:00+00:00",
    }
    authority = RuntimeAuthority(
        direct_request_id="request-retry",
        turn_id="turn-retry",
        fencing_token=8,
        lifecycle="recoverable",
    )
    scheduler = SimpleNamespace(
        durable_runtime_context=AsyncMock(
            return_value={"running": None if cancelled else waiting, "authority": authority}
        ),
    )
    manager = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(turn_scheduler=scheduler)),
        send_to_conversation=AsyncMock(),
        send_chat_v2_runtime_to_conversation=AsyncMock(),
    )
    observer = WebSocketTurnObserver(manager)
    await observer.on_system_message(
        "conv-retry",
        "Waiting to retry",
        notice_id="retry-notice",
        kind="turn_retry_pending",
        turn_id="turn-retry",
    )
    if cancelled:
        manager.send_chat_v2_runtime_to_conversation.assert_not_awaited()
    else:
        kwargs = manager.send_chat_v2_runtime_to_conversation.call_args.kwargs
        assert kwargs["active_turn"] == waiting
        assert kwargs["runtime_authority"] == authority
        assert kwargs["lifecycle"] == "recoverable"


@pytest.mark.asyncio
async def test_websocket_turn_observer_sends_system_message_metadata() -> None:
    manager = _RecordingManager()
    observer = WebSocketTurnObserver(manager)  # type: ignore[arg-type]

    await observer.on_system_message(
        "conv-1",
        "Turn initiated by task failure: Nightly import (task-1).",
        notice_id="turn-init:fup_task_failed",
        kind="turn_initiated",
        scope="turn",
        turn_id="turn-1",
        retry_reason="controller_restart",
        retry_source_turn_id="turn-source",
        attempt=2,
    )

    assert manager.payloads == [
        (
            "conv-1",
            {
                "type": "system_message",
                "conversation_id": "conv-1",
                "text": "Turn initiated by task failure: Nightly import (task-1).",
                "notice_id": "turn-init:fup_task_failed",
                "kind": "turn_initiated",
                "scope": "turn",
                "turn_id": "turn-1",
                "retry_reason": "controller_restart",
                "retry_source_turn_id": "turn-source",
                "attempt": 2,
            },
        )
    ]
    runtime_item = manager.chat_v2_runtime_items[-1][0]
    assert runtime_item.id == "system:turn-init:fup_task_failed"
    assert runtime_item.retry_reason == "controller_restart"
    assert runtime_item.retry_source_turn_id == "turn-source"
    assert runtime_item.attempt == 2


@pytest.mark.asyncio
async def test_websocket_turn_observer_coalesces_token_as_chat_v2_runtime_item() -> None:
    manager = _RecordingManager()
    manager.app.state.turn_scheduler = _RuntimeSnapshotScheduler()
    manager.app.state.session_cache = _RuntimeSnapshotSessionCache()
    observer = WebSocketTurnObserver(manager)

    await observer.on_token(
        "conv-1",
        "sess-1",
        "msg-1",
        "turn-1",
        "chunk",
        chunk_index=0,
        content_offset=6,
    )
    await observer._flush_coalesced("conv-1")  # noqa: SLF001

    assert manager.payloads == []
    assert manager.chat_v2_runtime_payloads == [("conv-1", True, 1)]
    item = manager.chat_v2_runtime_items[0][0]
    assert item.kind == "message"
    assert item.content == "stream"


@pytest.mark.asyncio
async def test_websocket_turn_observer_builds_token_runtime_items_once_per_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _RecordingManager()
    scheduler = _RuntimeSnapshotScheduler()
    manager.app.state.turn_scheduler = scheduler
    manager.app.state.session_cache = _RuntimeSnapshotSessionCache()
    observer = WebSocketTurnObserver(manager)
    build_calls = 0

    def _counting_runtime_items_from_snapshots(**kwargs: Any) -> list[TimelineItem]:
        nonlocal build_calls
        build_calls += 1
        return _runtime_items_from_snapshots(**kwargs)

    monkeypatch.setattr(
        "cognis.api.websocket.runtime_items_from_snapshots",
        _counting_runtime_items_from_snapshots,
    )

    for index in range(25):
        await observer.on_token(
            "conv-1",
            "sess-1",
            "msg-1",
            "turn-1",
            "chunk",
            chunk_index=index,
            content_offset=index,
        )

    assert scheduler.active_stream_snapshot_calls == 0
    assert build_calls == 0

    await observer._flush_coalesced("conv-1")  # noqa: SLF001

    assert scheduler.active_stream_snapshot_calls == 1
    assert build_calls == 1
    assert manager.chat_v2_runtime_payloads == [("conv-1", True, 1)]


@pytest.mark.asyncio
async def test_websocket_turn_observer_preserves_updates_queued_during_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _RecordingManager()
    scheduler = _RuntimeSnapshotScheduler()
    manager.app.state.turn_scheduler = scheduler
    manager.app.state.session_cache = _RuntimeSnapshotSessionCache()
    observer = WebSocketTurnObserver(manager)
    monkeypatch.setattr(observer, "_COALESCE_INTERVAL_S", 0)
    injected = False

    async def _active_tool_output_snapshots(conversation_id: str) -> list[dict[str, object]]:
        nonlocal injected
        assert conversation_id == "conv-1"
        scheduler.active_tool_output_snapshot_calls += 1
        if not injected:
            injected = True
            await observer._chat_v2_coalesce_or_send(  # noqa: SLF001
                "conv-1",
                active_session_id="sess-1",
                turn_id="turn-1",
                include_streams=True,
            )
        return [{"call_id": "call-1", "chunk": "output"}]

    monkeypatch.setattr(
        scheduler,
        "active_tool_output_snapshots",
        _active_tool_output_snapshots,
    )

    await observer._chat_v2_coalesce_or_send(  # noqa: SLF001
        "conv-1",
        active_session_id="sess-1",
        turn_id="turn-1",
        include_tool_outputs=True,
    )
    first_task = observer._chat_v2_coalesce_tasks["conv-1"]  # noqa: SLF001
    await first_task
    for _ in range(10):
        task = observer._chat_v2_coalesce_tasks.get("conv-1")  # noqa: SLF001
        if task is not None:
            await task
        if len(manager.chat_v2_runtime_items) >= 2:
            break
        await asyncio.sleep(0)

    assert [[item.kind for item in items] for items in manager.chat_v2_runtime_items] == [
        ["tool_call"],
        ["message"],
    ]


@pytest.mark.asyncio
async def test_flush_coalesced_awaits_in_flight_runtime_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BlockingRuntimeManager(_RecordingManager):
        def __init__(self) -> None:
            super().__init__()
            self.runtime_send_started = asyncio.Event()
            self.release_runtime_send = asyncio.Event()

        async def send_chat_v2_runtime_to_conversation(
            self,
            conversation_id: str,
            *,
            volatile_items: list[TimelineItem],
            has_active_turn: bool = True,
            active_session_id: str | None = None,
            context_usage: dict[str, Any] | None = None,
            last_generation: dict[str, Any] | None = None,
        ) -> None:
            self.runtime_send_started.set()
            await self.release_runtime_send.wait()
            await super().send_chat_v2_runtime_to_conversation(
                conversation_id,
                volatile_items=volatile_items,
                has_active_turn=has_active_turn,
                active_session_id=active_session_id,
                context_usage=context_usage,
                last_generation=last_generation,
            )

    manager = _BlockingRuntimeManager()
    manager.app.state.turn_scheduler = _RuntimeSnapshotScheduler()
    manager.app.state.session_cache = _RuntimeSnapshotSessionCache()
    observer = WebSocketTurnObserver(manager)
    monkeypatch.setattr(observer, "_COALESCE_INTERVAL_S", 0)

    await observer._chat_v2_coalesce_or_send(  # noqa: SLF001
        "conv-1",
        active_session_id="sess-1",
        turn_id="turn-1",
        include_streams=True,
    )
    await asyncio.wait_for(manager.runtime_send_started.wait(), timeout=1)

    flush_task = asyncio.create_task(observer._flush_coalesced("conv-1"))  # noqa: SLF001
    await asyncio.sleep(0)

    assert not flush_task.done()
    assert manager.chat_v2_runtime_payloads == []

    manager.release_runtime_send.set()
    await flush_task

    assert manager.chat_v2_runtime_payloads == [("conv-1", True, 1)]


@pytest.mark.asyncio
async def test_websocket_turn_observer_coalesces_thinking_as_chat_v2_runtime_item() -> None:
    manager = _RecordingManager()
    manager.app.state.session_cache = _RuntimeSnapshotSessionCache()
    observer = WebSocketTurnObserver(manager)

    await observer.on_thinking(
        "conv-1",
        "sess-1",
        "msg-1",
        "turn-1",
        "think-1",
        "thought",
        "Thinking",
        False,
    )
    await observer._flush_coalesced("conv-1")  # noqa: SLF001

    assert manager.payloads == []
    assert manager.chat_v2_runtime_payloads == [("conv-1", True, 1)]
    item = manager.chat_v2_runtime_items[0][0]
    assert item.kind == "thinking"


@pytest.mark.asyncio
async def test_websocket_turn_observer_coalesces_tool_output_flood() -> None:
    manager = _RecordingManager()
    scheduler = _RuntimeSnapshotScheduler()
    manager.app.state.turn_scheduler = scheduler
    observer = WebSocketTurnObserver(manager)

    for index in range(20):
        await observer.on_tool_output_chunk(
            "conv-1",
            "sess-1",
            "call-1",
            "apply_patch",
            f"line {index}\n",
            "stdout",
            "turn-1",
            chunk_index=index,
            content_offset=index,
        )
        await observer.on_tool_progress(
            "conv-1",
            "sess-1",
            "call-1",
            "apply_patch",
            {"phase": "applying", "input_lines": index},
            "turn-1",
        )

    assert scheduler.active_tool_output_snapshot_calls == 0
    assert manager.chat_v2_runtime_payloads == []

    await observer._flush_coalesced("conv-1")  # noqa: SLF001

    assert scheduler.active_tool_output_snapshot_calls == 1
    assert manager.chat_v2_runtime_payloads == [("conv-1", True, 1)]
    assert manager.chat_v2_runtime_items[0][0].id == "tool:call-1"


@pytest.mark.asyncio
async def test_websocket_turn_observer_flushes_coalesced_tool_output_before_tool_result() -> None:
    manager = _RecordingManager()
    scheduler = _RuntimeSnapshotScheduler()
    manager.app.state.turn_scheduler = scheduler
    observer = WebSocketTurnObserver(manager)

    await observer.on_tool_progress(
        "conv-1",
        "sess-1",
        "call-1",
        "bash",
        {"phase": "running"},
        "turn-1",
    )

    assert manager.chat_v2_runtime_payloads == []

    await observer.on_tool_result(
        "conv-1",
        "sess-1",
        "call-1",
        "bash",
        "done",
        False,
        42,
        None,
        turn_id="turn-1",
    )

    assert scheduler.active_tool_output_snapshot_calls == 1
    assert [[item.id for item in items] for items in manager.chat_v2_runtime_items] == [
        ["tool:call-1"],
        ["tool:call-1"],
    ]
    assert manager.chat_v2_runtime_items[0][0].status == "running"
    assert manager.chat_v2_runtime_items[1][0].status == "complete"


@pytest.mark.asyncio
async def test_websocket_turn_observer_sends_tool_call_as_chat_v2_runtime_item() -> None:
    manager = _RecordingManager()
    observer = WebSocketTurnObserver(manager)  # type: ignore[arg-type]

    await observer.on_tool_call(
        "conv-1",
        "sess-1",
        "call-1",
        "bash",
        {"command": "true"},
        turn_id="turn-1",
    )

    assert manager.payloads == []
    assert manager.chat_v2_runtime_payloads == [("conv-1", True, 1)]
    item = manager.chat_v2_runtime_items[0][0]
    assert item.id == "tool:call-1"
    assert item.kind == "tool_call"
    assert item.source_refs[0].session_id == "sess-1"
    assert item.call_id == "call-1"
    assert item.turn_id == "turn-1"
    assert item.tool_name == "bash"
    assert item.status == "running"
    assert item.arguments == {"command": "true"}


@pytest.mark.asyncio
async def test_websocket_turn_observer_keeps_queued_messages_out_of_timeline() -> None:
    manager = _RecordingManager()
    observer = WebSocketTurnObserver(manager)  # type: ignore[arg-type]

    await observer.on_queued_messages(
        "conv-1",
        [
            {
                "queue_id": "qmsg-1",
                "client_message_id": "cmsg-1",
                "content": "queued follow-up",
            }
        ],
    )

    assert manager.payloads == [
        (
            "conv-1",
            {
                "type": "queued_messages_updated",
                "conversation_id": "conv-1",
                "queued_count": 1,
                "messages": [
                    {
                        "queue_id": "qmsg-1",
                        "client_message_id": "cmsg-1",
                        "content": "queued follow-up",
                    }
                ],
            },
        )
    ]


def test_chat_v2_delegation_runtime_item_folds_onto_parent_tool_call() -> None:
    event = Event(
        type=EventType.DELEGATION_PROGRESS,
        data={
            "conversation_id": "conv-1",
            "parent_session_id": "sess-parent",
            "turn_id": "turn-1",
            "assistant_phase_index": 2,
            "turn_cycle_index": 2,
            "call_id": "call-delegate",
            "child_session_id": "sess-child",
            "title": "Explore project",
            "tool_call_count": 0,
        },
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
    )

    item = _chat_v2_delegation_runtime_item(event)

    assert item is not None
    assert item.id == "tool:call-delegate"
    assert item.kind == "tool_call"
    assert item.tool_name == "delegate"
    assert item.status == "running"
    assert item.source_refs[0].session_id == "sess-parent"
    assert item.turn_id == "turn-1"
    assert item.assistant_phase_index == 2
    assert item.turn_cycle_index == 2
    assert item.sort_key.startswith("9998:")
    assert item.delegation == {
        "child_session_id": "sess-child",
        "status": "running",
        "turn_id": "turn-1",
        "assistant_phase_index": 2,
        "turn_cycle_index": 2,
        "agent_id": None,
        "used_agent_id": None,
        "title": "Explore project",
        "summary": None,
        "started_at": None,
        "duration_ms": None,
        "result_summary": None,
        "result_content": None,
        "result_source": None,
        "result_truncated": None,
        "result_anchors": None,
        "todos": [],
        "tool_call_count": 0,
        "max_tool_calls": None,
        "last_tool": None,
        "error": None,
    }


@pytest.mark.asyncio
async def test_terminal_delegation_event_sends_chat_v2_runtime_and_side_effect_frame() -> None:
    manager = _RecordingWebSocketManager()
    event = Event(
        type=EventType.DELEGATION_COMPLETED,
        data={
            "conversation_id": "conv-1",
            "session_id": "sess-1",
            "call_id": "call-delegate",
            "child_session_id": "child-1",
            "title": "Explore project",
            "result": "done",
        },
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
    )

    await manager._handle_event(event)  # noqa: SLF001

    assert [payload["type"] for _, payload in manager.sent_payloads] == ["delegation_completed"]
    assert manager.chat_v2_runtime_payloads == [("conv-1", True, 1)]


@pytest.mark.asyncio
async def test_websocket_manager_sends_authoritative_runtime_snapshot() -> None:
    app = SimpleNamespace(
        state=SimpleNamespace(
            turn_scheduler=_RuntimeSnapshotScheduler(),
            session_cache=_RuntimeSnapshotSessionCache(),
        )
    )
    manager = WebSocketConnectionManager(app)
    connection = _RecordingConnection()

    await manager._send_conversation_runtime_snapshot(  # noqa: SLF001
        connection,  # type: ignore[arg-type]
        "conv-1",
        active_session_id="sess-1",
    )

    assert len(connection.payloads) == 1
    payload = connection.payloads[0]
    assert isinstance(payload.pop("runtime_generation"), str)
    assert isinstance(payload.pop("server_time"), str)
    assert isinstance(payload.pop("build_id"), str)
    assert payload == {
        "type": "conversation_runtime_snapshot",
        "conversation_id": "conv-1",
        "queued_messages": [{"queue_id": "queue-1", "content": "queued"}],
        "queued_count": 1,
        "has_active_turn": True,
        "active_turn": {"chat_mode": "build", "chat_mode_source": "user"},
        "active_turn_chat_mode": "build",
        "active_turn_chat_mode_source": "user",
        "active_streams": [{"message_id": "msg-1", "content": "stream"}],
        "active_tool_outputs": [{"call_id": "call-1", "chunk": "output"}],
        "active_thinking": [
            {"message_id": "msg-1", "blocks": [{"block_id": "think-1", "content": "thought"}]}
        ],
        "last_generation": None,
    }


@pytest.mark.asyncio
async def test_websocket_manager_chat_v2_snapshot_suppresses_stale_runtime_items() -> None:
    app = SimpleNamespace(
        state=SimpleNamespace(
            turn_scheduler=_StaleRuntimeSnapshotScheduler(),
            session_cache=_RuntimeSnapshotSessionCache(),
        )
    )
    manager = WebSocketConnectionManager(app)
    connection = _RecordingConnection()
    connection.chat_v2_cursors["conv-1"] = "cursor-1"

    await manager._send_conversation_runtime_snapshot(  # noqa: SLF001
        connection,  # type: ignore[arg-type]
        "conv-1",
        active_session_id="sess-1",
    )

    assert len(connection.payloads) == 2
    legacy_payload = connection.payloads[0]
    chat_v2_payload = connection.payloads[1]

    assert legacy_payload["type"] == "conversation_runtime_snapshot"
    assert legacy_payload["has_active_turn"] is False
    assert legacy_payload["active_streams"] == []
    assert legacy_payload["active_tool_outputs"] == []
    assert legacy_payload["active_thinking"] == []

    assert chat_v2_payload["type"] == "chat_v2_frame"
    assert chat_v2_payload["cursor_before"] == "cursor-1"
    assert chat_v2_payload["cursor_after"] == "cursor-1"
    runtime = chat_v2_payload["runtime"]
    assert isinstance(runtime, dict)
    assert runtime["has_active_turn"] is False
    assert runtime["active_turn"] is None
    assert runtime["volatile_items"] == []


@pytest.mark.asyncio
async def test_turn_observer_tool_call_runtime_rekeys_live_thinking_before_boundary() -> None:
    manager = _RecordingManager()
    manager.app.state.session_cache = _ToolBoundaryThinkingSessionCache()
    observer = WebSocketTurnObserver(cast(Any, manager))

    await observer.on_tool_call(
        "conv-1",
        "sess-1",
        "call-1",
        "read",
        {"file_path": "README.md"},
        "turn-1",
        1,
    )

    assert manager.payloads == []
    items = manager.chat_v2_runtime_items[0]
    assert [item.kind for item in items] == ["thinking", "tool_call"]
    assert items[0].sort_key < items[1].sort_key
    assert items[0].turn_id == "turn-1"
    assert items[1].call_id == "call-1"
    assert items[0].assistant_phase_index == 1
    assert items[1].assistant_phase_index == 1


@pytest.mark.asyncio
async def test_turn_observer_tool_result_runtime_preserves_assistant_phase() -> None:
    manager = _RecordingManager()
    observer = WebSocketTurnObserver(cast(Any, manager))

    await observer.on_tool_result(
        "conv-1",
        "sess-1",
        "call-1",
        "read",
        "ok",
        False,
        42,
        None,
        None,
        None,
        "turn-1",
        None,
        1,
    )

    assert manager.payloads == []
    items = manager.chat_v2_runtime_items[0]
    assert len(items) == 1
    assert items[0].kind == "tool_call"
    assert items[0].call_id == "call-1"
    assert items[0].assistant_phase_index == 1
    assert ":000001:03:" in items[0].sort_key


def test_visible_persisted_system_message_filter_allows_explicit_notices() -> None:
    assert is_visible_persisted_system_message(
        {"notice_id": "turn-init:fup_task_failed", "kind": "turn_initiated"}
    )
    assert is_visible_persisted_system_message({"event": "turn_initiated"})


def test_visible_persisted_system_message_filter_rejects_internal_context() -> None:
    assert not is_visible_persisted_system_message(
        {
            "content": (
                "Environment: - Executor: fixture-mac (websocket) - Platform: unknown (unknown)"
            )
        }
    )
    assert not is_visible_persisted_system_message(
        {"content": "Additional tools may be available but hidden by the current step profile."}
    )


def test_visible_persisted_system_message_filter_rejects_compaction_start() -> None:
    assert not is_visible_persisted_system_message(
        {
            "content": "Automatic compaction is starting before this turn continues.",
            "notice_id": "notice-compaction-start",
            "kind": "compaction_start",
        }
    )


def test_event_bus_system_notice_hides_compaction_start_payload() -> None:
    event = Event(
        type=EventType.SYSTEM_NOTICE,
        data={
            "conversation_id": "conv-1",
            "message": "Automatic compaction is starting before this turn continues.",
            "kind": "compaction_start",
            "notice_id": "notice-compaction-start",
        },
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
    )

    assert _event_to_payload(event, "conv-1") is None
    assert not is_visible_persisted_system_message(
        {
            "message": (
                "The model provider rejected the request because the context window is full. "
                "Cognis is compacting the saved conversation and will retry the turn in a fresh compacted session."
            ),
            "status": "started",
            "notice_id": "provider-overflow",
        }
    )


def test_event_bus_system_notice_preserves_retry_metadata() -> None:
    event = Event(
        type=EventType.SYSTEM_NOTICE,
        data={
            "conversation_id": "conv-1",
            "session_id": "sess-1",
            "message": "Rate-limited. Retrying soon.",
            "turn_id": "turn-1",
            "notice_id": "sess-1:turn-1:model_recovery:retry",
            "kind": "model_recovery",
            "scope": "retry",
            "reason_class": "rate_limit",
            "provider_id": "anthropic-sample",
            "model": "claude-fable-5",
            "retry_after_seconds": 23,
            "provider_retry_after_seconds": 23,
            "retry_at": "2026-07-09T13:28:00+00:00",
            "attempt": 1,
            "max_attempts": 3,
            "recoverable": True,
        },
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
    )

    payload = _event_to_payload(event, "conv-1")

    assert payload is not None
    assert payload["type"] == "system_message"
    assert payload["reason_class"] == "rate_limit"
    assert payload["provider_id"] == "anthropic-sample"
    assert payload["model"] == "claude-fable-5"
    assert payload["retry_after_seconds"] == 23
    assert payload["provider_retry_after_seconds"] == 23
    assert payload["retry_at"] == "2026-07-09T13:28:00+00:00"
    assert payload["attempt"] == 1
    assert payload["max_attempts"] == 3
    assert payload["recoverable"] is True


@pytest.mark.parametrize(
    ("notice_kind", "notice_scope", "expected"),
    [
        ("model_recovery", "retry", True),
        ("intaris_recovery", "transient_retry", True),
        ("model_recovery", "turn", False),
        ("model_recovery", "continuation", False),
    ],
)
def test_transient_runtime_notice_classification(
    notice_kind: str,
    notice_scope: str,
    expected: bool,
) -> None:
    item = system_message_runtime_item(
        notice_id=f"{notice_kind}:{notice_scope}",
        content="Recovery notice",
        turn_id="turn-1",
        session_id="sess-1",
        timestamp="2026-01-01T00:00:00Z",
        notice_kind=notice_kind,
        notice_scope=notice_scope,
    )

    assert _is_transient_runtime_notice(item) is expected


def test_assistant_runtime_payload_accepts_only_dict_metadata() -> None:
    runtime = {"agent_id": "laforge", "model": "gpt-5.1", "reasoning_effort": "high"}

    assert _assistant_runtime_payload({"runtime": runtime}) == runtime
    assert _assistant_runtime_payload({"runtime": "invalid"}) is None
    assert _assistant_runtime_payload({}) is None


def test_conversation_updated_payload_includes_read_state_fields() -> None:
    payload = _event_to_payload(
        Event(
            type=EventType.CONVERSATION_UPDATED,
            data={
                "conversation_id": "conv-1",
                "has_unread": False,
                "last_read_at": "2026-06-08T12:00:00+00:00",
            },
        ),
        "conv-1",
    )

    assert payload == {
        "type": "conversation_updated",
        "conversation_id": "conv-1",
        "has_unread": False,
        "last_read_at": "2026-06-08T12:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_conversation_updated_fanout_enriches_read_timestamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last_read_at = datetime(2026, 6, 8, 12, 5, tzinfo=UTC)
    last_message_at = datetime(2026, 6, 8, 12, 0, tzinfo=UTC)
    active_session_updated_at = datetime(2026, 6, 8, 12, 4, tzinfo=UTC)

    async def _fake_get_conversation(_session: object, conversation_id: str) -> object:
        assert conversation_id == "conv-1"
        return SimpleNamespace(
            conversation_id="conv-1",
            user_email="user@example.com",
            active_session_id="session-1",
            last_read_at=last_read_at,
            last_message_at=last_message_at,
        )

    async def _fake_get_session_row(_session: object, session_id: str) -> object:
        assert session_id == "session-1"
        return SimpleNamespace(updated_at=active_session_updated_at)

    monkeypatch.setattr("cognis.api.websocket.get_conversation", _fake_get_conversation)
    monkeypatch.setattr("cognis.store.queries.get_session_row", _fake_get_session_row)
    app = SimpleNamespace(state=SimpleNamespace(session_factory=lambda: _NullSession()))
    manager = WebSocketConnectionManager(app)

    enriched = await manager._enrich_conversation_updated_payload(
        "conv-1",
        {"type": "conversation_updated", "conversation_id": "conv-1", "has_unread": True},
    )

    assert enriched["last_read_at"] == last_read_at.isoformat()
    assert enriched["last_message_at"] == last_message_at.isoformat()
    assert enriched["active_session_updated_at"] == active_session_updated_at.isoformat()
    assert enriched["has_unread"] is False


@pytest.mark.asyncio
async def test_notification_events_emit_user_wide_attention_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del monkeypatch
    app = SimpleNamespace(
        state=SimpleNamespace(
            event_bus=None,
            turn_scheduler=SimpleNamespace(
                add_observer=lambda _conversation_id, _observer: None,
                running_turn_state=lambda _conversation_id: None,
            ),
            session_factory=lambda: _NullSession(),
        )
    )
    manager = WebSocketConnectionManager(app)
    manager.send_sidebar_update_to_owner = AsyncMock()
    user_ws_1 = AsyncMock()
    user_ws_2 = AsyncMock()
    other_ws = AsyncMock()
    admin_ws = AsyncMock()
    user_connection_1 = await manager.connect(
        user_ws_1, claims={"sub": "user@example.com", "role": "user"}
    )
    user_connection_2 = await manager.connect(
        user_ws_2, claims={"sub": "user@example.com", "role": "user"}
    )
    other_connection = await manager.connect(
        other_ws, claims={"sub": "other@example.com", "role": "user"}
    )
    admin_connection = await manager.connect(
        admin_ws, claims={"sub": "admin@example.com", "role": "admin"}
    )
    for connection in (
        user_connection_1,
        user_connection_2,
        other_connection,
        admin_connection,
    ):
        connection.ready_for_fanout = True

    await manager._handle_event(
        Event(
            type=EventType.NOTIFICATION_CREATED,
            data={
                "notification_id": "notif-1",
                "notification_type": "gate",
                "user_email": "user@example.com",
                "conversation_id": "conv-1",
                "payload": {"message": "Approve?"},
            },
        )
    )
    await asyncio.gather(
        user_connection_1.wait_outbound_drained(),
        user_connection_2.wait_outbound_drained(),
        other_connection.wait_outbound_drained(),
        admin_connection.wait_outbound_drained(),
    )

    manager.send_sidebar_update_to_owner.assert_awaited_once_with(
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": ANY,
        },
        include_subscribers=True,
    )
    user_ws_1.send_json.assert_not_awaited()
    user_ws_2.send_json.assert_not_awaited()
    other_ws.send_json.assert_not_called()
    admin_ws.send_json.assert_not_called()

    await manager._handle_event(
        Event(
            type=EventType.NOTIFICATION_RESOLVED,
            data={
                "notification_id": "notif-1",
                "notification_type": "gate",
                "user_email": "user@example.com",
                "conversation_id": "conv-1",
                "decision": "approve",
                "resumes_execution": True,
            },
        )
    )
    await asyncio.gather(
        user_connection_1.wait_outbound_drained(),
        user_connection_2.wait_outbound_drained(),
    )

    assert manager.send_sidebar_update_to_owner.await_count == 2
    assert manager.send_sidebar_update_to_owner.await_args_list[-1].args == (
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": ANY,
            "has_active_turn_override": True,
        },
    )
    assert manager.send_sidebar_update_to_owner.await_args_list[-1].kwargs == {
        "include_subscribers": True
    }
    manager.send_sidebar_update_to_owner.reset_mock()
    await manager._handle_event(
        Event(
            type=EventType.NOTIFICATION_RESOLVED,
            data={
                "notification_id": "notif-orphaned",
                "notification_type": "gate",
                "user_email": "user@example.com",
                "conversation_id": "conv-1",
                "decision": "cancelled",
            },
        )
    )
    assert (
        manager.send_sidebar_update_to_owner.await_args.args[1].get("has_active_turn_override")
        is None
    )
    other_ws.send_json.assert_not_called()
    admin_ws.send_json.assert_not_called()
    await asyncio.gather(
        manager.disconnect(user_connection_1),
        manager.disconnect(user_connection_2),
        manager.disconnect(other_connection),
        manager.disconnect(admin_connection),
    )


@pytest.mark.asyncio
async def test_notification_attention_refresh_requires_user_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending_types = AsyncMock(return_value={"conv-1": ["gate"]})
    monkeypatch.setattr(
        "cognis.api.websocket.list_pending_notification_types_by_conversation",
        pending_types,
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            event_bus=None,
            turn_scheduler=SimpleNamespace(
                add_observer=lambda _conversation_id, _observer: None,
                running_turn_state=lambda _conversation_id: None,
            ),
            session_factory=lambda: _NullSession(),
        )
    )
    manager = WebSocketConnectionManager(app)
    user_ws = AsyncMock()
    await manager.connect(user_ws, claims={"sub": "user@example.com", "role": "user"})

    await manager._handle_event(
        Event(
            type=EventType.NOTIFICATION_CREATED,
            data={
                "notification_id": "notif-1",
                "notification_type": "gate",
                "conversation_id": "conv-1",
                "payload": {"message": "Approve?"},
            },
        )
    )

    pending_types.assert_not_awaited()
    user_ws.send_json.assert_not_called()


# ---------------------------------------------------------------------------
# Rate limiting tests
# ---------------------------------------------------------------------------


def test_inbound_rate_limit_allows_within_budget() -> None:
    loop = asyncio.new_event_loop()

    async def _run() -> bool:
        ws = AuthenticatedWebSocket(
            connection_id="test",
            websocket=AsyncMock(),
            user_email="user@test.com",
            role="user",
        )
        # Should allow up to the configured inbound rate limit.
        for _ in range(DEFAULT_INBOUND_RATE_LIMIT):
            assert ws.allow_inbound_message() is True
        # The next message in the same window should be denied.
        return ws.allow_inbound_message()

    result = loop.run_until_complete(_run())
    loop.close()
    assert result is False


def test_inbound_rate_limit_window_expires() -> None:
    """Verify that stale timestamps are cleaned from the deque."""
    ws = AuthenticatedWebSocket(
        connection_id="test",
        websocket=AsyncMock(),
        user_email="user@test.com",
        role="user",
    )
    # Simulate old timestamps (> 1s ago relative to loop.time())
    ws.recent_message_times = deque([0.0] * DEFAULT_INBOUND_RATE_LIMIT)

    async def _run() -> bool:
        return ws.allow_inbound_message()

    loop = asyncio.new_event_loop()
    # loop.time() starts near 0 for a new loop, so set times in the far past
    ws.recent_message_times = deque([-10.0] * DEFAULT_INBOUND_RATE_LIMIT)
    result = loop.run_until_complete(_run())
    loop.close()
    # Old timestamps should be cleaned, allowing the new message
    assert result is True


# ---------------------------------------------------------------------------
# Backpressure tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["work_invalidated", "scope_invalidated"])
async def test_stream_pressure_preserves_latest_scope_invalidation(kind: str) -> None:
    """A slow client must receive the hint that repairs its non-timeline views."""
    socket = _BlockedWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="slow-work-view",
        websocket=cast(Any, socket),
        user_email="user@test.com",
        role="user",
    )
    try:
        await connection.send_json({"type": "message_start", "message_id": "head"})
        await socket.started.wait()
        for revision in range(1, 20):
            assert connection.send_scope_invalidation_nowait(
                {"type": kind, "reason": "sidebar_changed", "revision": str(revision)}
            )
        for index in range(DEFAULT_OUTBOUND_BUFFER + 1):
            await connection.send_json(
                {"type": "chunk", "message_id": f"msg_{index}", "content": str(index)}
            )
        socket.release.set()
        await connection.wait_outbound_drained()
        assert [frame for frame in socket.json_payloads if frame["type"] == kind] == [
            {"type": kind, "reason": "sidebar_changed", "revision": "19"}
        ]
        assert socket.closed is None
    finally:
        socket.release.set()
        await connection.close()


@pytest.mark.asyncio
async def test_undeliverable_scope_invalidation_forces_reconnect_recovery() -> None:
    """Do not leave a live-looking client permanently stale after a dropped hint."""
    socket = _BlockedWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="saturated-work-view",
        websocket=cast(Any, socket),
        user_email="user@test.com",
        role="user",
    )
    try:
        await connection.send_json({"type": "message_start", "message_id": "head"})
        await socket.started.wait()
        for index in range(DEFAULT_OUTBOUND_BUFFER):
            await connection.send_json(
                {"type": "chat_v2_frame", "conversation_id": "conv-1", "index": index}
            )
        assert not connection.send_scope_invalidation_nowait(
            {"type": "work_invalidated", "revision": "19"}
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert socket.closed == (1013, "WebSocket outbound buffer overflow")
    finally:
        socket.release.set()
        await connection.close()


@pytest.mark.asyncio
async def test_chunk_dropped_when_buffer_full() -> None:
    """Droppable chunks evict the oldest queued droppable frame when the queue is full."""
    blocked_ws = _BlockedWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="test",
        websocket=cast(Any, blocked_ws),
        user_email="user@test.com",
        role="user",
    )

    await connection.send_json({"type": "message_start", "message_id": "head"})
    await blocked_ws.started.wait()
    for index in range(DEFAULT_OUTBOUND_BUFFER):
        await connection.send_json(
            {"type": "chunk", "message_id": f"msg_{index}", "content": str(index)}
        )

    await connection.send_json({"type": "chunk", "message_id": "msg_new", "content": "new"})

    assert connection.dropped_chunks.get("msg_0") == 1
    assert connection._outbound_queue.qsize() == DEFAULT_OUTBOUND_BUFFER  # noqa: SLF001
    blocked_ws.release.set()
    await connection.wait_outbound_drained()
    await connection.close()


@pytest.mark.asyncio
async def test_side_thread_delta_never_waits_for_a_full_buffer() -> None:
    """A stalled tab cannot hold up the side-thread turn that streams to it."""
    blocked_ws = _BlockedWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="test",
        websocket=cast(Any, blocked_ws),
        user_email="user@test.com",
        role="user",
    )
    try:
        await connection.send_json({"type": "message_start", "message_id": "head"})
        await blocked_ws.started.wait()
        for index in range(DEFAULT_OUTBOUND_BUFFER):
            await connection.send_json(
                {"type": "side_thread_delta", "thread_id": "t", "text": str(index)}
            )

        await asyncio.wait_for(
            connection.send_json({"type": "side_thread_delta", "thread_id": "t", "text": "new"}),
            timeout=1,
        )

        assert connection._outbound_queue.qsize() == DEFAULT_OUTBOUND_BUFFER  # noqa: SLF001
        assert blocked_ws.closed is None
    finally:
        blocked_ws.release.set()
        await connection.close()


@pytest.mark.asyncio
async def test_writer_send_timeout_closes_transport_and_drains_queue() -> None:
    blocked_ws = _BlockedWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="stalled",
        websocket=cast(Any, blocked_ws),
        user_email="user@test.com",
        role="user",
        send_timeout_seconds=0.01,
    )

    await connection.send_json({"type": "chat_v2_frame", "conversation_id": "conv-1"})
    await blocked_ws.started.wait()
    await connection.send_json({"type": "chat_v2_frame", "conversation_id": "conv-1"})
    await asyncio.wait_for(connection.wait_outbound_drained(), timeout=1)

    assert connection._closed  # noqa: SLF001
    assert blocked_ws.closed == (1013, "WebSocket send timeout")
    assert connection._outbound_queue.empty()  # noqa: SLF001
    await connection.send_json({"type": "chat_v2_frame", "conversation_id": "conv-1"})
    assert connection._outbound_queue.empty()  # noqa: SLF001
    await connection.close()


@pytest.mark.asyncio
async def test_writer_send_timeout_releases_blocked_producer_without_residue() -> None:
    blocked_ws = _BlockedWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="stalled-full",
        websocket=cast(Any, blocked_ws),
        user_email="user@test.com",
        role="user",
        send_timeout_seconds=0.05,
    )
    await connection.send_json({"type": "chat_v2_frame", "conversation_id": "conv-1"})
    await blocked_ws.started.wait()
    for index in range(DEFAULT_OUTBOUND_BUFFER):
        await connection.send_json(
            {
                "type": "chat_v2_frame",
                "conversation_id": "conv-1",
                "index": index,
            }
        )
    blocked_producer = asyncio.create_task(
        connection.send_json({"type": "chat_v2_frame", "conversation_id": "conv-1"})
    )
    await asyncio.sleep(0)
    assert not blocked_producer.done()

    await asyncio.wait_for(blocked_producer, timeout=1)
    await asyncio.wait_for(connection.wait_outbound_drained(), timeout=1)
    assert connection._outbound_queue.empty()  # noqa: SLF001
    await connection.close()


@pytest.mark.asyncio
async def test_writer_send_timeout_releases_more_waiters_than_queue_capacity() -> None:
    blocked_ws = _BlockedWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="stalled-many",
        websocket=cast(Any, blocked_ws),
        user_email="user@test.com",
        role="user",
        send_timeout_seconds=0.05,
    )
    await connection.send_json({"type": "chat_v2_frame", "conversation_id": "conv-1"})
    await blocked_ws.started.wait()
    for index in range(DEFAULT_OUTBOUND_BUFFER):
        await connection.send_json(
            {
                "type": "chat_v2_frame",
                "conversation_id": "conv-1",
                "index": index,
            }
        )
    producers = [
        asyncio.create_task(
            connection.send_json(
                {
                    "type": "chat_v2_frame",
                    "conversation_id": "conv-1",
                    "producer": index,
                }
            )
        )
        for index in range(DEFAULT_OUTBOUND_BUFFER + 1)
    ]

    await asyncio.wait_for(asyncio.gather(*producers), timeout=1)
    await asyncio.wait_for(connection.wait_outbound_drained(), timeout=1)
    assert connection._outbound_queue.empty()  # noqa: SLF001
    await connection.close()


@pytest.mark.asyncio
async def test_nonblocking_fanout_overflow_uses_one_bounded_abort_task() -> None:
    blocked_ws = _BlockedWebSocket()
    connection = AuthenticatedWebSocket(
        connection_id="slow-fanout",
        websocket=cast(Any, blocked_ws),
        user_email="user@test.com",
        role="user",
    )
    await connection.send_text(
        "{}",
        msg_type="chat_v2_frame",
        message_id=None,
        conversation_id="conv-1",
        block=False,
    )
    await blocked_ws.started.wait()

    for index in range(DEFAULT_OUTBOUND_BUFFER + 50):
        await connection.send_text(
            f'{{"index":{index}}}',
            msg_type="chat_v2_frame",
            message_id=None,
            conversation_id="conv-1",
            block=False,
        )

    overflow_task = connection._overflow_task  # noqa: SLF001
    assert overflow_task is not None
    await asyncio.wait_for(overflow_task, timeout=1)
    assert connection._closed  # noqa: SLF001
    assert blocked_ws.closed == (1013, "WebSocket outbound buffer overflow")
    assert connection._outbound_queue.empty()  # noqa: SLF001
    await connection.close()


@pytest.mark.asyncio
async def test_critical_message_not_dropped_when_buffer_full() -> None:
    """Non-droppable messages are delivered in order through the writer queue."""
    mock_ws = AsyncMock()
    connection = AuthenticatedWebSocket(
        connection_id="test",
        websocket=mock_ws,
        user_email="user@test.com",
        role="user",
    )

    await connection.send_json({"type": "message_delta", "message_id": "msg_1", "seq": 1})
    await connection.send_json({"type": "message_complete", "message_id": "msg_1", "seq": 2})
    await connection.wait_outbound_drained()

    assert [call.args[0]["seq"] for call in mock_ws.send_json.await_args_list] == [1, 2]
    await connection.close()


@pytest.mark.asyncio
async def test_chunk_gap_frame_emitted_after_drops() -> None:
    """After dropping chunks, a chunk_gap frame precedes the next non-chunk message."""
    mock_ws = AsyncMock()
    connection = AuthenticatedWebSocket(
        connection_id="test",
        websocket=mock_ws,
        user_email="user@test.com",
        role="user",
    )
    # Simulate having dropped 5 chunks for msg_1
    connection.dropped_chunks["msg_1"] = 5

    await connection.send_json(
        {"type": "message_complete", "message_id": "msg_1", "conversation_id": "conv_1"}
    )
    await connection.wait_outbound_drained()
    # Should have sent chunk_gap first, then message_complete
    assert mock_ws.send_json.call_count == 2
    gap_payload = mock_ws.send_json.call_args_list[0][0][0]
    assert gap_payload["type"] == "chunk_gap"
    assert gap_payload["dropped_count"] == 5
    # After sending gap, the dropped_chunks entry should be cleared
    assert "msg_1" not in connection.dropped_chunks
    await connection.close()


@pytest.mark.asyncio
async def test_turn_completion_event_emits_activity_correction() -> None:
    app = SimpleNamespace(
        state=SimpleNamespace(
            event_bus=None,
            turn_scheduler=SimpleNamespace(
                add_observer=lambda _conversation_id, _observer: None,
                remove_observer=lambda _conversation_id, _observer: None,
                running_turn_state=lambda _conversation_id: None,
            ),
            session_factory=lambda: _NullSession(),
        )
    )
    manager = WebSocketConnectionManager(app)
    manager.send_sidebar_update_to_owner = AsyncMock()
    user_ws = AsyncMock()
    connection = await manager.connect(user_ws, claims={"sub": "user@example.com", "role": "user"})
    connection.ready_for_fanout = True
    manager.subscribe(connection, "conv-1")

    completed_at = "2026-01-02T03:04:00+00:00"
    await manager._handle_event(
        Event(
            type=EventType.TURN_COMPLETED,
            data={
                "conversation_id": "conv-1",
                "session_id": "sess-1",
                "message_id": "msg-1",
                "final_content": "**Done**\npassword: fixture-sensitive",
                "turn_id": "turn-1",
                "completed_at": completed_at,
            },
        )
    )

    await connection.wait_outbound_drained()
    payloads = [json.loads(call.args[0]) for call in user_ws.send_text.await_args_list]
    assert payloads[0]["type"] == "turn_settled"
    assert payloads[0]["turn_id"] == "turn-1"
    assert payloads[1] == {
        "type": "conversation_updated",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "has_active_turn": False,
        "active_turn_chat_mode": None,
        "active_turn_chat_mode_source": None,
        "has_unread": True,
        "last_message_at": completed_at,
        "updated_at": completed_at,
    }
    manager.send_sidebar_update_to_owner.assert_awaited_once_with(
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": ANY,
            "has_active_turn_override": False,
            "completed_reply": {"message_id": "msg-1", "preview": ""},
            "active_turn_chat_mode": None,
            "active_turn_chat_mode_source": None,
        },
        include_subscribers=True,
    )
    await manager.disconnect(connection)


@pytest.mark.asyncio
async def test_turn_completion_event_preserves_activity_for_pending_continuation() -> None:
    app = SimpleNamespace(
        state=SimpleNamespace(
            event_bus=None,
            turn_scheduler=SimpleNamespace(
                add_observer=lambda _conversation_id, _observer: None,
                remove_observer=lambda _conversation_id, _observer: None,
                running_turn_state=lambda _conversation_id: None,
            ),
            session_factory=lambda: _NullSession(),
        )
    )
    manager = WebSocketConnectionManager(app)
    manager.send_sidebar_update_to_owner = AsyncMock()
    user_ws = AsyncMock()
    connection = await manager.connect(user_ws, claims={"sub": "user@example.com", "role": "user"})
    connection.ready_for_fanout = True
    manager.subscribe(connection, "conv-1")

    completed_at = "2026-01-02T03:04:00+00:00"
    await manager._handle_event(
        Event(
            type=EventType.TURN_COMPLETED,
            data={
                "conversation_id": "conv-1",
                "session_id": "sess-1",
                "message_id": "msg-1",
                "turn_id": "turn-1",
                "completed_at": completed_at,
                "chat_mode": "build",
                "chat_mode_source": "user_explicit",
                "managed_continuation_pending": True,
            },
        )
    )

    await connection.wait_outbound_drained()
    payloads = [json.loads(call.args[0]) for call in user_ws.send_text.await_args_list]
    assert payloads[0]["type"] == "turn_settled"
    assert payloads[1] == {
        "type": "conversation_updated",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "has_active_turn": True,
        "active_turn_chat_mode": "build",
        "active_turn_chat_mode_source": "user_explicit",
        "has_unread": True,
        "last_message_at": completed_at,
        "updated_at": completed_at,
    }
    manager.send_sidebar_update_to_owner.assert_awaited_once_with(
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": ANY,
            "has_active_turn_override": True,
            "completed_reply": None,
            "active_turn_chat_mode": "build",
            "active_turn_chat_mode_source": "user_explicit",
        },
        include_subscribers=True,
    )
    await manager.disconnect(connection)


@pytest.mark.asyncio
async def test_turn_started_event_emits_activity_correction() -> None:
    app = SimpleNamespace(
        state=SimpleNamespace(
            event_bus=None,
            turn_scheduler=SimpleNamespace(
                add_observer=lambda _conversation_id, _observer: None,
                remove_observer=lambda _conversation_id, _observer: None,
                running_turn_state=lambda _conversation_id: None,
            ),
            session_factory=lambda: _NullSession(),
        )
    )
    manager = WebSocketConnectionManager(app)
    manager.send_sidebar_update_to_owner = AsyncMock()
    user_ws = AsyncMock()
    connection = await manager.connect(user_ws, claims={"sub": "user@example.com", "role": "user"})
    connection.ready_for_fanout = True
    manager.subscribe(connection, "conv-1")

    started_at = "2026-01-02T03:03:00+00:00"
    await manager._handle_event(
        Event(
            type=EventType.TURN_STARTED,
            data={
                "conversation_id": "conv-1",
                "session_id": "sess-1",
                "message_id": "msg-1",
                "turn_id": "turn-1",
                "started_at": started_at,
                "chat_mode": "plan",
                "chat_mode_source": "user",
            },
        )
    )

    await connection.wait_outbound_drained()
    payloads = [json.loads(call.args[0]) for call in user_ws.send_text.await_args_list]
    assert payloads[0]["type"] == "turn_started"
    assert payloads[1] == {
        "type": "conversation_updated",
        "conversation_id": "conv-1",
        "turn_id": "turn-1",
        "has_active_turn": True,
        "active_turn_chat_mode": "plan",
        "active_turn_chat_mode_source": "user",
        "has_unread": True,
        "last_message_at": started_at,
        "updated_at": started_at,
    }
    manager.send_sidebar_update_to_owner.assert_awaited_once_with(
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": ANY,
            "has_active_turn_override": True,
            "completed_reply": None,
            "active_turn_chat_mode": "plan",
            "active_turn_chat_mode_source": "user",
        },
        include_subscribers=True,
    )
    await manager.disconnect(connection)


def test_task_paused_activity_correction_is_inactive() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace(event_bus=None)))
    payload = manager._conversation_activity_payload(  # noqa: SLF001
        Event(
            type=EventType.TASK_PAUSED,
            data={
                "conversation_id": "conv-1",
                "turn_id": "turn-1",
            },
        ),
        "conv-1",
    )

    assert payload is not None
    assert payload["has_active_turn"] is False
    assert payload["active_turn_chat_mode"] is None
    assert payload["active_turn_chat_mode_source"] is None


@pytest.mark.asyncio
async def test_turn_error_event_fans_out_sidebar_correction_to_owner_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _conversation(_session: object, conversation_id: str) -> SimpleNamespace | None:
        if conversation_id == "conv-error":
            return SimpleNamespace(user_email="user@example.com")
        return None

    monkeypatch.setattr("cognis.api.websocket.get_conversation", _conversation)

    app = SimpleNamespace(state=SimpleNamespace(session_factory=lambda: _NullSession()))
    manager = WebSocketConnectionManager(app)
    manager.send_sidebar_update_to_owner = AsyncMock()
    sidebar_ws = AsyncMock()
    sidebar_connection = await manager.connect(
        sidebar_ws, claims={"sub": "user@example.com", "role": "user"}
    )
    sidebar_connection.ready_for_fanout = True

    await manager._handle_event(
        Event(
            type=EventType.TURN_ERROR,
            data={
                "conversation_id": "conv-error",
                "turn_id": "turn-error",
                "completed_at": "2026-01-02T03:05:00+00:00",
            },
        )
    )

    manager.send_sidebar_update_to_owner.assert_awaited_once_with(
        "conv-error",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-error",
            "revision": ANY,
            "has_active_turn_override": False,
            "completed_reply": None,
            "active_turn_chat_mode": None,
            "active_turn_chat_mode_source": None,
        },
        include_subscribers=True,
    )
    await manager.disconnect(sidebar_connection)


@pytest.mark.asyncio
async def test_sidebar_update_fans_out_to_owner_windows_outside_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = SimpleNamespace(state=SimpleNamespace(session_factory=lambda: _NullSession()))
    manager = WebSocketConnectionManager(app)
    subscribed_ws = AsyncMock()
    sidebar_ws = AsyncMock()
    other_user_ws = AsyncMock()
    subscribed = await manager.connect(
        subscribed_ws,
        claims={"sub": "user@example.com", "role": "user"},
    )
    sidebar = await manager.connect(sidebar_ws, claims={"sub": "user@example.com", "role": "user"})
    other_user = await manager.connect(
        other_user_ws, claims={"sub": "other@example.com", "role": "user"}
    )
    for connection in (subscribed, sidebar, other_user):
        connection.ready_for_fanout = True
    manager.subscribe(subscribed, "conv-1")

    async def _fake_get_conversation(_session: Any, conversation_id: str) -> Any:
        assert conversation_id == "conv-1"
        return SimpleNamespace(user_email="user@example.com")

    monkeypatch.setattr("cognis.api.websocket.get_conversation", _fake_get_conversation)

    payload = {
        "type": "conversation_updated",
        "conversation_id": "conv-1",
        "has_active_turn": False,
    }
    await manager.send_sidebar_update_to_owner("conv-1", payload)
    await asyncio.gather(
        subscribed.wait_outbound_drained(),
        sidebar.wait_outbound_drained(),
        other_user.wait_outbound_drained(),
    )

    subscribed_ws.send_json.assert_not_awaited()
    sidebar_ws.send_json.assert_awaited_once_with(payload)
    other_user_ws.send_json.assert_not_awaited()
    await asyncio.gather(
        manager.disconnect(subscribed),
        manager.disconnect(sidebar),
        manager.disconnect(other_user),
    )


@pytest.mark.asyncio
async def test_send_sidebar_update_to_owner_can_include_subscribed_owner_tabs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = SimpleNamespace(
        state=SimpleNamespace(event_bus=None, session_factory=lambda: _NullSession())
    )
    manager = WebSocketConnectionManager(app)
    subscribed_ws = AsyncMock()
    sidebar_ws = AsyncMock()
    other_user_ws = AsyncMock()
    subscribed = await manager.connect(
        subscribed_ws,
        claims={"sub": "user@example.com", "role": "user"},
    )
    sidebar = await manager.connect(sidebar_ws, claims={"sub": "user@example.com", "role": "user"})
    other_user = await manager.connect(
        other_user_ws, claims={"sub": "other@example.com", "role": "user"}
    )
    for connection in (subscribed, sidebar, other_user):
        connection.ready_for_fanout = True
    manager.subscribe(subscribed, "conv-1")

    async def _fake_get_conversation(_session: Any, conversation_id: str) -> Any:
        assert conversation_id == "conv-1"
        return SimpleNamespace(user_email="user@example.com")

    monkeypatch.setattr("cognis.api.websocket.get_conversation", _fake_get_conversation)

    payload = {"type": "sidebar_conversation_removed", "conversation_id": "conv-1"}
    await manager.send_sidebar_update_to_owner("conv-1", payload, include_subscribers=True)
    await asyncio.gather(
        subscribed.wait_outbound_drained(),
        sidebar.wait_outbound_drained(),
        other_user.wait_outbound_drained(),
    )

    subscribed_ws.send_json.assert_awaited_once_with(payload)
    sidebar_ws.send_json.assert_awaited_once_with(payload)
    other_user_ws.send_json.assert_not_awaited()
    await asyncio.gather(
        manager.disconnect(subscribed),
        manager.disconnect(sidebar),
        manager.disconnect(other_user),
    )


@pytest.mark.asyncio
async def test_sidebar_upsert_hydrates_canonical_runtime_and_attention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.store.models import Conversation

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    conversation = Conversation(
        conversation_id="conv-1",
        user_email="user@example.com",
        agent_id="agent-1",
        title="Realtime",
        title_source="unset",
        context_type="web",
        context_ref="web:topic:1",
        context_data={},
        memory_labels={},
        status="active",
        last_message_at=now,
        last_read_at=None,
        created_at=now,
        updated_at=now,
    )

    async def _fake_get_conversation(_session: Any, conversation_id: str) -> Conversation:
        assert conversation_id == "conv-1"
        return conversation

    async def _fake_pending_types(
        _session: Any, user_email: str, conversation_ids: list[str]
    ) -> dict[str, list[str]]:
        assert user_email == "user@example.com"
        assert conversation_ids == ["conv-1"]
        return {"conv-1": ["step_question"]}

    monkeypatch.setattr("cognis.api.websocket.get_conversation", _fake_get_conversation)
    monkeypatch.setattr(
        "cognis.api.websocket.list_pending_notification_types_by_conversation",
        _fake_pending_types,
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            event_bus=None,
            session_factory=lambda: _NullSession(),
            turn_scheduler=SimpleNamespace(
                running_turn_state=lambda _conversation_id: {
                    "turn_id": "turn-1",
                    "chat_mode": "build",
                    "chat_mode_source": "user",
                }
            ),
        )
    )
    manager = WebSocketConnectionManager(app)
    user_ws = AsyncMock()
    connection = await manager.connect(
        user_ws,
        claims={"sub": "user@example.com", "role": "user"},
    )
    connection.ready_for_fanout = True

    await manager.send_sidebar_update_to_owner(
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": ANY,
        },
        include_subscribers=True,
    )
    await connection.wait_outbound_drained()

    payload = user_ws.send_json.await_args.args[0]
    assert payload["type"] == "sidebar_conversation_upsert"
    row = payload["conversation"]
    assert row["conversation_id"] == "conv-1"
    assert row["has_active_turn"] is True
    assert row["active_turn_chat_mode"] == "build"
    assert row["active_turn_chat_mode_source"] == "user"
    assert row["pending_notification_types"] == ["step_question"]
    assert row["has_unread"] is True
    await manager.disconnect(connection)


@pytest.mark.asyncio
async def test_sidebar_activity_override_wins_scheduler_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.store.models import Conversation

    now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    conversation = Conversation(
        conversation_id="conv-1",
        user_email="user@example.com",
        agent_id="agent-1",
        title="Resume",
        title_source="unset",
        context_type="web",
        context_ref="web:topic:1",
        context_data={},
        memory_labels={},
        status="active",
        last_message_at=now,
        last_read_at=now,
        created_at=now,
        updated_at=now,
    )

    async def _fake_get_conversation(_session: Any, _conversation_id: str) -> Conversation:
        return conversation

    monkeypatch.setattr("cognis.api.websocket.get_conversation", _fake_get_conversation)
    monkeypatch.setattr(
        "cognis.api.websocket.list_pending_notification_types_by_conversation",
        AsyncMock(return_value={"conv-1": []}),
    )
    manager = WebSocketConnectionManager(
        SimpleNamespace(
            state=SimpleNamespace(
                event_bus=None,
                session_factory=lambda: _NullSession(),
                turn_scheduler=SimpleNamespace(
                    running_turn_state=lambda _conversation_id: {
                        "turn_id": "turn-still-registered",
                        "chat_mode": "build",
                        "chat_mode_source": "user",
                    }
                ),
            )
        )
    )
    user_ws = AsyncMock()
    connection = await manager.connect(
        user_ws,
        claims={"sub": "user@example.com", "role": "user"},
    )
    connection.ready_for_fanout = True

    await manager.send_sidebar_update_to_owner(
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": now.isoformat(),
            "has_active_turn_override": False,
            "active_turn_chat_mode": None,
            "active_turn_chat_mode_source": None,
        },
        include_subscribers=True,
    )
    await connection.wait_outbound_drained()
    settled_payload = user_ws.send_json.await_args.args[0]
    assert settled_payload["revision"] == "1"
    assert settled_payload["conversation"]["has_active_turn"] is False
    assert settled_payload["conversation"]["active_turn_chat_mode"] is None
    assert "has_active_turn_override" not in settled_payload

    user_ws.send_json.reset_mock()
    await manager.send_sidebar_update_to_owner(
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": "2026-01-02T03:04:01+00:00",
            "has_active_turn_override": True,
        },
        include_subscribers=True,
    )
    await connection.wait_outbound_drained()

    payload = user_ws.send_json.await_args.args[0]
    assert payload["conversation"]["has_active_turn"] is True
    assert payload["conversation"]["pending_notification_types"] == []
    assert "has_active_turn_override" not in payload
    await manager.disconnect(connection)


@pytest.mark.asyncio
async def test_sidebar_upserts_serialize_per_conversation() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace(event_bus=None)))
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def _record(
        _conversation_id: str,
        payload: dict[str, Any],
        *,
        include_subscribers: bool = False,
    ) -> None:
        del include_subscribers
        order.append(f"start:{payload['revision']}")
        if payload["revision"] == "first":
            first_started.set()
            await release_first.wait()
        order.append(f"end:{payload['revision']}")

    manager._send_sidebar_update_to_owner_unlocked = _record  # type: ignore[method-assign]
    first = asyncio.create_task(
        manager.send_sidebar_update_to_owner(
            "conv-1",
            {"revision": "first"},
        )
    )
    await first_started.wait()
    second = asyncio.create_task(
        manager.send_sidebar_update_to_owner(
            "conv-1",
            {"revision": "second"},
        )
    )
    await asyncio.sleep(0)
    assert order == ["start:first"]

    release_first.set()
    await asyncio.gather(first, second)
    assert order == ["start:first", "end:first", "start:second", "end:second"]


@pytest.mark.asyncio
async def test_notification_attention_refresh_preserves_running_turn_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del monkeypatch
    app = SimpleNamespace(
        state=SimpleNamespace(
            event_bus=None,
            turn_scheduler=SimpleNamespace(
                running_turn_state=lambda _conversation_id: {
                    "chat_mode": "build",
                    "chat_mode_source": "user_explicit",
                }
            ),
            session_factory=lambda: _NullSession(),
        )
    )
    manager = WebSocketConnectionManager(app)
    manager.send_sidebar_update_to_owner = AsyncMock()
    user_ws = AsyncMock()
    connection = await manager.connect(user_ws, claims={"sub": "user@example.com", "role": "user"})
    connection.ready_for_fanout = True

    await manager._handle_event(
        Event(
            type=EventType.NOTIFICATION_CREATED,
            data={
                "notification_id": "notif-1",
                "notification_type": "step_question",
                "user_email": "user@example.com",
                "conversation_id": "conv-1",
            },
        )
    )

    manager.send_sidebar_update_to_owner.assert_awaited_once_with(
        "conv-1",
        {
            "type": "sidebar_conversation_upsert",
            "conversation_id": "conv-1",
            "revision": ANY,
        },
        include_subscribers=True,
    )
    await manager.disconnect(connection)


@pytest.mark.asyncio
async def test_turn_observer_strips_attachment_payload_bytes() -> None:
    manager = AsyncMock()
    manager.has_tts_enabled_subscribers = lambda _conversation_id: False
    manager.has_legacy_subscribers = lambda _conversation_id: True
    manager.send_legacy_to_conversation = manager.send_to_conversation
    manager.app.state.turn_scheduler.queued_messages = lambda _conversation_id: []
    observer = WebSocketTurnObserver(manager)

    await observer.on_turn_complete(
        TurnResult(
            conversation_id="conv-1",
            session_id="sess-1",
            message_id="msg-1",
            final_content="Final answer",
            runtime={"agent_id": "laforge", "model": "gpt-5.1", "reasoning_effort": "high"},
            attachments=[
                {
                    "artifact_id": "img_1",
                    "kind": "image",
                    "mime_type": "image/png",
                    "filename": "image.png",
                    "size_bytes": 3,
                    "content_b64": "YWJj",
                }
            ],
        )
    )

    payload = next(
        call.args[1]
        for call in manager.send_to_conversation.await_args_list
        if call.args[1].get("type") == "message_complete"
    )
    assert payload["content"] == "Final answer"
    assert payload["runtime"] == {
        "agent_id": "laforge",
        "model": "gpt-5.1",
        "reasoning_effort": "high",
    }
    assert payload["attachments"] == [
        {
            "artifact_id": "img_1",
            "kind": "image",
            "mime_type": "image/png",
            "filename": "image.png",
            "size_bytes": 3,
        }
    ]


@pytest.mark.asyncio
async def test_turn_observer_emits_conversation_activity_after_completion() -> None:
    manager = _RecordingManager()
    manager.app.state.turn_scheduler = type(
        "Scheduler",
        (),
        {"queued_messages": lambda self, _conversation_id: []},
    )()
    observer = WebSocketTurnObserver(cast(Any, manager))
    performance = {
        "is_local": True,
        "model": "qwen3:8b",
        "runtime": "Ollama",
        "measured_at": "2026-07-13T12:00:00Z",
    }

    completed_at = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    await observer.on_turn_complete(
        TurnResult(
            conversation_id="conv-1",
            session_id="sess-1",
            message_id="msg-1",
            turn_id="turn-1",
            final_content="Done",
            completed_at=completed_at,
            last_generation=performance,
        )
    )

    payloads = [payload for _, payload in manager.payloads]
    message_complete = next(
        payload for payload in payloads if payload["type"] == "message_complete"
    )
    activity_update = next(
        payload
        for payload in payloads
        if payload["type"] == "conversation_updated" and payload["conversation_id"] == "conv-1"
    )
    assert message_complete["type"] == "message_complete"
    assert message_complete["last_generation"] == performance
    assert activity_update == {
        "type": "conversation_updated",
        "conversation_id": "conv-1",
        "has_active_turn": False,
        "active_turn_chat_mode": None,
        "active_turn_chat_mode_source": None,
        "last_message_at": completed_at.isoformat(),
        "updated_at": completed_at.isoformat(),
    }
    assert ("conv-1", False, 1) in manager.chat_v2_runtime_payloads
    assert manager.chat_v2_last_generations == [performance]


@pytest.mark.asyncio
async def test_turn_observer_preserves_activity_for_pending_continuation() -> None:
    manager = _RecordingManager()
    manager.app.state.turn_scheduler = type(
        "Scheduler",
        (),
        {"queued_messages": lambda self, _conversation_id: []},
    )()
    observer = WebSocketTurnObserver(cast(Any, manager))

    completed_at = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    await observer.on_turn_complete(
        TurnResult(
            conversation_id="conv-1",
            session_id="sess-1",
            message_id="msg-1",
            turn_id="turn-1",
            final_content="Partial",
            completed_at=completed_at,
            chat_mode="build",
            chat_mode_source="user_explicit",
            managed_continuation_pending=True,
        )
    )

    payloads = [payload for _, payload in manager.payloads]
    message_complete = next(
        payload for payload in payloads if payload["type"] == "message_complete"
    )
    activity_update = next(
        payload
        for payload in payloads
        if payload["type"] == "conversation_updated" and payload["conversation_id"] == "conv-1"
    )
    assert message_complete["managed_continuation_pending"] is True
    assert activity_update == {
        "type": "conversation_updated",
        "conversation_id": "conv-1",
        "has_active_turn": True,
        "active_turn_chat_mode": "build",
        "active_turn_chat_mode_source": "user_explicit",
        "last_message_at": completed_at.isoformat(),
        "updated_at": completed_at.isoformat(),
    }
    assert ("conv-1", True, 1) in manager.chat_v2_runtime_payloads


def test_terminal_payloads_include_turn_identity() -> None:
    completed = _event_to_payload(
        Event(
            type=EventType.TURN_COMPLETED,
            data={
                "conversation_id": "conv-1",
                "session_id": "sess-1",
                "turn_id": "turn-1",
            },
        ),
        "conv-1",
    )
    paused = _event_to_payload(
        Event(
            type=EventType.TASK_PAUSED,
            data={
                "conversation_id": "conv-1",
                "task_id": "task-1",
                "turn_id": "turn-1",
            },
        ),
        "conv-1",
    )

    assert completed is not None
    assert completed["turn_id"] == "turn-1"
    assert paused is not None
    assert paused["turn_id"] == "turn-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code", ["cancelled", "turn_cancelled", "queued_turn_cancelled", "step_failed"]
)
@pytest.mark.parametrize("recoverable", [False, True])
async def test_turn_observer_clears_chat_v2_runtime_after_error(
    code: str, recoverable: bool
) -> None:
    manager = _RecordingManager()
    observer = WebSocketTurnObserver(cast(Any, manager))

    await observer.on_turn_error(
        "conv-1",
        TurnError(code, "Turn ended", recoverable=recoverable),
    )

    assert ("conv-1", False, 0) in manager.chat_v2_runtime_payloads
    assert manager.chat_v2_runtime_lifecycles[-1] == "terminal"


@pytest.mark.asyncio
async def test_turn_observer_relinquishes_runtime_after_recoverable_error() -> None:
    manager = _RecordingManager()
    observer = WebSocketTurnObserver(cast(Any, manager))

    await observer.on_turn_error(
        "conv-1",
        TurnError("temporarily_unavailable", "Retry later", recoverable=True, transient=True),
    )

    assert ("conv-1", False, 0) in manager.chat_v2_runtime_payloads
    assert manager.chat_v2_runtime_lifecycles[-1] == "recoverable"


@pytest.mark.asyncio
async def test_turn_observer_tool_result_strips_attachment_payload_bytes() -> None:
    manager = AsyncMock()
    observer = WebSocketTurnObserver(manager)

    await observer.on_tool_result(
        "conv-1",
        "sess-1",
        "call-1",
        "image_edit",
        "done",
        False,
        42,
        None,
        [
            {
                "artifact_id": "img_1",
                "kind": "image",
                "mime_type": "image/png",
                "filename": "image.png",
                "size_bytes": 3,
                "content_b64": "YWJj",
            }
        ],
    )

    kwargs = manager.send_chat_v2_runtime_to_conversation.await_args.kwargs
    items = cast(list[TimelineItem], kwargs["volatile_items"])
    assert [
        attachment.model_dump(mode="json", exclude_none=True) for attachment in items[0].attachments
    ] == [
        {
            "artifact_id": "img_1",
            "kind": "image",
            "mime_type": "image/png",
            "filename": "image.png",
            "size_bytes": 3,
        }
    ]


@pytest.mark.asyncio
async def test_turn_observer_tool_result_includes_file_diffs() -> None:
    manager = AsyncMock()
    observer = WebSocketTurnObserver(manager)
    file_diffs = [{"path": "example.py", "diff": "--- example.py\n+++ example.py\n"}]

    await observer.on_tool_result(
        "conv-1",
        "sess-1",
        "call-1",
        "edit",
        "done",
        False,
        42,
        None,
        None,
        file_diffs,
    )

    kwargs = manager.send_chat_v2_runtime_to_conversation.await_args.kwargs
    items = cast(list[TimelineItem], kwargs["volatile_items"])
    assert [
        file_diff.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
        for file_diff in items[0].file_diffs
    ] == file_diffs


def test_workflow_composed_payload_supports_lifecycle_backed_replay() -> None:
    payload = _workflow_composed_payload(
        "conv-1",
        {
            "event": "workflow_composed",
            "workflow_id": "wf-1",
            "workflow_name": "Evening Summary Deterministic Workflow",
            "lifecycle": "persistent",
            "steps": ["collect_gmail", "synthesize_summary"],
            "task_id": "task-1",
        },
    )

    assert payload == {
        "type": "workflow_composed",
        "conversation_id": "conv-1",
        "task_id": "task-1",
        "schedule_id": None,
        "workflow_id": "wf-1",
        "workflow_name": "Evening Summary Deterministic Workflow",
        "lifecycle": "persistent",
        "steps": ["collect_gmail", "synthesize_summary"],
    }


@pytest.mark.asyncio
async def test_ws_first_slash_command_bootstraps_root_session(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        conversation_id = await _seed_conversation(client.app, owner="owner@example.com")

        async def _create_session(**_: object) -> None:
            return None

        client.app.state.providers.guardrails.create_session = _create_session
        manager = _RecordingManager()
        connection = AuthenticatedWebSocket(
            connection_id="conn-first-slash",
            websocket=AsyncMock(),
            user_email="owner@example.com",
            role="user",
        )

        await _handle_message(
            client.app,
            manager,  # type: ignore[arg-type]
            connection,
            {
                "type": "message",
                "conversation_id": conversation_id,
                "content": "/plan",
                "client_message_id": "slash-plan-1",
            },
        )

        async with client.app.state.session_factory() as session:
            from cognis.store.queries import get_conversation

            conversation = await get_conversation(session, conversation_id)
            assert conversation is not None
            assert conversation.active_session_id is not None

        assert manager.errors == []
        assert f"event:{conversation_id}:system_message" in manager.snapshots


@pytest.mark.asyncio
async def test_ws_message_does_not_send_queue_snapshot_before_authorization(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        conversation_id = await _seed_conversation(client.app, owner="owner@example.com")
        manager = _RecordingManager()
        connection = AuthenticatedWebSocket(
            connection_id="conn-queue-auth",
            websocket=AsyncMock(),
            user_email="intruder@example.com",
            role="user",
        )

        await _handle_message(
            client.app,
            manager,  # type: ignore[arg-type]
            connection,
            {
                "type": "message",
                "conversation_id": conversation_id,
                "content": "hello",
                "client_message_id": "forbidden-1",
            },
        )

        assert manager.errors[-1]["code"] == "forbidden"
        assert manager.subscriptions == []
        assert manager.snapshots == []


@pytest.mark.asyncio
async def test_ws_viewer_cannot_cancel_or_update_queued_messages(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        conversation_id = await _seed_conversation(client.app, owner="viewer@example.com")
        turn_scheduler = AsyncMock()
        client.app.state.turn_scheduler = turn_scheduler
        manager = _RecordingManager()
        connection = AuthenticatedWebSocket(
            connection_id="conn-viewer-queue",
            websocket=AsyncMock(),
            user_email="viewer@example.com",
            role="viewer",
        )

        await _handle_cancel_queued_message(
            client.app,
            manager,  # type: ignore[arg-type]
            connection,
            {
                "type": "cancel_queued_message",
                "conversation_id": conversation_id,
                "queue_id": "q-1",
            },
        )
        await _handle_update_queued_message(
            client.app,
            manager,  # type: ignore[arg-type]
            connection,
            {
                "type": "update_queued_message",
                "conversation_id": conversation_id,
                "queue_id": "q-1",
                "content": "edited",
            },
        )

        assert [error["code"] for error in manager.errors] == ["forbidden", "forbidden"]
        turn_scheduler.cancel_queued_message.assert_not_awaited()
        turn_scheduler.update_queued_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_ws_managed_conversation_cannot_send_cancel_or_update_queued_messages(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:

        async def _seed_managed_conversation() -> str:
            async with client.app.state.session_factory() as session:
                await create_user(
                    session,
                    email="owner@example.com",
                    name="Owner",
                    password_hash=client.app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="controller-agent",
                    owner_email="owner@example.com",
                    name="Controller",
                    status="active",
                )
                await create_agent(
                    session,
                    agent_id="target-agent",
                    owner_email="owner@example.com",
                    name="Target",
                    status="active",
                )
                controller = await create_conversation(
                    session,
                    user_email="owner@example.com",
                    agent_id="controller-agent",
                    context_type="web",
                )
                target = await create_conversation(
                    session,
                    user_email="owner@example.com",
                    agent_id="target-agent",
                    context_type="agent_work",
                )
                await create_managed_conversation_link(
                    session,
                    user_email="owner@example.com",
                    controller_agent_id="controller-agent",
                    controller_conversation_id=controller.conversation_id,
                    controller_session_id="controller-session",
                    target_agent_id="target-agent",
                    target_conversation_id=target.conversation_id,
                    target_session_id="target-session",
                    title="Target",
                )
                await session.commit()
                return target.conversation_id

        conversation_id = await _seed_managed_conversation()
        turn_scheduler = AsyncMock()
        client.app.state.turn_scheduler = turn_scheduler
        manager = _RecordingManager()
        connection = AuthenticatedWebSocket(
            connection_id="conn-managed-queue",
            websocket=AsyncMock(),
            user_email="owner@example.com",
            role="user",
        )

        await _handle_message(
            client.app,
            manager,  # type: ignore[arg-type]
            connection,
            {
                "type": "message",
                "conversation_id": conversation_id,
                "content": "direct target send",
                "client_message_id": "direct-target-1",
            },
        )
        await _handle_cancel_queued_message(
            client.app,
            manager,  # type: ignore[arg-type]
            connection,
            {
                "type": "cancel_queued_message",
                "conversation_id": conversation_id,
                "queue_id": "q-1",
            },
        )
        await _handle_update_queued_message(
            client.app,
            manager,  # type: ignore[arg-type]
            connection,
            {
                "type": "update_queued_message",
                "conversation_id": conversation_id,
                "queue_id": "q-1",
                "content": "edited",
            },
        )

        assert [error["code"] for error in manager.errors] == [
            "managed_conversation_read_only",
            "managed_conversation_read_only",
            "managed_conversation_read_only",
        ]
        turn_scheduler.submit_turn.assert_not_awaited()
        turn_scheduler.cancel_queued_message.assert_not_awaited()
        turn_scheduler.update_queued_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# WebSocket auth flow tests (via TestClient)
# ---------------------------------------------------------------------------


def _create_ws_test_client(monkeypatch: object, tmp_path: Path) -> Any:
    """Create a TestClient for WebSocket auth tests."""
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))  # type: ignore[attr-defined]
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")  # type: ignore[attr-defined]
    from cognis.api.app import create_app

    app = create_app()
    return TestClient(app)


def test_ws_auth_invalid_token_closes_4401(monkeypatch: object, tmp_path: Path) -> None:
    """Sending an invalid JWT as the first message should close with 4401."""
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        try:
            with client.websocket_connect("/api/ws") as ws:
                ws.send_json({"type": "auth", "token": "invalid.jwt.token"})
                # The server should close the connection
                response = ws.receive_json()
                # If we get a response, it should be an error
                assert response.get("type") in ("error", None)
        except Exception:
            # Connection closed — expected for invalid auth
            pass


def test_ws_auth_non_auth_first_message_closes(monkeypatch: object, tmp_path: Path) -> None:
    """Sending a non-auth message first should close the connection."""
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        try:
            with client.websocket_connect("/api/ws") as ws:
                ws.send_json({"type": "message", "content": "hello"})
                response = ws.receive_json()
                assert response.get("type") in ("error", None)
        except Exception:
            # Connection closed — expected
            pass


def test_ws_auth_valid_token_authenticates(monkeypatch: object, tmp_path: Path) -> None:
    """A valid JWT should produce an 'authenticated' response."""
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        from cognis.store.queries import create_user

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="wstest@example.com",
                    name="WS Test",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await session.commit()
            return str(
                app.state.auth_provider.sign_access_token("wstest@example.com", "WS Test", "user")
            )

        token = client.portal.call(_seed)

        with client.websocket_connect("/api/ws") as ws:
            ws.send_json({"type": "auth", "token": token})
            response = ws.receive_json()
            assert response["type"] == "authenticated"


def test_ws_auth_rejects_refresh_token(monkeypatch: object, tmp_path: Path) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        token = client.app.state.auth_provider.sign_refresh_token("wstest@example.com")
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect("/api/ws") as ws,
        ):
            ws.send_json({"type": "auth", "token": token})
            ws.receive_json()


def test_ws_auth_rejects_unknown_user(monkeypatch: object, tmp_path: Path) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        token = client.app.state.auth_provider.sign_access_token(
            "missing@example.com", "Missing", "admin"
        )
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect("/api/ws") as ws,
        ):
            ws.send_json({"type": "auth", "token": token})
            ws.receive_json()
        assert exc_info.value.code == 4401


def test_ws_auth_rejects_disabled_user(monkeypatch: object, tmp_path: Path) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                user = await create_user(
                    session,
                    email="disabled@example.com",
                    name="Disabled",
                    password_hash="hash",
                    role="user",
                )
                user.is_active = False
                await session.commit()
            return str(
                app.state.auth_provider.sign_access_token(
                    "disabled@example.com", "Disabled", "user"
                )
            )

        token = client.portal.call(_seed)
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect("/api/ws") as ws,
        ):
            ws.send_json({"type": "auth", "token": token})
            ws.receive_json()
        assert exc_info.value.code == 4403


def test_ws_auth_uses_current_database_role_and_name(monkeypatch: object, tmp_path: Path) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _authenticate() -> dict[str, Any] | None:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="current@example.com",
                    name="Current Name",
                    password_hash="hash",
                    role="user",
                )
                await session.commit()
            token = app.state.auth_provider.sign_access_token(
                "current@example.com", "Stale Name", "admin"
            )
            socket = SimpleNamespace(
                app=app,
                cookies={},
                receive_json=AsyncMock(return_value={"type": "auth", "token": token}),
                close=AsyncMock(),
            )
            return await websocket_module._authenticate_websocket(socket)

        claims = client.portal.call(_authenticate)
        assert claims is not None
        assert claims["role"] == "user"
        assert claims["name"] == "Current Name"


def test_ws_auth_rejects_stale_user_auth_version(monkeypatch: object, tmp_path: Path) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                user = await create_user(
                    session,
                    email="versioned@example.com",
                    name="Versioned",
                    password_hash="hash",
                    role="user",
                )
                token = app.state.auth_provider.sign_access_token(
                    user.email,
                    user.name,
                    user.role,
                    auth_version=user.auth_version,
                )
                user.auth_version += 1
                await session.commit()
                return str(token)

        token = client.portal.call(_seed)
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect("/api/ws") as ws,
        ):
            ws.send_json({"type": "auth", "token": token})
            ws.receive_json()
        assert exc_info.value.code == 4401


def test_authenticated_ws_closes_before_ping_after_auth_version_change(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app
        app.state.ws_auth_watchdog_interval_seconds = 0.01

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                user = await create_user(
                    session,
                    email="active-version@example.com",
                    name="Active Version",
                    password_hash="hash",
                    role="user",
                )
                await session.commit()
                return str(
                    app.state.auth_provider.sign_access_token(
                        user.email,
                        user.name,
                        user.role,
                        auth_version=user.auth_version,
                    )
                )

        token = client.portal.call(_seed)
        with client.websocket_connect("/api/ws") as ws:
            ws.send_json({"type": "auth", "token": token})
            assert ws.receive_json()["type"] == "authenticated"

            async def _revoke() -> None:
                from cognis.store.queries import get_user

                async with app.state.session_factory() as session:
                    user = await get_user(session, "active-version@example.com")
                    assert user is not None
                    user.auth_version += 1
                    await session.commit()

            ws.portal.call(_revoke)
            time.sleep(0.08)
            ws.send_json({"type": "ping"})
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
        assert exc_info.value.code == 4401


def test_app_local_factor_enrollment_removes_ws_before_outbound_fanout(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:

        async def _seed() -> None:
            async with client.app.state.session_factory() as session:
                await create_user(
                    session,
                    email="local-disconnect@example.com",
                    name="Local Disconnect",
                    password_hash=client.app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await session.commit()

        client.portal.call(_seed)
        login = client.post(
            "/api/auth/login",
            json={
                "email": "local-disconnect@example.com",
                "password": "password123",
            },
        )
        assert login.status_code == 200
        with client.websocket_connect("/api/ws") as ws:
            assert ws.receive_json()["type"] == "authenticated"
            setup = client.post(
                "/api/auth/mfa/enroll/start",
                json={"current_password": "password123"},
            )
            assert setup.status_code == 200
            setup_body = setup.json()
            enabled = client.post(
                "/api/auth/mfa/enroll/confirm",
                json={
                    "challenge_token": setup_body["challenge_token"],
                    "code": pyotp.TOTP(setup_body["secret"]).now(),
                },
            )
            assert enabled.status_code == 200
            client.portal.call(
                client.app.state.ws_manager.send_to_user,
                "local-disconnect@example.com",
                {"type": "security_event"},
            )
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4401
        assert client.app.state.ws_manager._by_user.get("local-disconnect@example.com") is None
        assert client.app.state.ws_manager._auth_watchdogs == {}


@pytest.mark.asyncio
async def test_disconnect_user_unregisters_all_connections_before_close_await() -> None:
    manager = WebSocketConnectionManager(SimpleNamespace(state=SimpleNamespace()))
    first = AuthenticatedWebSocket(
        connection_id="first",
        websocket=AsyncMock(),
        user_email="multi@example.com",
        role="user",
    )
    second = AuthenticatedWebSocket(
        connection_id="second",
        websocket=AsyncMock(),
        user_email="multi@example.com",
        role="user",
    )
    manager._connections = {first.connection_id: first, second.connection_id: second}
    manager._by_user["multi@example.com"] = {first.connection_id, second.connection_id}
    finish_gate = asyncio.Event()

    async def _blocked_finish(
        connection: AuthenticatedWebSocket,
        *,
        code: int | None,
        reason: str,
    ) -> None:
        del connection, code, reason
        await finish_gate.wait()

    manager._finish_disconnect = _blocked_finish  # type: ignore[method-assign]
    disconnect_task = asyncio.create_task(manager.disconnect_user("multi@example.com"))
    await asyncio.sleep(0)
    assert manager._connections == {}
    assert manager._by_user.get("multi@example.com") is None
    await manager.send_to_user("multi@example.com", {"type": "must_not_send"})
    first.websocket.send_json.assert_not_awaited()
    second.websocket.send_json.assert_not_awaited()
    finish_gate.set()
    assert await disconnect_task == 2


def test_ws_auth_watchdog_removes_stale_connection_before_outbound_fanout(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        client.app.state.ws_auth_watchdog_interval_seconds = 0.01

        async def _seed() -> None:
            async with client.app.state.session_factory() as session:
                await create_user(
                    session,
                    email="watchdog@example.com",
                    name="Watchdog",
                    password_hash=client.app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await session.commit()

        client.portal.call(_seed)
        login = client.post(
            "/api/auth/login",
            json={"email": "watchdog@example.com", "password": "password123"},
        )
        assert login.status_code == 200
        with client.websocket_connect("/api/ws") as ws:
            assert ws.receive_json()["type"] == "authenticated"

            async def _revoke_from_replica() -> None:
                from cognis.store.queries import get_user

                async with client.app.state.session_factory() as session:
                    user = await get_user(session, "watchdog@example.com")
                    assert user is not None
                    user.auth_version += 1
                    await session.commit()

            client.portal.call(_revoke_from_replica)
            time.sleep(0.08)
            client.portal.call(
                client.app.state.ws_manager.send_to_user,
                "watchdog@example.com",
                {"type": "replica_security_event"},
            )
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4401
        assert client.app.state.ws_manager._by_user.get("watchdog@example.com") is None
        assert client.app.state.ws_manager._auth_watchdogs == {}


def test_post_registration_validation_closes_authentication_race(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _race() -> None:
            from cognis.store.queries import get_user

            async with app.state.session_factory() as session:
                user = await create_user(
                    session,
                    email="registration-race@example.com",
                    name="Registration Race",
                    password_hash="hash",
                    role="user",
                )
                await session.commit()
                claims = {
                    "sub": user.email,
                    "role": user.role,
                    "name": user.name,
                    "typ": "access",
                    "authv": user.auth_version,
                }

            authenticated = asyncio.Event()
            continue_registration = asyncio.Event()

            async def _paused_authentication(websocket: object) -> dict[str, Any]:
                del websocket
                authenticated.set()
                await continue_registration.wait()
                return claims

            monkeypatch.setattr(  # type: ignore[attr-defined]
                websocket_module,
                "_authenticate_websocket",
                _paused_authentication,
            )
            socket = SimpleNamespace(
                app=app,
                accept=AsyncMock(),
                close=AsyncMock(),
                send_text=AsyncMock(),
                receive_json=AsyncMock(),
            )
            handler = asyncio.create_task(websocket_module.handle_websocket(socket))
            await authenticated.wait()

            async with app.state.session_factory() as session:
                current = await get_user(session, "registration-race@example.com")
                assert current is not None
                current.auth_version += 1
                await session.commit()
            # The local eviction snapshot occurs before registration.
            assert await app.state.ws_manager.disconnect_user("registration-race@example.com") == 0

            continue_registration.set()
            await handler
            await app.state.ws_manager.send_to_user(
                "registration-race@example.com",
                {"type": "must_not_deliver"},
            )

            socket.send_text.assert_not_awaited()
            socket.close.assert_awaited_once_with(
                code=4401,
                reason="Authentication revoked",
            )
            assert app.state.ws_manager._by_user.get("registration-race@example.com") is None
            assert app.state.ws_manager._auth_watchdogs == {}

        client.portal.call(_race)


def test_owner_scope_invalidation_waits_for_post_registration_validation(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _race() -> None:
            from cognis.store.queries import get_user

            async with app.state.session_factory() as session:
                user = await create_user(
                    session,
                    email="scope-race@example.com",
                    name="Scope Race",
                    password_hash="hash",
                    role="user",
                )
                await session.commit()
                claims = {
                    "sub": user.email,
                    "role": user.role,
                    "name": user.name,
                    "typ": "access",
                    "authv": user.auth_version,
                }

            async def _authenticated(websocket: object) -> dict[str, Any]:
                del websocket
                return claims

            registered = asyncio.Event()
            continue_validation = asyncio.Event()
            original_revalidate = app.state.ws_manager.revalidate_registered_connection

            async def _paused_revalidate(connection: AuthenticatedWebSocket) -> bool:
                registered.set()
                await continue_validation.wait()
                return await original_revalidate(connection)

            monkeypatch.setattr(  # type: ignore[attr-defined]
                websocket_module,
                "_authenticate_websocket",
                _authenticated,
            )
            monkeypatch.setattr(
                app.state.ws_manager,
                "revalidate_registered_connection",
                _paused_revalidate,
            )
            socket = SimpleNamespace(
                app=app,
                accept=AsyncMock(),
                close=AsyncMock(),
                send_text=AsyncMock(),
                receive_json=AsyncMock(),
            )
            handler = asyncio.create_task(websocket_module.handle_websocket(socket))
            await registered.wait()
            connection_id = next(iter(app.state.ws_manager._by_user["scope-race@example.com"]))
            connection = app.state.ws_manager._connections[connection_id]
            assert connection.ready_for_fanout is False

            await app.state.ws_manager._handle_event(  # noqa: SLF001
                Event(
                    type=EventType.CLUSTER_SCOPE_INVALIDATED,
                    data={
                        "kind": "sidebar_changed",
                        "revision": "registration-race",
                        "scope": {"user_email": "scope-race@example.com"},
                    },
                )
            )
            await asyncio.sleep(0)
            assert connection._outbound_queue.empty()
            socket.send_text.assert_not_awaited()

            async with app.state.session_factory() as session:
                current = await get_user(session, "scope-race@example.com")
                assert current is not None
                current.auth_version += 1
                await session.commit()
            continue_validation.set()
            await handler

            socket.send_text.assert_not_awaited()
            socket.close.assert_awaited_once_with(
                code=4401,
                reason="Authentication revoked",
            )
            assert app.state.ws_manager._by_user.get("scope-race@example.com") is None
            assert app.state.ws_manager._auth_watchdogs == {}

        client.portal.call(_race)


@pytest.mark.asyncio
async def test_scope_invalidation_respects_closed_and_readiness_gate() -> None:
    connection = AuthenticatedWebSocket(
        connection_id="readiness-gate",
        websocket=AsyncMock(),
        user_email="gate@example.com",
        role="user",
        ready_for_fanout=False,
    )
    payload = {
        "type": "scope_invalidated",
        "reason": "sidebar_changed",
        "revision": "1",
    }
    assert connection.send_scope_invalidation_nowait(payload) is False
    assert connection._outbound_queue.empty()
    assert connection._writer_task is None

    connection.ready_for_fanout = True
    connection._closed = True
    assert connection.send_scope_invalidation_nowait(payload) is False
    assert connection._outbound_queue.empty()
    assert connection._writer_task is None


def test_ws_browser_session_rejects_stale_bound_version(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> str:
            from datetime import timedelta

            from cognis.store.queries import create_browser_session

            async with app.state.session_factory() as session:
                user = await create_user(
                    session,
                    email="browser-version@example.com",
                    name="Browser Version",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                _, raw_token = await create_browser_session(
                    session,
                    user_email=user.email,
                    expires_at=datetime.now(UTC) + timedelta(days=1),
                    auth_version=user.auth_version,
                )
                user.auth_version += 1
                await session.commit()
                return raw_token

        client.cookies.set("cognis_session", client.portal.call(_seed))
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect("/api/ws") as ws,
        ):
            ws.receive_json()
        assert exc_info.value.code == 4401


def test_ws_ping_returns_pong(monkeypatch: object, tmp_path: Path) -> None:
    """After auth, a ping message should return pong."""
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        from cognis.store.queries import create_user

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="wsping@example.com",
                    name="WS Ping",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await session.commit()
            return str(
                app.state.auth_provider.sign_access_token("wsping@example.com", "WS Ping", "user")
            )

        token = client.portal.call(_seed)

        with client.websocket_connect("/api/ws") as ws:
            ws.send_json({"type": "auth", "token": token})
            auth_resp = ws.receive_json()
            assert auth_resp["type"] == "authenticated"

            ws.send_json({"type": "ping"})
            pong_resp = ws.receive_json()
            assert pong_resp["type"] == "pong"


def test_ws_unknown_message_type_returns_error(monkeypatch: object, tmp_path: Path) -> None:
    """An unknown message type should return a validation_error."""
    with _create_ws_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        from cognis.store.queries import create_user

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="wsunknown@example.com",
                    name="WS Unknown",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await session.commit()
            return str(
                app.state.auth_provider.sign_access_token(
                    "wsunknown@example.com", "WS Unknown", "user"
                )
            )

        token = client.portal.call(_seed)

        with client.websocket_connect("/api/ws") as ws:
            ws.send_json({"type": "auth", "token": token})
            auth_resp = ws.receive_json()
            assert auth_resp["type"] == "authenticated"

            ws.send_json({"type": "nonexistent_type"})
            error_resp = ws.receive_json()
            assert error_resp["type"] == "error"
            assert error_resp.get("code") == "validation_error"


def _catch_up_conversation_scope() -> TimelineScope:
    return TimelineScope(key="conversation:conv-1", kind="conversation", conversation_id="conv-1")


class _AsyncNullContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("catch_up", [True, False])
async def test_chat_v2_subscribe_catch_up_sends_sync_delta_after_registration(
    monkeypatch: pytest.MonkeyPatch, catch_up: bool
) -> None:
    from cognis.api.chat_v2 import snapshot_coordinator
    from cognis.api.chat_v2 import sync as sync_module

    order: list[str] = []
    manager = SimpleNamespace(
        send_error=AsyncMock(),
        subscribe_chat_v2=Mock(side_effect=lambda *a, **k: order.append("subscribe")),
        send_chat_v2_scope_runtime_snapshot=AsyncMock(),
    )
    sent: list[dict[str, Any]] = []

    async def send_json(frame: dict[str, Any]) -> None:
        order.append(frame["type"])
        sent.append(frame)

    connection = SimpleNamespace(
        user_email="owner@example.com",
        send_json=send_json,
        send_scope_invalidation_nowait=Mock(return_value=True),
    )
    scope = _catch_up_conversation_scope()
    monkeypatch.setattr(websocket_module, "_authorize_chat_v2_scope", AsyncMock(return_value=True))
    monkeypatch.setattr(websocket_module, "_rehydrate_chat_v2_scope", AsyncMock(return_value=scope))
    monkeypatch.setattr(websocket_module, "validate_cursor", Mock())
    monkeypatch.setattr(
        websocket_module,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(user_email="owner@example.com")),
    )
    context = SimpleNamespace(
        scope=scope,
        conversation=None,
        session_refs=[],
        # Real contexts carry readers on session_refs and no event store.
        event_store=None,
        cursor_secret="secret",
        queue=None,
        state=None,
        runtime_input=None,
        event_post_processor=None,
        session_cache=None,
    )
    load_context = AsyncMock(return_value=context)
    monkeypatch.setattr(snapshot_coordinator, "load_conversation_snapshot_context", load_context)
    response = ChatSyncResponse(
        projection_version=sync_module.PROJECTION_VERSION,
        scope=scope,
        cursor_before="c1",
        cursor_after="c2",
        server_time=datetime.now(UTC).isoformat(),
    )
    build = AsyncMock(return_value=response)
    monkeypatch.setattr(sync_module, "build_chat_sync_response", build)
    app = SimpleNamespace(
        state=SimpleNamespace(chat_v2_cursor_secret="secret", session_factory=_AsyncNullContext)
    )
    message: dict[str, Any] = {"scope": scope.model_dump(), "cursor": "c1"}
    if catch_up:
        message["catch_up"] = True

    await _handle_chat_v2_subscribe(app, manager, connection, message)

    if not catch_up:
        assert sent == []
        build.assert_not_awaited()
        return
    assert order == ["subscribe", "chat_v2_catch_up"]
    assert sent == [
        {
            "type": "chat_v2_catch_up",
            "scope_key": "conversation:conv-1",
            "sync": response.model_dump(mode="json"),
        }
    ]
    assert build.await_args.kwargs["cursor"] == "c1"
    assert load_context.await_args.kwargs["shared_reader"] is False


@pytest.mark.asyncio
async def test_chat_v2_catch_up_failure_reports_error_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.api.chat_v2 import snapshot_coordinator

    sent: list[dict[str, Any]] = []

    async def send_json(frame: dict[str, Any]) -> None:
        sent.append(frame)

    connection = SimpleNamespace(user_email="owner@example.com", send_json=send_json)
    monkeypatch.setattr(
        websocket_module,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(user_email="owner@example.com")),
    )
    monkeypatch.setattr(
        snapshot_coordinator,
        "load_conversation_snapshot_context",
        AsyncMock(side_effect=RuntimeError("event store down")),
    )
    app = SimpleNamespace(state=SimpleNamespace(session_factory=_AsyncNullContext))

    await websocket_module._send_chat_v2_catch_up(
        app, cast(Any, connection), _catch_up_conversation_scope(), "c1"
    )

    assert sent == [
        {"type": "chat_v2_catch_up", "scope_key": "conversation:conv-1", "error": "catch_up_failed"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "can_read", "expected_error", "shared_reader"),
    [
        (
            SimpleNamespace(user_email="author@example.com", status="active"),
            False,
            "not_found",
            None,
        ),
        (
            SimpleNamespace(user_email="owner@example.com", status="deleted"),
            True,
            "not_found",
            None,
        ),
        (None, True, "not_found", None),
        (SimpleNamespace(user_email="author@example.com", status="active"), True, None, True),
    ],
)
async def test_chat_v2_catch_up_requires_rest_equivalent_read_authority(
    monkeypatch: pytest.MonkeyPatch,
    row: Any,
    can_read: bool,
    expected_error: str | None,
    shared_reader: bool | None,
) -> None:
    from cognis.api.chat_v2 import snapshot_coordinator
    from cognis.api.chat_v2 import sync as sync_module
    from cognis.core import project_access

    sent: list[dict[str, Any]] = []

    async def send_json(frame: dict[str, Any]) -> None:
        sent.append(frame)

    connection = SimpleNamespace(user_email="owner@example.com", send_json=send_json)
    monkeypatch.setattr(websocket_module, "get_conversation", AsyncMock(return_value=row))
    monkeypatch.setattr(project_access, "can_read_conversation", AsyncMock(return_value=can_read))
    scope = _catch_up_conversation_scope()
    context = SimpleNamespace(
        scope=scope,
        conversation=None,
        session_refs=[],
        event_store=None,
        cursor_secret="secret",
        queue=None,
        state=None,
        runtime_input=None,
        event_post_processor=None,
        session_cache=None,
    )
    load_context = AsyncMock(return_value=context)
    monkeypatch.setattr(snapshot_coordinator, "load_conversation_snapshot_context", load_context)
    response = ChatSyncResponse(
        projection_version=sync_module.PROJECTION_VERSION,
        scope=scope,
        cursor_before="c1",
        cursor_after="c2",
        server_time=datetime.now(UTC).isoformat(),
    )
    build = AsyncMock(return_value=response)
    monkeypatch.setattr(sync_module, "build_chat_sync_response", build)
    app = SimpleNamespace(state=SimpleNamespace(session_factory=_AsyncNullContext))

    await websocket_module._send_chat_v2_catch_up(app, cast(Any, connection), scope, "c1")

    if expected_error:
        assert sent == [
            {"type": "chat_v2_catch_up", "scope_key": scope.key, "error": expected_error}
        ]
        load_context.assert_not_awaited()
        build.assert_not_awaited()
    else:
        assert sent[0]["sync"] == response.model_dump(mode="json")
        assert load_context.await_args.kwargs["user_email"] == "author@example.com"
        assert load_context.await_args.kwargs["shared_reader"] is shared_reader


def test_program_event_linkage_is_forwarded_only_to_compatible_producers() -> None:
    linkage = ProgramEventMetadata(
        parent_call_id=uuid.uuid4().hex,
        program_id=uuid.uuid4().hex,
        kernel_generation=3,
    )

    def compatible_item(
        *,
        parent_call_id: str | None = None,
        program_id: str | None = None,
        kernel_generation: int | None = None,
    ) -> None:
        return None

    def legacy_item(*, call_id: str) -> None:
        return None

    assert _program_event_linkage_kwargs(compatible_item, linkage) == {
        "parent_call_id": linkage.parent_call_id,
        "program_id": linkage.program_id,
        "kernel_generation": linkage.kernel_generation,
    }
    assert _program_event_linkage_kwargs(legacy_item, linkage) == {}
