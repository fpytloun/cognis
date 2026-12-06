"""Forked internal children render their source's prompt prefix byte for byte."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.core.context import ContextAssembler
from cognis.core.forked_children import (
    FORK_ORIGIN_KEY,
    ServedTarget,
    boundary_served_target,
    fork_boundary_seq,
)
from cognis.core.session_cache import CachedEvent, SessionCache
from cognis.core.session_fork import clone_session_history
from cognis.models.agent import AgentDefinition
from cognis.models.config import ModelInfo
from cognis.models.session import (
    ConversationContext,
    ConversationModel,
    EventAppendResult,
    EventReadResult,
    SessionModel,
)
from cognis.providers.llm.message_projection import project_messages_for_provider

ANTHROPIC = SimpleNamespace(config={"preset": "anthropic"})


class _Streams:
    """Intaris-shaped event streams per session with idempotent appends."""

    def __init__(self) -> None:
        self.streams: dict[str, list[dict[str, Any]]] = {}
        self.keys: dict[tuple[str, str], EventAppendResult] = {}

    def seed(self, session_id: str, events: list[dict[str, Any]]) -> None:
        stream = self.streams.setdefault(session_id, [])
        for event in events:
            stream.append({"seq": len(stream) + 1, **deepcopy(event)})

    async def record_events(self, session_id: str, events: list[Any], **kwargs: Any) -> Any:
        key = (session_id, str(kwargs.get("idempotency_key")))
        if kwargs.get("idempotency_key") is not None and key in self.keys:
            return self.keys[key]
        stream = self.streams.setdefault(session_id, [])
        first = len(stream) + 1
        for event in events:
            stream.append(
                {"seq": len(stream) + 1, "type": event.type, "data": deepcopy(event.data)}
            )
        result = EventAppendResult(
            ok=True, count=len(events), first_seq=first, last_seq=len(stream)
        )
        self.keys[key] = result
        return result

    async def read_events(self, session_id: str, after_seq: int = 0, **kwargs: Any) -> Any:
        stream = self.streams.get(session_id, [])
        selected = [event for event in stream if event["seq"] > after_seq]
        if kwargs.get("types") is not None:
            selected = [event for event in selected if event["type"] in kwargs["types"]]
        if kwargs.get("last_n"):
            selected = selected[-kwargs["last_n"] :]
        return EventReadResult(events=deepcopy(selected), last_seq=len(stream), has_more=False)


class _LLM:
    async def get_model_info(self, *args: Any, **kwargs: Any) -> ModelInfo:
        return ModelInfo(model_id="fork-model", provider="anthropic", max_input_tokens=200_000)

    def count_tokens(self, text: Any, model: str | None = None) -> int:
        return max(1, len(str(text)) // 4)

    def count_messages_tokens(
        self, messages: list[dict[str, Any]], model: str | None = None
    ) -> int:
        return sum(self.count_tokens(message) for message in messages)


def _notice(content: str, source: str, turn_id: str) -> dict[str, Any]:
    return {
        "type": "developer_message",
        "data": {
            "role": "developer",
            "content": content,
            "source": source,
            "turn_id": turn_id,
            "context_injection": True,
            "replayable": True,
            "visibility": "agent_context",
            "model_role": "developer",
        },
    }


def _source_history() -> list[dict[str, Any]]:
    """A source that was itself copied once, with notices, decisions and anchors."""
    return [
        {"type": "lifecycle", "data": {"event": "session_opened"}},
        {
            "type": "system_message",
            "data": {"role": "system", "source": "identity", "content": "Source identity."},
        },
        {
            "type": "developer_message",
            "data": {"role": "developer", "source": "core_memories", "content": "Prefers Python."},
        },
        {
            "type": "context_snapshot",
            "data": {
                "entries": [{"seq": 2}, {"seq": 3}],
                "source": "bootstrap",
                "extras": {"memory_policy_fingerprint": "fingerprint-1"},
            },
        },
        {
            "type": "lifecycle",
            "data": {"event": "history_copy_started", "history_copy_id": "source"},
        },
        {
            "type": "lifecycle",
            "data": {"event": "history_copy_completed", "history_copy_id": "source"},
        },
        {
            "type": "lifecycle",
            "data": {
                "event": "context_preamble",
                "version": 1,
                "blocks": [{"role": "system", "content": "Environment: alpha."}],
                "turn_id": "turn-1",
            },
        },
        {"type": "user_message", "data": {"content": "First request.", "turn_id": "turn-1"}},
        _notice("Routing notice for turn one.", "routing_reminder", "turn-1"),
        {
            "type": "tool_call",
            "data": {"call_id": "call-read", "name": "read", "arguments": {"path": "a.py"}},
        },
        {
            "type": "tool_result",
            "data": {"call_id": "call-read", "name": "read", "result": "print('a')"},
        },
        {"type": "tool_result_chunk", "data": {"call_id": "call-read", "content": "live"}},
        {"type": "assistant_message", "data": {"content": "First answer."}},
        {"type": "user_message", "data": {"content": "Second request.", "turn_id": "turn-2"}},
        {
            "type": "lifecycle",
            "data": {
                "event": "context_preamble",
                "version": 1,
                "blocks": [{"role": "system", "content": "Environment: beta."}],
                "content": "Context update: Environment: beta.",
                "turn_id": "turn-2",
                "before_user_seq": 14,
            },
        },
        _notice("Executor notice for turn two.", "executor_pool_reminder", "turn-2"),
        {"type": "assistant_message", "data": {"content": "Second answer."}},
        {
            "type": "lifecycle",
            "data": {
                "event": "context_projection",
                "decisions": [
                    {
                        "event_seq": 9,
                        "operation": "omit_event",
                        "rendering_policy_version": 1,
                        "parameters": {"event_seq": 9},
                    }
                ],
            },
        },
    ]


async def _render(streams: _Streams, session: SessionModel) -> list[dict[str, Any]]:
    cache = SessionCache(streams)
    try:
        assembler = ContextAssembler(
            memory=SimpleNamespace(),
            guardrails=streams,
            llm=_LLM(),
            session_cache=cache,
            session_factory=None,
            session_manager=None,
        )
        result = await assembler.assemble_snapshot(
            snapshot=await cache.acquire_context_snapshot(session),
            session=session,
            conversation=ConversationModel(
                conversation_id="conv-fork",
                user_email=session.user_email,
                agent_id=session.agent_id,
                context=ConversationContext(type="web"),
            ),
            agent=AgentDefinition(
                agent_id=session.agent_id, owner_email=session.user_email, name="Forker"
            ),
            instruction="Child prompt.",
            tool_schema_tokens=0,
            resolved_target=("fork-model", "anthropic"),
        )
        return project_messages_for_provider(
            result.messages, provider=ANTHROPIC, llm_api="chat"
        ).messages
    finally:
        await cache.aclose()


def _session(session_id: str) -> SessionModel:
    return SessionModel(
        session_id=session_id,
        intaris_session_id=session_id,
        conversation_id="conv-fork",
        user_email="owner@fork.test",
        agent_id="agent-fork",
    )


@pytest.mark.asyncio
async def test_cloned_history_replays_exactly_like_its_source() -> None:
    streams = _Streams()
    streams.seed("source", _source_history())
    source, child = _session("source"), _session("sess_hook_child")
    expected = await _render(streams, source)
    # Later source activity is outside the fork.
    streams.seed("source", [{"type": "user_message", "data": {"content": "After the fork."}}])

    source_events = list(streams.streams["source"])
    boundary = await clone_session_history(
        providers=SimpleNamespace(guardrails=streams),
        source_events=source_events,
        target_session=child,
        through_seq=18,
    )
    rendered = await _render(streams, child)

    assert rendered == expected
    text = str(rendered)
    assert "Executor notice for turn two." in text
    assert "Routing notice for turn one." not in text  # omitted in the source too
    assert "After the fork." not in text
    assert boundary == streams.streams["sess_hook_child"][-1]["seq"]
    # A retry reproduces the same copy instead of appending a second one.
    assert (
        await clone_session_history(
            providers=SimpleNamespace(guardrails=streams),
            source_events=source_events,
            target_session=child,
            through_seq=18,
        )
        == boundary
    )
    assert streams.streams["sess_hook_child"][-1]["seq"] == boundary


def _carried(event: dict[str, Any], source_seq: int) -> dict[str, Any]:
    data = {
        **event["data"],
        "compaction_tail": True,
        "source_session_id": "sess_rotated_from",
        "source_seq": source_seq,
    }
    return {"type": event["type"], "data": data}


def _rotated_source_history() -> list[dict[str, Any]]:
    """A rotated session whose carried preamble updates keep old-session anchors."""

    def update(content: str, turn_id: str, anchor: int) -> dict[str, Any]:
        return {
            "type": "lifecycle",
            "data": {
                "event": "context_preamble",
                "version": 1,
                "blocks": [{"role": "system", "content": content}],
                "content": f"Context update: {content}",
                "turn_id": turn_id,
                "before_user_seq": anchor,
            },
        }

    return [
        {"type": "lifecycle", "data": {"event": "session_opened"}},
        {
            "type": "system_message",
            "data": {"role": "system", "source": "identity", "content": "Source identity."},
        },
        {"type": "context_snapshot", "data": {"entries": [{"seq": 2}], "source": "bootstrap"}},
        {"type": "compaction_summary", "data": {"content": "Earlier work summary."}},
        # Its user message (old seq 40) was compacted away, not carried.
        _carried(update("Environment: dropped.", "turn-old", 40), 41),
        _carried(
            {"type": "user_message", "data": {"content": "Carried request.", "turn_id": "t-1"}},
            50,
        ),
        _carried(update("Environment: carried.", "t-1", 50), 51),
        _carried({"type": "assistant_message", "data": {"content": "Carried answer."}}, 52),
        {"type": "user_message", "data": {"content": "New request.", "turn_id": "t-2"}},
        {"type": "assistant_message", "data": {"content": "New answer."}},
    ]


@pytest.mark.asyncio
async def test_fork_of_rotated_session_keeps_carried_preamble_placement() -> None:
    streams = _Streams()
    streams.seed("source", _rotated_source_history())
    source, child = _session("source"), _session("sess_side_child")
    expected = await _render(streams, source)

    await clone_session_history(
        providers=SimpleNamespace(guardrails=streams),
        source_events=list(streams.streams["source"]),
        target_session=child,
        through_seq=len(streams.streams["source"]),
    )
    rendered = await _render(streams, child)

    assert rendered == expected
    contents = [str(message.get("content")) for message in expected]
    update = next(i for i, text in enumerate(contents) if "Environment: carried." in text)
    assert "Carried request." in contents[update + 1]
    assert not any("Context update: Environment: dropped." in text for text in contents)


def test_compacted_fork_no_longer_shares_its_source_prefix() -> None:
    origin = {
        "source_session_id": "source",
        "source_intaris_session_id": "source",
        "through_seq": 3,
    }
    child = _session("sess_hook_child").model_copy(
        update={"delegation_metadata": {FORK_ORIGIN_KEY: origin}}
    )
    marker = CachedEvent(
        seq=7,
        type="lifecycle",
        data={"event": "history_copy_completed", "history_copy_id": "sess_hook_child"},
    )
    summary = CachedEvent(seq=1, type="compaction_summary", data={"content": "Child work."})

    assert fork_boundary_seq(child, [marker]) == 7
    # Rotation drops the copy marker; the rotated child caches like any child.
    assert fork_boundary_seq(child, [summary]) is None
    assert fork_boundary_seq(_session("sess_plain_child"), [marker]) is None


def test_tool_calls_recorded_before_served_targets_existed_keep_the_last_known_target() -> None:
    def answer(seq: int, model: str) -> dict[str, Any]:
        runtime = {"model": model, "provider_id": "anthropic", "reasoning_effort": "high"}
        return {"seq": seq, "type": "assistant_message", "data": {"runtime": runtime}}

    def call(seq: int, served_by: dict[str, Any] | None) -> dict[str, Any]:
        data: dict[str, Any] = {"name": "read", "call_id": f"call-{seq}"}
        if served_by is not None:
            data["served_by"] = served_by
        return {"seq": seq, "type": "tool_call", "data": data}

    events = [
        answer(2, "opus"),
        call(3, None),  # Recorded by an earlier release.
        call(5, {"model": "sonnet", "provider_id": "anthropic-lumilens"}),
        answer(7, "haiku"),
    ]

    assert boundary_served_target(events[:2], 3) == ServedTarget("opus", "anthropic", "high")
    assert boundary_served_target(events, 6) == ServedTarget("sonnet", "anthropic-lumilens", None)
    assert boundary_served_target(events, 7) == ServedTarget("haiku", "anthropic", "high")
