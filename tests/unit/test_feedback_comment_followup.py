"""Later chat turns can follow up on comment questions the agent left open."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from cognis.core.agent_loop import StepContext
from cognis.core.feedback.agents import ExecutionScope
from cognis.core.untrusted_content import unwrap_untrusted
from cognis.models import feedback as dto
from cognis.models.agent import AgentDefinition
from cognis.models.tool import ToolCall
from cognis.store.models import Session
from cognis.store.queries import create_conversation
from tests.unit.test_agent_loop import (
    _AnswerOnceLLM,
    _comment_turn_context,
    _comment_turn_loop,
    _CommentCallLLM,
    _SessionStub,
)
from tests.unit.test_feedback_runtime import OWNER, Harness, _running_packet
from tests.unit.test_feedback_runtime import harness as harness

FEEDBACK_TOOLS = {"comment_reply", "feedback_submission_read", "feedback_submission_record"}


async def _sent_comment(h: Harness, body: str) -> tuple[str, ExecutionScope]:
    """Send one comment to an admitted turn of the harness conversation."""
    context = dto.ChatFeedbackContext(kind="chat", conversation_id=h.conversation_id)
    source = await h.source(context=context)
    _, scope, _ = await _running_packet(h, source, body=body)
    sent = await h.service.agents.sent_comments(scope)
    return sent[0].entry.thread_id, scope


async def _answer(
    h: Harness, scope: ExecutionScope, thread_id: str, reply: str, *, resolve: bool
) -> None:
    """Answer in the turn that received the comment, as the agent would."""
    result = await h.service.agents.handle(
        ToolCall(
            call_id=uuid4().hex,
            name="comment_reply",
            arguments={"comment_id": thread_id, "reply": reply, "resolve": resolve},
        ),
        scope.session_id,
        scope.turn_id,
    )
    assert not result.is_error, result.output


def _later_turn(h: Harness, session_id: str) -> StepContext:
    """A later direct turn of the same conversation that carries no comments."""
    ctx = _comment_turn_context()
    ctx.session = _SessionStub(
        session_id=session_id,
        intaris_session_id=session_id,
        mnemory_session_id=None,
        user_email=OWNER,
        agent_id=h.agent_id,
    )
    ctx.conversation = SimpleNamespace(conversation_id=h.conversation_id)
    ctx.agent = AgentDefinition(agent_id=h.agent_id, owner_email=OWNER, name="Feedback agent")
    ctx.user_message = "Use the shorter title."
    return ctx


def _callable(llm: _AnswerOnceLLM) -> set[str]:
    return {tool["function"]["name"] for tool in llm.tools[0]} & FEEDBACK_TOOLS


def _tool_result(llm: _AnswerOnceLLM) -> str:
    framed = next(str(message["content"]) for message in llm.calls[1] if message["role"] == "tool")
    body = unwrap_untrusted(framed, "tool_result")
    assert body is not None, "feedback results reach the model as untrusted data"
    return body


async def _thread(h: Harness, thread_id: str) -> tuple[str, list[str]]:
    thread = await h.service.threads.thread(h.actor, thread_id)
    return thread.state, [entry.body for entry in thread.entries if entry.author.kind == "agent"]


@pytest.mark.asyncio
async def test_later_turn_answers_open_question_with_stable_comment_tools(
    harness: Harness,
) -> None:
    h = harness
    thread_id, scope = await _sent_comment(h, "Change the title")
    await _answer(h, scope, thread_id, "Which title?", resolve=False)

    llm = _CommentCallLLM(
        "comment_reply", {"comment_id": thread_id, "reply": "Used the shorter title."}
    )
    output = await _comment_turn_loop(llm, h.service.agents).run_step(
        _later_turn(h, scope.session_id)
    )

    assert output is not None and output.error is None
    # The session that received comments keeps the same comment schemas on later turns,
    # so the serialized tool list and the provider prompt cache stay stable.
    assert _callable(llm) == FEEDBACK_TOOLS
    answer: dict[str, Any] = json.loads(_tool_result(llm))
    assert (answer["state"], answer["replied"]) == ("resolved", True)
    # No completion reminder: the model ran for the call and its final answer only.
    assert len(llm.calls) == 2
    assert await _thread(h, thread_id) == (
        "resolved",
        ["Which title?", "Used the shorter title."],
    )

    after = _AnswerOnceLLM()
    await _comment_turn_loop(after, h.service.agents).run_step(_later_turn(h, scope.session_id))
    assert _callable(after) == FEEDBACK_TOOLS
    assert [tool["function"]["name"] for tool in after.tools[0]] == [
        tool["function"]["name"] for tool in llm.tools[0]
    ]


@pytest.mark.asyncio
async def test_retried_followup_answer_stays_idempotent_after_resolving(harness: Harness) -> None:
    h = harness
    thread_id, scope = await _sent_comment(h, "Change the title")
    await _answer(h, scope, thread_id, "Which title?", resolve=False)
    later = await h.service.agents.scope(scope.session_id, f"turn_{uuid4().hex[:12]}")

    async def follow_up(call_id: str, reply: str) -> tuple[bool, dict[str, Any]]:
        result = await h.service.agents.handle(
            ToolCall(
                call_id=call_id,
                name="comment_reply",
                arguments={"comment_id": thread_id, "reply": reply},
            ),
            later.session_id,
            later.turn_id,
        )
        return result.is_error, json.loads(result.output)

    first = await follow_up("call-follow-up", "Used the shorter title.")
    retried = await follow_up("call-follow-up", "Used the shorter title.")
    another = await follow_up("call-another", "One more thing.")

    expected = {"comment_id": thread_id, "state": "resolved", "remaining_comments": 0}
    assert first == (False, {**expected, "replied": True})
    # Retrying the call that closed the question repeats its outcome without a new reply.
    assert retried == (False, {**expected, "replied": False})
    # A new reply to the now resolved comment is no longer a follow-up.
    assert another[0] is True and another[1]["code"] == "not_found"
    assert await _thread(h, thread_id) == (
        "resolved",
        ["Which title?", "Used the shorter title."],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_later_turn_without_open_question_keeps_only_session_schemas(
    harness: Harness, answered: bool
) -> None:
    h = harness
    thread_id, scope = await _sent_comment(h, "Change the title")
    if answered:
        await _answer(h, scope, thread_id, "Changed the title.", resolve=True)

    llm = _AnswerOnceLLM()
    output = await _comment_turn_loop(llm, h.service.agents).run_step(
        _later_turn(h, scope.session_id)
    )

    assert output is not None and output.error is None
    assert _callable(llm) == FEEDBACK_TOOLS
    # An older unanswered comment does not produce a reminder in a later turn.
    assert len(llm.calls) == 1

    # A rotated session that never received comments starts without them.
    rotated = uuid4().hex
    async with h.factory() as db:
        db.add(
            Session(
                session_id=rotated,
                agent_id=h.agent_id,
                user_email=OWNER,
                conversation_id=h.conversation_id,
                previous_session_id=scope.session_id,
            )
        )
        await db.commit()
    fresh = _AnswerOnceLLM()
    await _comment_turn_loop(fresh, h.service.agents).run_step(_later_turn(h, rotated))
    assert _callable(fresh) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["unanswered", "other_conversation"])
async def test_later_turn_rejects_threads_outside_its_open_questions(
    harness: Harness, target: str
) -> None:
    h = harness
    asked_id, scope = await _sent_comment(h, "Change the title")
    await _answer(h, scope, asked_id, "Which title?", resolve=False)
    if target == "unanswered":
        target_id, _ = await _sent_comment(h, "Fix the typo")
        expected = ("open", [])
    else:
        async with h.factory() as db:
            other = await create_conversation(db, OWNER, h.agent_id, "web")
            await db.commit()
        elsewhere = replace(h, conversation_id=other.conversation_id)
        target_id, other_scope = await _sent_comment(elsewhere, "Shorten the intro")
        await _answer(elsewhere, other_scope, target_id, "Which part?", resolve=False)
        expected = ("open", ["Which part?"])

    llm = _CommentCallLLM("comment_reply", {"comment_id": target_id, "reply": "Done."})
    output = await _comment_turn_loop(llm, h.service.agents).run_step(
        _later_turn(h, scope.session_id)
    )

    assert output is not None and output.error is None
    assert _callable(llm) == FEEDBACK_TOOLS
    assert "not_found" in _tool_result(llm)
    assert await _thread(h, target_id) == expected
    assert await _thread(h, asked_id) == ("open", ["Which title?"])
