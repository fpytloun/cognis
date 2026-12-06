"""Agent workflow authoring through the controller tools: round-trip and step patches."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.bootstrap import run_schema_bootstrap
from cognis.core.agent_loop import CHAT_POLICY, AgentLoop, PauseWaiter, StepContext
from cognis.core.workflow_management import create_user_workflow
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationContext
from cognis.models.tool import ToolCall
from cognis.models.workflow import StepDefinition, Workflow, canonical_workflow_digest
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, User

_OWNER = "owner@example.com"

# A workflow with every step type and the optional fields get_workflow echoes back.
_ALL_STEP_TYPES: dict[str, Any] = {
    "workflow_id": "wf-every-step",
    "name": "Every step",
    "steps": [
        {
            "name": "due",
            "type": "tool_call",
            "tool_call": {"tool": "web_fetch", "args": {"url": "https://example.com"}},
            # Valid in the model and echoed back by get_workflow.
            "when": "{{ task.title != '' }}",
            "on_skip": {"summary": ""},
        },
        {
            "name": "count",
            "type": "program",
            "program": {
                "description": "Count due items.",
                "code": "await cognis.emit({'count': 0})",
                "input_schema": {"type": "object"},
                "output_schema": {"type": "object"},
                "tools": [],
            },
        },
        {
            "name": "any_due",
            "type": "condition",
            "condition": {
                "if": "{{ steps.count.outputs.count > 0 }}",
                "then": "act",
                "else": "done",
            },
        },
        {"name": "act", "type": "run", "prompt": "Handle {{ steps.due.outputs | tojson }}."},
        {
            "name": "review",
            "type": "gate",
            "prompt": "Check.",
            "gate": {"message": "Approve?"},
        },
        {"name": "done", "type": "complete", "complete": {"summary": "Nothing due."}},
    ],
}


class _SessionManager:
    def __init__(self, session_factory: Any) -> None:
        self.session_factory = session_factory


async def _store(tmp_path: Path) -> tuple[Any, Any]:
    db = create_engine(f"sqlite+aiosqlite:///{tmp_path}/workflows.db")
    await run_schema_bootstrap(db)
    session_factory = create_session_factory(db)
    async with session_factory() as db_session:
        db_session.add(User(email=_OWNER, name="Owner", password_hash="x", role="user"))
        await db_session.flush()
        db_session.add(Agent(agent_id="agent-1", owner_email=_OWNER, name="Agent"))
        await db_session.commit()
    return db, session_factory


def _owner_chat(session_factory: Any) -> tuple[Any, StepContext]:
    agent_loop: Any = AgentLoop.__new__(AgentLoop)
    agent_loop.session_manager = _SessionManager(session_factory)
    agent_loop.pause_waiter = PauseWaiter()
    ctx = StepContext(
        step_definition=StepDefinition(name="direct", type="run", prompt=""),
        session=SimpleNamespace(
            session_id="sess-1",
            intaris_session_id="sess-1",
            user_email=_OWNER,
            parent_session_id=None,
            delegation_mode=None,
        ),
        conversation=SimpleNamespace(
            conversation_id="conv-1", context=ConversationContext(type="web")
        ),
        agent=AgentDefinition(agent_id="agent-1", owner_email=_OWNER, name="Agent"),
        policy=CHAT_POLICY,
    )
    return agent_loop, ctx


async def _call(agent_loop: Any, ctx: StepContext, tool: str, arguments: dict[str, Any]) -> Any:
    result = await agent_loop._handle_orchestration_tool(
        ToolCall(call_id=f"call-{tool}", name=tool, arguments=arguments),
        ctx=ctx,
        events_to_record=[],
    )
    payload = json.loads(result.output)
    assert not result.is_error, payload
    return payload


async def _stored(session_factory: Any, workflow_id: str) -> Workflow:
    from cognis.store.queries import get_workflow

    async with session_factory() as db_session:
        row = await get_workflow(db_session, workflow_id)
    assert row is not None
    return Workflow.model_validate(row.definition)


@pytest.mark.asyncio
async def test_get_workflow_output_is_accepted_unchanged_by_update_workflow(
    tmp_path: Path,
) -> None:
    db, session_factory = await _store(tmp_path)
    await create_user_workflow(
        session_factory=session_factory, owner_email=_OWNER, payload=_ALL_STEP_TYPES
    )
    before = canonical_workflow_digest(await _stored(session_factory, "wf-every-step"))
    agent_loop, ctx = _owner_chat(session_factory)

    fetched = await _call(agent_loop, ctx, "get_workflow", {"workflow_id": "wf-every-step"})
    # get_workflow reports unset optionals as null, e.g. tool_call.summary.
    assert fetched["steps"][0]["tool_call"]["summary"] is None
    updated = await _call(agent_loop, ctx, "update_workflow", fetched)

    assert updated["status"] == "updated"
    assert canonical_workflow_digest(await _stored(session_factory, "wf-every-step")) == before

    # A real edit in the fetched shape lands; every other step stays as it was.
    fetched["steps"][3]["prompt"] = "Handle only overdue items."
    await _call(agent_loop, ctx, "update_workflow", fetched)
    stored = await _stored(session_factory, "wf-every-step")
    assert stored.steps[3].prompt == "Handle only overdue items."
    assert [step.type for step in stored.steps] == [
        "tool_call",
        "program",
        "condition",
        "run",
        "gate",
        "complete",
    ]
    await db.dispose()


@pytest.mark.asyncio
async def test_update_workflow_step_patches_change_one_step(tmp_path: Path) -> None:
    db, session_factory = await _store(tmp_path)
    await create_user_workflow(
        session_factory=session_factory, owner_email=_OWNER, payload=_ALL_STEP_TYPES
    )
    original = await _stored(session_factory, "wf-every-step")
    agent_loop, ctx = _owner_chat(session_factory)

    await _call(
        agent_loop,
        ctx,
        "update_workflow",
        {
            "workflow_id": "wf-every-step",
            "step_patches": [
                {
                    "name": "act",
                    "set": {
                        "prompt": "Handle {{ steps.due.outputs.items | tojson }}.",
                        "reasoning_effort": "high",
                    },
                }
            ],
        },
    )

    stored = await _stored(session_factory, "wf-every-step")
    assert stored.steps[3].prompt == "Handle {{ steps.due.outputs.items | tojson }}."
    assert stored.steps[3].reasoning_effort == "high"
    assert [step for index, step in enumerate(stored.steps) if index != 3] == [
        step for index, step in enumerate(original.steps) if index != 3
    ]

    # null removes a field again.
    await _call(
        agent_loop,
        ctx,
        "update_workflow",
        {
            "workflow_id": "wf-every-step",
            "step_patches": [{"name": "act", "set": {"reasoning_effort": None}}],
        },
    )
    assert (await _stored(session_factory, "wf-every-step")).steps[3].reasoning_effort is None
    await db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"step_patches": [{"name": "missing", "set": {"prompt": "x"}}]}, "unknown step"),
        ({"step_patches": [{"name": "act", "set": {"name": "renamed"}}]}, "cannot rename"),
        ({"step_patches": [{"name": "act", "set": {"promt": "x"}}]}, "unknown step fields: promt"),
        (
            {"step_patches": [{"name": "act", "set": {"prompt": "x"}}], "steps": []},
            "either steps or step_patches",
        ),
        (
            {"step_patches": [{"name": "act", "set": {"prompt": "{{ steps.due.outputs"}}]},
            "prompt is rendered as a workflow template",
        ),
    ],
)
async def test_update_workflow_rejects_invalid_step_patches(
    tmp_path: Path, arguments: dict[str, Any], message: str
) -> None:
    db, session_factory = await _store(tmp_path)
    await create_user_workflow(
        session_factory=session_factory, owner_email=_OWNER, payload=_ALL_STEP_TYPES
    )
    before = canonical_workflow_digest(await _stored(session_factory, "wf-every-step"))
    agent_loop, ctx = _owner_chat(session_factory)

    result = await agent_loop._handle_orchestration_tool(
        ToolCall(
            call_id="call-1",
            name="update_workflow",
            arguments={"workflow_id": "wf-every-step", **arguments},
        ),
        ctx=ctx,
        events_to_record=[],
    )

    assert result.is_error is True
    assert message in result.output
    assert canonical_workflow_digest(await _stored(session_factory, "wf-every-step")) == before
    await db.dispose()
