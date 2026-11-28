"""Projections of parallel batches must not rewrite accepted sibling results."""

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from cognis.core.agent_loop import AgentLoop
from cognis.core.context import events_to_messages
from cognis.core.context_projection import (
    ToolHistoryProjection,
    apply_projection_decisions,
    project_tool_history,
    projection_decisions_from_diff,
)
from cognis.core.message_markers import PROTECTED_TOOL_OUTPUT
from cognis.core.session_cache import SessionCache
from cognis.models.session import SessionEvent
from cognis.providers.llm.message_projection import project_messages_for_provider
from cognis.providers.llm.responses_bridge import messages_to_responses_input
from tests.unit.test_context_delivery import _EventStore, _projection_runtime

LARGE_CALL = "call_abc5ab37a31e4a28a56da007bd49a5e8"
SIBLING_CALL = "call_d40d0c4bc9f0469f90068429563816f2"
INTERRUPTED = "[No result recorded - step may have been interrupted]"
COMPACT = {"operation": "compact_result", "rendering_policy_version": 1, "parameters": {}}


def _project(messages: list[dict]) -> ToolHistoryProjection:
    """Project as deep as possible with no recency protection."""

    return project_tool_history(
        messages, required_savings_tokens=10**9, token_counter=len, protected_recent_results=0
    )


@pytest.mark.parametrize("image_last", [False, True])
def test_fresh_parallel_image_reaches_first_consuming_request(image_last: bool) -> None:
    output = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(output, format="PNG")
    image_url = "data:image/png;base64," + base64.b64encode(output.getvalue()).decode()
    messages = _batch("Sibling output\n" * 4000)[:-1]
    image_call = SIBLING_CALL if image_last else LARGE_CALL
    messages.append(
        {
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": image_url}}],
            "_tool_attachment_context": True,
            "_tool_call_id": image_call,
        }
    )

    wire = messages_to_responses_input(_project(messages).messages)

    images = [
        part["image_url"]
        for item in wire
        for part in item.get("content", [])
        if isinstance(part, dict) and part.get("type") == "input_image"
    ]
    assert images == [image_url]
    # The following assistant response consumes the evidence; a later projection
    # must not pin the image forever.
    consumed = messages + [
        {
            "role": "assistant",
            "content": "I inspected the screenshot.",
            "tool_calls": [
                {
                    "id": "next-read",
                    "type": "function",
                    "function": {"name": "read", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "next-read", "content": "New evidence"},
    ]
    decisions = projection_decisions_from_diff(consumed, _project(consumed).messages)
    assert {
        "operation": "compact_attachment",
        "rendering_policy_version": 2,
        "parameters": {},
    } in decisions[image_call]
    replay_wire = messages_to_responses_input(apply_projection_decisions(consumed, decisions))
    assert not any(
        part.get("type") == "input_image"
        for item in replay_wire
        for part in item.get("content", [])
        if isinstance(part, dict)
    )


@pytest.mark.parametrize("version", [1, 2])
def test_accepted_attachment_rendering_survives_a_later_projection(version: int) -> None:
    original = _batch("Sibling output\n" * 4000)
    original.insert(
        4,
        {
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,cG5n"}}],
            "_tool_attachment_context": True,
            "_tool_attachment_artifact_ids": ["att_replay_image"],
            "_tool_call_id": LARGE_CALL,
        },
    )
    compact_attachment = {
        "operation": "compact_attachment",
        "rendering_policy_version": version,
        "parameters": {},
    }
    accepted = apply_projection_decisions(original, {LARGE_CALL: [compact_attachment]})
    placeholder = accepted[4]["content"]

    projection = _project(accepted)

    assert projection.messages[4]["content"] == placeholder
    assert not any(
        decision.get("operation") == "compact_attachment"
        and decision.get("rendering_policy_version") != version
        for decisions in projection_decisions_from_diff(accepted, projection.messages).values()
        for decision in decisions
    )


@pytest.mark.parametrize("protected", [False, True])
def test_projection_of_a_batch_keeps_the_interrupted_sibling_marker(protected: bool) -> None:
    """Synthetic interruption evidence stays verbatim; repeated projections change nothing."""

    batch = _batch(INTERRUPTED)
    if protected:
        batch[3][PROTECTED_TOOL_OUTPUT] = True
        # A protected result protects its whole group.
        assert not _project(batch).changed
        return
    first = _project(batch)
    second = _project(first.messages)

    assert first.messages[3]["content"] == INTERRUPTED
    assert first.messages[2]["content"] != batch[2]["content"]
    assert not second.changed


def _batch(sibling: str) -> list[dict]:
    return [
        {"role": "user", "content": "Inspect earlier evidence."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "read", "arguments": "{}"},
                }
                for call_id in (LARGE_CALL, SIBLING_CALL)
            ],
        },
        {
            "role": "tool",
            "tool_call_id": LARGE_CALL,
            "content": "Large output\n" * 4000,
            "_tool_name": "read",
            "_recovery_call_id": LARGE_CALL,
        },
        {"role": "tool", "tool_call_id": SIBLING_CALL, "content": sibling},
        {"role": "user", "content": "Continue with the retained evidence."},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_marker_decision", [False, True])
async def test_partial_batch_delivery_and_cold_replay_keep_provider_prefix(
    legacy_marker_decision: bool,
) -> None:
    store = _EventStore()
    await store.record_events(
        events=[
            SessionEvent(type="user_message", data={"content": "Inspect earlier evidence."}),
            *[
                SessionEvent(
                    type="tool_call",
                    data={"call_id": cid, "name": "read", "arguments": {}},
                )
                for cid in (LARGE_CALL, SIBLING_CALL)
            ],
            SessionEvent(
                type="tool_result",
                data={
                    "call_id": LARGE_CALL,
                    "name": "read",
                    "result": "Large output\n" * 4000,
                    "recovery_call_id": LARGE_CALL,
                },
            ),
            SessionEvent(type="user_message", data={"content": "Continue."}),
        ],
        idempotency_key="partial_batch_initial",
    )
    session, agent, cache, assembler = await _projection_runtime(store)
    cold = SessionCache(store)
    try:
        decisions = {LARGE_CALL: [COMPACT]}
        if legacy_marker_decision:
            decisions[SIBLING_CALL] = [COMPACT]
        raw = events_to_messages(store.events)
        marker = next(m for m in raw if m.get("tool_call_id") == SIBLING_CALL)
        assert marker["content"] == INTERRUPTED
        assert marker[PROTECTED_TOOL_OUTPUT]
        accepted = apply_projection_decisions(raw, decisions)
        if legacy_marker_decision:
            assert (
                len(next(m for m in accepted if m.get("tool_call_id") == SIBLING_CALL)["content"])
                == 140
            )
        loop = object.__new__(AgentLoop)
        loop.context_assembler = assembler
        loop._record_events_strict = AsyncMock()
        ctx = SimpleNamespace(
            session=session,
            agent=agent,
            turn_id="turn_partial_batch",
            execution_fence=None,
            pending_events=[],
        )
        await loop._commit_context_delivery(
            ctx, audit_messages=[], projection_decisions=decisions, on_token=None
        )
        await cold.refresh(session)
        replay = events_to_messages(
            cold.get_events_since_compaction(session.session_id),
            projection_decisions=cold.get_projection_decisions(session.session_id),
        )
        # A later projection finds nothing more to clear in the accepted batch.
        projected = _project(replay)
        assert not projection_decisions_from_diff(replay, projected.messages)
        for provider, api in (
            (SimpleNamespace(config={"preset": "anthropic"}), "chat"),
            (None, "responses"),
        ):
            prior = project_messages_for_provider(accepted, provider=provider, llm_api=api).messages
            following = project_messages_for_provider(
                projected.messages + [{"role": "user", "content": "Next request."}],
                provider=provider,
                llm_api=api,
            ).messages
            assert following[: len(prior)] == prior
    finally:
        await cache.aclose()
        await cold.aclose()
