"""Primary task steps create and manage the owner's tasks and workflows."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cognis.bootstrap import run_schema_bootstrap
from cognis.core.agent_loop import WORKFLOW_POLICY, AgentLoop, PauseWaiter, StepContext
from cognis.core.events import EventBus
from cognis.core.task_queue import TaskQueue
from cognis.core.workflow_registry import WorkflowRegistry
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationContext
from cognis.models.tool import ToolCall, ToolResult
from cognis.models.workflow import StepDefinition
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, User
from cognis.store.queries import (
    count_tasks_by_source,
    create_conversation,
    create_task,
    get_task,
)
from cognis.tools.builtin.orchestration import OrchestrationMode

_OWNER = "owner@example.com"
_OTHER = "other@example.com"


class _SessionManager:
    def __init__(self, session_factory: Any) -> None:
        self.session_factory = session_factory


@pytest.fixture
async def step(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/task-step.db")
    await run_schema_bootstrap(engine)
    factory = create_session_factory(engine)
    async with factory() as db:
        db.add_all(
            [
                User(email=_OWNER, name="Owner", password_hash="x", role="user"),
                User(email=_OTHER, name="Other", password_hash="x", role="user"),
            ]
        )
        await db.flush()
        db.add(Agent(agent_id="primary", owner_email=_OWNER, name="Primary"))
        db.add(Agent(agent_id="shared", owner_email=_OTHER, name="Shared"))
        await db.flush()
        owned = await create_conversation(
            db, user_email=_OWNER, agent_id="primary", context_type="web"
        )
        foreign = await create_conversation(
            db, user_email=_OTHER, agent_id="primary", context_type="web"
        )
        parent = await create_task(
            db, created_by=_OWNER, agent_id="primary", title="Journal handler", status="running"
        )
        await db.commit()

    queue = TaskQueue(
        session_factory=factory,
        workflow_engine=SimpleNamespace(_notification_service=None, _pause_waiter=PauseWaiter()),
        workflow_registry=WorkflowRegistry(factory),
        event_bus=EventBus(),
    )
    queue._launch_claimed_task_run = lambda task, claim: None
    loop: Any = AgentLoop.__new__(AgentLoop)
    loop.session_manager = _SessionManager(factory)
    loop.pause_waiter = PauseWaiter()
    loop.event_bus = EventBus()
    loop._task_queue = queue
    loop._session_factory = factory

    def ctx_for(task_id: str, mode: OrchestrationMode, agent: AgentDefinition) -> StepContext:
        return StepContext(
            step_definition=StepDefinition(name="handle", type="run", prompt=""),
            session=SimpleNamespace(
                session_id="step-session",
                intaris_session_id="step-session",
                user_email=_OWNER,
                parent_session_id=None,
                delegation_mode=None,
            ),
            conversation=SimpleNamespace(
                conversation_id="step-conversation",
                context=ConversationContext(type="task", ref=task_id),
            ),
            agent=agent,
            policy=WORKFLOW_POLICY,
            task_id=task_id,
            step_run_id="step-run",
            orchestration_mode=mode,
        )

    async def call(
        name: str,
        arguments: dict[str, Any],
        *,
        task_id: str = parent.task_id,
        mode: OrchestrationMode = OrchestrationMode.TASK_PRIMARY,
        agent: AgentDefinition = AgentDefinition(
            agent_id="primary", owner_email=_OWNER, name="Primary"
        ),
    ) -> ToolResult:
        if name == "create_task":
            arguments = {"description": "Do the follow-up work.", **arguments}
        return await loop._handle_orchestration_tool(
            ToolCall(call_id=f"call-{name}", name=name, arguments=arguments),
            ctx=ctx_for(task_id, mode, agent),
            events_to_record=[],
        )

    try:
        yield SimpleNamespace(
            call=call,
            factory=factory,
            parent_id=parent.task_id,
            owned_conversation=owned.conversation_id,
            foreign_conversation=foreign.conversation_id,
        )
    finally:
        await engine.dispose()


async def _stored_task(step: SimpleNamespace, result: ToolResult) -> Any:
    assert not result.is_error, result.output
    async with step.factory() as db:
        return await get_task(db, json.loads(result.output)["task_id"])


@pytest.mark.asyncio
async def test_task_step_creates_task_for_preferred_channel_with_parent(step) -> None:
    result = await step.call(
        "create_task", {"title": "Reply to the supplier", "description": "Answer the quote."}
    )

    assert json.loads(result.output)["status"] == "queued"
    task = await _stored_task(step, result)
    assert task.created_by == _OWNER
    assert task.delivery_mode == "preferred_channel"
    assert task.delivery_target is None
    assert (task.source_type, task.source_ref) == ("task", step.parent_id)
    assert task.source_session_id == "step-session"


@pytest.mark.asyncio
async def test_task_step_never_hands_its_step_conversation_to_the_child(step) -> None:
    result = await step.call(
        "create_task", {"title": "Fix review", "delivery_mode": "same_conversation"}
    )

    assert result.is_error
    assert json.loads(result.output)["code"] == "invalid_delivery"


@pytest.mark.asyncio
async def test_specific_conversation_must_belong_to_the_owner(step) -> None:
    owned = await step.call(
        "create_task",
        {
            "title": "Fix review findings on PR #123",
            "delivery_mode": "specific_conversation",
            "delivery_target": step.owned_conversation,
        },
    )
    task = await _stored_task(step, owned)
    assert (task.delivery_mode, task.delivery_target) == (
        "specific_conversation",
        step.owned_conversation,
    )

    foreign = await step.call(
        "create_task",
        {
            "title": "Leak",
            "delivery_mode": "specific_conversation",
            "delivery_target": step.foreign_conversation,
        },
    )
    assert foreign.is_error
    payload = json.loads(foreign.output)
    assert payload["code"] == "invalid_delivery"
    assert step.foreign_conversation in payload["message"]


@pytest.mark.asyncio
async def test_task_chain_depth_is_limited(step) -> None:
    task_id = step.parent_id
    for level in range(1, 4):
        result = await step.call("create_task", {"title": f"Level {level}"}, task_id=task_id)
        task_id = (await _stored_task(step, result)).task_id

    too_deep = await step.call("create_task", {"title": "Level 4"}, task_id=task_id)

    assert too_deep.is_error
    assert json.loads(too_deep.output)["code"] == "task_lineage_depth_exceeded"


@pytest.mark.asyncio
async def test_one_task_creates_a_bounded_number_of_tasks(step) -> None:
    for index in range(10):
        result = await step.call("create_task", {"title": f"Child {index}"})
        assert not result.is_error, result.output

    eleventh = await step.call("create_task", {"title": "Child 10"})

    assert eleventh.is_error
    assert json.loads(eleventh.output)["code"] == "task_children_limit_reached"


@pytest.mark.asyncio
async def test_task_step_manages_the_owners_workflows(step) -> None:
    created = await step.call(
        "create_workflow",
        {
            "workflow_id": "wf-follow-up",
            "name": "Follow-up",
            "steps": [{"name": "work", "type": "run", "prompt": "Do it."}],
        },
    )
    assert not created.is_error, created.output

    listed = json.loads((await step.call("list_workflows", {})).output)
    assert "wf-follow-up" in {item["workflow_id"] for item in listed["workflows"]}


@pytest.mark.asyncio
async def test_update_task_cannot_clear_a_required_destination(step) -> None:
    created = await step.call(
        "create_task",
        {
            "title": "Draft follow-up",
            "status": "draft",
            "delivery_mode": "specific_conversation",
            "delivery_target": step.owned_conversation,
        },
    )
    task = await _stored_task(step, created)

    cleared = await step.call("update_task", {"task_id": task.task_id, "delivery_target": None})

    assert cleared.is_error
    assert json.loads(cleared.output)["code"] == "invalid_delivery"
    async with step.factory() as db:
        stored = await get_task(db, task.task_id)
    assert stored.delivery_target == step.owned_conversation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [OrchestrationMode.NONE, OrchestrationMode.DELEGATE_SYNC_ONLY, OrchestrationMode.TASK_PRIMARY],
    ids=["secondary-step", "delegate-sync-only", "shared-primary-agent"],
)
async def test_restricted_steps_still_cannot_create_tasks_or_workflows(step, mode) -> None:
    # A primary agent shared with the owner by another user runs as TASK_PRIMARY
    # but does not act for the owner.
    agent = (
        AgentDefinition(agent_id="shared", owner_email=_OTHER, name="Shared")
        if mode == OrchestrationMode.TASK_PRIMARY
        else AgentDefinition(agent_id="primary", owner_email=_OWNER, name="Primary")
    )
    for name, arguments in (
        ("create_task", {"title": "Nope"}),
        ("create_workflow", {"name": "Nope", "steps": []}),
        ("cancel_task", {"task_id": "any"}),
    ):
        result = await step.call(name, arguments, mode=mode, agent=agent)
        assert result.is_error
        assert "not available" in json.loads(result.output)["message"]
    # Status reads stay available, as before.
    listed = await step.call("list_tasks", {}, mode=mode, agent=agent)
    assert not listed.is_error, listed.output
    async with step.factory() as db:
        children = await count_tasks_by_source(
            db, created_by=_OWNER, source_type="task", source_ref=step.parent_id
        )
    assert children == 0
