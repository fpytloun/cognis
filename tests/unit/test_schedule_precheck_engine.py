"""Schedule prechecks: a workflow's leading deterministic steps before a task exists."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from cognis.core.runtime import ResolvedStepRuntime, TransientExecutorUnavailable
from cognis.core.schedule_precheck import PrecheckError, PrecheckIdle, PrecheckWork
from cognis.models.task import TaskModel
from cognis.models.tool import EvaluationResult, NativeToolDefinition, ToolResult, ToolSource
from cognis.models.workflow import (
    CompletionDeliveryPolicy,
    StepDefinition,
    StepOutput,
    Workflow,
    WorkflowState,
)
from cognis.store.models import Conversation, StepRun
from cognis.store.models import Session as SessionRow
from cognis.store.queries import (
    create_project,
    create_schedule,
    create_workflow,
    list_conversations,
)
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_workflow_deterministic_execution import (
    _DeterministicAgentLoop,
    _engine_runtime,
    _mock_tool_runtime,
)

SCHEDULE_ID = "sched-journal"


def _journal_workflow(artifact_id: str) -> Workflow:
    """The production journal-handler shape: due → has_due → idle | act."""
    return Workflow(
        workflow_id="journal-handler",
        name="Journal handler",
        defaults={"evaluate": False},
        steps=[
            StepDefinition(
                name="due",
                type="tool_call",
                tool_call={
                    "tool": "data_sql",
                    "allow_side_effects": True,
                    "args": {
                        "sources": {"j": artifact_id},
                        "sql": (
                            "SELECT id FROM j WHERE state = 'open' AND agent_id = "
                            "regexp_extract($desc, 'handler=([a-z0-9_-]+)', 1) ORDER BY id"
                        ),
                        "params": {"desc": "{{ task.description }}"},
                    },
                    "outputs": {"items": "{{ result.value.rows }}"},
                },
            ),
            StepDefinition(
                name="has_due",
                type="condition",
                condition={
                    "if": "{{ steps.due.outputs.items | length > 0 }}",
                    "then": "act",
                    "else": "idle",
                },
            ),
            StepDefinition(
                name="idle",
                type="complete",
                complete={
                    "status": "completed",
                    "summary": "Nothing due in the journal.",
                    "notification": {"mode": "silent", "reason": "nothing due"},
                },
            ),
            StepDefinition(name="act", type="run", prompt="Handle the due items."),
        ],
    )


def _fire_task(task: TaskModel, **update: object) -> TaskModel:
    """The in-memory task a schedule fire would create; it has no row."""
    return task.model_copy(
        update={
            "task_id": f"task_sched_{uuid.uuid4().hex}",
            "title": "Deník – LaForge",
            "description": "handler=laforge\nHandle due journal items.",
            "source_ref": SCHEDULE_ID,
            "creation_origin": "owner_delegated",
            "configured_by_agent_id": task.agent_id,
            "completion_delivery": CompletionDeliveryPolicy(allow_silent_completion=True),
            "workflow_state": None,
            **update,
        }
    )


async def _persist_schedule(
    factory, task: TaskModel, workflow: Workflow, *, origin: str = "owner_delegated"
) -> None:
    """The schedule and workflow rows a precheck's authority is checked against."""
    async with factory() as db:
        await create_workflow(
            db,
            workflow_id=workflow.workflow_id,
            name=workflow.name,
            definition=workflow.model_dump(mode="json", exclude_none=True),
            owner_email=task.created_by,
        )
        await create_schedule(
            db,
            schedule_id=SCHEDULE_ID,
            name="Deník – LaForge",
            schedule_type="interval",
            interval_seconds=3600,
            agent_id=task.agent_id,
            workflow_id=workflow.workflow_id,
            task_template={},
            created_by=task.created_by,
            creation_origin=origin,
            configured_by_agent_id=task.agent_id,
            precheck=True,
        )
        await db.commit()


_TRIGGER = {
    "type": "schedule",
    "fire_id": "sfire_test",
    "schedule_id": SCHEDULE_ID,
    "scheduled_fire_at": "2026-12-03T12:00:00Z",
    "timezone": "Europe/Prague",
}


class _RoutedLoop(_DeterministicAgentLoop):
    """Dispatch through the real ToolRouter and keep each call's step context."""

    def __init__(self) -> None:
        super().__init__()
        self.router = None
        self.contexts: list[object] = []

    async def execute_controller_tool(self, ctx, tool_call):
        self.contexts.append(ctx)
        return await self.router.execute(
            tool_call,
            ctx.session,
            ctx.agent,
            ctx.tool_registry,
            executor=None,
            workflow_step_scope=ctx.workflow_step_scope,
        )


@pytest.fixture
async def journal(tmp_path):
    """A real data_sql journal read through the ToolRouter and a real SessionManager."""
    from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
    from cognis.core.artifact_revisions import ContentActor, write_artifact_document
    from cognis.core.evaluation_runtime import EvaluationRuntime
    from cognis.core.rich_data import RichDataService
    from cognis.core.session import SessionManager
    from cognis.core.tool_router import ToolRouter
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL

    loop = _RoutedLoop()
    db_engine, factory, engine, task, event_bus = await _engine_runtime(tmp_path, agent_loop=loop)
    store = ArtifactStore(ArtifactStoreConfig(path=str(tmp_path / "journal")))
    pool = EvaluationRuntime()
    service = RichDataService(factory, store, pool)
    factory.configure(info={"rich_data_service": service})
    session_guardrails = engine._providers.guardrails
    session_guardrails.create_session = AsyncMock()
    session_guardrails.update_session_policy = AsyncMock()
    session_guardrails.update_session_status = AsyncMock()
    session_guardrails.report_reasoning = AsyncMock()
    guardrails = AsyncMock()
    guardrails.evaluate.return_value = EvaluationResult(decision="approve", call_id="eval_sql")
    loop.router = ToolRouter(guardrails=guardrails, artifact_store=store, session_factory=factory)
    manager = SessionManager(factory, engine._providers, SimpleNamespace(evict=AsyncMock()))
    manager.refresh_intaris_session_policy = AsyncMock(
        return_value={"evaluation_policy_version": "hybrid_v1"}
    )
    engine._session_manager = manager
    engine._providers._session_factory = factory
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    engine._resolve_step_runtime = AsyncMock(
        return_value=ResolvedStepRuntime(
            tool_registry=registry,
            executor_connection=None,
            cleanup=AsyncMock(),
            executor_environment=None,
        )
    )

    async def write_journal(rows: str) -> str:
        document, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=store,
            actor=ContentActor(task.created_by, task.agent_id, None, None),
            content=f"id,agent_id,state\n{rows}".encode(),
            filename="journal.csv",
            mime_type="text/csv",
            kind="file",
            purpose="artifact_write",
        )
        return document.artifact_id

    try:
        yield SimpleNamespace(
            engine=engine,
            factory=factory,
            task=task,
            loop=loop,
            guardrails=guardrails,
            event_bus=event_bus,
            write_journal=write_journal,
        )
    finally:
        await pool.close()
        await service.close()
        await db_engine.dispose()


async def _precheck(engine, task, workflow, *, before_write=None, attempt=1):
    return await engine.run_schedule_precheck(
        task=task.model_copy(update={"workflow_id": workflow.workflow_id}),
        workflow=workflow,
        trigger_context=_TRIGGER,
        fire_id="sfire_test",
        attempt=attempt,
        before_write=before_write or AsyncMock(),
    )


@pytest.mark.asyncio
async def test_nothing_due_is_idle_without_task_records(journal) -> None:
    workflow = _journal_workflow(await journal.write_journal("rem:1,lumi,open\n"))
    await _persist_schedule(journal.factory, journal.task, workflow)
    events: list[object] = []

    async def capture(event: object) -> None:
        events.append(event.type)

    journal.event_bus.subscribe_all(capture)
    before_write = AsyncMock()
    task = _fire_task(journal.task)

    outcome = await _precheck(journal.engine, task, workflow, before_write=before_write)

    assert outcome == PrecheckIdle("Nothing due in the journal.")
    before_write.assert_not_awaited()
    assert events == []
    async with journal.factory() as db:
        assert (await db.execute(select(StepRun))).scalars().all() == []
    # Every call is evaluated by Intaris as a declared workflow step of the reserved task.
    (call,) = journal.guardrails.evaluate.await_args_list
    declaration = call.kwargs["workflow_binding"].declaration
    assert (declaration.task_id, declaration.step_name, declaration.authorized_by) == (
        task.task_id,
        "due",
        "owner_configured",
    )
    assert journal.loop.contexts[0].task_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # Returned in UTC, which SQLite also stores without an offset.
        ("2030-01-01T10:00:00+01:00", datetime(2030, 1, 1, 9, 0, tzinfo=UTC)),
        ("2030-01-01 09:00:00", datetime(2030, 1, 1, 9, 0, tzinfo=UTC)),
        ("", None),
        ("tomorrow", "invalid_wake_time"),
    ],
)
async def test_a_precheck_step_can_set_the_next_wake_time(journal, value, expected) -> None:
    workflow = _journal_workflow(await journal.write_journal("rem:1,lumi,open\n"))
    due = workflow.steps[0].model_dump(exclude_none=True)
    due["tool_call"]["outputs"]["next_wake_at"] = value
    workflow.steps[0] = StepDefinition.model_validate(due)
    await _persist_schedule(journal.factory, journal.task, workflow)

    if expected == "invalid_wake_time":
        with pytest.raises(PrecheckError) as raised:
            await _precheck(journal.engine, _fire_task(journal.task), workflow)
        assert raised.value.code == expected
        return
    outcome = await _precheck(journal.engine, _fire_task(journal.task), workflow)

    assert outcome == PrecheckIdle("Nothing due in the journal.", expected)
    assert outcome.next_wake_at is None or outcome.next_wake_at.utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_due_items_seed_the_task_at_the_agent_step_like_the_task_path(
    journal, monkeypatch
) -> None:
    workflow = _journal_workflow(
        await journal.write_journal("rem:1,laforge,open\nrem:2,laforge,done\nrem:3,lumi,open\n")
    )
    await _persist_schedule(journal.factory, journal.task, workflow)
    task = _fire_task(journal.task)

    outcome = await _precheck(journal.engine, task, workflow)

    assert isinstance(outcome, PrecheckWork)
    seeded = outcome.workflow_state
    assert workflow.steps[seeded.current_step_index].name == "act"
    assert seeded.step_outputs["due"]["outputs"]["items"] == [{"id": "rem:1"}]
    assert seeded.effective_workflow_definition is not None

    # The same steps run by a task leave the same state when its agent step starts.
    reached: list[WorkflowState] = []

    async def agent_step(task, step_def, state, workflow, **kwargs):
        reached.append(state.model_copy(deep=True))
        raise RuntimeError("stop at the agent step")

    monkeypatch.setattr(journal.engine, "_execute_run_step", agent_step)
    run = journal.task.model_copy(update={"description": task.description})
    await journal.engine.execute_workflow(run, workflow)

    def comparable(state: WorkflowState) -> dict[str, object]:
        # Persistence bookkeeping and per-call identities differ by design.
        dumped = state.model_dump(mode="json", exclude={"version", "current_step_status"})
        for output in dumped["step_outputs"].values():
            for key in ("call_identity", "output_ref", "precheck_fire_id"):
                output["metadata"].pop(key, None)
        return dumped

    assert comparable(seeded) == comparable(reached[0])


def _parameterized_handler() -> Workflow:
    """One stored handler for every journal and agent: vars.journal and task.agent_id."""
    workflow = _journal_workflow("unused")
    due = workflow.steps[0].model_dump(exclude_none=True)
    due["tool_call"]["args"] = {
        "sources": {"j": "{{ vars.journal }}"},
        "sql": "SELECT id FROM j WHERE state = 'open' AND agent_id = $agent ORDER BY id",
        "params": {"agent": "{{ task.agent_id }}"},
    }
    workflow.steps[0] = StepDefinition.model_validate(due)
    return workflow


@pytest.mark.asyncio
async def test_schedule_vars_and_the_task_agent_reach_the_precheck_and_the_task(
    journal, monkeypatch
) -> None:
    agent = journal.task.agent_id
    journal_id = await journal.write_journal(
        f"rem:1,{agent},open\nrem:2,{agent},done\nrem:3,someone-else,open\n"
    )
    workflow = _parameterized_handler()
    await _persist_schedule(journal.factory, journal.task, workflow)
    task_vars = {"vars": {"journal": journal_id}}

    outcome = await _precheck(
        journal.engine, _fire_task(journal.task, result_data=task_vars), workflow
    )

    assert isinstance(outcome, PrecheckWork)
    assert outcome.workflow_state.step_outputs["due"]["outputs"]["items"] == [{"id": "rem:1"}]

    reached: list[WorkflowState] = []

    async def agent_step(task, step_def, state, workflow, **kwargs):
        reached.append(state.model_copy(deep=True))
        raise RuntimeError("stop at the agent step")

    monkeypatch.setattr(journal.engine, "_execute_run_step", agent_step)
    run = journal.task.model_copy(update={"result_data": task_vars})
    finished = await journal.engine.execute_workflow(run, workflow)

    assert reached[0].step_outputs["due"]["outputs"]["items"] == [{"id": "rem:1"}]
    # The failure's result keeps the inputs, so a retry renders the same vars.
    assert finished.result_data["vars"] == {"journal": journal_id}


@pytest.mark.asyncio
async def test_prechecks_share_one_hidden_session_per_day(journal) -> None:
    workflow = _journal_workflow(await journal.write_journal("rem:1,lumi,open\n"))
    await _persist_schedule(journal.factory, journal.task, workflow)
    task = _fire_task(journal.task)

    await _precheck(journal.engine, task, workflow)
    await _precheck(journal.engine, _fire_task(journal.task), workflow)
    async with journal.factory() as db:
        conversations = (
            (await db.execute(select(Conversation).where(Conversation.context_ref == SCHEDULE_ID)))
            .scalars()
            .all()
        )
        (first,) = (await db.execute(select(SessionRow))).scalars().all()
        await db.execute(
            update(SessionRow).values(started_at=datetime.now(UTC) - timedelta(days=1))
        )
        await db.commit()

    await _precheck(journal.engine, _fire_task(journal.task), workflow)

    async with journal.factory() as db:
        sessions = {
            row.session_id: row for row in (await db.execute(select(SessionRow))).scalars().all()
        }
        dashboard = await list_conversations(db, task.created_by, topic_only=True)
        waiting = await list_conversations(db, task.created_by, waiting_candidates=True)
    assert len(conversations) == 1 and conversations[0].context_type == "task"
    assert len(sessions) == 2
    assert sessions[first.session_id].status == "completed"
    successor = next(row for key, row in sessions.items() if key != first.session_id)
    assert successor.conversation_id == first.conversation_id
    assert successor.status == "active"
    assert dashboard == [] and waiting == []


@pytest.mark.asyncio
async def test_a_session_taken_meanwhile_is_left_to_its_new_owner(journal, monkeypatch) -> None:
    workflow = _journal_workflow(await journal.write_journal("rem:1,lumi,open\n"))
    await _persist_schedule(journal.factory, journal.task, workflow)
    await _precheck(journal.engine, _fire_task(journal.task), workflow)
    async with journal.factory() as db:
        (first,) = (await db.execute(select(SessionRow))).scalars().all()
        await db.execute(update(SessionRow).values(status="idle"))
        await db.commit()

    # Someone else resumes the idle session between the read and the claim.
    async def taken(session_id: str) -> bool:
        return False

    monkeypatch.setattr(journal.engine._session_manager, "mark_active", taken)
    await _precheck(journal.engine, _fire_task(journal.task), workflow)

    async with journal.factory() as db:
        sessions = {
            row.session_id: row for row in (await db.execute(select(SessionRow))).scalars().all()
        }
    successor = next(row for key, row in sessions.items() if key != first.session_id)
    assert len(sessions) == 2
    assert successor.conversation_id == first.conversation_id
    assert sessions[first.session_id].status == "idle"


@pytest.mark.asyncio
async def test_a_schedule_moved_to_another_project_gets_its_own_session(journal) -> None:
    workflow = _journal_workflow(await journal.write_journal("rem:1,lumi,open\n"))
    await _persist_schedule(journal.factory, journal.task, workflow)
    await _precheck(journal.engine, _fire_task(journal.task), workflow)
    async with journal.factory() as db:
        project = await create_project(db, owner_email=journal.task.created_by, name="Moved")
        await db.commit()

    await _precheck(
        journal.engine, _fire_task(journal.task, project_id=project.project_id), workflow
    )

    async with journal.factory() as db:
        conversations = {
            row.conversation_id: row
            for row in (
                await db.execute(
                    select(Conversation).where(Conversation.context_ref == SCHEDULE_ID)
                )
            ).scalars()
        }
        sessions = list((await db.execute(select(SessionRow))).scalars())
    assert sorted(row.project_id or "" for row in conversations.values()) == [
        "",
        project.project_id,
    ]
    by_status = {row.status: conversations[row.conversation_id].project_id for row in sessions}
    assert by_status == {"completed": None, "active": project.project_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["origin", "definition"])
async def test_a_precheck_runs_under_the_schedules_current_authority(journal, change) -> None:
    workflow = _journal_workflow(await journal.write_journal("rem:1,lumi,open\n"))
    if change == "origin":
        # An agent acting outside the owner's authority reconfigured the schedule.
        await _persist_schedule(journal.factory, journal.task, workflow, origin="agent_composed")
    else:
        # The stored workflow was edited after the scheduler read it.
        edited = workflow.model_copy(update={"description": "edited"})
        await _persist_schedule(journal.factory, journal.task, edited)

    await _precheck(journal.engine, _fire_task(journal.task), workflow)

    (call,) = journal.guardrails.evaluate.await_args_list
    assert call.kwargs["workflow_binding"].declaration.authorized_by == "agent_composed"


@pytest.mark.asyncio
async def test_a_denied_check_is_a_precheck_error(journal) -> None:
    workflow = _journal_workflow(await journal.write_journal("rem:1,lumi,open\n"))
    await _persist_schedule(journal.factory, journal.task, workflow)
    journal.guardrails.evaluate.return_value = EvaluationResult(
        decision="deny", reasoning="not now", call_id="eval_sql"
    )

    with pytest.raises(PrecheckError) as raised:
        await _precheck(journal.engine, _fire_task(journal.task), workflow)

    assert raised.value.code == "step_failed"


def _write_workflow() -> Workflow:
    """The mail-check shape: a read, a journal write, then the decision."""
    return Workflow(
        workflow_id="mail-check",
        name="Mail check",
        defaults={"evaluate": False},
        steps=[
            StepDefinition(
                name="fetch",
                type="tool_call",
                tool_call={"tool": "search_mail", "args": {"query": "newer_than:6h"}},
            ),
            StepDefinition(
                name="record",
                type="tool_call",
                tool_call={
                    "tool": "data_sql",
                    "allow_side_effects": True,
                    "args": {
                        "sources": {"j": "/srv/journal.duckdb"},
                        "sql": "INSERT INTO j VALUES (1)",
                        "commit": "mail check",
                    },
                },
            ),
            StepDefinition(
                name="has_new",
                type="condition",
                condition={"if": "{{ false }}", "then": "act", "else": "idle"},
            ),
            StepDefinition(
                name="idle",
                type="complete",
                complete={"summary": "No new mail.", "delivery_mode_override": "silent"},
            ),
            StepDefinition(name="act", type="run", prompt="Triage."),
        ],
    )


def _fake_tools(engine, monkeypatch, loop) -> None:
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL

    registry = ToolRegistry()
    registry.register(
        RegisteredTool(
            definition=NativeToolDefinition(
                name="search_mail",
                description="Read mail headers",
                source=ToolSource(type="executor"),
                read_only=True,
                capabilities=["read"],
            )
        )
    )
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    _mock_tool_runtime(engine, monkeypatch, registry=registry)
    conversation, session, _ = engine._reuse_or_create_step_session.return_value
    monkeypatch.setattr(
        engine, "_precheck_session", AsyncMock(return_value=(conversation, session))
    )
    engine._session_manager.refresh_intaris_session_policy = AsyncMock(
        return_value={"evaluation_policy_version": "hybrid_v1"}
    )
    engine._providers.guardrails.report_reasoning = AsyncMock()


@pytest.mark.asyncio
async def test_a_write_is_announced_before_it_is_dispatched(tmp_path, monkeypatch) -> None:
    order: list[str] = []

    class Loop(_DeterministicAgentLoop):
        async def execute_controller_tool(self, ctx, tool_call):
            order.append(tool_call.name)
            return ToolResult(output="{}")

    db_engine, factory, engine, task, _ = await _engine_runtime(tmp_path, agent_loop=Loop())
    _fake_tools(engine, monkeypatch, engine._agent_loop)
    await _persist_schedule(factory, task, _write_workflow())

    async def before_write() -> None:
        order.append("before_write")

    try:
        outcome = await _precheck(
            engine, _fire_task(task), _write_workflow(), before_write=before_write
        )
    finally:
        await db_engine.dispose()

    assert outcome == PrecheckIdle("No new mail.")
    assert order == ["search_mail", "before_write", "data_sql"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "tolerance", "code"),
    [
        (ToolResult(output="mail backend failed", is_error=True), {}, "step_failed"),
        # Even a step that tolerates errors in a task must not make a check idle.
        (
            ToolResult(output="mail backend failed", is_error=True),
            {"on_error": "continue"},
            "step_failed",
        ),
        (
            ToolResult(output="mail backend failed", is_error=True),
            {"on_error": "skip"},
            "step_failed",
        ),
        (
            ToolResult(output="mail backend failed", is_error=True),
            {"fail_on_error": False},
            "step_failed",
        ),
        (TransientExecutorUnavailable("executor offline"), {}, "executor_unavailable"),
    ],
)
async def test_a_failing_check_is_a_precheck_error(
    tmp_path, monkeypatch, failure, tolerance, code
) -> None:
    class Loop(_DeterministicAgentLoop):
        async def execute_controller_tool(self, ctx, tool_call):
            if isinstance(failure, Exception):
                raise failure
            return failure

    workflow = _write_workflow()
    fetch = workflow.steps[0].model_dump(exclude_none=True)
    if "fail_on_error" in tolerance:
        fetch["tool_call"]["fail_on_error"] = tolerance["fail_on_error"]
    if "on_error" in tolerance:
        fetch["on_error"] = tolerance["on_error"]
    workflow.steps[0] = StepDefinition.model_validate(fetch)
    db_engine, factory, engine, task, _ = await _engine_runtime(tmp_path, agent_loop=Loop())
    _fake_tools(engine, monkeypatch, engine._agent_loop)
    await _persist_schedule(factory, task, workflow)
    try:
        with pytest.raises(PrecheckError) as raised:
            await _precheck(engine, _fire_task(task), workflow)
    finally:
        await db_engine.dispose()

    assert raised.value.code == code
    # Tool output never reaches the schedule's error text.
    assert "mail backend failed" not in raised.value.message


@pytest.mark.asyncio
async def test_a_notifying_completion_is_left_to_the_task(tmp_path, monkeypatch) -> None:
    db_engine, factory, engine, task, _ = await _engine_runtime(tmp_path)
    _fake_tools(engine, monkeypatch, engine._agent_loop)
    workflow = Workflow(
        workflow_id="notify",
        name="Notify",
        steps=[
            StepDefinition(
                name="check",
                type="tool_call",
                tool_call={"tool": "search_mail", "args": {}},
            ),
            StepDefinition(
                name="report",
                type="complete",
                complete={"summary": "Something changed."},
            ),
        ],
    )
    await _persist_schedule(factory, task, workflow)
    try:
        outcome = await _precheck(
            engine,
            _fire_task(task, completion_delivery=CompletionDeliveryPolicy()),
            workflow,
        )
    finally:
        await db_engine.dispose()

    assert isinstance(outcome, PrecheckWork)
    assert outcome.workflow_state.current_step_index == 1
    assert list(outcome.workflow_state.step_outputs) == ["check"]
    assert StepOutput.model_validate(outcome.workflow_state.step_outputs["check"]).summary
