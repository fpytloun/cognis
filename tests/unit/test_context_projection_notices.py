"""Superseded transient notices are projectable once a later notice replaces them."""

from __future__ import annotations

from hashlib import sha256
from typing import Any

from cognis.core.context import events_to_messages
from cognis.core.context_projection import (
    apply_projection_decisions,
    project_tool_history,
    projection_decisions_from_diff,
)
from cognis.core.message_markers import TOKEN_ESTIMATE
from cognis.models.session import SessionEvent


def _notice(source: str, content: str, **extra: Any) -> SessionEvent:
    return SessionEvent(
        type="developer_message",
        data={
            "content": content,
            "source": source,
            "context_injection": True,
            "replayable": True,
            "replay_scope": "same_session",
            "visibility": "agent_context",
            "model_role": "system",
            "canonical_role": "developer",
            **extra,
        },
    )


def _exposure(root: str, body: str, **extra: Any) -> SessionEvent:
    return _notice(
        "project_context_exposure",
        f"Instructions for project at {root} loaded from {root}/AGENTS.md.\n"
        f"Project root: {root}\n\n<project_instructions>\n{body}\n</project_instructions>",
        **extra,
    )


def _with_seqs(events: list[SessionEvent]) -> list[dict[str, Any]]:
    return [
        {"seq": seq, "type": event.type, "data": event.data}
        for seq, event in enumerate(events, start=1)
    ]


def _replay(events: list[SessionEvent], decisions: dict | None = None) -> list[dict[str, Any]]:
    return events_to_messages(_with_seqs(events), projection_decisions=decisions)


def _contents(messages: list[dict[str, Any]]) -> list[str]:
    return [str(message.get("content")) for message in messages]


def _without_estimates(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in m.items() if k != TOKEN_ESTIMATE} for m in messages]


def _turns() -> list[SessionEvent]:
    events: list[SessionEvent] = []
    for index in range(3):
        events.extend(
            [
                SessionEvent(type="user_message", data={"content": f"request {index}"}),
                _notice("todos_reminder", f"todos v{index}"),
                _notice("background_work_reminder", f"jobs v{index}"),
                _notice("memory_search", f"recall v{index}"),
                _notice("follow_up_boundary", "same boundary text"),
                SessionEvent(type="assistant_message", data={"content": f"answer {index}"}),
            ]
        )
    events.extend(
        [
            SessionEvent(type="user_message", data={"content": "current request"}),
            _notice("todos_reminder", "todos current"),
        ]
    )
    return events


def test_projection_keeps_only_the_latest_notice_of_each_kind() -> None:
    messages = _replay(_turns())

    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=len)

    # Each memory recall answered a different request, so none supersedes another.
    assert _contents(projection.messages) == [
        "request 0",
        "recall v0",
        "answer 0",
        "request 1",
        "recall v1",
        "answer 1",
        "request 2",
        "jobs v2",
        "recall v2",
        "same boundary text",
        "answer 2",
        "current request",
        "todos current",
    ]
    assert projection.omitted_notices == 7


def test_notice_omission_replays_byte_identically_from_events() -> None:
    events = _turns()
    messages = _replay(events)
    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=len)

    decisions = projection_decisions_from_diff(messages, projection.messages)

    assert all(key.startswith("event:") for key in decisions)
    assert _without_estimates(_replay(events, decisions)) == _without_estimates(projection.messages)


def test_notices_in_the_current_turn_and_changed_text_stay() -> None:
    events = [
        SessionEvent(type="user_message", data={"content": "old"}),
        _notice("follow_up_boundary", "boundary A"),
        SessionEvent(type="assistant_message", data={"content": "ok"}),
        SessionEvent(type="user_message", data={"content": "current"}),
        _notice("todos_reminder", "todos 1"),
        _notice("todos_reminder", "todos 2"),
        _notice("follow_up_boundary", "boundary B"),
    ]
    messages = _replay(events)

    projection = project_tool_history(messages, required_savings_tokens=10**9, token_counter=len)

    assert projection.messages == messages
    assert not projection.changed


def test_no_notice_is_omitted_below_the_trigger() -> None:
    messages = _replay(_turns())

    projection = project_tool_history(messages, required_savings_tokens=0, token_counter=len)

    assert projection.messages == messages


def test_a_projection_omits_every_later_superseded_notice_for_free() -> None:
    events = _turns()
    messages = _replay(events)
    oldest_notice = len("todos v0")

    projection = project_tool_history(
        messages, required_savings_tokens=oldest_notice, token_counter=len
    )

    # The first notice alone met the requirement; the rewritten suffix drops the rest.
    assert projection.omitted_notices == 7


def test_only_an_identical_memory_recall_supersedes_an_earlier_one() -> None:
    events = [
        SessionEvent(type="user_message", data={"content": "a"}),
        _notice("memory_search", "fact A"),
        SessionEvent(type="assistant_message", data={"content": "ok"}),
        SessionEvent(type="user_message", data={"content": "b"}),
        _notice("memory_search", "fact B"),
        _notice("memory_search", "fact A"),
        SessionEvent(type="assistant_message", data={"content": "ok"}),
        SessionEvent(type="user_message", data={"content": "current"}),
    ]

    projection = project_tool_history(_replay(events), required_savings_tokens=1, token_counter=len)

    assert _contents(projection.messages) == [
        "a",
        "ok",
        "b",
        "fact B",
        "fact A",
        "ok",
        "current",
    ]


def test_worktree_copies_of_the_same_instructions_supersede_each_other() -> None:
    events = [
        SessionEvent(type="user_message", data={"content": "a"}),
        _exposure("/src/repo-a", "# Rules\nsame"),
        _exposure("/src/repo-b", "# Rules\nsame"),
        _exposure("/src/other", "# Other\nrules"),
        SessionEvent(type="assistant_message", data={"content": "ok"}),
        SessionEvent(type="user_message", data={"content": "current"}),
    ]
    messages = _replay(events)

    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=len)

    roots = [
        content.split("\n", 1)[0]
        for content in _contents(projection.messages)
        if content.startswith("Instructions")
    ]
    assert roots == [
        "Instructions for project at /src/repo-b loaded from /src/repo-b/AGENTS.md.",
        "Instructions for project at /src/other loaded from /src/other/AGENTS.md.",
    ]


def test_a_retained_reference_exposure_keeps_its_full_base() -> None:
    repo = {"project_repo_identity": "/src/repo/.git"}
    events = [
        SessionEvent(type="user_message", data={"content": "a"}),
        _exposure("/src/repo", "# Rules\nv1", project_exposure_kind="full", **repo),
        _exposure("/src/repo-old", "# Rules\nv0", project_exposure_kind="full", **repo),
        _notice(
            "project_context_exposure",
            "Instructions for project at /src/repo-wt are identical to /src/repo-old.",
            project_exposure_kind="reference",
            project_instructions_hash=sha256(b"# Rules\nv0").hexdigest(),
            **repo,
        ),
        SessionEvent(type="assistant_message", data={"content": "ok"}),
        SessionEvent(type="user_message", data={"content": "current"}),
    ]
    messages = _replay(events)

    projection = project_tool_history(messages, required_savings_tokens=1, token_counter=len)

    kept = [c for c in _contents(projection.messages) if c.startswith("Instructions")]
    assert len(kept) == 2
    assert kept[0].startswith("Instructions for project at /src/repo-old loaded")
    assert kept[1].endswith("identical to /src/repo-old.")


def test_legacy_decisions_without_notice_omission_still_apply() -> None:
    messages = _replay(_turns())

    assert apply_projection_decisions(messages, {}) == messages
