"""Creating managed channels: which tools a controller can grant and how.

Runs ``agent_conversation_create_channel`` through the production application
wiring (SQLite, agent loop, scheduler, managed channel service). Only external
providers and the channel transport are replaced.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from cognis.api import app as app_module
from cognis.channels.target_refs import ChannelTargetRef, ChannelTargetRefCodec
from cognis.core.agent_loop import CONTROLLER_TOOL_SURFACE_DIRECT_CHAT
from cognis.models.channel import ChannelCapabilities
from cognis.models.config import ModelInfo
from cognis.models.tool import ToolCall
from cognis.models.workflow import StepProfileMode
from cognis.store import queries
from cognis.tools.builtin.memory import MEMORY_ADD_TOOL as MEMORY_ADD
from tests.unit.test_agent_loop import _background_work_ctx, _FakeReminderLLM, _RecordingGuardrails
from tests.unit.test_step_profile_enforcement import (
    DELETE_NOTES,
    IN_PROFILE,
    OUT_OF_PROFILE,
    READ_NOTES,
    _profiles,
    _registry,
    _stored,
)

OWNER = "owner@example.com"
CONTROLS = {"agent_conversation_send_controller", "agent_conversation_complete"}


class _ChildLLM(_FakeReminderLLM):
    """Answers every child turn and records the tool names it was offered."""

    def __init__(self) -> None:
        super().__init__()
        self.offered: list[set[str]] = []

    async def clear_inference_limits(self, provider) -> int:
        return 0

    async def stream_generate(self, messages, **kwargs):
        self.calls.append(messages)
        self.offered.append(
            {tool["function"]["name"] for tool in kwargs.get("tools") or [] if "function" in tool}
        )
        yield {"choices": [{"delta": {"content": "Hello from the channel."}}]}


@pytest.fixture
async def channel_app(tmp_path, monkeypatch):
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'grant.db'}")
    monkeypatch.setenv("COGNIS_SERVE_UI", "false")
    monkeypatch.setenv("COGNIS_REDIS_URL", "")
    build_registry = app_module.build_provider_registry
    llm = _ChildLLM()
    llm.set_artifact_store = lambda store: None
    llm.set_reauthorization_observer = lambda observer: None
    llm.close = AsyncMock()
    llm.aclose = AsyncMock()
    llm.resolve_model = AsyncMock(return_value="test-model")
    llm.get_model_info = AsyncMock(return_value=ModelInfo(model_id="test-model"))
    llm.count_messages_tokens = lambda messages, *args, **kwargs: len(str(messages)) // 4
    guardrails = _RecordingGuardrails()
    guardrails.client = SimpleNamespace(aclose=AsyncMock())
    original_record_events = guardrails.record_events

    async def record_events(*args, **kwargs):
        previous = len(guardrails.recorded_events)
        result = await original_record_events(*args, **kwargs)
        return result.model_copy(
            update={"first_seq": previous + 1, "last_seq": len(guardrails.recorded_events)}
        )

    async def read_events(**kwargs):
        after = kwargs.get("after_seq") or 0
        return SimpleNamespace(
            events=[
                {"seq": index, **event.model_dump(mode="json")}
                for index, event in enumerate(guardrails.recorded_events, 1)
                if index > after
            ],
            last_seq=len(guardrails.recorded_events),
            has_more=False,
            missing_stream_fallback_used=False,
        )

    guardrails.record_events = record_events
    guardrails.read_events = read_events
    guardrails.create_session = AsyncMock()
    guardrails.add_event_append_listener = lambda listener: None
    guardrails.remove_event_append_listener = lambda listener: None
    guardrails.close = AsyncMock()
    guardrails.set_status = AsyncMock()
    guardrails.update_session = AsyncMock()
    guardrails.update_session_policy = AsyncMock(
        side_effect=lambda _session_id, **configuration: configuration["policy"]
    )
    memory = AsyncMock()
    memory.health.return_value = SimpleNamespace(status="healthy")
    adapter = SimpleNamespace(
        start=AsyncMock(),
        stop=AsyncMock(),
        sync_profile=AsyncMock(),
        send_message=AsyncMock(return_value="platform-message"),
        capabilities=ChannelCapabilities(),
        channel_type="signal",
    )
    monkeypatch.setattr("cognis.channels.manager._create_adapter", lambda _: adapter)

    def external_providers(*args, **kwargs):
        providers = build_registry(*args, **kwargs)
        providers.llm = llm
        providers.guardrails = guardrails
        providers.memory = memory
        return providers

    monkeypatch.setattr(app_module, "build_provider_registry", external_providers)
    app = app_module.create_app()
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(app.router.lifespan_context(app))
        factory = app.state.session_factory
        async with factory() as session:
            await queries.create_user(session, OWNER, "Owner", "hash")
            executor = await queries.create_executor(
                session,
                name="Isolated test executor",
                owner_email=OWNER,
                enabled_tools=[],
                enabled_tool_groups=[],
                config={"workspace_root": str(tmp_path)},
            )
            for agent_id in ("controller", "target"):
                await queries.create_agent(
                    session,
                    agent_id=agent_id,
                    owner_email=OWNER,
                    name=agent_id,
                    status="active",
                    llm_config={"provider_id": "test", "model": "test-model"},
                    execution={"executor_id": executor.executor_id},
                    capabilities={"memory_backend": "none", "guardrails_backend": "none"},
                )
            controller = await queries.create_conversation(session, OWNER, "controller", "web")
            await queries.create_channel_account(
                session,
                account_id="account-1",
                channel_type="signal",
                display_name="Signal",
                agent_id="target",
                user_email=OWNER,
            )
            await queries.upsert_channel_observed_target(
                session,
                user_email=OWNER,
                account_id="account-1",
                channel_type="signal",
                chat_id="chat-1",
                sender_id="sender-1",
                chat_kind="direct",
                display_name="Participant",
            )
            await session.commit()
        app.state.agent_loop._step_profile_registry = _profiles(
            _stored("channel-profile", StepProfileMode.SOFT, [IN_PROFILE, "memory_add"]),
            _stored("agent-hard", StepProfileMode.HARD, [IN_PROFILE]),
        )
        target_ref = ChannelTargetRefCodec(
            app.state.agent_loop.providers.channel_target_ref_secret
        ).encode(
            ChannelTargetRef(
                kind="target",
                user_email=OWNER,
                account_id="account-1",
                channel_type="signal",
                chat_id="chat-1",
                chat_kind="direct",
                sender_id="sender-1",
            )
        )
        yield SimpleNamespace(
            app=app,
            llm=llm,
            factory=factory,
            controller=controller,
            target_ref=target_ref,
            adapter=adapter,
        )


async def _create(env: Any, **arguments: Any) -> dict[str, Any]:
    ctx = _background_work_ctx(env.controller.conversation_id)
    ctx.session.user_email = OWNER
    ctx.agent.agent_id = "controller"
    ctx.agent.owner_email = OWNER
    ctx.controller_tool_surface = CONTROLLER_TOOL_SURFACE_DIRECT_CHAT
    ctx.tool_registry = _registry(READ_NOTES, DELETE_NOTES, MEMORY_ADD)
    result = await env.app.state.agent_loop._handle_managed_conversation_tool(
        ToolCall(
            call_id="create-channel",
            name="agent_conversation_create_channel",
            arguments={
                "target_ref": env.target_ref,
                "agent_id": "target",
                "objective": "Answer the participant's question.",
                "initial_message": "Greet the participant.",
                "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
                **arguments,
            },
        ),
        ctx=ctx,
    )
    payload = json.loads(result.output)
    assert result.is_error == (payload["status"] == "error")
    return payload


async def _snapshot(env: Any, payload: dict[str, Any]) -> dict[str, Any]:
    async with env.factory() as session:
        link = await queries.get_managed_conversation_link(
            session, payload["conversation"]["link_id"]
        )
    return dict(link.creation_policy_snapshot)


async def _first_child_tools(env: Any) -> set[str]:
    async with asyncio.timeout(15):
        while not env.llm.offered:
            await asyncio.sleep(0.02)
    return env.llm.offered[0]


@pytest.mark.asyncio
async def test_write_deliverable_can_be_granted_and_reaches_the_channel_agent(channel_app):
    payload = await _create(channel_app, allowed_tools=["write_deliverable", IN_PROFILE])

    assert payload["status"] == "created", payload
    snapshot = await _snapshot(channel_app, payload)
    assert set(snapshot["explicit_tool_allowlist"]) == {
        "builtin:write_deliverable",
        f"builtin:{IN_PROFILE}",
        "builtin:agent_conversation_send_controller",
        "builtin:agent_conversation_complete",
    }
    offered = await _first_child_tools(channel_app)
    assert {"write_deliverable", *CONTROLS} <= offered
    assert "attach_artifact" not in offered


@pytest.mark.asyncio
async def test_step_profile_selects_the_channel_tools_and_unions_with_explicit_tools(channel_app):
    payload = await _create(
        channel_app, step_profile_id="channel-profile", allowed_tools=["attach_artifact"]
    )

    assert payload["status"] == "created", payload
    snapshot = await _snapshot(channel_app, payload)
    # The profile's memory_add is dropped by the channel memory floor, and its
    # rules never reach tools this controller turn cannot call.
    assert set(snapshot["explicit_tool_allowlist"]) == {
        f"builtin:{IN_PROFILE}",
        "builtin:attach_artifact",
        "builtin:agent_conversation_send_controller",
        "builtin:agent_conversation_complete",
    }
    assert snapshot["step_profile_id"] == "channel-profile"
    offered = await _first_child_tools(channel_app)
    assert {"attach_artifact", *CONTROLS} <= offered
    assert OUT_OF_PROFILE not in offered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "code", "message"),
    [
        ({"allowed_tools": ["memory_add"]}, "managed_channel_tool_unavailable", "memory_add"),
        ({"allowed_tools": ["bash"]}, "managed_channel_tool_unavailable", "bash"),
        # Only execution-contract tools this controller turn exposes can be granted.
        ({"allowed_tools": ["todo_write"]}, "managed_channel_tool_unavailable", "todo_write"),
        ({"step_profile_id": "missing"}, "step_profile_unavailable", "missing"),
        ({}, None, "allowed_tools or step_profile_id"),
    ],
)
async def test_ungrantable_tools_and_profiles_are_rejected_before_creation(
    channel_app, arguments, code, message
):
    payload = await _create(channel_app, **arguments)

    assert payload["status"] == "error"
    assert payload.get("code") == code
    assert message in payload["message"]
    async with channel_app.factory() as session:
        assert not await queries.list_managed_conversation_links(session, user_email=OWNER)
    assert not channel_app.llm.offered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target_tools",
    [
        {"disabled_tools": [IN_PROFILE]},
        # A builtin allowlist that leaves the tool out selects it away too.
        {"builtin_tools": [OUT_OF_PROFILE]},
    ],
)
async def test_tools_the_target_agent_does_not_use_cannot_be_granted(channel_app, target_tools):
    async with channel_app.factory() as session:
        await queries.update_agent(session, "target", updates={"tools": target_tools})
        await session.commit()

    explicit = await _create(channel_app, allowed_tools=[IN_PROFILE])
    assert explicit["status"] == "error"
    assert explicit.get("code") == "managed_channel_tool_unavailable"
    assert IN_PROFILE in explicit["message"]

    payload = await _create(
        channel_app, step_profile_id="channel-profile", allowed_tools=["write_deliverable"]
    )
    assert payload["status"] == "created", payload
    snapshot = await _snapshot(channel_app, payload)
    assert set(snapshot["explicit_tool_allowlist"]) == {
        "builtin:write_deliverable",
        "builtin:agent_conversation_send_controller",
        "builtin:agent_conversation_complete",
    }


@pytest.mark.asyncio
async def test_a_hard_target_profile_keeps_the_channel_controls_and_grants(channel_app):
    async with channel_app.factory() as session:
        await queries.update_agent(
            session, "target", updates={"tools": {"step_profile_id": "agent-hard"}}
        )
        await session.commit()

    payload = await _create(channel_app, allowed_tools=[IN_PROFILE, "write_deliverable"])

    assert payload["status"] == "created", payload
    offered = await _first_child_tools(channel_app)
    assert {IN_PROFILE, "write_deliverable", *CONTROLS} <= offered


def test_channel_scope_decides_controls_and_deliverable_tools_at_dispatch() -> None:
    from cognis.core.step_profiles import channel_allowlist_boundary, with_boundary
    from cognis.core.tool_router import tool_scope_for

    agent_hard = _profiles(
        _stored("agent-hard", StepProfileMode.HARD, [IN_PROFILE])
    ).resolve_reference("agent-hard", "agent")
    grant = [
        f"builtin:{IN_PROFILE}",
        "builtin:write_deliverable",
        *(f"builtin:{name}" for name in CONTROLS),
    ]
    scope = tool_scope_for(
        with_boundary(
            agent_hard,
            channel_allowlist_boundary({"tool_ids": grant, "explicit_tool_allowlist": grant}),
        )
    )
    registry = _registry(READ_NOTES, DELETE_NOTES)

    assert scope is not None
    for name in (IN_PROFILE, "write_deliverable", *CONTROLS):
        assert scope.admits_call(name, registry), name
    for name in (OUT_OF_PROFILE, "attach_artifact"):
        assert not scope.admits_call(name, registry), name
    # Other execution-contract tools keep their usual exemption.
    assert scope.admits_call("todo_write", registry)
