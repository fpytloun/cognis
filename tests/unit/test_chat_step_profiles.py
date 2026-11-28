"""Step profiles in interactive chats and managed channel conversations."""

from __future__ import annotations

import json

import pytest

from cognis.core.agent_loop import (
    CONTROLLER_TOOL_SURFACE_DIRECT_CHAT,
    StepContext,
    direct_chat_inference_contract,
)
from cognis.core.step_profiles import (
    DIRECT_DEFAULT_PROFILE_ID,
    StepProfileMode,
    StepProfileRegistry,
)
from cognis.core.tool_router import TOOL_NOT_IN_PROFILE, ToolRouter
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationContext, ConversationModel
from cognis.models.tool import Permission, ToolCall
from tests.unit.test_step_profile_enforcement import (
    DELETE_NOTES,
    IN_PROFILE,
    OUT_OF_PROFILE,
    OWNER,
    READ_NOTES,
    _call,
    _loop,
    _profiles,
    _RecordingRouter,
    _registry,
    _ScriptedLLM,
    _stored,
)
from tests.unit.test_tool_router import _agent, _Executor, _Guardrails, _session

CONTRACT_STEP, _surface = direct_chat_inference_contract({})


def _chat(
    *,
    conversation_profile_id: str | None = None,
    agent_profile_id: str | None = None,
    platform_data: dict | None = None,
) -> StepContext:
    from tests.unit.test_agent_loop import _SessionStub

    return StepContext(
        step_definition=CONTRACT_STEP,
        session=_SessionStub(
            session_id="session-chat",
            intaris_session_id="session-chat",
            mnemory_session_id=None,
            user_email=OWNER,
            agent_id="agent-chat",
        ),
        conversation=ConversationModel(
            conversation_id="conversation-chat",
            user_email=OWNER,
            agent_id="agent-chat",
            step_profile_id=conversation_profile_id,
            context=ConversationContext(type="web", platform_data=platform_data or {}),
        ),
        agent=AgentDefinition(
            agent_id="agent-chat",
            owner_email=OWNER,
            name="Chat",
            tools={"step_profile_id": agent_profile_id} if agent_profile_id else None,
        ),
        tool_registry=_registry(READ_NOTES, DELETE_NOTES),
        controller_tool_surface=CONTROLLER_TOOL_SURFACE_DIRECT_CHAT,
    )


def _profile_store() -> StepProfileRegistry:
    return _profiles(
        _stored("chat-soft", StepProfileMode.SOFT, [IN_PROFILE, OUT_OF_PROFILE]),
        _stored("agent-hard", StepProfileMode.HARD, [IN_PROFILE]),
    )


def test_chat_without_conversation_or_agent_profile_resolves_exactly_as_before() -> None:
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())
    loop._step_profile_registry = _profile_store()

    resolved = loop._tool_profile(_chat())

    assert resolved == _profile_store().resolve_step_profile(CONTRACT_STEP)
    assert resolved.profile_id == DIRECT_DEFAULT_PROFILE_ID
    assert loop._tool_scope(_chat()) is None


def test_chat_precedence_is_conversation_then_agent_then_contract() -> None:
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())
    loop._step_profile_registry = _profile_store()

    by_conversation = loop._tool_profile(
        _chat(conversation_profile_id="chat-soft", agent_profile_id="agent-hard")
    )
    by_agent = loop._tool_profile(_chat(agent_profile_id="agent-hard"))

    assert (by_conversation.profile_id, by_conversation.level) == ("chat-soft", "conversation")
    # The agent's hard profile still bounds the conversation's soft one.
    scope = loop._tool_scope(
        _chat(conversation_profile_id="chat-soft", agent_profile_id="agent-hard")
    )
    assert scope is not None
    assert scope.admits(READ_NOTES) and not scope.admits(DELETE_NOTES)
    assert (by_agent.profile_id, by_agent.level, by_agent.mode) == (
        "agent-hard",
        "agent",
        StepProfileMode.HARD,
    )


def test_task_step_continuation_chat_keeps_the_step_run_profile_most_specific() -> None:
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())
    loop._step_profile_registry = _profile_store()
    platform_data = {"forked_from": "task_step", "step_profile_id": "chat-soft"}
    ctx = _chat(conversation_profile_id="agent-hard", platform_data=platform_data)
    ctx.step_definition, _ = direct_chat_inference_contract(platform_data)

    resolved = loop._tool_profile(ctx)

    assert (resolved.profile_id, resolved.level) == ("chat-soft", "step")
    assert [boundary.profile_id for boundary in resolved.boundaries] == ["agent-hard"]


@pytest.mark.asyncio
async def test_hard_conversation_profile_limits_a_real_chat_turn() -> None:
    llm = _ScriptedLLM(
        [
            _call("direct", OUT_OF_PROFILE, {}),
            _call("wrapped", "call_tool", {"tool": OUT_OF_PROFILE, "arguments": {}}),
            _call("allowed", IN_PROFILE, {}),
        ]
    )
    router = _RecordingRouter()
    loop = _loop(llm, router)
    loop._step_profile_registry = _profile_store()

    output = await loop.run_step(_chat(conversation_profile_id="agent-hard"))

    assert output is not None and output.error is None, output
    assert llm.results["direct"]["reason"] == TOOL_NOT_IN_PROFILE
    assert llm.results["wrapped"]["reason"] == TOOL_NOT_IN_PROFILE
    assert [name for name, _ in router.executed] == [IN_PROFILE]
    assert all(OUT_OF_PROFILE not in names for names in llm.tool_names)


CHANNEL_SNAPSHOT = {
    "managed_conversation_kind": "channel",
    "managed_creation_policy_snapshot": {
        "tool_ids": [
            f"builtin:{IN_PROFILE}",
            "builtin:agent_conversation_send_controller",
            "builtin:agent_conversation_complete",
        ],
        "explicit_tool_allowlist": [
            f"builtin:{IN_PROFILE}",
            "builtin:agent_conversation_send_controller",
            "builtin:agent_conversation_complete",
        ],
        "memory_search_safety_permitted": False,
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation_profile_id", [None, "chat-soft"])
async def test_channel_allowlist_is_a_hard_boundary_enforced_by_the_router(
    conversation_profile_id: str | None,
) -> None:
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())
    loop._step_profile_registry = _profile_store()
    ctx = _chat(conversation_profile_id=conversation_profile_id, platform_data=CHANNEL_SNAPSHOT)
    scope = loop._tool_scope(ctx)
    assert scope is not None
    guardrails = _Guardrails()
    executor = _Executor()
    router = ToolRouter(guardrails=guardrails, non_bypassable_patterns=[])

    rejected = await router.execute(
        ToolCall(call_id="outside", name=OUT_OF_PROFILE, arguments={}),
        _session(),
        _agent({"*": Permission.EVALUATE}),
        ctx.tool_registry,
        executor,
        tool_scope=scope,
    )

    # Whatever the conversation profile says, the creation allowlist holds.
    assert rejected.is_error
    assert json.loads(rejected.output)["reason"] == TOOL_NOT_IN_PROFILE
    assert guardrails.evaluate_calls == 0 and executor.calls == 0
    assert scope.admits(READ_NOTES)
    child_controls = ("agent_conversation_send_controller", "agent_conversation_complete")
    assert all(scope.admits_call(name, ctx.tool_registry) for name in child_controls)
    assert not scope.admits_call("delegate", ctx.tool_registry)


def test_channel_without_a_snapshot_admits_no_tool() -> None:
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())
    ctx = _chat(platform_data={"managed_conversation_kind": "channel"})

    scope = loop._tool_scope(ctx)

    assert scope is not None
    assert not scope.admits(READ_NOTES)


def test_continuation_without_a_recorded_step_profile_follows_the_chat_profile() -> None:
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())
    loop._step_profile_registry = _profile_store()
    # The step ran without a stored profile: only the contract fallback is named.
    platform_data = {"forked_from": "task_step", "task_id": "task-1"}
    ctx = _chat(conversation_profile_id="chat-soft", platform_data=platform_data)
    ctx.step_definition, _ = direct_chat_inference_contract(platform_data)

    resolved = loop._tool_profile(ctx)

    assert (resolved.profile_id, resolved.level) == ("chat-soft", "conversation")


@pytest.mark.asyncio
async def test_channel_turn_dispatches_only_allowlisted_tools_through_the_router() -> None:
    llm = _ScriptedLLM(
        [
            _call("search", "search_tools", {"query": "date arithmetic"}),
            _call("direct", OUT_OF_PROFILE, {}),
            _call("allowed", IN_PROFILE, {}),
        ]
    )
    router = _RecordingRouter()
    loop = _loop(llm, router)
    loop._step_profile_registry = _profile_store()
    # The owner chose a broad soft profile for the channel; the snapshot still holds.
    ctx = _chat(conversation_profile_id="chat-soft", platform_data=CHANNEL_SNAPSHOT)

    output = await loop.run_step(ctx)

    assert output is not None and output.error is None, output
    # A rejected or malformed search must not pass as "the tool was not found".
    assert "matches" in llm.results["search"], llm.results["search"]
    found = {match["tool_id"] for match in llm.results["search"]["matches"]}
    assert f"builtin:{OUT_OF_PROFILE}" not in found
    assert llm.results["direct"]["reason"] == TOOL_NOT_IN_PROFILE
    # The admitted call reaches the router with the channel scope, which then
    # runs Intaris as in test_in_profile_call_is_still_evaluated_by_intaris.
    assert [name for name, _ in router.executed] == [IN_PROFILE]
    scope = router.executed[0][1]
    assert scope is not None and not scope.admits(DELETE_NOTES)
    assert all(OUT_OF_PROFILE not in names for names in llm.tool_names)


def _document_chat(profile_id: str) -> dict:
    return {"kind": "document_chat", "document_chat": {"step_profile": profile_id, "actions": []}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("task step", "Step profile 'gone' is no longer available (selected by the task)."),
        ("chat", "Step profile 'gone' is no longer available (selected by the conversation)."),
        ("agent", "Step profile 'gone' is no longer available (selected by the agent)."),
        ("channel", "Step profile 'gone' is no longer available (selected by the conversation)."),
        (
            "document chat",
            "Step profile 'gone' is no longer available (selected by the document chat).",
        ),
        (
            "soft document chat",
            "Step profile 'chat-soft' is no longer available: the document chat needs a hard "
            "profile.",
        ),
    ],
)
async def test_a_turn_whose_step_profile_is_unavailable_is_refused_with_its_reason(
    case: str, expected: str
) -> None:
    from tests.unit.test_step_profile_enforcement import _turn

    llm = _ScriptedLLM([_call("never", IN_PROFILE, {})])
    router = _RecordingRouter()
    loop = _loop(llm, router)
    loop._step_profile_registry = _profile_store()
    if case == "task step":
        ctx = _turn(StepProfileMode.SOFT)
        ctx.task_step_profile_id = "gone"
    elif case == "chat":
        ctx = _chat(conversation_profile_id="gone")
    elif case == "agent":
        ctx = _chat(agent_profile_id="gone")
    elif case == "channel":
        ctx = _chat(conversation_profile_id="gone", platform_data=CHANNEL_SNAPSHOT)
    else:
        data = _document_chat("gone" if case == "document chat" else "chat-soft")
        ctx = _chat(platform_data=data)
        ctx.step_definition, _ = direct_chat_inference_contract(data)
    recorded: list = []
    record_events = loop.providers.guardrails.record_events

    async def capture(*args, **kwargs):
        recorded.extend(kwargs.get("events") or [])
        return await record_events(*args, **kwargs)

    loop.providers.guardrails.record_events = capture

    output = await loop.run_step(ctx)

    assert output is not None
    assert (output.error, output.summary) == (expected, expected)
    assert output.metadata["error_code"] == "step_profile_unavailable"
    # Refused before the model is asked or any tool runs: no fallback rules.
    assert llm.tool_names == []
    assert router.executed == []
    # The chat's turn error keeps the code, and its durable history the reason.
    from cognis.core.turn_scheduler import (
        _durable_turn_error_detail,
        _turn_error_from_step_output,
    )

    turn_error = _turn_error_from_step_output(output)
    assert turn_error is not None
    assert (turn_error.code, turn_error.transient) == ("step_profile_unavailable", False)
    assert _durable_turn_error_detail(turn_error) == expected
    # A document chat reader sees why the message was not answered.
    from cognis.api.chat_v2.event_store import RawSessionEvent
    from cognis.api.chat_v2.normalizer import normalize_session_events
    from cognis.api.chat_v2.projector import project_timeline
    from cognis.api.document_chat_transcript import project_items

    raw = [
        RawSessionEvent(
            store_id="intaris", session_id="s", seq=seq, type=event.type, data=event.data
        )
        for seq, event in enumerate(recorded, 1)
    ]
    transcript = project_items(
        project_timeline(normalize_session_events(raw).events).timeline.items
    )
    assert [(item.event, item.status, item.label) for item in transcript] == [
        ("refused", "failed", expected)
    ]


@pytest.mark.asyncio
async def test_a_refusal_is_never_retried_whatever_the_profile_is_called() -> None:
    from cognis.core.turn_scheduler import _turn_error_from_step_output

    # Every word a transient-failure heuristic looks for, in one profile ID.
    profile_id = "dns-timeout-timed-out-temporary-circuit-breaker-status-503"
    loop = _loop(_ScriptedLLM([]), _RecordingRouter())
    loop._step_profile_registry = _profile_store()

    output = await loop.run_step(_chat(conversation_profile_id=profile_id))

    assert output is not None and profile_id in output.error
    turn_error = _turn_error_from_step_output(output)
    assert turn_error is not None
    assert (turn_error.code, turn_error.transient) == ("step_profile_unavailable", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [True, False])
async def test_a_task_step_with_interrupted_calls_is_not_failed_past_them(pending: bool) -> None:
    from cognis.core.step_profiles import StepProfileUnavailableError
    from cognis.core.task_execution import TaskExecutionFence
    from tests.unit.test_step_profile_enforcement import _turn

    class _InterruptedFence(TaskExecutionFence):
        def __init__(self, batches: dict) -> None:
            self.batches = batches

        async def recovery_batches(self) -> dict:
            return self.batches

    batches = {"turn-1": {"tool_calls": [{"call_id": "c1", "tool_name": IN_PROFILE}]}}
    llm = _ScriptedLLM([_call("never", IN_PROFILE, {})])
    loop = _loop(llm, _RecordingRouter())
    loop._step_profile_registry = _profile_store()
    ctx = _turn(StepProfileMode.SOFT)
    ctx.task_step_profile_id = "gone"
    ctx.execution_fence = _InterruptedFence(batches if pending else {})

    if pending:
        # The workflow pauses the task (recovery blocked) and keeps the calls.
        with pytest.raises(StepProfileUnavailableError, match="'gone' is no longer available"):
            await loop.run_step(ctx)
    else:
        output = await loop.run_step(ctx)
        assert output is not None and output.metadata["error_code"] == "step_profile_unavailable"
    assert llm.tool_names == []
