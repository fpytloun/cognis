"""Decisions persisted by earlier rendering policies keep their exact rendering."""

from __future__ import annotations

from typing import Any

from cognis import json_codec as json
from cognis.core.context import events_to_messages

BIG = "saved output line\n" * 100
NOTICE = {
    "source": "todos_reminder",
    "context_injection": True,
    "replayable": True,
    "replay_scope": "same_session",
    "visibility": "agent_context",
    "model_role": "system",
}
DECISIONS: dict[str, list[dict[str, Any]]] = {
    "c1": [{"operation": "compact_result", "rendering_policy_version": 1, "parameters": {}}],
    "c2": [{"operation": "compact_result", "rendering_policy_version": 2, "parameters": {}}],
    "c3": [
        {
            "operation": "clear_arguments",
            "rendering_policy_version": 1,
            "parameters": {"threshold": 6000},
        }
    ],
    "c4": [{"operation": "omit_tool_group", "rendering_policy_version": 1, "parameters": {}}],
    "event:10": [
        {"operation": "omit_event", "rendering_policy_version": 1, "parameters": {"event_seq": 10}}
    ],
}


def _events() -> list[dict[str, Any]]:
    saved = {"has_full_output": True, "output_size": len(BIG)}
    raw: list[tuple[str, dict[str, Any]]] = [
        ("user_message", {"content": "old"}),
        ("tool_call", {"call_id": "c1", "name": "read", "arguments": {"path": "/a"}}),
        (
            "tool_result",
            {"call_id": "c1", "name": "read", "result": BIG, "recovery_call_id": "c1", **saved},
        ),
        ("tool_call", {"call_id": "c2", "name": "grep", "arguments": {"pattern": "x"}}),
        (
            "tool_result",
            {"call_id": "c2", "name": "grep", "result": BIG, "recovery_call_id": "c2", **saved},
        ),
        (
            "tool_call",
            {
                "call_id": "c3",
                "name": "write",
                "arguments": {"content": "x" * 7000, "path": "/tmp/f"},
            },
        ),
        ("tool_result", {"call_id": "c3", "name": "write", "result": "written"}),
        ("tool_call", {"call_id": "c4", "name": "bash", "arguments": {"command": "ls"}}),
        ("tool_result", {"call_id": "c4", "name": "bash", "result": "files"}),
        ("developer_message", {"content": "old notice", **NOTICE}),
        ("assistant_message", {"content": "done"}),
        ("user_message", {"content": "current"}),
    ]
    return [{"seq": seq, "type": kind, "data": data} for seq, (kind, data) in enumerate(raw, 1)]


def test_legacy_decisions_render_unchanged() -> None:
    messages = events_to_messages(_events(), projection_decisions=DECISIONS)

    visible = [
        (m["role"], m.get("content"), m.get("tool_call_id"))
        for m in messages
        if m["role"] != "assistant" or m.get("content")
    ]
    assert visible == [
        ("user", "old", None),
        (
            "tool",
            "[Tool output omitted from prompt. Tool: read. Original call_id: c1. Original output "
            "size: 1,800 chars. Recover with call_id 'c1': read_tool_output(call_id='c1'), "
            "search_tool_output(call_id='c1', pattern='error|timeout|keyword'). Only recover if "
            "a specific missing detail is needed.]",
            "c1",
        ),
        (
            "tool",
            "[Tool output omitted from prompt. Recover only if needed: "
            "read_tool_output(call_id='c2').]",
            "c2",
        ),
        ("tool", "written", "c3"),
        ("assistant", "done", None),
        ("user", "current", None),
    ]
    write_call = next(
        call for m in messages for call in m.get("tool_calls") or [] if call["id"] == "c3"
    )
    assert json.loads(write_call["function"]["arguments"]) == {
        "_cleared": "[Arguments cleared - 7033 chars]",
        "path": "/tmp/f",
        "content_preview": "x" * 500,
        "content_preview_truncated": True,
    }
