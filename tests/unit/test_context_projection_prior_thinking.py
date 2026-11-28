"""A turn-start projection leaves out the native thinking of earlier turns.

Rule (docs/guide/context-management.md): when the first request of a turn is
projected anyway, it also leaves out every thinking block recorded before the new
user message, as a decision anchored to that user event. Writing the decision is
gated by ``session.prior_thinking_projection_enabled`` (on by default). Expected
values are the thinking signatures the provider still receives, derived from the
event order: only blocks recorded at or after the anchor (and the live turn) remain.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.bootstrap import run_schema_bootstrap
from cognis.core.context import ContextAssembler, ContextAssemblyResult, events_to_messages
from cognis.core.context_projection import (
    ContextProjectionPolicy,
    apply_projection_decisions,
    context_projection_log_fields,
    omit_prior_thinking_decision,
    prior_thinking_anchor,
    project_tool_history,
)
from cognis.core.message_markers import PROJECTION_EVENT_SEQS, RECOVERY_CALL_ID, TURN_BOUNDARY
from cognis.core.session_cache import CachedEvent, SessionCache
from cognis.models.config import ModelInfo
from cognis.models.session import SessionEvent, SessionModel
from cognis.providers.llm.anthropic.contracts import AnthropicNativeEnvelope, native_chain_id
from cognis.providers.llm.anthropic.integration import (
    OFFICIAL_MESSAGES_ENDPOINT,
    build_native_request,
)
from cognis.providers.llm.anthropic.thinking_replay import (
    REPLAY_FINGERPRINTS,
    seal_thinking_replay,
)
from cognis.providers.llm.anthropic.transport import _payload
from cognis.providers.llm.message_projection import project_messages_for_provider
from cognis.store.database import create_engine, create_session_factory
from cognis.store.queries import upsert_setting
from tests.unit.test_context_assembler import (
    _agent,
    _conversation,
    _ExplicitCacheLLM,
    _IntarisHistory,
    _Memory,
    _session,
    _SessionManager,
)
from tests.unit.test_session_manager import (
    SessionManager,
    _Providers,
    _session_factory,
    _StreamGuardrails,
)

ENVELOPE = "_anthropic_native_envelope"
SETTING = "session.prior_thinking_projection_enabled"
TURN = "turn-new"
# A context window whose prompt budget puts the reentry history above the trigger.
TIGHT_WINDOW = 7_000
OPUS = "claude-opus-5-5"
READ_TOOL = {
    "type": "function",
    "function": {
        "name": "read",
        "description": "Read",
        "parameters": {"type": "object", "properties": {}},
    },
}
PROVIDER = SimpleNamespace(
    provider_id="anthropic",
    location="controller",
    config={"preset": "anthropic", "auth_config": {"mode": "secret"}},
)


@pytest.fixture
async def settings(tmp_path: Any) -> AsyncIterator[Any]:
    """A real settings table; tests set the rollout flag through it."""

    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'settings.db'}")
    await run_schema_bootstrap(engine)
    factory = create_session_factory(engine)

    async def set_enabled(value: bool) -> None:
        async with factory() as db_session:
            await upsert_setting(db_session, SETTING, value, "session")
            await db_session.commit()

    yield SimpleNamespace(factory=factory, set_enabled=set_enabled)
    await engine.dispose()


async def _assemble(
    intaris: _IntarisHistory,
    cache: SessionCache,
    settings: Any,
    *,
    first_turn_request: bool = True,
    profile_switch_reentry: bool = False,
    llm: Any | None = None,
) -> ContextAssemblyResult:
    assembler = ContextAssembler(
        memory=_Memory(),
        guardrails=intaris,
        llm=llm or _ExplicitCacheLLM(),
        session_cache=cache,
        session_manager=_SessionManager(),
        session_factory=settings.factory,
    )
    return await assembler.assemble(
        session=_session(),
        conversation=_conversation(),
        agent=_agent(),
        user_message="Continue",
        # The recorded user event's metadata, as the agent loop passes it.
        user_message_metadata=dict(_user("Continue")["data"]["message_metadata"]),
        skip_memory=True,
        # A profile-switch reentry, as the agent loop sends it.
        skip_user_message=profile_switch_reentry,
        required_turn_id=TURN if profile_switch_reentry else None,
        first_turn_request=first_turn_request,
    )


async def _switch_profile(intaris: _IntarisHistory, cache: SessionCache) -> None:
    """Record the durable switch boundary a profile-switch reentry requires."""

    await _record(
        intaris,
        cache,
        [
            {
                "type": "tool_call",
                "data": {
                    "call_id": "call-switch",
                    "name": "switch_agent_profile",
                    "arguments": "{}",
                    "turn_id": TURN,
                },
            },
            {
                "type": "tool_result",
                "data": {
                    "call_id": "call-switch",
                    "name": "switch_agent_profile",
                    "result": "switched",
                    "turn_id": TURN,
                },
            },
            {
                "type": "lifecycle",
                "data": {
                    "event": "system_notice",
                    "kind": "agent_profile_changed",
                    "call_id": "call-switch",
                    "turn_id": TURN,
                },
            },
        ],
    )


def _native_wire(messages: list[dict[str, Any]]) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """Run assembled messages through the provider projection and native transport."""

    projected = project_messages_for_provider(
        messages,
        provider=PROVIDER,
        llm_api="chat_completions",
        preserve_internal_fields=frozenset(
            {"_anthropic_native_envelope", "_anthropic_thinking_blocks", "_tool_is_error"}
        ),
    ).messages
    context, request, bundle = build_native_request(
        provider=PROVIDER,
        model=OPUS,
        model_info=ModelInfo(model_id=OPUS),
        messages=projected,
        request_kwargs={"tools": [deepcopy(READ_TOOL)], "thinking": {"type": "adaptive"}},
        credential_ref="$credential:anthropic",
    )
    return context, request, _payload(context, request, bundle, stream=False)


def _without_cache(value: Any) -> Any:
    """Drop cache annotations, which move between requests and bind nothing."""

    if isinstance(value, dict):
        return {key: _without_cache(item) for key, item in value.items() if key != "cache_control"}
    if isinstance(value, list):
        return [_without_cache(item) for item in value]
    return value


def _wire_thinking(wire: dict[str, Any]) -> list[str]:
    return [
        block["signature"]
        for message in wire["messages"]
        for block in message["content"]
        if block.get("type") == "thinking"
    ]


def _sealed_response(
    messages: list[dict[str, Any]], signature: str, blocks: list[dict[str, Any]], stop: str
) -> dict[str, Any]:
    """A model response to ``messages``, sealed against the wire it was produced from."""

    context, _, wire = _native_wire(messages)
    envelope = AnthropicNativeEnvelope(
        native_blocks=(
            {"type": "thinking", "thinking": "", "signature": signature},
            *blocks,
        ),
        stop_reason=stop,
        stop_details={},
        usage={},
        pending_client_message_id=None,
        pending_server_message_id=None,
        bundle_fingerprint="bundle",
        provider_fingerprint=context.chain_id,
        model_fingerprint=context.model,
        thinking_fingerprint=context.thinking_fingerprint,
    )
    return seal_thinking_replay(envelope, context, wire).to_dict()


def _envelope(signature: str, *, tool_call_id: str | None = None) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = [{"type": "thinking", "thinking": "", "signature": signature}]
    if tool_call_id is None:
        blocks.append({"type": "text", "text": f"Answer {signature}"})
    else:
        blocks.append({"type": "tool_use", "id": tool_call_id, "name": "read", "input": {}})
    return AnthropicNativeEnvelope(
        native_blocks=tuple(blocks),
        stop_reason="tool_use" if tool_call_id else "end_turn",
        stop_details={},
        usage={},
        pending_client_message_id=None,
        pending_server_message_id=None,
        bundle_fingerprint="bundle",
        provider_fingerprint="provider",
        model_fingerprint="claude-opus-5-5",
        thinking_fingerprint="thinking",
    ).to_dict()


def _answer(signature: str) -> dict[str, Any]:
    return {
        "type": "assistant_message",
        "data": {
            "content": f"Answer {signature}",
            "anthropic_native_envelope": _envelope(signature),
        },
    }


def _user(content: str, *, turn_id: str | None = None) -> dict[str, Any]:
    """A user event as the controller records it, with its persisted timestamp."""

    data: dict[str, Any] = {
        "content": content,
        "message_metadata": {"ts": "2026-11-19T09:00:00Z"},
    }
    if turn_id is not None:
        data["turn_id"] = turn_id
    return {"type": "user_message", "data": data}


def _history(turns: int, *, idle_seconds: int) -> list[dict[str, Any]]:
    """Tool-heavy turns, each closed by an answer with thinking, then a new user turn."""

    events: list[dict[str, Any]] = []
    for index in range(turns):
        call_id = f"call-{index}"
        events.extend(
            [
                _user(f"Step {index}"),
                {
                    "type": "tool_call",
                    "data": {"call_id": call_id, "name": "read", "arguments": "{}"},
                },
                {
                    "type": "tool_result",
                    "data": {
                        "call_id": call_id,
                        "name": "read",
                        "result": f"result-{index}:" + " data" * 800,
                        "recovery_call_id": call_id,
                    },
                },
                _answer(f"T{index}"),
            ]
        )
    # The new turn's user message is recorded before assembly, as in production.
    events.append(_user("Continue", turn_id=TURN))
    responded_at = datetime.fromtimestamp(time.time() - idle_seconds, UTC).isoformat()
    for event in events:
        event["ts"] = responded_at
    return events


def _thinking(messages: list[dict[str, Any]]) -> list[str]:
    return [
        str(block.get("signature"))
        for message in messages
        for block in (message.get(ENVELOPE) or {}).get("native_blocks", [])
        if block.get("type") == "thinking"
    ]


def _prior_thinking_decisions(intaris: _IntarisHistory) -> list[dict[str, Any]]:
    return [
        decision
        for event in intaris.events
        if event["type"] == "lifecycle" and event["data"].get("event") == "context_projection"
        for decision in event["data"]["decisions"]
        if decision["operation"] == "omit_prior_thinking"
    ]


@pytest.mark.asyncio
async def test_cold_turn_start_drops_prior_thinking_and_a_fresh_replica_replays_it_exactly(
    settings: Any,
) -> None:
    # The setting is on by default; no stored value.
    intaris = _IntarisHistory(_history(12, idle_seconds=7_200))
    anchor = intaris.events[-1]["seq"]

    live = await _assemble(intaris, SessionCache(intaris), settings)

    assert live.context_projection_phase == "cold_turn_start"
    assert _thinking(live.messages) == []
    # The new user message is still there, after every answer.
    assert live.messages[-1]["role"] == "user"
    assert "Continue" in str(live.messages[-1]["content"])
    assert _prior_thinking_decisions(intaris) == [
        {
            "event_seq": anchor,
            "operation": "omit_prior_thinking",
            "rendering_policy_version": 1,
            "parameters": {"event_seq": anchor},
        }
    ]

    # Another replica, after a restart or Redis loss, renders the same bytes.
    replayed = await _assemble(intaris, SessionCache(intaris), settings)

    assert replayed.context_projection_phase is None
    assert replayed.messages == live.messages
    assert len(_prior_thinking_decisions(intaris)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "first_turn_request"),
    [
        (False, True),
        (True, False),  # a retry or replay of a turn already in progress
    ],
    ids=["disabled", "not-first-request"],
)
async def test_the_decision_is_written_only_on_a_first_request_with_the_setting_on(
    settings: Any, enabled: bool, first_turn_request: bool
) -> None:
    await settings.set_enabled(enabled)
    intaris = _IntarisHistory(_history(12, idle_seconds=7_200))

    result = await _assemble(
        intaris, SessionCache(intaris), settings, first_turn_request=first_turn_request
    )

    # The cold projection still clears tool evidence; thinking stays.
    assert result.context_projection_phase == "cold_turn_start"
    assert _thinking(result.messages) == [f"T{index}" for index in range(12)]
    assert _prior_thinking_decisions(intaris) == []


@pytest.mark.asyncio
async def test_after_the_drop_later_thinking_is_kept_and_the_oldest_blocks_go_first(
    settings: Any,
) -> None:
    await settings.set_enabled(True)
    intaris = _IntarisHistory(_history(12, idle_seconds=7_200))
    await _assemble(intaris, SessionCache(intaris), settings)

    # The turn finishes with thinking; the next turn starts warm, below the trigger.
    session = _session()
    for event in (
        SessionEvent(**_answer("N1")),
        SessionEvent(**_user("Continue")),
    ):
        await intaris.record_events(events=[event], session=session)

    warm = await _assemble(intaris, SessionCache(intaris), settings)

    assert warm.context_projection_phase is None
    every_block = [f"T{index}" for index in range(12)] + ["N1"]
    kept = _thinking(warm.messages)
    assert kept == ["N1"]
    # An unbroken run: what remains is always the newest suffix.
    assert kept == every_block[len(every_block) - len(kept) :]


@pytest.mark.asyncio
async def test_a_warm_turn_start_below_the_trigger_keeps_prior_thinking_and_writes_nothing(
    settings: Any,
) -> None:
    await settings.set_enabled(True)
    intaris = _IntarisHistory(_history(12, idle_seconds=600))

    result = await _assemble(intaris, SessionCache(intaris), settings)

    assert result.context_projection_phase is None
    assert _thinking(result.messages) == [f"T{index}" for index in range(12)]
    assert _prior_thinking_decisions(intaris) == []


async def _record(intaris: _IntarisHistory, cache: SessionCache, data: list[dict]) -> None:
    session = _session()
    for item in data:
        events = [SessionEvent(**item)]
        appended = await intaris.record_events(events=events, session=session)
        await cache.append_recorded_events(session, events, appended)


PAUSE_TURN_REPLAY_BUG = (
    "Known replay bug, fixed in a separate follow-up after this change: cold replay "
    "merges a pause_turn segment into its tool continuation (_flush_tool_calls in "
    "cognis/core/context.py) and replaces the paused response's native blocks, so the "
    "reloaded prefix differs from the one sent live."
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "with_pause",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.xfail(
                strict=True, raises=AssertionError, reason=PAUSE_TURN_REPLAY_BUG
            ),
        ),
    ],
    ids=["tool-batch", "pause-turn"],
)
async def test_the_active_turn_keeps_signed_thinking_byte_for_byte_after_a_cold_reload(
    settings: Any, with_pause: bool
) -> None:
    """Real prefix proofs through the provider projection and native transport.

    The first request drops earlier turns' thinking. The turn then produces a
    parallel tool batch recorded split, with shadow argument bytes that disagree
    with its native blocks (optionally after a ``pause_turn`` segment whose
    canonical text disagrees with its native blocks), each sealed against the
    request it answered, built as the agent loop sends it live. After a profile
    switch, reentry on the serving replica and on a fresh replica must send the
    live prefix unchanged, so the active turn's thinking passes the prefix check.
    """

    await settings.set_enabled(True)
    intaris = _IntarisHistory(_history(12, idle_seconds=7_200))
    serving = SessionCache(intaris)
    first = await _assemble(intaris, serving, settings)
    assert _wire_thinking(_native_wire(first.messages)[2]) == []

    live = list(first.messages)
    responses: list[str] = []
    if with_pause:
        paused = _sealed_response(live, "P1", [{"type": "text", "text": "Working"}], "pause_turn")
        live.append({"role": "assistant", "content": "Working", ENVELOPE: paused})
        responses.append("P1")
        await _record(
            intaris,
            serving,
            [
                {
                    "type": "assistant_message",
                    # Shadow text: the native blocks, not this field, reach the wire.
                    "data": {
                        "content": "Shadow summary",
                        "anthropic_native_envelope": paused,
                        "turn_id": TURN,
                    },
                }
            ],
        )
    batch = _sealed_response(
        live,
        "N1",
        [
            {"type": "tool_use", "id": "call-a", "name": "read", "input": {}},
            {"type": "tool_use", "id": "call-b", "name": "read", "input": {"path": "x"}},
        ],
        "tool_use",
    )
    responses.append("N1")
    live += [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-a",
                    "type": "function",
                    "function": {"name": "read", "arguments": "{}"},
                },
                {
                    "id": "call-b",
                    "type": "function",
                    "function": {"name": "read", "arguments": '{"path":"x"}'},
                },
            ],
            ENVELOPE: batch,
        },
        {"role": "tool", "tool_call_id": "call-a", "content": "a"},
        {"role": "tool", "tool_call_id": "call-b", "content": "b"},
    ]
    _, live_request, live_wire = _native_wire(live)
    assert _wire_thinking(live_wire) == responses
    await _record(
        intaris,
        serving,
        [
            {
                "type": "tool_call",
                "data": {
                    "call_id": "call-a",
                    "name": "read",
                    "arguments": "{}",
                    "anthropic_native_envelope": batch,
                    "native_batch_replay_version": 1,
                    "turn_id": TURN,
                },
            },
            {
                "type": "tool_result",
                "data": {"call_id": "call-a", "name": "read", "result": "a", "turn_id": TURN},
            },
            {
                "type": "tool_call",
                "data": {
                    "call_id": "call-b",
                    "name": "read",
                    "arguments": {"path": "x"},
                    # Shadow bytes: the native block's input, not this copy, reaches the wire.
                    "provider_arguments_json": '{"path":  "x"}',
                    "turn_id": TURN,
                },
            },
            {
                "type": "tool_result",
                "data": {"call_id": "call-b", "name": "read", "result": "b", "turn_id": TURN},
            },
        ],
    )

    await _switch_profile(intaris, serving)

    reentry = await _assemble(
        intaris, serving, settings, first_turn_request=False, profile_switch_reentry=True
    )
    reload = await _assemble(
        intaris,
        SessionCache(intaris),
        settings,
        first_turn_request=False,
        profile_switch_reentry=True,
    )
    _, reentry_request, reentry_wire = _native_wire(reentry.messages)
    _, cold_request, cold_wire = _native_wire(reload.messages)

    assert cold_wire == reentry_wire
    assert cold_request[REPLAY_FINGERPRINTS] == reentry_request[REPLAY_FINGERPRINTS]
    # The reassembly extends what was sent live; the switch exchange follows it.
    sent = len(live_wire["messages"])
    assert _without_cache(reentry_wire["messages"][:sent]) == _without_cache(live_wire["messages"])
    assert (
        reentry_request[REPLAY_FINGERPRINTS][: len(responses)] == live_request[REPLAY_FINGERPRINTS]
    )
    assert _wire_thinking(reentry_wire) == responses
    # The split batch replays as the one response that produced it, after the
    # pause segment when there is one.
    assert [block["type"] for block in reentry_wire["messages"][sent - 2]["content"]] == [
        *(["thinking", "text"] if with_pause else []),
        "thinking",
        "tool_use",
        "tool_use",
    ]
    assert reentry_wire["messages"][sent - 2]["content"][-1]["input"] == {"path": "x"}
    assert len(_prior_thinking_decisions(intaris)) == 1


@pytest.mark.asyncio
async def test_a_reentry_under_a_tighter_budget_never_invalidates_the_active_turn(
    settings: Any,
) -> None:
    """A profile switch to a smaller context limit reassembles the turn.

    The reassembly is projected at the turn-start trigger, but it is not the
    turn's first request: dropping earlier turns' thinking there would change
    the signed prefix of the thinking the turn already produced.
    """

    await settings.set_enabled(True)
    # Earlier turns ran on Opus 5, whose thinking is not prefix-bound: it stays
    # valid on the wire through the same provider and endpoint.
    opus_5_chain = native_chain_id(
        provider_id="anthropic",
        model="claude-opus-5",
        endpoint=OFFICIAL_MESSAGES_ENDPOINT,
        protocol="anthropic_messages",
    )
    events: list[dict[str, Any]] = []
    for index in range(6):
        envelope = {
            **_envelope(f"T{index}"),
            "model_fingerprint": "claude-opus-5",
            "provider_fingerprint": opus_5_chain,
        }
        events += [
            _user(f"Step {index}"),
            {
                "type": "assistant_message",
                "data": {
                    "content": f"Answer T{index}:" + " text" * 600,
                    "anthropic_native_envelope": envelope,
                },
            },
        ]
    events.append(_user("Continue", turn_id=TURN))
    intaris = _IntarisHistory(events)
    serving = SessionCache(intaris)
    first = await _assemble(intaris, serving, settings)
    assert first.context_projection_phase is None
    assert _wire_thinking(_native_wire(first.messages)[2]) == [f"T{i}" for i in range(6)]

    active = _sealed_response(
        first.messages,
        "A1",
        [{"type": "tool_use", "id": "call-x", "name": "read", "input": {}}],
        "tool_use",
    )
    await _record(
        intaris,
        serving,
        [
            {
                "type": "tool_call",
                "data": {
                    "call_id": "call-x",
                    "name": "read",
                    "arguments": "{}",
                    "anthropic_native_envelope": active,
                    "native_batch_replay_version": 1,
                    "turn_id": TURN,
                },
            },
            {
                "type": "tool_result",
                "data": {"call_id": "call-x", "name": "read", "result": "x", "turn_id": TURN},
            },
        ],
    )
    await _switch_profile(intaris, serving)

    class _TightLLM(_ExplicitCacheLLM):
        """The switched-to profile's smaller context limit."""

        async def get_model_info(self, model_id: str) -> ModelInfo:
            info = await super().get_model_info(model_id)
            return info.model_copy(update={"context_window": TIGHT_WINDOW})

    switched = await _assemble(
        intaris,
        serving,
        settings,
        first_turn_request=False,
        profile_switch_reentry=True,
        llm=_TightLLM(),
    )

    # The reassembly is at the trigger: a first request would drop thinking here.
    assert switched.prompt_tokens >= 0.85 * switched.available_prompt_tokens
    assert _prior_thinking_decisions(intaris) == []
    # The earlier turns and the active turn still pass the prefix check.
    assert _wire_thinking(_native_wire(switched.messages)[2]) == [
        *(f"T{i}" for i in range(6)),
        "A1",
    ]


def _message(role: str, seq: int | None, signature: str | None = None, **extra: Any) -> dict:
    message: dict[str, Any] = {"role": role, "content": extra.pop("content", f"{role} {seq}")}
    if seq is not None:
        message[PROJECTION_EVENT_SEQS] = [seq]
    if role == "user":
        message[TURN_BOUNDARY] = True
    if signature is not None:
        message[ENVELOPE] = _envelope(signature, tool_call_id=extra.pop("tool_call_id", None))
    return {**message, **extra}


def test_the_current_turn_and_its_tool_loop_keep_their_thinking() -> None:
    """A resumed turn keeps its recorded loop; the live loop is never touched."""

    messages = [
        _message("user", 1),
        _message("assistant", 2, "A"),
        _message("user", 3),
        _message("assistant", 4, "B", tool_call_id="call-b"),
        {"role": "tool", "tool_call_id": "call-b", "content": "b", PROJECTION_EVENT_SEQS: [5]},
        # Produced in the live turn, not yet replayed from an event.
        _message("assistant", None, "C", tool_call_id="call-c"),
        {"role": "tool", "tool_call_id": "call-c", "content": "c"},
    ]

    anchor = prior_thinking_anchor(messages)
    projected = apply_projection_decisions(messages, omit_prior_thinking_decision(anchor or 0))

    assert anchor == 3
    assert _thinking(projected) == ["B", "C"]
    # Only thinking is left out: the visible answer stays.
    assert projected[1][ENVELOPE]["native_blocks"] == [{"type": "text", "text": "Answer A"}]
    assert projected[3:] == messages[3:]


def test_a_later_anchor_covers_the_earlier_one() -> None:
    messages = [
        _message("user", 1),
        _message("assistant", 2, "A"),
        _message("user", 3),
        _message("assistant", 4, "B"),
        _message("user", 5),
        _message("assistant", 6, "C"),
    ]
    decisions = {**omit_prior_thinking_decision(3), **omit_prior_thinking_decision(5)}

    assert _thinking(apply_projection_decisions(messages, decisions)) == ["C"]


def test_sessions_without_the_decision_replay_unchanged() -> None:
    messages = [
        _message("user", 1),
        _message("assistant", 2, "A"),
        _message("user", 3),
        _message("assistant", 4, "B"),
    ]
    legacy = {
        "event:3": [
            {
                "operation": "omit_event",
                "rendering_policy_version": 1,
                "parameters": {"event_seq": 9},
            }
        ]
    }

    assert apply_projection_decisions(messages, legacy) == messages
    assert apply_projection_decisions(messages, {}) is messages


@pytest.mark.asyncio
async def test_rotation_rebases_the_anchor_onto_the_copied_user_event(tmp_path) -> None:
    engine, session_factory = await _session_factory(tmp_path)
    providers = _Providers()
    providers.guardrails = _StreamGuardrails()
    cache = SessionCache(providers.guardrails)
    manager = SessionManager(session_factory, providers, cache)
    tail = [
        CachedEvent(seq=40, type="assistant_message", data=_answer("Old")["data"]),
        CachedEvent(seq=41, type="user_message", data={"content": "Next turn"}),
        CachedEvent(seq=42, type="assistant_message", data=_answer("New")["data"]),
        CachedEvent(
            seq=43,
            type="lifecycle",
            data={
                "event": "context_projection",
                "decisions": [
                    # Anchored before the copied tail: it covered nothing that is copied.
                    {"event_seq": 7, **omit_prior_thinking_decision(7)["event:7"][0]},
                    {"event_seq": 41, **omit_prior_thinking_decision(41)["event:41"][0]},
                ],
            },
        ),
    ]
    session = SessionModel(
        session_id="rotated",
        conversation_id="conv-1",
        user_email="user@example.com",
        agent_id="agent-1",
    )
    await providers.guardrails.record_events(
        session.session_id,
        [SessionEvent(type="lifecycle", data={"event": "session_created"})] * 5,
    )

    for _ in range(2):  # A retried seeding must not duplicate or renumber the anchor.
        await manager._seed_rotated_tail_events(
            session, tail_events=tail, previous_session_id="previous"
        )
    warm = await cache.refresh(session)
    cold = await SessionCache(providers.guardrails).refresh(session)

    # Five creation events, then the copied tail: seq 41 became 7.
    assert (
        warm.projection_decisions
        == cold.projection_decisions
        == {"event:7": omit_prior_thinking_decision(7)["event:7"]}
    )
    messages = events_to_messages(cold.events, projection_decisions=cold.projection_decisions)
    assert _thinking(messages) == ["New"]
    await engine.dispose()


def test_a_within_turn_projection_reports_the_thinking_it_invalidates() -> None:
    """Within a turn the loss is accepted; the log says how much was invalidated."""

    messages: list[dict[str, Any]] = [_message("user", 1, content="Go")]
    for index in range(3):
        call_id = f"call-{index}"
        messages.extend(
            [
                {
                    **_message("assistant", None, f"L{index}", tool_call_id=call_id),
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "read", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": "data " * 4_000,
                    RECOVERY_CALL_ID: call_id,
                },
            ]
        )

    projection = project_tool_history(
        messages, required_savings_tokens=1, protected_recent_results=1
    )
    fields = context_projection_log_fields(
        projection,
        phase="within_turn",
        policy=ContextProjectionPolicy.from_budget(100_000),
        before_prompt_tokens=90_000,
        after_prompt_tokens=80_000,
    )

    # The oldest group is cleared; its own thinking precedes the change, the
    # two later blocks follow it and fail the prefix check.
    assert projection.cleared_call_ids == frozenset({"call-0"})
    assert fields["invalidated_thinking_blocks"] == 2
    assert fields["dropped_thinking_blocks"] == 0
    # Within a turn, thinking is never removed from the transcript.
    assert _thinking(projection.messages) == ["L0", "L1", "L2"]
