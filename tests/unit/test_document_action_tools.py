"""Agents run a document's declared actions through the real router and action admission."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from cognis.core.tool_router import ToolRouter
from cognis.models.agent import (
    AgentCapabilities,
    AgentDefinition,
    AgentPermissions,
    Permission,
)
from cognis.models.session import SessionModel
from cognis.models.tool import ToolCall
from cognis.store.feedback_models import FeedbackSubjectRow
from cognis.store.models import DeliverableActionRun
from cognis.store.queries import (
    create_agent,
    create_conversation,
    create_managed_conversation_link,
)
from cognis.tools.builtin.document_action_tools import DOCUMENT_ACTION_TOOLS
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_document_chat import chat, payload, publish  # noqa: F401
from tests.unit.test_feedback_runtime import OWNER, harness  # noqa: F401


def _router(h, actions, decision: str = "approve") -> tuple[ToolRouter, AsyncMock]:
    evaluate = AsyncMock(
        return_value=SimpleNamespace(
            decision=decision,
            reasoning=f"Intaris said {decision}.",
            risk=None,
            path=None,
            latency_ms=0,
            call_id="eval_1",
            session_status=None,
            status_reason=None,
        )
    )
    router = ToolRouter(
        guardrails=SimpleNamespace(evaluate=evaluate),
        non_bypassable_patterns=[],
        artifact_store=h.store,
        session_factory=h.factory,
    )
    router.configure_rich_actions(actions)
    return router, evaluate


async def _call(
    router,
    agent_id: str,
    conversation_id: str,
    name: str,
    arguments: dict,
    *,
    guardrails: str = "intaris",
    tools=DOCUMENT_ACTION_TOOLS,
):
    registry = ToolRegistry()
    for tool in tools:
        registry.register(RegisteredTool(definition=tool))
    agent = AgentDefinition(
        agent_id=agent_id,
        owner_email=OWNER,
        name="Agent",
        tools={},
        permissions=AgentPermissions(tool_permissions={"*": Permission.ALLOW}),
        capabilities=AgentCapabilities(guardrails_backend=guardrails),
    )
    session = SessionModel(
        session_id=f"sess_{uuid4().hex[:8]}",
        conversation_id=conversation_id,
        user_email=OWNER,
        agent_id=agent_id,
    )
    call = ToolCall(call_id=f"call_{uuid4().hex[:8]}", name=name, arguments=arguments)
    return await router.execute(call, session, agent, registry, None)


async def _runs(h) -> int:
    async with h.factory() as db:
        return await db.scalar(select(func.count()).select_from(DeliverableActionRun))


@pytest.mark.asyncio
async def test_owner_agent_runs_an_action_and_follows_it(chat):  # noqa: F811
    h, service, _client = chat
    first = await publish(h)
    head = await publish(h, supersedes=first.deliverable_id)
    router, evaluate = _router(h, service.actions)
    arguments = {
        "deliverable_id": first.deliverable_id,
        "action": "add_bag",
        "inputs": {"grams": 500},
        "idempotency_key": "bag-1",
    }

    ran = await _call(router, h.agent_id, h.conversation_id, "deliverable_action_run", arguments)

    assert not ran.is_error, ran.output
    evaluate.assert_awaited_once()
    result = ran.metadata
    # An older reference runs the current revision, as the person who uses the agent.
    assert (result["deliverable_id"], result["action"]) == (head.deliverable_id, "add_bag")
    async with h.factory() as db:
        run = await db.get(DeliverableActionRun, result["run_id"])
    assert (run.triggered_by, run.surface, run.inputs) == (f"user:{OWNER}", "owner", {"grams": 500})

    again = await _call(router, h.agent_id, h.conversation_id, "deliverable_action_run", arguments)
    assert again.metadata["run_id"] == result["run_id"]
    assert await _runs(h) == 1

    got = await _call(
        router,
        h.agent_id,
        h.conversation_id,
        "deliverable_action_get",
        {"deliverable_id": head.deliverable_id, "run_id": result["run_id"]},
    )
    assert not got.is_error, got.output
    assert got.metadata["run_id"] == result["run_id"]

    invalid = await _call(
        router,
        h.agent_id,
        h.conversation_id,
        "deliverable_action_run",
        {"deliverable_id": head.deliverable_id, "action": "add_bag", "inputs": {"grams": 5000}},
    )
    assert invalid.is_error and invalid.metadata["error"] == "invalid_inputs"
    assert await _runs(h) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", "escalate"])
async def test_intaris_decides_before_an_action_runs(chat, decision):  # noqa: F811
    h, service, _client = chat
    row = await publish(h)
    router, _evaluate = _router(h, service.actions, decision)

    refused = await _call(
        router,
        h.agent_id,
        h.conversation_id,
        "deliverable_action_run",
        {"deliverable_id": row.deliverable_id, "action": "reorder"},
    )

    assert refused.is_error and refused.metadata["evaluation"]["decision"] == decision
    assert await _runs(h) == 0


@pytest.mark.asyncio
async def test_an_agent_without_guardrails_cannot_run_actions(chat):  # noqa: F811
    h, service, _client = chat
    row = await publish(h)
    router, evaluate = _router(h, service.actions)

    refused = await _call(
        router,
        h.agent_id,
        h.conversation_id,
        "deliverable_action_run",
        {"deliverable_id": row.deliverable_id, "action": "reorder"},
        guardrails="none",
    )

    assert refused.is_error and refused.metadata["error"] == "guardrails_required"
    evaluate.assert_not_awaited()
    assert await _runs(h) == 0


@pytest.mark.asyncio
async def test_file_inputs_are_refused(chat):  # noqa: F811
    h, service, _client = chat
    body = payload()
    body["actions"]["photo"] = {
        "label": "Add photo",
        "inputs": {"photo": {"type": "file", "required": False}},
        "workflow": {"steps": [{"name": "store", "type": "run", "prompt": "Store it."}]},
    }
    row = await publish(h, body)
    router, _evaluate = _router(h, service.actions)
    async with h.factory() as db:
        subjects = await db.scalar(select(func.count()).select_from(FeedbackSubjectRow))

    refused = await _call(
        router,
        h.agent_id,
        h.conversation_id,
        "deliverable_action_run",
        {"deliverable_id": row.deliverable_id, "action": "photo", "inputs": {"photo": ["x"]}},
    )

    assert refused.is_error and refused.metadata["error"] == "file_inputs_unsupported"
    assert await _runs(h) == 0
    async with h.factory() as db:
        assert await db.scalar(select(func.count()).select_from(FeedbackSubjectRow)) == subjects


@pytest.mark.asyncio
async def test_following_an_unknown_run_changes_nothing(chat):  # noqa: F811
    h, service, _client = chat
    row = await publish(h)
    router, _evaluate = _router(h, service.actions)
    async with h.factory() as db:
        subjects = await db.scalar(select(func.count()).select_from(FeedbackSubjectRow))

    missing = await _call(
        router,
        h.agent_id,
        h.conversation_id,
        "deliverable_action_get",
        {"deliverable_id": row.deliverable_id, "run_id": "run_unknown"},
    )

    assert missing.is_error and missing.metadata["error"] == "not_found"
    async with h.factory() as db:
        assert await db.scalar(select(func.count()).select_from(FeedbackSubjectRow)) == subjects


@pytest.mark.asyncio
async def test_a_managed_output_runs_only_from_its_own_conversation(chat):  # noqa: F811
    h, service, _client = chat
    row = await publish(h)
    router, _evaluate = _router(h, service.actions)
    async with h.factory() as db:
        other = uuid4().hex
        await create_agent(db, agent_id=other, owner_email=OWNER, name="Other", status="active")
        controller = await create_conversation(db, OWNER, h.agent_id, "web")
        elsewhere = await create_conversation(db, OWNER, other, "web")
        # The document's conversation is a managed child of another chat.
        await create_managed_conversation_link(
            db,
            user_email=OWNER,
            controller_agent_id=h.agent_id,
            controller_conversation_id=controller.conversation_id,
            controller_session_id="sess-controller",
            target_agent_id=h.agent_id,
            target_conversation_id=h.conversation_id,
            target_session_id="sess-target",
            title="Child",
        )
        await db.commit()
    arguments = {"deliverable_id": row.deliverable_id, "action": "reorder"}

    # Another agent of the same person, in its own chat, has no access to the output.
    fenced = await _call(
        router, other, elsewhere.conversation_id, "deliverable_action_run", arguments
    )
    assert fenced.is_error and fenced.metadata["error"] in {"access_denied", "not_found"}
    assert await _runs(h) == 0

    # The managed conversation that wrote the document runs its actions.
    ran = await _call(router, h.agent_id, h.conversation_id, "deliverable_action_run", arguments)
    assert not ran.is_error, ran.output
    assert await _runs(h) == 1


@pytest.mark.asyncio
async def test_an_agent_without_write_access_cannot_run_or_read_runs(chat):  # noqa: F811
    h, service, _client = chat
    row = await publish(h)
    router, _evaluate = _router(h, service.actions)
    ran = await _call(
        router,
        h.agent_id,
        h.conversation_id,
        "deliverable_action_run",
        {"deliverable_id": row.deliverable_id, "action": "reorder"},
    )
    run_id = ran.metadata["run_id"]
    stranger = uuid4().hex
    async with h.factory() as db:
        await create_agent(db, agent_id=stranger, owner_email=OWNER, name="Other", status="active")
        conversation = await create_conversation(db, OWNER, stranger, "web")
        await db.commit()

    run = await _call(
        router,
        stranger,
        conversation.conversation_id,
        "deliverable_action_run",
        {"deliverable_id": row.deliverable_id, "action": "reorder"},
    )
    get = await _call(
        router,
        stranger,
        conversation.conversation_id,
        "deliverable_action_get",
        {"deliverable_id": row.deliverable_id, "run_id": run_id},
    )

    for result in (run, get):
        assert result.is_error
        assert result.metadata["error"] in {"access_denied", "not_found"}
    assert await _runs(h) == 1
