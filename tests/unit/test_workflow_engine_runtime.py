"""Focused workflow engine runtime tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

import cognis.core.workflow_engine as workflow_engine_module
from cognis.core.agent_loop import PauseResolution, PauseWaiter, PendingPause, StepContext
from cognis.core.events import Event, EventType
from cognis.core.runtime import TransientExecutorUnavailable
from cognis.core.session_cache import CachedEvent
from cognis.core.workflow_engine import WorkflowEngine, _resolve_task_execution_paths
from cognis.core.workflow_registry import GENERAL_TASK_WORKFLOW, SOFTWARE_DEVELOPMENT_WORKFLOW
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationContext, EventReadResult
from cognis.models.task import TaskModel, TaskStatus
from cognis.models.workflow import (
    CompletionConfig,
    GateConfig,
    GateOption,
    OutcomeRoute,
    StepDefinition,
    StepEvaluation,
    StepInputConfig,
    StepOutcome,
    StepOutput,
    Workflow,
    WorkflowState,
)
from cognis.runtime_context import (
    current_agent_id,
    current_agent_owner_email,
    current_runtime_access_context,
)
from cognis.store.models import Session


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome_status", ["failed", "success", "rejected"])
async def test_general_task_outcome_routing_in_autonomous_mode(outcome_status: str) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Verify task",
        created_by="user@example.com",
        agent_id="agent-1",
        interaction_mode_override="none",
    )
    state = WorkflowState()
    output = StepOutput(
        summary="Verification result",
        outcome=StepOutcome(status=outcome_status, reason="Verification result"),
    )
    result = await engine._handle_step_outcome(
        task, GENERAL_TASK_WORKFLOW.steps[0], output, state, GENERAL_TASK_WORKFLOW
    )
    assert result == ("failed" if outcome_status == "failed" else "continue")


class _SessionFactory:
    def __init__(self) -> None:
        self.rows: list[object] = []

    def __call__(self) -> _SessionFactory:
        return self

    def begin(self) -> _SessionFactory:
        return self

    def add(self, row: object) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None

    async def __aenter__(self) -> _SessionFactory:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def get(self, *_args: object, **_kwargs: object) -> None:
        return None

    async def execute(self, *_args: object, **_kwargs: object) -> object:
        return SimpleNamespace(scalar_one_or_none=lambda: None)


class _EventBus:
    async def publish(self, _: object) -> None:
        return None


def _build_engine() -> WorkflowEngine:
    async def _refresh_intaris_session_policy(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    engine = WorkflowEngine(
        session_factory=_SessionFactory(),
        providers=SimpleNamespace(llm=None),
        agent_loop=SimpleNamespace(),
        step_evaluator=SimpleNamespace(),
        workflow_registry=SimpleNamespace(),
        session_manager=SimpleNamespace(
            refresh_intaris_session_policy=_refresh_intaris_session_policy
        ),
        event_bus=_EventBus(),
        pause_waiter=PauseWaiter(),
    )
    engine._deliver_task_result_inbox = AsyncMock()
    return engine


@pytest.mark.asyncio
async def test_create_step_session_passes_task_project_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    calls: list[dict[str, object]] = []

    async def _get_task(*args: object, **kwargs: object) -> object:
        del args, kwargs
        return SimpleNamespace(active_executor_id="executor-1")

    async def _create_conversation_with_root_session(**kwargs: object) -> tuple[object, object]:
        calls.append(dict(kwargs))
        return SimpleNamespace(conversation_id="conv-1"), SimpleNamespace(session_id="sess-1")

    monkeypatch.setattr("cognis.store.queries.get_task", _get_task)
    monkeypatch.setattr(
        engine._session_manager,
        "create_conversation_with_root_session",
        _create_conversation_with_root_session,
        raising=False,
    )

    await engine._create_step_session(
        TaskModel(
            task_id="task-1",
            title="Task",
            created_by="user@example.com",
            agent_id="agent-1",
            project_id="proj-1",
        ),
        StepDefinition(name="plan", type="run", prompt="Plan"),
        AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
    )

    assert calls
    assert calls[0]["project_id"] == "proj-1"
    assert calls[0]["initial_active_executor_id"] == "executor-1"
    context = cast(ConversationContext, calls[0]["context"])
    assert context.platform_data == {
        "workspace_root": None,
        "working_directory": None,
    }


@pytest.mark.asyncio
async def test_task_control_direct_turn_admits_and_executes_with_injected_session_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = SimpleNamespace(
        task_id="task-1",
        created_by="user@example.com",
        control_conversation_id="conv-control",
        session_policy={"executor_id": "executor-1"},
        interaction_mode_override="explicit_gates",
    )
    runtime = SimpleNamespace(
        tool_registry=SimpleNamespace(),
        rebuild_tool_registry=None,
        executor_connection=SimpleNamespace(),
        executor_environment=SimpleNamespace(home="/home/user", cwd="/home/user"),
        executor_pool=None,
        refresh_executor_pool=None,
        active_executor_id="executor-1",
        runtime_info={},
        cleanup=AsyncMock(),
    )
    step_output = StepOutput(summary="Task control response", content="Task control response")
    run_step = AsyncMock(return_value=step_output)
    resolve_runtime = AsyncMock(return_value=runtime)
    engine._agent_loop = SimpleNamespace(run_step=run_step)
    monkeypatch.setattr("cognis.store.queries.get_task", AsyncMock(return_value=task))
    monkeypatch.setattr(engine, "_resolve_step_runtime", resolve_runtime)

    result = await engine.run_direct_turn(
        conversation=SimpleNamespace(
            conversation_id="conv-control",
            context=ConversationContext(
                type="web",
                ref="web:task_control:task-1",
                platform_data={"kind": "task_control", "task_id": "task-1"},
            ),
        ),
        session=SimpleNamespace(
            session_id="session-control",
            user_email="user@example.com",
            parent_session_id=None,
            delegation_mode=None,
        ),
        agent=AgentDefinition(
            agent_id="agent-1",
            owner_email="user@example.com",
            name="Agent",
        ),
        user_message="Report task status.",
    )

    assert result is step_output
    access_context = resolve_runtime.await_args.kwargs["access_context"]
    assert access_context.task_id == "task-1"
    assert access_context.control_surface == "task_control"
    assert access_context.interaction_mode_override == "explicit_gates"
    assert access_context.session_policy == {"executor_id": "executor-1"}
    run_step.assert_awaited_once()
    step_context = run_step.await_args.args[0]
    assert step_context.controller_tool_surface == "task_control"
    assert current_runtime_access_context.get() is None
    runtime.cleanup.assert_awaited_once()


def test_resolve_task_execution_paths_defaults_unassigned_task_to_executor_home() -> None:
    task = TaskModel(
        task_id="task-1",
        title="Research",
        created_by="user@example.com",
        agent_id="agent-1",
    )

    workspace_root, working_directory = _resolve_task_execution_paths(
        task,
        executor_home="/home/user",
        executor_cwd="/home/user",
    )

    assert workspace_root == "/home/user"
    assert working_directory == "/home/user"


def test_resolve_task_execution_paths_preserves_project_paths() -> None:
    task = TaskModel(
        task_id="task-1",
        title="Project work",
        created_by="user@example.com",
        agent_id="agent-1",
        project_id="proj-1",
        workspace_root="/home/user/src/cognis",
        working_directory="/home/user/src/cognis/ui/src/lib",
    )

    workspace_root, working_directory = _resolve_task_execution_paths(
        task,
        executor_home="/home/user",
        executor_cwd="/home/user",
    )

    assert workspace_root == "/home/user/src/cognis"
    assert working_directory == "/home/user/src/cognis/ui/src/lib"


@pytest.mark.asyncio
async def test_system_step_full_input_does_not_copy_primary_prefix() -> None:
    engine = _build_engine()
    target_session = SimpleNamespace(session_id="architect-session")
    state = WorkflowState(
        step_outputs={
            "plan": {
                "session_id": "plan-session",
                "intaris_session_id": "plan-intaris",
            }
        }
    )
    system_step_agent = AgentDefinition(
        agent_id="system:architect",
        owner_email="system@cognis.local",
        name="Architect",
        agent_type="secondary",
        is_system=True,
    )
    calls: list[dict[str, object]] = []

    async def _fork_session_events(**kwargs: object) -> bool:
        calls.append(dict(kwargs))
        return True

    engine._fork_session_events = _fork_session_events  # type: ignore[method-assign]

    copied = await engine._fork_source_events(
        source_name="plan",
        target_session=target_session,
        state=state,
        copy_prefix=not (
            system_step_agent.is_system or system_step_agent.agent_type == "secondary"
        ),
    )

    assert copied is True
    assert calls == [
        {
            "source_cognis_session_id": "plan-session",
            "source_intaris_session_id": "plan-intaris",
            "target_session": target_session,
            "source_label": "plan",
            "copy_prefix": False,
        }
    ]


class _NotificationService:
    def __init__(self) -> None:
        self.created: list[dict[str, object]] = []
        self.notifications: dict[str, SimpleNamespace] = {}
        self.resolved: list[tuple[str, str, dict[str, object] | None, str | None]] = []

    async def create(self, **kwargs: object) -> object:
        payload = dict(kwargs)
        self.created.append(payload)
        notification_id = str(payload.get("notification_id"))
        self.notifications[notification_id] = SimpleNamespace(
            notification_id=notification_id,
            status="pending",
            resolution=None,
        )
        return SimpleNamespace()

    async def get(self, notification_id: str) -> object | None:
        return self.notifications.get(notification_id)

    async def resolve(
        self,
        notification_id: str,
        decision: str,
        data: dict[str, object] | None = None,
        *,
        user_email: str | None = None,
    ) -> bool:
        self.resolved.append((notification_id, decision, data, user_email))
        notification = self.notifications.get(notification_id)
        if notification is not None:
            notification.status = "resolved"
            notification.resolution = {"decision": decision, **(data or {})}
        return True


def test_build_step_task_context_includes_operator_instruction() -> None:
    engine = _build_engine()

    task_context = engine._build_step_task_context(
        TaskModel(
            task_id="task-1",
            title="Task",
            description="Build feature",
            expected_output="Concrete implementation plan with tests.",
            created_by="user@example.com",
            agent_id="agent-1",
        ),
        WorkflowState(last_operator_instruction="Incorporate the review and continue."),
    )

    assert "Task title: Task" in task_context
    assert "Task description: Build feature" in task_context
    assert "Expected output: Concrete implementation plan with tests." in task_context
    assert "Build feature" in task_context
    assert "Operator instruction for this step" in task_context
    assert "Incorporate the review and continue." in task_context


@pytest.mark.asyncio
async def test_handle_step_outcome_routes_rejected_step_to_prior_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test Workflow",
        steps=[
            StepDefinition(name="plan", type="run"),
            StepDefinition(
                name="architect_review",
                type="run",
                outcome_routes=[
                    OutcomeRoute(
                        status="rejected",
                        action="revise(plan)",
                        max_loop_iterations=3,
                        on_exhausted="gate",
                    )
                ],
            ),
        ],
    )
    state = WorkflowState(current_step_index=1, loop_iterations={"attempts:plan": 2})
    step_result = StepOutput(
        summary="review complete",
        content="Full architect review with verdict REQUEST REWORK",
        outputs={"verdict": "REQUEST REWORK"},
        claims=["Completed review"],
        outcome=StepOutcome(status="rejected", reason="Plan needs revision."),
    )
    persisted: list[int] = []

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        persisted.append(state.current_step_index)

    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)

    result = await engine._handle_step_outcome(
        task,
        workflow.steps[1],
        step_result,
        state,
        workflow,
    )

    assert result == "routed"
    assert state.current_step_index == 0
    assert "attempts:plan" not in state.loop_iterations
    assert state.last_evaluation_feedback == "Plan needs revision."
    assert state.last_revision_context is not None
    assert "Reviewer Output:" in state.last_revision_context
    assert "REQUEST REWORK" in state.last_revision_context
    assert persisted == [0]


@pytest.mark.asyncio
async def test_handle_step_outcome_revise_route_respects_loop_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test Workflow",
        steps=[
            StepDefinition(name="plan", type="run"),
            StepDefinition(
                name="architect_review",
                type="run",
                outcome_routes=[
                    OutcomeRoute(
                        status="rejected",
                        action="revise(plan)",
                        max_loop_iterations=1,
                        on_exhausted="gate",
                    )
                ],
            ),
        ],
    )
    state = WorkflowState(
        current_step_index=1, loop_iterations={"outcome:architect_review:revise(plan)": 1}
    )
    step_result = StepOutput(
        summary="review complete",
        outputs={},
        claims=["Completed review"],
        outcome=StepOutcome(status="rejected", reason="Needs changes."),
    )
    exhausted_calls: list[tuple[str, str | None]] = []

    async def _handle_exhausted(*args: object, **kwargs: object) -> bool:
        exhausted_calls.append((str(args[4]), kwargs.get("last_error")))
        return True

    monkeypatch.setattr(engine, "_handle_exhausted", _handle_exhausted)

    result = await engine._handle_step_outcome(
        task,
        workflow.steps[1],
        step_result,
        state,
        workflow,
    )

    assert result == "routed"
    assert exhausted_calls == [("gate", "Needs changes.")]


@pytest.mark.asyncio
async def test_handle_step_outcome_defaults_failed_without_route() -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test Workflow",
        steps=[StepDefinition(name="commit", type="run")],
    )
    state = WorkflowState(current_step_index=0)
    step_result = StepOutput(
        summary="commit blocked",
        outputs={},
        claims=["Could not create the commit"],
        outcome=StepOutcome(status="failed", reason="git identity missing"),
    )

    result = await engine._handle_step_outcome(
        task, workflow.steps[0], step_result, state, workflow
    )

    assert result == "failed"


@pytest.mark.asyncio
async def test_build_result_data_uses_final_deliverable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status="completed",
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Deliverable Workflow",
        steps=[
            StepDefinition(name="plan", type="run", require_deliverable=True),
            StepDefinition(name="final_summary", type="run", require_deliverable=True),
        ],
    )
    state = WorkflowState(
        step_outputs={
            "plan": {"summary": "planned", "deliverable_id": "dlv-plan"},
            "final_summary": {"summary": "done", "deliverable_id": "dlv-final"},
        }
    )

    async def _get_deliverable(_session: object, deliverable_id: str) -> SimpleNamespace | None:
        if deliverable_id != "dlv-final":
            return None
        return SimpleNamespace(
            deliverable_id="dlv-final",
            step_run_id="sr-final",
            version=2,
            content="# Final result",
            format="markdown",
            title="Final summary",
            target="channel",
            outputs={"tests": "passed"},
            attempt_number=1,
            status="approved",
            evaluator_feedback=None,
            created_at=None,
            updated_at=None,
        )

    monkeypatch.setattr("cognis.core.workflow_engine.get_deliverable", _get_deliverable)

    async def _get_step_run(_session: object, step_run_id: str) -> SimpleNamespace:
        assert step_run_id == "sr-final"
        return SimpleNamespace(task_id="task-1", attempt_number=1)

    monkeypatch.setattr("cognis.core.workflow_engine.get_step_run", _get_step_run)

    result = await engine._build_result_data(task, state, workflow)

    assert result is not None
    assert result["final_deliverable_id"] == "dlv-final"
    assert result["final_content"] == "# Final result"


@pytest.mark.asyncio
async def test_final_deliverable_does_not_fall_back_to_plan_when_final_step_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status="completed",
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Deliverable Workflow",
        steps=[
            StepDefinition(name="plan", type="run", require_deliverable=True),
            StepDefinition(name="final_summary", type="run", require_deliverable=True),
        ],
    )
    state = WorkflowState(
        step_outputs={
            "plan": {"summary": "planned", "deliverable_id": "dlv-plan"},
            "final_summary": {"summary": "async work spawned"},
        }
    )

    async def _no_step_run(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _no_step_run,
    )

    assert await engine._resolve_final_deliverable(task, state, workflow) is None


def test_required_deliverable_backstop_rejects_alternate_step_exit() -> None:
    step = StepDefinition(name="research", type="run", require_deliverable=True)

    assert WorkflowEngine._missing_required_deliverable(
        step,
        StepOutput(summary="Async orchestration spawned"),
    )
    assert not WorkflowEngine._missing_required_deliverable(
        step,
        StepOutput(summary="Complete", deliverable_id="dlv-final"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("must_fix_count", [0, 1])
async def test_software_development_post_review_gate_only_blocks_required_findings(
    monkeypatch: pytest.MonkeyPatch,
    must_fix_count: int,
) -> None:
    engine = _build_engine()
    notifications = _NotificationService()
    engine._notification_service = notifications

    task = TaskModel(
        task_id="task-1",
        title="Feature",
        created_by="user@example.com",
        agent_id="agent-1",
        status="running",
    )
    state = WorkflowState(
        step_outputs={
            "plan": {"summary": "planned", "metadata": {}},
            "implement": {"summary": "implemented", "metadata": {}},
            "code_review": {
                "summary": "reviewed with non-blocking follow-up",
                "metadata": {
                    "decision": "approved",
                    "required_scope_complete": True,
                    "missing_scope_count": 0,
                    "must_fix_count": must_fix_count,
                    "should_fix_count": 1,
                },
            },
        }
    )
    gate_step = next(
        step for step in SOFTWARE_DEVELOPMENT_WORKFLOW.steps if step.name == "post_review_gate"
    )

    persisted_statuses: list[str] = []

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        persisted_statuses.append(state.status)

    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)

    async def _resolve_soon() -> None:
        while not state.pending_pause_payload:
            await asyncio.sleep(0.01)
        pause_id = str(state.pending_pause_payload["pause_id"])
        while engine._pause_waiter.get(pause_id) is None:
            await asyncio.sleep(0.01)
        engine._pause_waiter.resolve(pause_id, PauseResolution(decision="continue"))

    resolver = asyncio.create_task(_resolve_soon()) if must_fix_count else None
    result = await engine._handle_gate_step(task, gate_step, state, SOFTWARE_DEVELOPMENT_WORKFLOW)
    if resolver is not None:
        await resolver

    assert result == "continue"
    assert ("paused" in persisted_statuses) == bool(must_fix_count)
    assert bool(notifications.created) == bool(must_fix_count)
    if must_fix_count:
        assert notifications.created[0]["step_name"] == "post_review_gate"


@pytest.mark.asyncio
async def test_post_review_gate_revise_sets_revision_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    notifications = _NotificationService()
    engine._notification_service = notifications

    task = TaskModel(
        task_id="task-1",
        title="Feature",
        created_by="user@example.com",
        agent_id="agent-1",
        status="running",
    )
    state = WorkflowState(
        step_outputs={
            "code_review": {
                "summary": "reviewed with missing UI",
                "metadata": {
                    "decision": "revise",
                    "required_scope_complete": False,
                    "missing_scope_count": 1,
                    "must_fix_count": 0,
                    "should_fix_count": 1,
                },
            },
        }
    )
    gate_step = next(
        step for step in SOFTWARE_DEVELOPMENT_WORKFLOW.steps if step.name == "post_review_gate"
    )

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs

    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)

    async def _resolve_soon() -> None:
        while not state.pending_pause_payload:
            await asyncio.sleep(0.01)
        pause_id = str(state.pending_pause_payload["pause_id"])
        while engine._pause_waiter.get(pause_id) is None:
            await asyncio.sleep(0.01)
        engine._pause_waiter.resolve(
            pause_id,
            PauseResolution(
                decision="revise(implement)",
                data={"note": "Fix the missing UI test before commit."},
            ),
        )

    asyncio.create_task(_resolve_soon())
    result = await engine._handle_gate_step(task, gate_step, state, SOFTWARE_DEVELOPMENT_WORKFLOW)

    assert result == "revise(implement)"
    assert state.last_revision_context is not None
    assert "post_review_gate" in state.last_revision_context
    assert "Required scope or blocking review findings" in state.last_revision_context
    assert "should_fix_count" in state.last_revision_context
    assert "Fix the missing UI test before commit." in state.last_revision_context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_type", "source_ref", "expected_conversations"),
    [
        ("chat", "conv-origin", ["conv-origin"]),
        ("agent", "conv-origin", ["conv-origin"]),
        ("scheduler", "sched-1", []),
    ],
)
async def test_gate_pause_requests_follow_up_in_originating_conversation(
    monkeypatch: pytest.MonkeyPatch,
    source_type: str,
    source_ref: str,
    expected_conversations: list[str],
) -> None:
    engine = _build_engine()
    engine._notification_service = _NotificationService()
    published: list[Event] = []

    class _CapturingEventBus:
        async def publish(self, event: Event) -> None:
            published.append(event)

    engine._event_bus = _CapturingEventBus()

    async def _no_channel_route(*args: object, **kwargs: object) -> None:
        del args, kwargs

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs

    monkeypatch.setattr("cognis.store.queries.get_conversation_channel_route", _no_channel_route)
    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)

    task = TaskModel(
        task_id="task-1",
        title="Weekly refresh",
        created_by="user@example.com",
        agent_id="agent-1",
        status="running",
        source_type=source_type,
        source_ref=source_ref,
        source_session_id="sess-origin",
    )
    gate_step = StepDefinition(
        name="execute_gate",
        type="gate",
        gate=GateConfig(
            message="Execute stopped early.",
            options=[
                GateOption(label="Retry step", action="revise(execute)"),
                GateOption(label="Continue", action="continue"),
            ],
        ),
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test",
        steps=[StepDefinition(name="execute", type="run", prompt="Do work"), gate_step],
    )
    state = WorkflowState(status="running", current_step_index=1)

    async def _resolve_soon() -> None:
        while not state.pending_pause_payload:
            await asyncio.sleep(0.01)
        pause_id = str(state.pending_pause_payload["pause_id"])
        while engine._pause_waiter.get(pause_id) is None:
            await asyncio.sleep(0.01)
        engine._pause_waiter.resolve(pause_id, PauseResolution(decision="continue"))

    resolver = asyncio.create_task(_resolve_soon())
    result = await engine._handle_gate_step(task, gate_step, state, workflow)
    await resolver

    assert result == "continue"
    follow_ups = [event for event in published if event.type == EventType.FOLLOW_UP_TURN_REQUESTED]
    assert [event.data["conversation_id"] for event in follow_ups] == expected_conversations
    for event in follow_ups:
        assert event.data["origin_session_id"] == "sess-origin"
        assert event.data["follow_up"]["origin_kind"] == "gate"
        assert event.data["follow_up"]["task_id"] == "task-1"


@pytest.mark.asyncio
async def test_handle_gate_step_reuses_existing_pause_id(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _build_engine()
    notifications = _NotificationService()
    engine._notification_service = notifications
    notifications.notifications["gate_existing"] = SimpleNamespace(
        notification_id="gate_existing",
        status="pending",
        resolution=None,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        payload={},
    )

    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status="paused",
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[])
    state = WorkflowState(
        status="paused",
        current_step_status="paused",
        pending_pause_type="gate",
        pending_pause_payload={
            "pause_id": "gate_existing",
            "task_id": "task-1",
            "step_name": "review",
            "message": "Review it",
            "context": {},
            "options": [{"label": "Continue", "action": "continue"}],
        },
    )
    step_def = StepDefinition(
        name="review",
        type="gate",
        gate=GateConfig(
            message="Review it",
            options=[GateOption(label="Continue", action="continue")],
        ),
    )

    persisted: list[str] = []

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        persisted.append(
            str(state.pending_pause_payload.get("pause_id")) if state.pending_pause_payload else ""
        )

    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)
    engine._pause_waiter.register(
        PendingPause(
            pause_id="gate_existing",
            pause_type="gate",
            task_id="task-1",
            step_name="review",
            options=[{"label": "Continue", "action": "continue"}],
        )
    )

    async def _resolve_soon() -> None:
        await asyncio.sleep(0.01)
        engine._pause_waiter.resolve("gate_existing", PauseResolution(decision="continue"))

    asyncio.create_task(_resolve_soon())
    workflow.steps = [step_def]
    result = await engine._handle_gate_step(task, step_def, state, workflow)

    assert result == "continue"
    assert notifications.created == []
    assert persisted[0] == "gate_existing"


@pytest.mark.asyncio
async def test_handle_gate_step_timeout_defaults_to_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _build_engine()
    notifications = _NotificationService()
    engine._notification_service = notifications

    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[])
    state = WorkflowState()
    step_def = StepDefinition(
        name="review",
        type="gate",
        gate=GateConfig(
            message="Review it",
            timeout_seconds=1,
            options=[GateOption(label="Continue", action="continue")],
        ),
    )

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _timeout(*args: object, **kwargs: object) -> PauseResolution:
        del args, kwargs
        raise TimeoutError

    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)
    monkeypatch.setattr(engine._pause_waiter, "wait", _timeout)
    notifications.wait_for_resolution = AsyncMock(
        side_effect=[TimeoutError(), PauseResolution(decision="fail", data={"reason": "timeout"})]
    )

    workflow.steps = [step_def]
    result = await engine._handle_gate_step(task, step_def, state, workflow)

    assert result == "fail"
    assert len(notifications.created) == 1
    assert notifications.resolved == [
        (
            notifications.created[0]["notification_id"],
            "fail",
            {"reason": "timeout"},
            None,
        )
    ]


@pytest.mark.asyncio
async def test_handle_gate_step_recreates_missing_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    notifications = _NotificationService()
    engine._notification_service = notifications

    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status="paused",
        source_type="api",
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[])
    state = WorkflowState(
        status="paused",
        current_step_status="paused",
        pending_pause_type="gate",
        pending_pause_payload={
            "pause_id": "gate_missing",
            "task_id": "task-1",
            "step_name": "review",
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        },
    )
    step_def = StepDefinition(
        name="review",
        type="gate",
        gate=GateConfig(
            message="Review it",
            options=[GateOption(label="Continue", action="continue")],
        ),
    )

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _resolve_soon() -> None:
        await asyncio.sleep(0.01)
        engine._pause_waiter.resolve("gate_missing", PauseResolution(decision="continue"))

    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)
    asyncio.create_task(_resolve_soon())

    workflow.steps = [step_def]
    result = await engine._handle_gate_step(task, step_def, state, workflow)

    assert result == "continue"
    assert len(notifications.created) == 1
    assert notifications.created[0]["notification_id"] == "gate_missing"


@pytest.mark.asyncio
async def test_handle_gate_step_uses_resolved_notification_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    notifications = _NotificationService()
    engine._notification_service = notifications
    notifications.notifications["gate_resolved"] = SimpleNamespace(
        notification_id="gate_resolved",
        status="resolved",
        resolution={"decision": "continue", "note": "Use the approved version."},
    )

    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status="paused",
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[])
    state = WorkflowState(
        status="paused",
        current_step_status="paused",
        pending_pause_type="gate",
        pending_pause_payload={
            "pause_id": "gate_resolved",
            "task_id": "task-1",
            "step_name": "review",
        },
    )
    step_def = StepDefinition(
        name="review",
        type="gate",
        gate=GateConfig(
            message="Review it",
            options=[GateOption(label="Continue", action="continue")],
        ),
    )
    workflow.steps = [step_def]
    persisted: list[str | None] = []

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        persisted.append(state.pending_pause_type)

    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)

    result = await engine._handle_gate_step(task, step_def, state, workflow)

    assert result == "continue"
    assert notifications.created == []
    assert state.pending_pause_type is None
    assert state.last_operator_instruction == "Use the approved version."
    # Consumption is committed with the caller's destination transition, not here.
    assert persisted == []


@pytest.mark.asyncio
async def test_has_prior_step_session_accepts_completed_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()

    async def _latest_step_run(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(session_id="sess-1")

    async def _get_session_row(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(status="completed")

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.store.queries.get_session_row", _get_session_row)

    reusable = await engine._has_prior_step_session(
        TaskModel(
            task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
        ),
        StepDefinition(name="plan", type="run"),
    )

    assert reusable is True


@pytest.mark.asyncio
async def test_has_prior_step_session_accepts_idle_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()

    async def _latest_step_run(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(session_id="sess-1")

    async def _get_session_row(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(status="idle")

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.store.queries.get_session_row", _get_session_row)

    reusable = await engine._has_prior_step_session(
        TaskModel(
            task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
        ),
        StepDefinition(name="plan", type="run"),
    )

    assert reusable is True


@pytest.mark.asyncio
async def test_reuse_or_create_step_session_resumes_completed_step_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    resumed_session = SimpleNamespace(session_id="sess-2", intaris_session_id="sess-2")
    fork_calls: list[tuple[str | None, str | None, str]] = []
    query_kwargs: dict[str, object] = {}

    async def _latest_step_run(*args: object, **kwargs: object) -> SimpleNamespace:
        del args
        query_kwargs.update(kwargs)
        return SimpleNamespace(
            step_run_id="run-1",
            session_id="sess-1",
            intaris_session_id="sess-1",
        )

    async def _get_session_row(*args: object, **kwargs: object) -> Session:
        del args, kwargs
        return Session(
            session_id="sess-1",
            conversation_id="conv-1",
            user_email="user@example.com",
            agent_id="agent-1",
            status="completed",
            intaris_session_id="sess-1",
        )

    async def _get_conversation(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            conversation_id="conv-1",
            user_email="user@example.com",
            agent_id="agent-1",
            title="Task: Task / Step: plan",
            title_source="manual",
            context_type="task",
            context_ref="task-1",
            context_data={},
            memory_labels={},
            active_session_id="sess-1",
            status="active",
            last_message_at=None,
            created_at=None,
            updated_at=None,
        )

    async def _create_root_session(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return resumed_session

    async def _fork_session_events(**kwargs: object) -> bool:
        fork_calls.append(
            (
                str(kwargs.get("source_cognis_session_id") or "") or None,
                str(kwargs.get("source_intaris_session_id") or "") or None,
                str(kwargs.get("source_label") or ""),
            )
        )
        return True

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.store.queries.get_session_row", _get_session_row)
    monkeypatch.setattr("cognis.store.queries.get_conversation", _get_conversation)
    monkeypatch.setattr(
        engine._session_manager, "create_root_session", _create_root_session, raising=False
    )
    monkeypatch.setattr(engine, "_fork_session_events", _fork_session_events)

    conversation, session, seeded = await engine._reuse_or_create_step_session(
        TaskModel(
            task_id="task-1",
            title="Task",
            created_by="user@example.com",
            agent_id="agent-1",
            attempt_number=3,
        ),
        StepDefinition(name="plan", type="run", prompt="Plan"),
        AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
    )

    assert conversation.conversation_id == "conv-1"
    assert session is resumed_session
    assert seeded is True
    assert fork_calls == [("sess-1", "sess-1", "plan:resume")]
    assert query_kwargs == {
        "attempt_number": 3,
        "current_revision_only": True,
        "eligible_statuses": {"approved", "rejected", "failed", "running", "paused", "pending"},
    }


@pytest.mark.asyncio
async def test_reuse_or_create_step_session_reports_unseeded_resume_when_fork_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    resumed_session = SimpleNamespace(session_id="sess-2", intaris_session_id="sess-2")

    async def _latest_step_run(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            step_run_id="run-1",
            session_id="sess-1",
            intaris_session_id="sess-1",
        )

    async def _get_session_row(*args: object, **kwargs: object) -> Session:
        del args, kwargs
        return Session(
            session_id="sess-1",
            conversation_id="conv-1",
            user_email="user@example.com",
            agent_id="agent-1",
            status="completed",
            intaris_session_id="sess-1",
        )

    async def _get_conversation(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            conversation_id="conv-1",
            user_email="user@example.com",
            agent_id="agent-1",
            title="Task: Task / Step: plan",
            title_source="manual",
            context_type="task",
            context_ref="task-1",
            context_data={},
            memory_labels={},
            active_session_id="sess-1",
            status="active",
            last_message_at=None,
            created_at=None,
            updated_at=None,
        )

    async def _create_root_session(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return resumed_session

    async def _fork_session_events(**kwargs: object) -> bool:
        del kwargs
        return False

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.store.queries.get_session_row", _get_session_row)
    monkeypatch.setattr("cognis.store.queries.get_conversation", _get_conversation)
    monkeypatch.setattr(
        engine._session_manager, "create_root_session", _create_root_session, raising=False
    )
    monkeypatch.setattr(engine, "_fork_session_events", _fork_session_events)

    _, _, seeded = await engine._reuse_or_create_step_session(
        TaskModel(
            task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
        ),
        StepDefinition(name="plan", type="run", prompt="Plan"),
        AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
    )

    assert seeded is False


@pytest.mark.asyncio
async def test_reuse_fallback_preserves_profile_and_session_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    captured: dict[str, object] = {}

    async def _no_prior_run(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _create_step_session(
        *args: object, **kwargs: object
    ) -> tuple[SimpleNamespace, SimpleNamespace]:
        del args
        captured.update(kwargs)
        return SimpleNamespace(conversation_id="conv-new"), SimpleNamespace(session_id="sess-new")

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _no_prior_run,
    )
    monkeypatch.setattr(engine, "_create_step_session", _create_step_session)
    policy = {"allow_policies": ["read only"]}

    conversation, session, seeded = await engine._reuse_or_create_step_session(
        TaskModel(
            task_id="task-1",
            title="Task",
            created_by="user@example.com",
            agent_id="agent-1",
        ),
        StepDefinition(name="research", type="run", prompt="Research"),
        AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
        agent_profile_id="developer-senior",
        session_policy=policy,
    )

    assert (conversation.conversation_id, session.session_id, seeded) == (
        "conv-new",
        "sess-new",
        False,
    )
    assert captured["agent_profile_id"] == "developer-senior"
    assert captured["session_policy"] == policy


@pytest.mark.asyncio
async def test_reuse_source_step_session_reattaches_current_approved_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    source_run = SimpleNamespace(
        step_run_id="sr-plan",
        session_id="sess-plan",
        intaris_session_id="intaris-plan",
        conversation_id="conv-plan",
        agent_id="agent-1",
        agent_profile_id="developer",
    )

    async def _approved(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return source_run

    async def _get_session_row(_session: object, session_id: str) -> SimpleNamespace:
        assert session_id == "sess-plan"
        return SimpleNamespace(
            session_id="sess-plan",
            conversation_id="conv-plan",
            parent_session_id=None,
            previous_session_id=None,
            user_email="user@example.com",
            agent_id="agent-1",
            agent_profile_id="developer",
            delegation_mode="primary",
            delegation_task=None,
            delegation_metadata={},
            status="idle",
            completion_reason=None,
            intaris_session_id="intaris-plan",
            mnemory_session_id=None,
            started_at=None,
            idle_since=None,
            completed_at=None,
            result_summary=None,
            result_content=None,
            updated_at=None,
        )

    async def _get_conversation(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            conversation_id="conv-plan",
            user_email="user@example.com",
            agent_id="agent-1",
            agent_profile_id="developer",
            title="Task / plan",
            title_source="manual",
            context_type="task",
            context_ref="task-1",
            context_data={},
            memory_labels={},
            active_session_id="sess-plan",
            status="active",
            last_message_at=None,
            created_at=None,
            updated_at=None,
        )

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_approved_step_run_for_task_step",
        _approved,
    )
    monkeypatch.setattr("cognis.store.queries.get_session_row", _get_session_row)
    monkeypatch.setattr("cognis.store.queries.get_conversation", _get_conversation)

    conversation, session, selected_run, recovery = await engine._reuse_source_step_session(
        TaskModel(
            task_id="task-1",
            title="Task",
            created_by="user@example.com",
            agent_id="agent-1",
        ),
        StepDefinition(name="implement", type="run"),
        AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
        source_name="plan",
        agent_profile_id="developer",
        session_policy={},
    )

    assert conversation.conversation_id == "conv-plan"
    assert session.session_id == "sess-plan"
    assert selected_run is source_run
    assert recovery["reason"] == "reattached"


@pytest.mark.asyncio
async def test_reuse_source_step_session_rejects_profile_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()

    async def _approved(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            step_run_id="sr-plan",
            agent_id="agent-1",
            agent_profile_id="architect",
        )

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_approved_step_run_for_task_step",
        _approved,
    )

    with pytest.raises(RuntimeError, match="runtime profile differs"):
        await engine._reuse_source_step_session(
            TaskModel(
                task_id="task-1",
                title="Task",
                created_by="user@example.com",
                agent_id="agent-1",
            ),
            StepDefinition(name="implement", type="run"),
            AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
            source_name="plan",
            agent_profile_id="developer",
            session_policy={},
        )


@pytest.mark.asyncio
async def test_reuse_source_step_session_rejects_missing_current_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()

    async def _approved(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_approved_step_run_for_task_step",
        _approved,
    )

    with pytest.raises(RuntimeError, match="No current approved StepRun"):
        await engine._reuse_source_step_session(
            TaskModel(
                task_id="task-1",
                title="Task",
                created_by="user@example.com",
                agent_id="agent-1",
            ),
            StepDefinition(name="implement", type="run"),
            AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
            source_name="plan",
            agent_profile_id="developer",
            session_policy={},
        )


@pytest.mark.asyncio
async def test_reuse_source_step_session_follows_compacted_active_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    source_run = SimpleNamespace(
        step_run_id="sr-plan",
        session_id="sess-old",
        intaris_session_id="intaris-old",
        conversation_id="conv-plan",
        agent_id="agent-1",
        agent_profile_id="developer",
    )
    old_session = SimpleNamespace(
        session_id="sess-old",
        conversation_id="conv-plan",
        status="completed",
        intaris_session_id="intaris-old",
    )
    compacted_session = SimpleNamespace(
        session_id="sess-compacted",
        conversation_id="conv-plan",
        status="active",
        intaris_session_id="intaris-compacted",
    )
    conversation = SimpleNamespace(
        conversation_id="conv-plan",
        active_session_id="sess-compacted",
    )

    async def _approved(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return source_run

    async def _get_session_row(_session: object, session_id: str) -> SimpleNamespace:
        return compacted_session if session_id == "sess-compacted" else old_session

    async def _get_conversation(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return conversation

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_approved_step_run_for_task_step",
        _approved,
    )
    monkeypatch.setattr("cognis.store.queries.get_session_row", _get_session_row)
    monkeypatch.setattr("cognis.store.queries.get_conversation", _get_conversation)
    monkeypatch.setattr("cognis.core.session._to_conversation_model", lambda row: row)
    monkeypatch.setattr("cognis.core.session._to_session_model", lambda row: row)

    _, session, _, recovery = await engine._reuse_source_step_session(
        TaskModel(
            task_id="task-1",
            title="Task",
            created_by="user@example.com",
            agent_id="agent-1",
        ),
        StepDefinition(name="implement", type="run"),
        AgentDefinition(agent_id="agent-1", owner_email="user@example.com", name="Agent"),
        source_name="plan",
        agent_profile_id="developer",
        session_policy={},
    )

    assert session is compacted_session
    assert recovery == {
        "reason": "conversation_active_session",
        "source_session_id": "sess-old",
        "selected_session_id": "sess-compacted",
    }


def test_session_lifecycle_keeps_only_reachable_continuations_idle() -> None:
    workflow = Workflow(
        workflow_id="wf:reuse",
        name="Reuse",
        steps=[
            StepDefinition(name="plan", type="run"),
            StepDefinition(
                name="implement",
                type="run",
                input=StepInputConfig(
                    type="last",
                    source="plan",
                    reuse_session_from="plan",
                ),
            ),
            StepDefinition(name="review", type="run"),
        ],
    )
    state = WorkflowState(
        step_outputs={
            "plan": StepOutput(
                summary="plan",
                content="plan",
                session_id="sess-shared",
            ).model_dump(mode="json")
        }
    )

    assert WorkflowEngine._session_needed_by_future_reuse(
        workflow,
        state,
        current_step_index=0,
        current_step_name="plan",
        session_id="sess-shared",
    )
    assert not WorkflowEngine._session_needed_by_future_reuse(
        workflow,
        state,
        current_step_index=1,
        current_step_name="implement",
        session_id="sess-shared",
    )
    assert not WorkflowEngine._session_needed_by_reuse_from_index(
        workflow,
        state,
        start_step_index=2,
        session_id="sess-shared",
    )


def test_reuse_recovery_strips_provider_private_reasoning_state() -> None:
    event = CachedEvent(
        seq=7,
        type="tool_call",
        data={
            "name": "apply_patch",
            "responses_output_items": [{"type": "reasoning", "id": "rs_1"}],
            "anthropic_native_envelope": {"content": [{"type": "thinking"}]},
            "reasoning_content": "private",
        },
        source="cognis",
        ts=None,
    )

    sanitized = WorkflowEngine._sanitize_reuse_recovery_event(event)

    assert sanitized is not None
    assert sanitized.data == {"name": "apply_patch"}
    assert (
        WorkflowEngine._sanitize_reuse_recovery_event(
            CachedEvent(
                seq=8,
                type="assistant_thinking",
                data={"content": "private"},
                source="cognis",
                ts=None,
            )
        )
        is None
    )


def test_reuse_restart_detects_durable_prompt_boundary() -> None:
    engine = _build_engine()
    engine._session_cache = SimpleNamespace(
        get_entry=lambda _session_id: SimpleNamespace(
            events=[
                CachedEvent(
                    seq=12,
                    type="user_message",
                    data={"turn_id": "sr-implement", "content": "continued input"},
                    source="cognis",
                    ts=None,
                )
            ]
        )
    )

    assert engine._step_prompt_boundary_recorded("sess-plan", "sr-implement")
    assert not engine._step_prompt_boundary_recorded("sess-plan", "sr-other")


@pytest.mark.asyncio
async def test_reuse_boundary_requires_authoritative_durable_stream() -> None:
    engine = _build_engine()
    session = SimpleNamespace(session_id="sess-plan", intaris_session_id="intaris-plan")
    engine._session_cache = SimpleNamespace(
        refresh=lambda _session: asyncio.sleep(
            0,
            result=SimpleNamespace(last_event_seq=4),
        )
    )

    async def _read_events(**kwargs: object) -> object:
        del kwargs
        raise RuntimeError("missing durable stream")

    engine._providers.guardrails = SimpleNamespace(read_events=_read_events)

    with pytest.raises(RuntimeError, match="missing durable stream"):
        await engine._refresh_reused_session_authoritatively(session, "implement")


@pytest.mark.asyncio
async def test_execute_workflow_preserves_cancelled_status_from_outcome_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_state=WorkflowState(),
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test Workflow",
        steps=[
            StepDefinition(
                name="commit",
                type="run",
                outcome_routes=[OutcomeRoute(status="failed", action="gate")],
            )
        ],
    )
    step_result = StepOutput(
        summary="commit blocked",
        outputs={},
        claims=["Could not create the commit"],
        outcome=StepOutcome(status="failed", reason="git identity missing"),
        session_id="sess-1",
        intaris_session_id="sess-1",
    )

    async def _execute_run_step(*args: object, **kwargs: object) -> StepOutput:
        del args, kwargs
        return step_result

    async def _mark_completed(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    async def _persist_state(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _persist_final(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _cleanup(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _deliver(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _evaluate_step(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            decision="approved", model_dump=lambda mode=None: {"decision": "approved"}
        )

    async def _handle_gate_step(*args: object, **kwargs: object) -> str:
        del args, kwargs
        return "cancel"

    async def _latest_step_run(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(step_run_id="sr-1")

    async def _update_step_run(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    monkeypatch.setattr(engine, "_execute_run_step", _execute_run_step)
    monkeypatch.setattr(engine._session_manager, "mark_completed", _mark_completed, raising=False)
    monkeypatch.setattr(engine, "_persist_workflow_state", _persist_state)
    monkeypatch.setattr(engine, "_persist_task_final", _persist_final)
    monkeypatch.setattr(engine, "_build_result_data", _persist_final)
    monkeypatch.setattr(engine, "_cleanup_step_sessions", _cleanup)
    monkeypatch.setattr(engine, "_deliver_task_result", _deliver)
    monkeypatch.setattr(engine, "_evaluate_step", _evaluate_step)
    monkeypatch.setattr(engine, "_handle_gate_step", _handle_gate_step)
    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.core.workflow_engine.update_step_run", _update_step_run)

    result = await engine.execute_workflow(task, workflow)

    assert result.status == "cancelled"
    assert result.workflow_state is not None
    assert result.workflow_state.status == "cancelled"


@pytest.mark.asyncio
async def test_handle_exhausted_gate_cancel_marks_task_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
    )
    workflow = Workflow(
        workflow_id="wf:test", name="Test", steps=[StepDefinition(name="plan", type="run")]
    )
    state = WorkflowState(current_step_index=0)

    async def _handle_gate_step(*args: object, **kwargs: object) -> str:
        del args, kwargs
        return "cancel"

    persisted: list[tuple[str, int]] = []

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        persisted.append((state.status, state.current_step_index))

    monkeypatch.setattr(engine, "_handle_gate_step", _handle_gate_step)
    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)

    handled = await engine._handle_exhausted(task, workflow.steps[0], state, workflow, "gate")

    assert handled is True
    assert state.status == "cancelled"
    assert state.current_step_index == len(workflow.steps)
    assert persisted == [("cancelled", len(workflow.steps))]


@pytest.mark.asyncio
async def test_handle_exhausted_gate_continue_does_not_mark_step_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
    )
    workflow = Workflow(
        workflow_id="wf:test", name="Test", steps=[StepDefinition(name="plan", type="run")]
    )
    state = WorkflowState(current_step_index=0, skipped_steps=["architect_review"])

    async def _handle_gate_step(*args: object, **kwargs: object) -> str:
        del args, kwargs
        return "continue"

    persisted: list[tuple[list[str], int]] = []

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        persisted.append((list(state.skipped_steps), state.current_step_index))

    monkeypatch.setattr(engine, "_handle_gate_step", _handle_gate_step)
    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)

    handled = await engine._handle_exhausted(task, workflow.steps[0], state, workflow, "gate")

    assert handled is True
    assert state.current_step_index == len(workflow.steps)
    assert state.skipped_steps == ["architect_review"]
    assert persisted == [(["architect_review"], len(workflow.steps))]


@pytest.mark.asyncio
async def test_handle_exhausted_continue_promotes_rejected_deliverable_into_step_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1", title="Task", created_by="user@example.com", agent_id="agent-1"
    )
    workflow = Workflow(
        workflow_id="wf:test", name="Test", steps=[StepDefinition(name="plan", type="run")]
    )
    state = WorkflowState(current_step_index=0)

    async def _latest_step_run(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(step_run_id="sr-1", output={"summary": "Old summary"})

    async def _latest_rejected(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            deliverable_id="dlv-1",
            version=3,
            format="markdown",
            title="Recovered summary",
            content="Recovered deliverable body",
            evaluator_feedback="Needs work",
        )

    async def _update_deliverable_status(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    async def _update_step_run(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    async def _persist(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_rejected_deliverable_for_step_run",
        _latest_rejected,
    )
    monkeypatch.setattr(
        "cognis.core.workflow_engine.update_deliverable_status",
        _update_deliverable_status,
    )
    monkeypatch.setattr("cognis.core.workflow_engine.update_step_run", _update_step_run)
    monkeypatch.setattr(engine, "_persist_workflow_state", _persist)

    handled = await engine._handle_exhausted(task, workflow.steps[0], state, workflow, "continue")

    assert handled is True
    assert state.step_outputs["plan"]["deliverable_id"] == "dlv-1"
    assert state.step_outputs["plan"]["content"] == "Recovered deliverable body"


@pytest.mark.asyncio
async def test_execute_workflow_updates_current_step_run_id_after_retry_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_id="wf:test",
        workflow_state=WorkflowState(current_step_index=0),
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test",
        steps=[StepDefinition(name="implement", type="run", completion={"evaluate": True})],
    )
    updated_ids: list[str] = []

    async def _execute_run_step(*args: object, **kwargs: object):
        del args, kwargs
        return StepOutput(summary="done", content="done", execution_evidence={}), "sr-current"

    async def _evaluate_step(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            decision="approved", model_dump=lambda mode=None: {"decision": "approved"}
        )

    async def _update_step_run(_session: object, step_run_id: str, **kwargs: object) -> bool:
        if kwargs.get("evaluation") is not None:
            updated_ids.append(step_run_id)
        return True

    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(engine, "_execute_run_step", _execute_run_step)
    monkeypatch.setattr(engine, "_evaluate_step", _evaluate_step)
    monkeypatch.setattr(engine, "_persist_workflow_state", _noop)
    monkeypatch.setattr(engine, "_persist_task_final", _noop)
    monkeypatch.setattr(engine, "_build_result_data", _noop)
    monkeypatch.setattr(engine, "_cleanup_step_sessions", _noop)
    monkeypatch.setattr(engine, "_deliver_task_result", _noop)
    monkeypatch.setattr("cognis.core.workflow_engine.update_step_run", _update_step_run)
    monkeypatch.setattr(engine._session_manager, "mark_completed", _noop, raising=False)

    result = await engine.execute_workflow(task, workflow)

    assert result.status == "completed"
    assert updated_ids == ["sr-current"]


@pytest.mark.asyncio
async def test_execute_workflow_fails_when_active_runtime_exceeds_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-timeout",
        title="Timeout",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_id="wf:test",
        workflow_state=WorkflowState(current_step_index=0),
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Timeout Workflow",
        steps=[StepDefinition(name="execute", type="run")],
    )

    async def _execute_run_step(*args: object, **kwargs: object):
        del args, kwargs
        await asyncio.sleep(0.05)
        return StepOutput(summary="done", content="done"), "sr-timeout"

    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    async def _fail_running_step_runs_for_task(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(engine, "_execute_run_step", _execute_run_step)
    monkeypatch.setattr(engine, "_persist_task_final", _noop)
    monkeypatch.setattr(engine, "_cleanup_step_sessions", _noop)
    monkeypatch.setattr(engine, "_deliver_task_result", _noop)
    monkeypatch.setattr(
        "cognis.core.workflow_engine.fail_running_step_runs_for_task",
        _fail_running_step_runs_for_task,
    )
    monkeypatch.setattr("cognis.core.workflow_engine.DEFAULT_MAX_WORKFLOW_SECONDS", 0.01)

    result = await engine.execute_workflow(task, workflow)

    assert result.status == "failed"
    assert result.workflow_state is not None
    assert result.workflow_state.status == "failed"


@pytest.mark.asyncio
async def test_execute_run_step_marks_step_run_failed_when_agent_loop_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_state=WorkflowState(),
        workspace_root="/workspace",
        working_directory="/workspace",
    )
    step_def = StepDefinition(
        name="execute",
        type="run",
        prompt="Do work",
        require_deliverable=False,
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step_def])
    conversation = SimpleNamespace(conversation_id="conv-1")
    session = SimpleNamespace(
        session_id="sess-1",
        intaris_session_id="sess-1",
        user_email="user@example.com",
        parent_session_id=None,
        delegation_mode="primary",
        status="active",
    )
    updated_statuses: list[tuple[str, str]] = []

    async def _resolve_step_agents(
        *args: object, **kwargs: object
    ) -> tuple[SimpleNamespace, SimpleNamespace]:
        del args, kwargs
        agent = SimpleNamespace(
            agent_id="agent-1",
            agent_type="primary",
            owner_email="user@example.com",
            is_system=False,
            agent_profiles={},
            default_agent_profile_id=None,
            llm_config=None,
        )
        return agent, agent

    async def _reuse_or_create(*args: object, **kwargs: object):
        del args, kwargs
        return conversation, session, False

    async def _create_step_session(*args: object, **kwargs: object):
        del args, kwargs
        return conversation, session

    async def _resolve_runtime(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            tool_registry=None,
            rebuild_tool_registry=None,
            executor_connection=None,
            executor_environment=None,
            refresh_executor_pool=None,
            runtime_info=None,
            cleanup=lambda: asyncio.sleep(0),
        )

    async def _latest_step_run(*args: object, **kwargs: object):
        del args, kwargs
        return None

    async def _create_step_run(*args: object, **kwargs: object):
        del args, kwargs
        return SimpleNamespace()

    async def _update_step_run(_session: object, step_run_id: str, **kwargs: object) -> bool:
        status = kwargs.get("status")
        if isinstance(status, str):
            updated_statuses.append((step_run_id, status))
        return True

    async def _run_step(*args: object, **kwargs: object):
        del args, kwargs
        raise RuntimeError("boom")

    monkeypatch.setattr(engine, "_resolve_step_agents", _resolve_step_agents)
    monkeypatch.setattr(engine, "_reuse_or_create_step_session", _reuse_or_create)
    monkeypatch.setattr(engine, "_create_step_session", _create_step_session)
    monkeypatch.setattr(engine, "_resolve_step_runtime", _resolve_runtime)
    monkeypatch.setattr(engine._agent_loop, "run_step", _run_step, raising=False)
    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.core.workflow_engine.create_step_run", _create_step_run)
    monkeypatch.setattr("cognis.core.workflow_engine.update_step_run", _update_step_run)

    with pytest.raises(RuntimeError, match="boom"):
        await engine._execute_run_step(
            task, step_def, task.workflow_state or WorkflowState(), workflow
        )

    assert ("sr_" in updated_statuses[0][0]) is True
    assert updated_statuses[-1][1] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "rendered", "error"),
    [
        ("Handle {{ steps.due.outputs.items | tojson }}.", 'Handle ["a", "b"].', None),
        ("Handle everything due.", None, None),
        ("Handle {{ steps.due.outputs.items | nosuchfilter }}.", None, "could not be rendered"),
    ],
)
async def test_execute_run_step_renders_prompt_with_earlier_step_outputs(
    monkeypatch: pytest.MonkeyPatch, prompt: str, rendered: str | None, error: str | None
) -> None:
    engine = _build_engine()
    state = WorkflowState(
        step_outputs={"due": {"summary": "2 due", "outputs": {"items": ["a", "b"]}}}
    )
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_state=state,
    )
    step_def = StepDefinition(name="act", type="run", prompt=prompt, require_deliverable=False)
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step_def])
    agent = SimpleNamespace(
        agent_id="agent-1",
        agent_type="primary",
        owner_email="user@example.com",
        is_system=False,
        agent_profiles={},
        default_agent_profile_id=None,
        llm_config=None,
    )
    session = SimpleNamespace(
        session_id="sess-1",
        intaris_session_id="sess-1",
        user_email="user@example.com",
        parent_session_id=None,
        delegation_mode="primary",
        status="active",
    )
    seen: list[StepContext] = []

    async def _run_step(ctx: StepContext, **kwargs: object) -> StepOutput:
        del kwargs
        seen.append(ctx)
        return StepOutput(summary="done")

    async def _none(*args: object, **kwargs: object) -> None:
        del args, kwargs

    async def _step_run(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace()

    async def _runtime(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            tool_registry=None,
            rebuild_tool_registry=None,
            executor_connection=None,
            executor_environment=None,
            refresh_executor_pool=None,
            runtime_info=None,
            cleanup=lambda: asyncio.sleep(0),
        )

    monkeypatch.setattr(engine, "_resolve_step_agents", AsyncMock(return_value=(agent, agent)))
    monkeypatch.setattr(
        engine,
        "_reuse_or_create_step_session",
        AsyncMock(return_value=(SimpleNamespace(conversation_id="conv-1"), session, False)),
    )
    monkeypatch.setattr(
        engine,
        "_create_step_session",
        AsyncMock(return_value=(SimpleNamespace(conversation_id="conv-1"), session)),
    )
    monkeypatch.setattr(engine, "_resolve_step_runtime", _runtime)
    monkeypatch.setattr(engine._agent_loop, "run_step", _run_step, raising=False)
    monkeypatch.setattr("cognis.core.workflow_engine.get_latest_step_run_for_task_step", _none)
    monkeypatch.setattr("cognis.core.workflow_engine.create_step_run", _step_run)
    monkeypatch.setattr("cognis.core.workflow_engine.update_step_run", AsyncMock(return_value=True))

    output, _step_run_id = await engine._execute_run_step(task, step_def, state, workflow)

    assert output is not None
    if error is not None:
        assert seen == []
        assert error in (output.error or "")
        assert "'act'" in (output.error or "")
    else:
        assert output.error is None
        assert seen[0].rendered_step_prompt == rendered
        # The owner's template stays the step instruction.
        assert seen[0].step_definition.prompt == prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("recovering", [False, True])
@pytest.mark.parametrize(
    ("require_deliverable", "original_error"),
    [(False, None), (True, None), (True, "Provider stream failed")],
)
async def test_execute_run_step_refreshes_intaris_policy_with_executor_cwd(
    monkeypatch: pytest.MonkeyPatch,
    require_deliverable: bool,
    original_error: str | None,
    recovering: bool,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_state=WorkflowState(),
    )
    if recovering:
        task.workflow_state.loop_iterations["recovery:execute"] = 1
        task.workflow_state.last_retry_reason = "execution_failed"
        engine._providers.guardrails = SimpleNamespace(
            read_events=AsyncMock(
                return_value=EventReadResult(
                    events=[
                        {
                            "seq": 1,
                            "type": "user_message",
                            "data": {"role": "user", "content": "Task", "turn_id": "sr-resumed"},
                        }
                    ],
                    last_seq=1,
                    has_more=False,
                )
            )
        )
    step_def = StepDefinition(
        name="execute",
        type="run",
        prompt="Do work",
        require_deliverable=require_deliverable,
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step_def])
    conversation = SimpleNamespace(conversation_id="conv-1")
    session = SimpleNamespace(
        session_id="sess-1",
        intaris_session_id="sess-1",
        user_email="user@example.com",
        parent_session_id=None,
        delegation_mode="primary",
        status="active",
    )
    refreshed: list[tuple[str | None, str | None]] = []
    observed: dict[str, object] = {}

    async def _resolve_step_agents(
        *args: object, **kwargs: object
    ) -> tuple[SimpleNamespace, SimpleNamespace]:
        del args, kwargs
        agent = SimpleNamespace(
            agent_id="agent-1",
            agent_type="primary",
            owner_email="user@example.com",
            is_system=False,
            agent_profiles={},
            default_agent_profile_id=None,
            llm_config=None,
        )
        return agent, agent

    async def _create_step_session(*args: object, **kwargs: object):
        del args, kwargs
        return conversation, session

    async def _resolve_runtime(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            tool_registry=None,
            rebuild_tool_registry=None,
            executor_connection=None,
            executor_environment=SimpleNamespace(home="/home/user", cwd="/home/user/src/cognis"),
            refresh_executor_pool=None,
            runtime_info=None,
            cleanup=lambda: asyncio.sleep(0),
        )

    async def _latest_step_run(*args: object, **kwargs: object):
        del args, kwargs
        if recovering:
            return SimpleNamespace(
                step_run_id="sr-resumed",
                session_id="sess-1",
                intaris_session_id="sess-1",
                status="failed",
                runtime_info={"step_event_start_seq": 1},
                todos=[],
            )
        return None

    async def _reuse_step_session(*args: object, **kwargs: object):
        assert recovering
        return conversation, session, True

    async def _create_step_run(*args: object, **kwargs: object):
        del args, kwargs
        return SimpleNamespace()

    async def _update_step_run(*args: object, **kwargs: object) -> bool:
        del args
        if kwargs.get("completed_at") is not None:
            observed["persisted_status"] = kwargs.get("status")
            observed["persisted_output"] = kwargs.get("output")
        return True

    async def _run_step(ctx: StepContext, **kwargs: object) -> StepOutput:
        del kwargs
        assert ctx.is_retry is recovering
        assert ctx.session.session_id == "sess-1"
        observed["orchestration_mode"] = ctx.orchestration_mode.value
        observed["has_boundary_consumer"] = ctx.consume_boundary_batch is not None
        observed["has_cooperative_wait_input"] = ctx.wait_for_boundary_input is not None
        return StepOutput(summary="done", content="done", error=original_error)

    async def _refresh(_session: object) -> None:
        del _session
        refreshed.append((task.workspace_root, task.working_directory))

    monkeypatch.setattr(engine, "_resolve_step_agents", _resolve_step_agents)
    monkeypatch.setattr(engine, "_create_step_session", _create_step_session)
    monkeypatch.setattr(engine, "_reuse_or_create_step_session", _reuse_step_session)
    monkeypatch.setattr(engine, "_resolve_step_runtime", _resolve_runtime)
    monkeypatch.setattr(engine._agent_loop, "run_step", _run_step, raising=False)
    monkeypatch.setattr(engine._session_manager, "refresh_intaris_session_policy", _refresh)
    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.core.workflow_engine.create_step_run", _create_step_run)
    monkeypatch.setattr("cognis.core.workflow_engine.update_step_run", _update_step_run)

    output, _step_run_id = await engine._execute_run_step(
        task, step_def, task.workflow_state or WorkflowState(), workflow
    )

    expected_error = original_error
    if require_deliverable and expected_error is None:
        expected_error = "Step 'execute' requires a deliverable, but the step finished without one."
    if expected_error:
        assert output is not None
        assert output.error == expected_error
    else:
        assert output is not None
        assert output.error is None
    assert observed.pop("persisted_status") == ("failed" if expected_error else "evaluating")
    persisted_output = observed.pop("persisted_output")
    assert isinstance(persisted_output, dict)
    assert persisted_output["error"] == expected_error
    assert refreshed == [("/home/user/src/cognis", "/home/user/src/cognis")]
    assert observed == {
        "orchestration_mode": "task_primary",
        "has_boundary_consumer": True,
        "has_cooperative_wait_input": False,
    }


@pytest.mark.asyncio
async def test_execute_run_step_scopes_runtime_context_to_executor_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-b",
        workflow_state=WorkflowState(),
    )
    step_def = StepDefinition(
        name="implement",
        type="run",
        prompt="Do work",
        agent_override="system:implement",
        require_deliverable=False,
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step_def])
    conversation = SimpleNamespace(conversation_id="conv-1")
    session = SimpleNamespace(
        session_id="sess-1",
        intaris_session_id="sess-1",
        user_email="user@example.com",
        parent_session_id=None,
        delegation_mode="primary",
        status="active",
    )
    primary_agent = AgentDefinition(
        agent_id="agent-b",
        owner_email="user@example.com",
        name="Agent B",
        agent_type="primary",
    )
    step_agent = AgentDefinition(
        agent_id="system:implement",
        owner_email="system@example.com",
        name="Implement",
        agent_type="secondary",
        is_system=True,
    )
    observed: dict[str, object] = {}

    async def _resolve_step_agents(
        *args: object, **kwargs: object
    ) -> tuple[AgentDefinition, AgentDefinition]:
        del args, kwargs
        return primary_agent, step_agent

    async def _create_step_session(*args: object, **kwargs: object):
        del args, kwargs
        return conversation, session

    async def _resolve_runtime(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            tool_registry=None,
            rebuild_tool_registry=None,
            executor_connection=None,
            executor_environment=SimpleNamespace(home="/home/user", cwd="/home/user"),
            refresh_executor_pool=None,
            runtime_info=None,
            cleanup=lambda: asyncio.sleep(0),
        )

    async def _latest_step_run(*args: object, **kwargs: object):
        del args, kwargs
        return None

    async def _create_step_run(*args: object, **kwargs: object):
        del args, kwargs
        return SimpleNamespace()

    async def _update_step_run(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    async def _refresh(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _run_step(ctx: StepContext, **kwargs: object) -> StepOutput:
        del kwargs
        observed["ctx_agent_id"] = getattr(getattr(ctx, "agent", None), "agent_id", None)
        observed["ctx_executor_agent_id"] = getattr(
            getattr(ctx, "executor_agent", None), "agent_id", None
        )
        observed["runtime_agent_id"] = current_agent_id.get()
        observed["runtime_agent_owner_email"] = current_agent_owner_email.get()
        runtime_access = current_runtime_access_context.get()
        observed["runtime_access_agent_id"] = (
            runtime_access.agent_id if runtime_access is not None else None
        )
        observed["runtime_access_agent_type"] = (
            runtime_access.agent_type if runtime_access is not None else None
        )
        observed["orchestration_mode"] = ctx.orchestration_mode.value
        observed["has_boundary_consumer"] = ctx.consume_boundary_batch is not None
        return StepOutput(summary="done", content="done")

    monkeypatch.setattr(engine, "_resolve_step_agents", _resolve_step_agents)
    monkeypatch.setattr(engine, "_create_step_session", _create_step_session)
    monkeypatch.setattr(engine, "_resolve_step_runtime", _resolve_runtime)
    monkeypatch.setattr(engine._agent_loop, "run_step", _run_step, raising=False)
    monkeypatch.setattr(engine._session_manager, "refresh_intaris_session_policy", _refresh)
    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.core.workflow_engine.create_step_run", _create_step_run)
    monkeypatch.setattr("cognis.core.workflow_engine.update_step_run", _update_step_run)

    output, _step_run_id = await engine._execute_run_step(
        task, step_def, task.workflow_state or WorkflowState(), workflow
    )

    assert output is not None
    assert observed == {
        "ctx_agent_id": "system:implement",
        "ctx_executor_agent_id": "agent-b",
        "runtime_agent_id": "agent-b",
        "runtime_agent_owner_email": "user@example.com",
        "runtime_access_agent_id": "agent-b",
        "runtime_access_agent_type": "primary",
        "orchestration_mode": "none",
        "has_boundary_consumer": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_override", "step_profile_id", "expected_agent_id", "expected_profile_id"),
    [
        # The task profile belongs to the owner agent, not to the override agent.
        ("system:architect", None, "system:architect", "standard"),
        (None, None, "laforge", "developer-senior"),
        ("system:architect", "critical", "system:architect", "critical"),
    ],
)
async def test_execute_run_step_applies_task_profile_only_to_owner_agent(
    monkeypatch: pytest.MonkeyPatch,
    agent_override: str | None,
    step_profile_id: str | None,
    expected_agent_id: str,
    expected_profile_id: str,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="laforge",
        agent_profile_id="developer-senior",
        workflow_state=WorkflowState(),
    )
    step_def = StepDefinition(
        name="architect_review",
        type="run",
        prompt="Review the plan",
        agent_override=agent_override,
        agent_profile_id=step_profile_id,
        require_deliverable=False,
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step_def])
    conversation = SimpleNamespace(conversation_id="conv-1")
    session = SimpleNamespace(
        session_id="sess-1",
        intaris_session_id="sess-1",
        user_email="user@example.com",
        parent_session_id=None,
        delegation_mode="primary",
        status="active",
    )
    owner_agent = AgentDefinition.model_validate(
        {
            "agent_id": "laforge",
            "owner_email": "user@example.com",
            "name": "LaForge",
            "agent_type": "primary",
            "agent_profiles": {"developer": {}, "developer-senior": {}},
            "default_agent_profile_id": "developer",
        }
    )
    override_agent = AgentDefinition.model_validate(
        {
            "agent_id": "system:architect",
            "owner_email": "system@example.com",
            "name": "Architect",
            "agent_type": "secondary",
            "is_system": True,
            "agent_profiles": {"standard": {}, "critical": {}},
            "default_agent_profile_id": "standard",
        }
    )
    observed: dict[str, object] = {}

    async def _resolve_step_agents(
        *args: object, **kwargs: object
    ) -> tuple[AgentDefinition, AgentDefinition]:
        del args, kwargs
        return owner_agent, override_agent if agent_override else owner_agent

    async def _create_step_session(*args: object, **kwargs: object):
        observed["session_profile_id"] = kwargs.get("agent_profile_id")
        return conversation, session

    async def _resolve_runtime(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            tool_registry=None,
            rebuild_tool_registry=None,
            executor_connection=None,
            executor_environment=SimpleNamespace(home="/home/user", cwd="/home/user"),
            refresh_executor_pool=None,
            runtime_info=None,
            cleanup=lambda: asyncio.sleep(0),
        )

    async def _latest_step_run(*args: object, **kwargs: object):
        del args, kwargs
        return None

    async def _create_step_run(*args: object, **kwargs: object):
        observed["step_run_agent_id"] = kwargs.get("agent_id")
        observed["step_run_profile_id"] = kwargs.get("agent_profile_id")
        return SimpleNamespace()

    async def _update_step_run(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    async def _refresh(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _run_step(ctx: StepContext, **kwargs: object) -> StepOutput:
        del ctx, kwargs
        return StepOutput(summary="done", content="done")

    monkeypatch.setattr(engine, "_resolve_step_agents", _resolve_step_agents)
    monkeypatch.setattr(engine, "_create_step_session", _create_step_session)
    monkeypatch.setattr(engine, "_resolve_step_runtime", _resolve_runtime)
    monkeypatch.setattr(engine._agent_loop, "run_step", _run_step, raising=False)
    monkeypatch.setattr(engine._session_manager, "refresh_intaris_session_policy", _refresh)
    monkeypatch.setattr(
        "cognis.core.workflow_engine.get_latest_step_run_for_task_step",
        _latest_step_run,
    )
    monkeypatch.setattr("cognis.core.workflow_engine.create_step_run", _create_step_run)
    monkeypatch.setattr("cognis.core.workflow_engine.update_step_run", _update_step_run)

    output, _step_run_id = await engine._execute_run_step(
        task, step_def, task.workflow_state or WorkflowState(), workflow
    )

    assert output is not None
    assert observed == {
        "session_profile_id": expected_profile_id,
        "step_run_agent_id": expected_agent_id,
        "step_run_profile_id": expected_profile_id,
    }


@pytest.mark.asyncio
async def test_execute_run_step_rejects_invalid_explicit_step_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-1",
        title="Task",
        created_by="user@example.com",
        agent_id="laforge",
        agent_profile_id="developer-senior",
        workflow_state=WorkflowState(),
    )
    step_def = StepDefinition(
        name="architect_review",
        type="run",
        prompt="Review the plan",
        agent_override="system:architect",
        agent_profile_id="developer-senior",
        require_deliverable=False,
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step_def])
    owner_agent = AgentDefinition(
        agent_id="laforge",
        owner_email="user@example.com",
        name="LaForge",
        agent_type="primary",
    )
    override_agent = AgentDefinition.model_validate(
        {
            "agent_id": "system:architect",
            "owner_email": "system@example.com",
            "name": "Architect",
            "agent_type": "secondary",
            "is_system": True,
            "agent_profiles": {"standard": {}},
            "default_agent_profile_id": "standard",
        }
    )

    async def _resolve_step_agents(
        *args: object, **kwargs: object
    ) -> tuple[AgentDefinition, AgentDefinition]:
        del args, kwargs
        return owner_agent, override_agent

    async def _create_step_session(*args: object, **kwargs: object):
        del args, kwargs
        raise AssertionError("an invalid step profile must fail before a session exists")

    monkeypatch.setattr(engine, "_resolve_step_agents", _resolve_step_agents)
    monkeypatch.setattr(engine, "_create_step_session", _create_step_session)

    with pytest.raises(ValueError, match="'developer-senior' does not exist"):
        await engine._execute_run_step(
            task, step_def, task.workflow_state or WorkflowState(), workflow
        )


@pytest.mark.asyncio
async def test_execute_workflow_exception_cleans_running_step_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    task = TaskModel(
        task_id="task-fail-cleanup",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_id="wf:test",
        workflow_state=WorkflowState(current_step_index=0),
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test Workflow",
        steps=[StepDefinition(name="execute", type="run")],
    )
    fail_calls: list[str] = []

    async def _execute_run_step(*args: object, **kwargs: object):
        del args, kwargs
        raise RuntimeError("step exploded")

    async def _persist_task_final(*args: object, **kwargs: object) -> None:
        return None

    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    async def _fail_running_step_runs_for_task(
        _session: object, task_id: str, *args: object, **kwargs: object
    ) -> None:
        del args, kwargs
        fail_calls.append(task_id)

    monkeypatch.setattr(engine, "_execute_run_step", _execute_run_step)
    monkeypatch.setattr(engine, "_persist_task_final", _persist_task_final)
    monkeypatch.setattr(engine, "_cleanup_step_sessions", _noop)
    monkeypatch.setattr(engine, "_deliver_task_result", _noop)
    monkeypatch.setattr(
        "cognis.core.workflow_engine.fail_running_step_runs_for_task",
        _fail_running_step_runs_for_task,
    )

    result = await engine.execute_workflow(task, workflow)

    assert result.status == "failed"
    assert fail_calls == ["task-fail-cleanup"]


@pytest.mark.asyncio
async def test_execute_workflow_defers_transient_executor_unavailable_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    state = WorkflowState()
    task = TaskModel(
        task_id="task-executor-race",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status=TaskStatus.RUNNING,
        workflow_state=state,
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test",
        steps=[
            StepDefinition(
                name="run",
                type="run",
                prompt="Do work",
                completion=CompletionConfig(evaluate=False),
            )
        ],
    )
    deferred: list[dict[str, object]] = []
    transient = TransientExecutorUnavailable(
        "Selected executor 'fixture-mac' is not connected or not ready",
        executor_id="fixture-mac",
        retry_after_seconds=5,
    )

    async def _defer_running_task(_session: object, task_id: str, **kwargs: object) -> bool:
        deferred.append({"task_id": task_id, **kwargs})
        return True

    async def _transient_step(*args: object, **kwargs: object):
        del args, kwargs
        raise transient

    async def _successful_step(*args: object, **kwargs: object):
        del args, kwargs
        return StepOutput(summary="done", content="done"), "sr-1"

    async def _persist_workflow_state(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _persist_task_final(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    monkeypatch.setattr(workflow_engine_module, "defer_running_task", _defer_running_task)
    monkeypatch.setattr(engine, "_execute_run_step", _transient_step)
    monkeypatch.setattr(engine, "_persist_workflow_state", _persist_workflow_state)
    monkeypatch.setattr(engine, "_persist_task_final", _persist_task_final)

    first_result = await engine.execute_workflow(task, workflow)

    assert first_result.status == TaskStatus.READY
    assert first_result.scheduled_for is not None
    assert deferred
    assert state.loop_iterations["transient_executor_unavailable:run"] == 1
    assert "attempts:run" not in state.loop_iterations

    task.status = TaskStatus.RUNNING
    monkeypatch.setattr(engine, "_execute_run_step", _successful_step)

    second_result = await engine.execute_workflow(task, workflow)

    assert second_result.status == TaskStatus.COMPLETED
    assert state.step_outputs["run"]["summary"] == "done"
    assert "attempts:run" not in state.loop_iterations


@pytest.mark.asyncio
async def test_unapproved_output_keeps_infrastructure_outage_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from cognis.providers.guardrails.errors import IntarisHTTPError

    engine = _build_engine()
    start = int((datetime.now(UTC) - timedelta(hours=11, minutes=59, seconds=50)).timestamp())
    state = WorkflowState(loop_iterations={"infrastructure_since:run": start})
    task = TaskModel(
        task_id="task-unapproved",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status=TaskStatus.RUNNING,
        workflow_state=state,
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test",
        steps=[
            StepDefinition(
                name="run",
                type="run",
                prompt="Do work",
                completion=CompletionConfig(evaluate=True),
            )
        ],
    )
    request = httpx.Request("GET", "https://example.org")
    failure = IntarisHTTPError(
        httpx.HTTPStatusError(
            "unavailable", request=request, response=httpx.Response(503, request=request)
        ),
        operation="read_events",
    )
    monkeypatch.setattr(
        engine, "_execute_run_step", AsyncMock(return_value=(StepOutput(summary="Draft"), "run"))
    )
    monkeypatch.setattr(engine, "_evaluate_step", AsyncMock(side_effect=failure))
    monkeypatch.setattr(workflow_engine_module, "defer_running_task", AsyncMock(return_value=True))

    result = await engine.execute_workflow(task, workflow)

    assert result.status == TaskStatus.READY
    assert state.loop_iterations["infrastructure_since:run"] == start
    assert result.scheduled_for <= datetime.fromtimestamp(start + 12 * 60 * 60, UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", [None, 86400])
async def test_provider_deferral_never_exceeds_outage_deadline(
    monkeypatch: pytest.MonkeyPatch, retry_after: int | None
) -> None:
    engine = _build_engine()
    start = int((datetime.now(UTC) - timedelta(hours=11, minutes=59)).timestamp())
    state = WorkflowState(loop_iterations={"infrastructure_since:run": start, "recovery:run": 120})
    task = TaskModel(
        task_id="task-deadline",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status=TaskStatus.RUNNING,
        workflow_state=state,
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test",
        steps=[StepDefinition(name="run", type="run", prompt="Do work")],
    )
    failure = StepOutput(
        summary="Provider unavailable",
        error="Provider unavailable",
        metadata={"model_error": {"transient": True, "retry_after_seconds": retry_after}},
    )
    monkeypatch.setattr(engine, "_execute_run_step", AsyncMock(return_value=(failure, "step-run")))
    monkeypatch.setattr(workflow_engine_module, "defer_running_task", AsyncMock(return_value=True))

    result = await engine.execute_workflow(task, workflow)

    assert result.status == TaskStatus.READY
    assert result.scheduled_for <= datetime.fromtimestamp(start + 12 * 60 * 60, UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", ["fresh", "legacy_counter", "long"])
async def test_provider_wait_releases_worker_without_spending_quality_attempts(
    monkeypatch: pytest.MonkeyPatch,
    outage: str,
) -> None:
    engine = _build_engine()
    state = WorkflowState()
    if outage != "fresh":
        state.loop_iterations["recovery:run"] = 120
    if outage == "long":
        state.loop_iterations["infrastructure_since:run"] = int(
            (datetime.now(UTC) - timedelta(hours=7)).timestamp()
        )
    task = TaskModel(
        task_id="task-provider-wait",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status=TaskStatus.RUNNING,
        workflow_state=state,
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test",
        steps=[
            StepDefinition(
                name="run",
                type="run",
                prompt="Do work",
                completion=CompletionConfig(evaluate=False, max_attempts=1),
            )
        ],
    )
    failure = StepOutput(
        summary="Rate limited",
        error="Provider rate limit resets in 600 seconds.",
        metadata={
            "model_error": {
                "reason_class": "rate_limit",
                "transient": True,
                "retry_after_seconds": 600,
                "recoverable": True,
            }
        },
    )
    execute_step = AsyncMock(return_value=(failure, "sr-provider-wait"))
    defer = AsyncMock(return_value=True)
    cleanup = AsyncMock()
    monkeypatch.setattr(engine, "_execute_run_step", execute_step)
    monkeypatch.setattr(engine, "_persist_workflow_state", AsyncMock())
    monkeypatch.setattr(engine, "_persist_task_final", AsyncMock())
    monkeypatch.setattr(engine, "_cleanup_step_sessions", cleanup)
    monkeypatch.setattr(workflow_engine_module, "defer_running_task", defer)
    started = datetime.now(UTC)

    first = await engine.execute_workflow(task, workflow)

    assert first.status == TaskStatus.READY
    assert 599 <= (first.scheduled_for - started).total_seconds() <= 605
    assert state.loop_iterations["recovery:run"] == (121 if outage != "fresh" else 1)
    assert "attempts:run" not in state.loop_iterations
    assert defer.await_count == execute_step.await_count == 1
    assert first.result_summary == (
        f"{failure.error} Waiting for {7 if outage == 'long' else 0} hours 0 minutes."
    )
    cleanup.assert_not_awaited()

    task.status = TaskStatus.RUNNING
    execute_step.return_value = (StepOutput(summary="done"), "sr-provider-wait")
    second = await engine.execute_workflow(task, workflow)
    assert second.status == TaskStatus.COMPLETED
    assert "recovery:run" not in state.loop_iterations
    assert "infrastructure_since:run" not in state.loop_iterations
    assert "attempts:run" not in state.loop_iterations

    state.current_step_index = 0
    state.status = "running"
    task.status = TaskStatus.RUNNING
    execute_step.return_value = (failure, "sr-provider-wait")
    third = await engine.execute_workflow(task, workflow)
    assert third.status == TaskStatus.READY
    assert state.loop_iterations["infrastructure_since:run"] >= int(started.timestamp())


@pytest.mark.asyncio
async def test_exhausted_provider_failure_preserves_cause_without_quality_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    exhausted = AsyncMock(return_value=False)
    monkeypatch.setattr(engine, "_handle_exhausted", exhausted)
    task = TaskModel(
        task_id="task-failure", title="Task", created_by="user@example.com", agent_id="agent-1"
    )
    step = StepDefinition(name="run", type="run", prompt="")
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step])
    failure = StepOutput(
        summary="Provider connection reset",
        error="Provider connection reset",
        metadata={
            "model_error": {"reason_class": "connection", "transient": False, "recoverable": True},
        },
    )
    state = WorkflowState()

    assert not await engine._handle_step_retry(task, step, state, workflow, failure=failure)
    assert "attempts:run" not in state.loop_iterations
    assert exhausted.call_args.kwargs["last_error"] == failure.error


@pytest.mark.asyncio
async def test_exhausted_provider_cause_reaches_terminal_task_without_accepted_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    failure = StepOutput(
        summary="Connection failed",
        error="Provider connection reset after 3 attempts",
        metadata={
            "model_error": {"reason_class": "connection", "recoverable": True, "transient": False}
        },
    )
    task = TaskModel(
        task_id="task-terminal-cause",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status=TaskStatus.RUNNING,
        workflow_state=WorkflowState(),
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test",
        interaction={"mode": "none"},
        steps=[
            StepDefinition(
                name="run",
                type="run",
                prompt="Do work",
                completion=CompletionConfig(evaluate=False),
            )
        ],
    )
    persist = AsyncMock()
    monkeypatch.setattr(engine, "_execute_run_step", AsyncMock(return_value=(failure, "sr-fail")))
    monkeypatch.setattr(engine, "_persist_workflow_state", AsyncMock())
    monkeypatch.setattr(engine, "_persist_task_final", persist)
    monkeypatch.setattr(engine, "_cleanup_step_sessions", AsyncMock())

    result = await engine.execute_workflow(task, workflow)

    assert result.status == TaskStatus.FAILED
    assert result.result_summary == failure.error
    assert result.workflow_state.step_outputs == {}
    assert persist.await_count == 1


@pytest.mark.asyncio
async def test_provider_deferral_cannot_revive_cancelled_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cognis.core.task_execution import StaleTaskExecutionOwner

    engine = _build_engine()
    defer = AsyncMock(return_value=False)
    monkeypatch.setattr(workflow_engine_module, "defer_running_task", defer)
    task = TaskModel(
        task_id="cancelled-task",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status=TaskStatus.RUNNING,
    )
    step = StepDefinition(name="run", type="run", prompt="")
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step])
    failure = StepOutput(
        summary="Rate limited", error="Rate limited", metadata={"model_error": {"transient": True}}
    )
    with pytest.raises(StaleTaskExecutionOwner):
        await engine._defer_step_recovery(task, step, WorkflowState(), workflow, failure)
    assert defer.await_count == 1


@pytest.mark.asyncio
async def test_evaluate_step_includes_actual_session_tool_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    captured: dict[str, object] = {}
    task = TaskModel(
        task_id="task-evidence",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_state=WorkflowState(),
    )
    step_def = StepDefinition(
        name="maintain",
        type="run",
        prompt="Inspect and update weekly notes.",
        completion=CompletionConfig(evaluate=True),
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step_def])
    output = StepOutput(
        summary="Updated weekly notes",
        content="Read current notes and wrote the weekly file.",
        execution_evidence={"files_written": ["Sample/Weekly/2026-W24.md"]},
        intaris_session_id="intaris-session-1",
    )

    async def _read_events(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            events=[
                {
                    "seq": 10,
                    "type": "tool_call",
                    "data": {
                        "call_id": "call-read",
                        "name": "read",
                        "arguments": {"file_path": "Sample/Weekly/2026-W24.md"},
                    },
                },
                {
                    "seq": 11,
                    "type": "tool_result",
                    "data": {
                        "call_id": "call-read",
                        "name": "read",
                        "content": "Existing weekly note content",
                    },
                },
                {
                    "seq": 12,
                    "type": "tool_call",
                    "data": {
                        "call_id": "call-patch",
                        "name": "apply_patch",
                        "arguments": {"patch": "*** Begin Patch"},
                    },
                },
            ]
        )

    async def _evaluate(**kwargs: object) -> StepEvaluation:
        captured.update(kwargs)
        return StepEvaluation(decision="approved", reasoning="Evidence present")

    engine._providers.guardrails = SimpleNamespace(read_events=_read_events)
    monkeypatch.setattr(engine._step_evaluator, "evaluate", _evaluate, raising=False)

    result = await engine._evaluate_step(step_def, output, WorkflowState(), task, workflow)

    assert result.decision == "approved"
    evidence = captured["execution_evidence"]
    assert isinstance(evidence, dict)
    assert evidence["files_written"] == ["Sample/Weekly/2026-W24.md"]
    session_events = evidence["session_events"]
    assert session_events["session_id"] == "intaris-session-1"
    assert session_events["tool_call_count"] == 2
    assert session_events["tool_result_count"] == 1
    assert [item["name"] for item in session_events["tool_calls"]] == ["read", "apply_patch"]


@pytest.mark.asyncio
async def test_step_execution_evidence_uses_recorded_step_boundaries() -> None:
    engine = _build_engine()
    observed_after_seq: list[int] = []

    async def _read_events(*args: object, **kwargs: object) -> SimpleNamespace:
        del args
        observed_after_seq.append(int(kwargs["after_seq"]))
        return SimpleNamespace(
            events=[
                {"seq": 4, "type": "tool_call", "data": {"name": "planning_tool"}},
                {"seq": 5, "type": "tool_call", "data": {"name": "implementation_tool"}},
                {"seq": 6, "type": "tool_call", "data": {"name": "review_tool"}},
            ]
        )

    engine._providers.guardrails = SimpleNamespace(read_events=_read_events)

    evidence = await engine._build_step_execution_evidence(
        StepOutput(
            summary="done",
            content="done",
            intaris_session_id="intaris-session-1",
        ),
        event_start_seq=5,
        event_end_seq=5,
    )

    assert observed_after_seq == [4]
    session_events = evidence["session_events"]
    assert [item["name"] for item in session_events["tool_calls"]] == ["implementation_tool"]
    assert session_events["event_start_seq"] == 5
    assert session_events["event_end_seq"] == 5


@pytest.mark.asyncio
async def test_evaluate_step_uses_persisted_deliverable_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    captured: dict[str, object] = {}
    task = TaskModel(
        task_id="task-deliverable",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        workflow_state=WorkflowState(),
    )
    step_def = StepDefinition(
        name="execute",
        type="run",
        prompt="Write the final plain text summary.",
        completion=CompletionConfig(evaluate=True),
    )
    workflow = Workflow(workflow_id="wf:test", name="Test", steps=[step_def])
    persisted_text = "🏠 Osobní\nHotovo.\n\nPozn.: závěrečná věta."
    output = StepOutput(
        summary="Summary written",
        content=f"{persisted_text!r}, False",
        deliverable_id="dlv_plain",
        deliverable_format="plain",
    )

    async def _get_deliverable(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(
            deliverable_id="dlv_plain",
            content=persisted_text,
            version=2,
            format="plain",
            title="Evening summary",
        )

    async def _evaluate(**kwargs: object) -> StepEvaluation:
        captured.update(kwargs)
        return StepEvaluation(decision="approved", reasoning="Canonical content used")

    monkeypatch.setattr(workflow_engine_module, "get_deliverable", _get_deliverable)
    monkeypatch.setattr(engine._step_evaluator, "evaluate", _evaluate, raising=False)

    result = await engine._evaluate_step(step_def, output, WorkflowState(), task, workflow)

    assert result.decision == "approved"
    evaluated_output = captured["step_output"]
    assert isinstance(evaluated_output, StepOutput)
    assert evaluated_output.content == persisted_text
    assert evaluated_output.deliverable_version == 2
    assert evaluated_output.deliverable_format == "plain"
    assert evaluated_output.metadata["evaluator_deliverable_source"] == {
        "source": "persisted_deliverable",
        "deliverable_id": "dlv_plain",
        "content_mirror_changed": True,
    }


@pytest.mark.asyncio
async def test_execute_workflow_never_pauses_for_transient_executor_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _build_engine()
    state = WorkflowState(loop_iterations={"transient_executor_unavailable:run": 200})
    task = TaskModel(
        task_id="task-executor-stuck",
        title="Task",
        created_by="user@example.com",
        agent_id="agent-1",
        status=TaskStatus.RUNNING,
        workflow_state=state,
    )
    workflow = Workflow(
        workflow_id="wf:test",
        name="Test",
        steps=[
            StepDefinition(
                name="run",
                type="run",
                prompt="Do work",
                completion=CompletionConfig(evaluate=False),
            )
        ],
    )
    transient = TransientExecutorUnavailable(
        "Selected executor 'fixture-mac' is not connected or not ready",
        executor_id="fixture-mac",
        retry_after_seconds=5,
    )

    async def _transient_step(*args: object, **kwargs: object):
        del args, kwargs
        raise transient

    async def _persist_workflow_state(*args: object, **kwargs: object) -> None:
        del args, kwargs
        return None

    async def _defer_running_task(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        return True

    monkeypatch.setattr(engine, "_execute_run_step", _transient_step)
    monkeypatch.setattr(engine, "_persist_workflow_state", _persist_workflow_state)
    monkeypatch.setattr(workflow_engine_module, "defer_running_task", _defer_running_task)

    started = int(datetime.now(UTC).timestamp())
    result = await engine.execute_workflow(task, workflow)

    assert result.status == TaskStatus.READY
    assert state.status == "running"
    assert state.pending_pause_payload is None
    assert state.loop_iterations["transient_executor_unavailable:run"] == 201
    assert state.loop_iterations["infrastructure_since:run"] >= started
    assert "attempts:run" not in state.loop_iterations
