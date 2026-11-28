"""Results without a saved copy are projectable with a placeholder naming their recovery."""

from __future__ import annotations

from typing import Any

import pytest

from cognis.core.context import events_to_messages
from cognis.core.context_projection import (
    apply_projection_decisions,
    project_tool_history,
    projection_decisions_from_diff,
)
from cognis.core.message_markers import TOKEN_ESTIMATE
from cognis.core.session_cache import SessionCache
from cognis.models.session import SessionModel

BIG = "line of current state\n" * 200
OLD_TOOLS = [
    ("call-get", "agent_conversation_get"),
    ("call-delegate", "delegate"),
    ("call-send", "agent_conversation_send"),
    ("call-custom", "mcp_home__read_sensor"),
]
EXPECTED = {
    "call-get": (
        "[Tool output omitted from prompt. Current state: call agent_conversation_get again "
        "with the same arguments. Original output: read_tool_output(call_id='call-get').]"
    ),
    "call-delegate": (
        "[Tool output omitted from prompt. Original output: "
        "read_tool_output(call_id='call-delegate'); the child's current state: "
        "get_subsession with its session_id.]"
    ),
    "call-send": (
        "[Tool output omitted from prompt. Original output: "
        "read_tool_output(call_id='call-send'); current state: agent_conversation_get or "
        "read_conversation_messages for that conversation.]"
    ),
    "call-custom": (
        "[Tool output omitted from prompt. Original output: read_tool_output(call_id='call-custom').]"
    ),
}


def _events() -> list[dict[str, Any]]:
    raw: list[tuple[str, dict[str, Any]]] = [("user_message", {"content": "orchestrate"})]
    for call_id, name in OLD_TOOLS:
        raw.append(("tool_call", {"call_id": call_id, "name": name, "arguments": {}}))
        raw.append(("tool_result", {"call_id": call_id, "name": name, "result": BIG}))
    raw.append(("tool_call", {"call_id": "call-small", "name": "describe_tool", "arguments": {}}))
    raw.append(("tool_result", {"call_id": "call-small", "name": "describe_tool", "result": "ok"}))
    raw.append(("assistant_message", {"content": "done"}))
    raw.append(("user_message", {"content": "next"}))
    for index in range(10):
        call_id = f"call-recent-{index}"
        raw.append(("tool_call", {"call_id": call_id, "name": "get_subsession", "arguments": {}}))
        raw.append(("tool_result", {"call_id": call_id, "name": "get_subsession", "result": "x"}))
    return [{"seq": seq, "type": kind, "data": data} for seq, (kind, data) in enumerate(raw, 1)]


def _results(messages: list[dict[str, Any]]) -> dict[str, str]:
    return {m["tool_call_id"]: m["content"] for m in messages if m.get("role") == "tool"}


def _without_estimates(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in m.items() if k != TOKEN_ESTIMATE} for m in messages]


def test_no_copy_results_get_recovery_specific_placeholders() -> None:
    messages = events_to_messages(_events())

    projection = project_tool_history(messages, required_savings_tokens=10**6, token_counter=len)

    results = _results(projection.messages)
    assert {call_id: results[call_id] for call_id in EXPECTED} == EXPECTED
    # Halving still applies: the small result is not worth a rewrite.
    assert results["call-small"] == "ok"


def test_no_copy_projection_replays_byte_identically() -> None:
    events = _events()
    messages = events_to_messages(events)
    projection = project_tool_history(messages, required_savings_tokens=10**6, token_counter=len)

    decisions = projection_decisions_from_diff(messages, projection.messages)

    assert {
        "operation": "compact_result",
        "rendering_policy_version": 3,
        "parameters": {"recovery_kind": 2},
    } in decisions["call-get"]
    assert _without_estimates(
        events_to_messages(events, projection_decisions=decisions)
    ) == _without_estimates(projection.messages)


def test_a_dense_single_line_result_is_projected() -> None:
    # The reader continues a long line by column, so it is recoverable too
    # (tests/unit/test_current_session_tool_output.py reads one back).
    events = _events()
    events[2]["data"]["result"] = "界" * 60_000

    projection = project_tool_history(
        events_to_messages(events), required_savings_tokens=10**6, token_counter=len
    )

    assert _results(projection.messages)["call-get"] == EXPECTED["call-get"]


def test_persisted_recovery_kind_wins_over_current_classification() -> None:
    messages = events_to_messages(_events())
    decision = {
        "operation": "compact_result",
        "rendering_policy_version": 3,
        "parameters": {"recovery_kind": 1},
    }

    replayed = apply_projection_decisions(messages, {"call-get": [decision]})

    assert _results(replayed)["call-get"] == (
        "[Tool output omitted from prompt. Original output: read_tool_output(call_id='call-get').]"
    )


class _Store:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events

    async def read_events(self, *_args: Any, after_seq: int = 0, **_kwargs: Any) -> Any:
        from types import SimpleNamespace

        selected = [event for event in self.events if event["seq"] > after_seq]
        return SimpleNamespace(events=selected, last_seq=len(self.events), has_more=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parameters", "accepted"),
    [
        ({"recovery_kind": 2}, True),
        ({"recovery_kind": 9}, False),
        ({}, False),
        ({"recovery_kind": 2, "extra": 1}, False),
    ],
)
async def test_session_cache_accepts_only_known_recovery_kinds(
    parameters: dict[str, int], accepted: bool
) -> None:
    events = _events()
    events.append(
        {
            "seq": len(events) + 1,
            "type": "lifecycle",
            "data": {
                "event": "context_projection",
                "decisions": [
                    {
                        "call_id": "call-get",
                        "operation": "compact_result",
                        "rendering_policy_version": 3,
                        "parameters": parameters,
                    }
                ],
            },
        }
    )
    session = SessionModel(
        session_id="sess-no-copy",
        intaris_session_id="sess-no-copy",
        conversation_id="conv-no-copy",
        user_email="owner@example.com",
        agent_id="agent",
    )
    cache = SessionCache(_Store(events))
    await cache.refresh(session)

    decisions = cache.get_projection_decisions(session.session_id)

    assert ("call-get" in decisions) is accepted
