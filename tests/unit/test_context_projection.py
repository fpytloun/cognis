from __future__ import annotations

import pytest

from cognis.core.agent_loop import _build_delegation_message_result
from cognis.core.context import events_to_messages
from cognis.core.context_projection import (
    PROTECTED_RECENT_TOOL_RESULTS,
    ContextProjectionPolicy,
    ContextProjectionTracker,
    apply_projection_decisions,
    compact_delegation_replay,
    project_tool_history,
    projection_decisions_from_diff,
    tool_call_signature,
)
from cognis.core.message_markers import PROJECTION_EVENT_SEQS, TOKEN_ESTIMATE, TURN_BOUNDARY

PLACEHOLDER = "Tool output omitted from prompt."
SALVAGE_SUMMARY = "Partial delegated result recovered from saved tool outputs."
SALVAGE_REPORT = (
    f"{SALVAGE_SUMMARY} The child session failed before it produced a final assistant response, "
    "so this report preserves the completed tool work instead of discarding it.\n\n"
    + "Saved child evidence "
    * 500
)


def _length(text: str) -> int:
    return len(text)


def _assistant_tool_call(call_id: str, name: str, arguments: object) -> dict[str, object]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        ],
    }


def _tool_result(
    call_id: str,
    content: str,
    *,
    tool_name: str = "read",
    recovery_call_id: str | None = None,
) -> dict[str, object]:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": content,
        "_tool_name": tool_name,
        "_recovery_call_id": recovery_call_id,
        "_output_size": len(content),
    }


def _tool_turns(count: int, *, size: int = 4_000) -> list[dict[str, object]]:
    """One user turn per tool call; results are recoverable and large."""

    messages: list[dict[str, object]] = []
    for index in range(count):
        call_id = f"call-{index}"
        messages.extend(
            [
                {"role": "user", "content": f"step {index}"},
                _assistant_tool_call(call_id, "read", {"path": f"f{index}.py"}),
                _tool_result(call_id, f"r{index}:" + "x" * size, recovery_call_id=call_id),
                {"role": "assistant", "content": f"done {index}"},
            ]
        )
    return messages


def _cleared(messages: list[dict[str, object]]) -> list[str]:
    return [
        str(message["tool_call_id"])
        for message in messages
        if message.get("role") == "tool" and PLACEHOLDER in str(message.get("content"))
    ]


def test_policy_derives_trigger_and_phase_targets_from_the_prompt_budget() -> None:
    policy = ContextProjectionPolicy.from_budget(200_000)

    assert (
        policy.trigger_tokens,
        policy.target_tokens("cross_turn"),
        policy.target_tokens("cold_turn_start"),
        policy.target_tokens("within_turn"),
    ) == (170_000, 50_000, 50_000, 70_000)


def test_projection_clears_oldest_results_first_and_only_as_much_as_needed() -> None:
    messages = _tool_turns(14)

    projection = project_tool_history(
        messages, required_savings_tokens=6_000, token_counter=_length
    )

    # Each cleared 4k result saves a little under 4k characters.
    assert _cleared(projection.messages) == ["call-0", "call-1"]
    assert projection.cleared_results == 2
    assert projection.oldest_cleared_turns_ago == 13
    assert projection.newest_cleared_turns_ago == 12


def test_projection_never_touches_the_newest_protected_results() -> None:
    messages = _tool_turns(14)

    projection = project_tool_history(
        messages, required_savings_tokens=10**9, token_counter=_length
    )

    assert _cleared(projection.messages) == [f"call-{index}" for index in range(4)]
    assert PROTECTED_RECENT_TOOL_RESULTS == 10


@pytest.mark.parametrize(
    ("token_budget", "protected"),
    [
        # 4k-character results: a 64k-window share protects only the floor of three.
        (10_000, 3),
        # Room for six results.
        (24_100, 6),
        # Large windows: the count cap of ten applies.
        (10**6, 10),
    ],
)
def test_recent_results_are_protected_by_tokens_between_floor_and_cap(
    token_budget: int, protected: int
) -> None:
    messages = _tool_turns(14)

    projection = project_tool_history(
        messages,
        required_savings_tokens=10**9,
        token_counter=_length,
        protected_recent_tokens=token_budget,
    )

    assert len(_cleared(projection.messages)) == 14 - protected


def test_exhaustion_point_lies_three_quarters_from_phase_target_to_trigger() -> None:
    policy = ContextProjectionPolicy.from_budget(200_000)

    # 72.5% and 70% of the budget.
    assert policy.exhaustion_tokens("within_turn") == 145_000
    assert policy.exhaustion_tokens("cross_turn") == 140_000
    assert policy.projection_exhausted("within_turn", before_tokens=170_000, after_tokens=145_001)
    assert not policy.projection_exhausted(
        "within_turn", before_tokens=170_000, after_tokens=145_000
    )
    # Below the trigger there was no projection to exhaust.
    assert not policy.projection_exhausted(
        "cross_turn", before_tokens=169_999, after_tokens=169_999
    )


@pytest.mark.parametrize(
    ("budget", "cap"),
    [(40_000, 8_000), (100_000, 20_000), (229_663, 45_932), (352_543, 50_000), (839_232, 50_000)],
)
def test_tool_result_ingestion_cap_scales_with_the_budget(budget: int, cap: int) -> None:
    assert ContextProjectionPolicy.from_budget(budget).tool_result_cap_chars == cap


def test_placeholders_name_the_recovery_path() -> None:
    projection = project_tool_history(
        _tool_turns(11), required_savings_tokens=1, token_counter=_length
    )

    placeholder = str(projection.messages[2]["content"])
    assert PLACEHOLDER in placeholder
    assert "read_tool_output(call_id='call-0')" in placeholder


def test_unrecoverable_results_are_never_projection() -> None:
    messages = _tool_turns(12)
    messages[2]["_recovery_call_id"] = None  # call-0 has no recovery handle

    projection = project_tool_history(
        messages, required_savings_tokens=10**9, token_counter=_length
    )

    assert _cleared(projection.messages) == ["call-1"]


def test_projection_clears_large_arguments_of_cleared_calls_only() -> None:
    messages = _tool_turns(12)
    messages[1] = _assistant_tool_call("call-0", "write", {"path": "a.py", "content": "y" * 7_000})
    messages[5] = _assistant_tool_call("call-1", "write", {"path": "b.py", "content": "y" * 7_000})

    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=_length)

    first_arguments = projection.messages[1]["tool_calls"][0]["function"]["arguments"]
    assert isinstance(first_arguments, str) and "Arguments cleared -" in first_arguments
    assert projection.messages[5] == messages[5]


def test_protected_and_incomplete_groups_stay_verbatim() -> None:
    messages = _tool_turns(12)
    messages[2]["_protected_tool_output"] = True
    messages.insert(4, _assistant_tool_call("pending", "bash", {"command": "make"}))

    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=_length)

    assert messages[2]["content"] == projection.messages[2]["content"]
    assert _cleared(projection.messages) == ["call-1"]


def test_projection_reports_the_share_cleared_from_the_current_turn() -> None:
    messages: list[dict[str, object]] = [{"role": "system", "content": "go", TURN_BOUNDARY: True}]
    for index in range(12):
        call_id = f"call-{index}"
        messages.extend(
            [
                _assistant_tool_call(call_id, "read", {"path": f"{index}"}),
                _tool_result(call_id, "x" * 4_000, recovery_call_id=call_id),
            ]
        )

    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=_length)

    assert projection.current_turn_cleared_tokens == projection.cleared_tokens > 0
    assert projection.oldest_cleared_turns_ago == 0


def test_projection_decisions_replay_to_the_same_rendering() -> None:
    messages = _tool_turns(12)
    for seq, message in enumerate(messages, start=1):
        message[PROJECTION_EVENT_SEQS] = [seq]

    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=_length)
    decisions = projection_decisions_from_diff(messages, projection.messages)

    def without_estimates(rendered: list[dict[str, object]]) -> list[dict[str, object]]:
        return [{k: v for k, v in m.items() if k != TOKEN_ESTIMATE} for m in rendered]

    assert set(decisions) == {"call-0"}
    assert without_estimates(apply_projection_decisions(messages, decisions)) == (
        without_estimates(projection.messages)
    )


def test_projection_event_omission_replays_using_only_event_sequences() -> None:
    messages = [
        {"role": "user", "content": "old", PROJECTION_EVENT_SEQS: [21]},
        {"role": "assistant", "content": "answer", PROJECTION_EVENT_SEQS: [22]},
        {"role": "user", "content": "current", PROJECTION_EVENT_SEQS: [23]},
    ]
    projected = [messages[-1]]

    decisions = projection_decisions_from_diff(messages, projected)

    assert set(decisions) == {"event:21", "event:22"}
    assert apply_projection_decisions(messages, decisions) == projected


def test_event_omission_does_not_drop_a_message_with_retained_source_events() -> None:
    message = {"role": "assistant", "content": "keep this text", PROJECTION_EVENT_SEQS: [31, 32]}

    replayed = apply_projection_decisions(
        [message],
        {
            "event:31": [
                {
                    "operation": "omit_event",
                    "rendering_policy_version": 1,
                    "parameters": {"event_seq": 31},
                }
            ]
        },
    )

    assert replayed == [message]


def test_persisted_delegation_decision_replays_byte_identically() -> None:
    """Decisions recorded before this policy must still render the same placeholder."""

    message = {
        "role": "system",
        "content": "delegation result " + "useful detail " * 40,
        "_delegation_result_replay": True,
        "_recovery_call_id": "delegate-call",
        "_source_session_id": "child-session",
    }
    persisted = {
        "delegate-call": [
            {
                "operation": "compact_delegation_result",
                "rendering_policy_version": 1,
                "parameters": {},
            }
        ]
    }

    replayed = apply_projection_decisions([message], persisted)

    assert replayed == [compact_delegation_replay(message)]
    assert replayed[0]["content"] == (
        "<delegation_result_compacted>\n"
        "Prior delegation result replay was compacted under context pressure. "
        "Recover the full result with read_tool_output(call_id='delegate-call') or "
        "get_subsession(session_id='child-session').\n"
        "</delegation_result_compacted>"
    )


@pytest.mark.parametrize(
    "result_metadata",
    [
        {
            "result_source": "saved_tool_results",
            "result_content": "Saved child evidence " * 500,
        },
        {
            "result_source": "assistant_messages",
            "result_summary": SALVAGE_SUMMARY,
            "result_content": _build_delegation_message_result(
                ["Child progress before interruption.", SALVAGE_REPORT]
            ).content,
        },
    ],
    ids=["saved-tool-results", "legacy-assistant-messages"],
)
def test_partial_delegation_after_running_tool_result_does_not_offer_a_recovery_link(
    result_metadata: dict[str, str],
) -> None:
    events = [
        {"type": "user_message", "data": {"content": "Investigate"}},
        {"type": "tool_call", "data": {"call_id": "delegate-call", "name": "delegate"}},
        {
            "type": "tool_result",
            "data": {
                "call_id": "delegate-call",
                "name": "delegate",
                "result": '{"status":"running","session_id":"child-session"}',
                "has_full_output": False,
            },
        },
        {
            "type": "delegation",
            "data": {
                "status": "completed",
                "child_session_id": "child-session",
                "call_id": "delegate-call",
                **result_metadata,
            },
        },
        {"type": "user_message", "data": {"content": "What can we use?"}},
    ]
    original = events_to_messages(events)
    replay = original[-2]["content"]
    assert "Saved child evidence" in replay
    assert "No verified recovery link is available for this partial result." in replay
    assert "read_tool_output" not in replay
    assert "get_subsession" not in replay

    projection = project_tool_history(
        original, required_savings_tokens=1, token_counter=_length, protected_recent_results=0
    )
    projected = projection.messages[-2]["content"]
    assert projected == (
        "<delegation_result_compacted>\n"
        "Prior delegation result replay was compacted under context pressure. "
        "No verified recovery link is available for this partial result.\n"
        "</delegation_result_compacted>"
    )
    decisions = projection_decisions_from_diff(original, projection.messages)
    assert events_to_messages(events, projection_decisions=decisions)[-2]["content"] == projected


@pytest.mark.parametrize(
    ("result_source", "result_content"),
    [
        ("deliverable", _build_delegation_message_result([SALVAGE_REPORT]).content),
        (
            "assistant_messages",
            _build_delegation_message_result(
                [f"Successful review quoting a prior summary:\n{SALVAGE_SUMMARY}\n" + "x" * 6_000]
            ).content,
        ),
        (
            "assistant_messages",
            _build_delegation_message_result(["x" * 6_000, SALVAGE_SUMMARY]).content,
        ),
    ],
)
def test_successful_delegation_with_salvage_summary_keeps_ordinary_replay(
    result_source: str, result_content: str
) -> None:
    events = [
        {
            "type": "delegation",
            "data": {
                "status": "completed",
                "child_session_id": "child-session",
                "call_id": "delegate-call",
                "result_source": result_source,
                "result_summary": SALVAGE_SUMMARY,
                "result_content": result_content,
            },
        }
    ]
    guidance = (
        "Recover the full result with read_tool_output(call_id='delegate-call') or "
        "get_subsession(session_id='child-session')."
    )
    assert events_to_messages(events)[0]["content"] == (
        '<delegation_result session="child-session" mode="delegate" status="completed">\n'
        + result_content[:6_000].rstrip()
        + f"\n\n[Delegation replay truncated for cross-turn context. {guidance}]\n"
        + "</delegation_result>"
    )

    persisted = {
        "delegate-call": [
            {
                "operation": "compact_delegation_result",
                "rendering_policy_version": 1,
                "parameters": {},
            }
        ]
    }
    assert events_to_messages(events, projection_decisions=persisted)[0]["content"] == (
        "<delegation_result_compacted>\n"
        "Prior delegation result replay was compacted under context pressure. "
        f"{guidance}\n"
        "</delegation_result_compacted>"
    )


def test_tracker_reports_recovery_and_re_read_within_the_window() -> None:
    messages = _tool_turns(12)
    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=_length)
    tracker = ContextProjectionTracker()
    tracker.record_projection(projection, projection_id="proj_1", phase="within_turn")
    tracker.note_request()

    recovered = tracker.observe_tool_call(
        signature=tool_call_signature("read_tool_output", {"call_id": "call-0"}),
        recovered_call_id="call-0",
    )
    re_read = tracker.observe_tool_call(
        signature=tool_call_signature("read", '{"path": "f0.py"}'), recovered_call_id=None
    )
    unrelated = tracker.observe_tool_call(
        signature=tool_call_signature("read", {"path": "f11.py"}), recovered_call_id=None
    )

    assert recovered is not None and (recovered.kind, recovered.projection_id) == (
        "recovered",
        "proj_1",
    )
    assert re_read is not None and (re_read.kind, re_read.requests_since_projection) == (
        "re_read",
        1,
    )
    assert unrelated is None
