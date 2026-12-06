"""Schedule fires that run their workflow's precheck before creating a task."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import schema as sa_schema
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.bootstrap import run_schema_bootstrap
from cognis.core.events import EventBus, EventType
from cognis.core.schedule_precheck import PrecheckError, PrecheckIdle, PrecheckWork
from cognis.core.scheduler import Scheduler
from cognis.core.workflow_registry import WorkflowRegistry
from cognis.models.workflow import WorkflowState
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import ProjectWorkflowRow, Schedule, ScheduleFireRow, Task
from cognis.store.queries import (
    create_agent,
    create_project,
    create_schedule,
    create_task,
    create_user,
    create_workflow,
    update_schedule,
)
from cognis.store.schedule_fires import ScheduleFireStore, schedule_task_id

FIRE_AT = datetime(2026, 7, 25, 12, 0, tzinfo=UTC)
WORKFLOW = {
    "workflow_id": "wf-check",
    "name": "Check",
    "steps": [
        {"name": "due", "type": "tool_call", "tool_call": {"tool": "data_sql", "args": {}}},
        {
            "name": "idle",
            "type": "complete",
            "complete": {"summary": "Nothing due.", "delivery_mode_override": "silent"},
        },
        {"name": "act", "type": "run", "prompt": "Handle it."},
    ],
}


class _SeedingTaskQueue:
    """Persists the task a fire submits, with its initial workflow state."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory
        self.fail_next: BaseException | None = None
        # Raised after the task is committed: a controller stopping right after.
        self.stop_after_create: BaseException | None = None
        self.submitted: list[dict[str, Any]] = []

    async def submit(self, **kwargs: Any) -> Task:
        self.submitted.append(kwargs)
        if self.fail_next is not None:
            failure, self.fail_next = self.fail_next, None
            raise failure
        row = await self._create(**kwargs)
        if self.stop_after_create is not None:
            failure, self.stop_after_create = self.stop_after_create, None
            raise failure
        return row

    async def _create(self, **kwargs: Any) -> Task:
        state = kwargs.get("workflow_state")
        async with self._session_factory() as session:
            row = await create_task(
                session,
                task_id=kwargs["task_id"],
                created_by=kwargs["created_by"],
                agent_id=kwargs["agent_id"],
                title=kwargs["title"],
                description=kwargs["description"],
                source_type=kwargs["source_type"],
                source_ref=kwargs["source_ref"],
                status="ready",
                scheduled_for=kwargs["scheduled_for"],
                workflow_state=state.model_dump(mode="json") if state is not None else None,
            )
            await session.commit()
        return row


class _Runner:
    """A precheck runner with a scripted outcome."""

    def __init__(self, outcome: Any = None, *, write_first: bool = False) -> None:
        self.outcome = outcome
        self.write_first = write_first
        self.calls: list[dict[str, Any]] = []
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        self.started.set()
        if self.write_first:
            await kwargs["before_write"]()
        if self.release is not None:
            await self.release.wait()
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


@pytest.fixture(params=["sqlite", "postgres"])
async def database(tmp_path: Any, request: Any) -> Any:
    if request.param == "sqlite":
        engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'precheck.db'}")
        yield engine
        await engine.dispose()
        return
    url = os.getenv("COGNIS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
    url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    schema = f"schedule_precheck_{uuid.uuid4().hex}"
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(sa_schema.CreateSchema(schema))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(sa_schema.DropSchema(schema, cascade=True))
        await admin.dispose()


async def _setup(
    engine: Any, *, check_errors: int = 0, idle_checks: int = 0, **schedule: Any
) -> tuple[Any, Any]:
    await run_schema_bootstrap(engine)
    factory = create_session_factory(engine)
    async with factory() as session:
        await create_user(session, email="owner@example.com", name="Owner", password_hash="x")
        await create_agent(
            session,
            agent_id="agent-1",
            owner_email="owner@example.com",
            name="Agent",
            status="active",
        )
        await create_workflow(
            session,
            workflow_id="wf-check",
            name="Check",
            definition=WORKFLOW,
            owner_email="owner@example.com",
        )
        await create_schedule(
            session,
            **{
                "schedule_id": "schedule-1",
                "name": "Journal",
                "schedule_type": "interval",
                "interval_seconds": 1800,
                "agent_id": "agent-1",
                "workflow_id": "wf-check",
                "task_template": {"title": "Journal", "description": "handler=agent-1"},
                "next_fire_at": FIRE_AT,
                "created_by": "owner@example.com",
                "creation_origin": "owner_delegated",
                "configured_by_agent_id": "agent-1",
                "precheck": True,
                **schedule,
            },
        )
        row = await session.get(Schedule, "schedule-1")
        row.consecutive_check_errors = check_errors
        row.idle_checks_since_run = idle_checks
        await session.commit()
    return engine, factory


def _scheduler(factory: Any, runner: Any, events: list[Any] | None = None) -> Scheduler:
    bus = EventBus()
    if events is not None:

        async def capture(event: Any) -> None:
            events.append(event)

        bus.subscribe_all(capture)
    return Scheduler(
        factory,
        _SeedingTaskQueue(factory),
        bus,
        controller_owner_id="controller-1",
        precheck_runner=runner,
        workflow_registry=WorkflowRegistry(factory),
    )


async def _state(factory: Any) -> tuple[Schedule, list[ScheduleFireRow], list[Task]]:
    async with factory() as session:
        schedule = await session.get(Schedule, "schedule-1")
        fires = list((await session.execute(select(ScheduleFireRow))).scalars())
        tasks = list((await session.execute(select(Task))).scalars())
    assert schedule is not None
    return schedule, fires, tasks


def _work_state() -> WorkflowState:
    return WorkflowState(
        current_step_index=2,
        step_outputs={"due": {"summary": "1 due", "outputs": {"items": [{"id": "rem:1"}]}}},
        routing_skips={"idle": "condition:has_due:then"},
    )


@pytest.mark.asyncio
async def test_an_idle_check_creates_no_task_and_is_recorded(database: Any) -> None:
    engine, factory = await _setup(database, idle_checks=2)
    events: list[Any] = []
    runner = _Runner(PrecheckIdle("Nothing due."))
    try:
        assert await _scheduler(factory, runner, events)._fire_schedule("schedule-1") is None
        schedule, fires, tasks = await _state(factory)
    finally:
        await engine.dispose()

    assert tasks == []
    assert [(fire.status, fire.precheck["outcome"]) for fire in fires] == [("idle", "idle")]
    assert (schedule.last_check_outcome, schedule.last_check_summary) == ("idle", "Nothing due.")
    assert schedule.last_checked_at is not None
    assert schedule.idle_checks_since_run == 3
    assert schedule.last_run_status is None
    # A precheck checks the present: a missed backlog collapses into this check.
    assert schedule.next_fire_at.replace(tzinfo=UTC) > datetime.now(UTC)
    assert events == []
    (call,) = runner.calls
    # The precheck runs as the task this fire would create, with the schedule's authority.
    assert call["task"].task_id == schedule_task_id("schedule-1", FIRE_AT)
    assert (call["task"].creation_origin, call["task"].configured_by_agent_id) == (
        "owner_delegated",
        "agent-1",
    )
    assert call["workflow"].workflow_id == "wf-check"
    assert call["trigger_context"]["fire_id"] == fires[0].fire_id
    assert call["attempt"] == 1


@pytest.mark.asyncio
async def test_work_creates_one_task_that_starts_from_the_precheck(database: Any) -> None:
    engine, factory = await _setup(database, idle_checks=4)
    events: list[Any] = []
    runner = _Runner(PrecheckWork(_work_state(), "Work for step 'act'."))
    try:
        task_id = await _scheduler(factory, runner, events)._fire_schedule("schedule-1")
        schedule, fires, tasks = await _state(factory)
    finally:
        await engine.dispose()

    (task,) = tasks
    assert task.task_id == task_id
    assert WorkflowState.model_validate(task.workflow_state) == _work_state()
    (fire,) = fires
    assert (fire.status, fire.task_id) == ("dispatched", task_id)
    assert "workflow_state" not in fire.precheck
    assert (schedule.last_check_outcome, schedule.idle_checks_since_run) == ("dispatched", 0)
    assert [event.type for event in events] == [EventType.SCHEDULE_FIRED]


@pytest.mark.asyncio
async def test_schedule_vars_reach_the_precheck_and_the_task(database: Any) -> None:
    journal_vars = {"journal": "art_" + "1" * 32, "quiet": ""}
    engine, factory = await _setup(
        database, task_template={"title": "Journal", "vars": journal_vars}
    )
    runner = _Runner(PrecheckWork(_work_state(), "Work for step 'act'."))
    scheduler = _scheduler(factory, runner)
    try:
        await scheduler._fire_schedule("schedule-1")
    finally:
        await engine.dispose()

    (call,) = runner.calls
    assert call["task"].result_data == {"vars": journal_vars}
    (submitted,) = scheduler._task_queue.submitted
    assert submitted["vars"] == journal_vars


@pytest.mark.asyncio
async def test_an_interrupted_dispatch_does_not_run_the_precheck_again(database: Any) -> None:
    engine, factory = await _setup(database)
    runner = _Runner(PrecheckWork(_work_state(), "Work for step 'act'."))
    scheduler = _scheduler(factory, runner)
    scheduler._task_queue.fail_next = asyncio.CancelledError()  # noqa: SLF001
    try:
        with pytest.raises(asyncio.CancelledError):
            await scheduler._fire_schedule("schedule-1")
        await scheduler._fire_schedule("schedule-1")
        _, fires, tasks = await _state(factory)
    finally:
        await engine.dispose()

    assert len(runner.calls) == 1
    (task,) = tasks
    assert WorkflowState.model_validate(task.workflow_state) == _work_state()
    assert [fire.status for fire in fires] == ["dispatched"]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["step_failed", "executor_unavailable"])
async def test_a_failed_check_backs_off_without_a_task(database: Any, code: str) -> None:
    engine, factory = await _setup(database)
    events: list[Any] = []
    runner = _Runner(PrecheckError(code, "Step 'due' failed: SQL error."))
    try:
        before = datetime.now(UTC)
        await _scheduler(factory, runner, events)._fire_schedule("schedule-1")
        schedule, fires, tasks = await _state(factory)
    finally:
        await engine.dispose()

    assert tasks == []
    (fire,) = fires
    assert fire.status == "failed"
    assert code in fire.last_error
    assert (schedule.consecutive_check_errors, schedule.consecutive_errors) == (1, 0)
    assert schedule.enabled is True
    assert schedule.last_check_outcome == "failed"
    retry_at = schedule.next_fire_at.replace(tzinfo=UTC)
    assert before + timedelta(seconds=29) <= retry_at <= datetime.now(UTC) + timedelta(seconds=31)
    assert [event.type for event in events] == [EventType.SCHEDULE_ERROR]


@pytest.mark.asyncio
async def test_repeated_check_failures_disable_the_schedule(database: Any) -> None:
    engine, factory = await _setup(database, check_errors=4)
    events: list[Any] = []
    runner = _Runner(PrecheckError("step_failed", "Step 'due' failed."))
    try:
        await _scheduler(factory, runner, events)._fire_schedule("schedule-1")
        schedule, _, tasks = await _state(factory)
    finally:
        await engine.dispose()

    assert tasks == []
    assert (schedule.enabled, schedule.disabled_reason, schedule.next_fire_at) == (
        False,
        "auto_precheck_failures:5",
        None,
    )
    assert [event.type for event in events] == [EventType.SCHEDULE_DISABLED]


@pytest.mark.asyncio
async def test_a_schedule_without_owner_authority_runs_its_task_in_full(database: Any) -> None:
    engine, factory = await _setup(database, creation_origin="agent_composed")
    runner = _Runner(PrecheckIdle("Nothing due."))
    try:
        task_id = await _scheduler(factory, runner)._fire_schedule("schedule-1")
        schedule, _, tasks = await _state(factory)
    finally:
        await engine.dispose()

    assert runner.calls == []
    (task,) = tasks
    assert task.task_id == task_id
    assert task.workflow_state is None
    assert schedule.last_check_outcome == "bypassed"


@pytest.mark.asyncio
async def test_an_interrupted_read_only_precheck_runs_again(database: Any) -> None:
    engine, factory = await _setup(database)
    runner = _Runner(asyncio.CancelledError())
    scheduler = _scheduler(factory, runner)
    try:
        with pytest.raises(asyncio.CancelledError):
            await scheduler._fire_schedule("schedule-1")
        runner.outcome = PrecheckIdle("Nothing due.")
        await scheduler._fire_schedule("schedule-1")
        schedule, fires, tasks = await _state(factory)
    finally:
        await engine.dispose()

    assert [call["attempt"] for call in runner.calls] == [1, 2]
    assert tasks == []
    assert [fire.status for fire in fires] == ["idle"]
    assert schedule.last_check_outcome == "idle"


@pytest.mark.asyncio
async def test_an_interrupted_precheck_that_may_have_written_is_not_run_again(
    database: Any,
) -> None:
    engine, factory = await _setup(database)
    runner = _Runner(asyncio.CancelledError(), write_first=True)
    scheduler = _scheduler(factory, runner)
    try:
        with pytest.raises(asyncio.CancelledError):
            await scheduler._fire_schedule("schedule-1")
        runner.outcome = PrecheckIdle("Nothing due.")
        await scheduler._fire_schedule("schedule-1")
        schedule, fires, tasks = await _state(factory)
    finally:
        await engine.dispose()

    assert len(runner.calls) == 1
    assert tasks == []
    (fire,) = fires
    assert fire.status == "failed" and "interrupted" in fire.last_error
    assert schedule.consecutive_check_errors == 1


@pytest.mark.asyncio
async def test_a_written_precheck_is_not_rerun_in_full_after_losing_authority(
    database: Any,
) -> None:
    engine, factory = await _setup(database)
    runner = _Runner(asyncio.CancelledError(), write_first=True)
    scheduler = _scheduler(factory, runner)
    with pytest.raises(asyncio.CancelledError):
        await scheduler._fire_schedule("schedule-1")
    async with factory() as session:
        await update_schedule(session, "schedule-1", creation_origin="agent_composed")
        await session.commit()

    await scheduler._fire_schedule("schedule-1")
    schedule, fires, tasks = await _state(factory)

    assert tasks == []
    (fire,) = fires
    assert fire.status == "failed" and "interrupted" in fire.last_error
    assert schedule.last_check_outcome == "failed"


@pytest.mark.asyncio
async def test_a_workflow_outside_the_schedules_project_is_not_prechecked(
    database: Any,
) -> None:
    engine, factory = await _setup(database)
    async with factory() as session:
        project = await create_project(session, owner_email="owner@example.com", name="Other")
        session.add(ProjectWorkflowRow(project_id=project.project_id, workflow_id="wf-check"))
        await session.commit()
    runner = _Runner(PrecheckIdle("Nothing due."))

    await _scheduler(factory, runner)._fire_schedule("schedule-1")
    schedule, _, tasks = await _state(factory)

    assert runner.calls == []
    assert len(tasks) == 1
    assert schedule.last_check_outcome == "bypassed"


@pytest.mark.asyncio
async def test_a_bypass_is_reported_after_a_stop_once_its_task_exists(database: Any) -> None:
    engine, factory = await _setup(database, creation_origin="agent_composed")
    scheduler = _scheduler(factory, _Runner(PrecheckIdle("Nothing due.")))
    scheduler._task_queue.stop_after_create = asyncio.CancelledError()  # noqa: SLF001
    with pytest.raises(asyncio.CancelledError):
        await scheduler._fire_schedule("schedule-1")

    await scheduler._fire_schedule("schedule-1")
    schedule, fires, tasks = await _state(factory)

    assert len(tasks) == 1
    assert [fire.status for fire in fires] == ["dispatched"]
    assert schedule.last_check_outcome == "bypassed"


@pytest.mark.asyncio
async def test_a_saved_seed_is_not_dispatched_once_its_workflow_is_unavailable(
    database: Any,
) -> None:
    engine, factory = await _setup(database)
    runner = _Runner(PrecheckWork(_work_state(), "Work for step 'act'."))
    scheduler = _scheduler(factory, runner)
    scheduler._task_queue.fail_next = asyncio.CancelledError()  # noqa: SLF001
    with pytest.raises(asyncio.CancelledError):
        await scheduler._fire_schedule("schedule-1")
    async with factory() as session:
        project = await create_project(session, owner_email="owner@example.com", name="Other")
        session.add(ProjectWorkflowRow(project_id=project.project_id, workflow_id="wf-check"))
        await session.commit()

    await scheduler._fire_schedule("schedule-1")
    schedule, fires, tasks = await _state(factory)

    assert len(runner.calls) == 1
    assert tasks == []
    (fire,) = fires
    assert fire.status == "failed" and "workflow_unavailable" in fire.last_error
    assert schedule.consecutive_check_errors == 1


@pytest.mark.asyncio
async def test_a_slow_precheck_does_not_delay_other_schedules(database: Any) -> None:
    engine, factory = await _setup(database)
    async with factory() as session:
        await create_schedule(
            session,
            schedule_id="schedule-2",
            name="Plain",
            schedule_type="interval",
            interval_seconds=1800,
            agent_id="agent-1",
            task_template={"title": "Plain"},
            next_fire_at=FIRE_AT,
            created_by="owner@example.com",
        )
        await session.commit()
    runner = _Runner(PrecheckIdle("Nothing due."))
    runner.release = asyncio.Event()
    scheduler = _scheduler(factory, runner)
    try:
        scheduler.wake()  # the tick must not sleep
        await asyncio.wait_for(scheduler._tick(), timeout=10)
        await asyncio.wait_for(runner.started.wait(), timeout=10)
        _, _, tasks = await _state(factory)
        assert [task.source_ref for task in tasks] == ["schedule-2"]
        runner.release.set()
        await asyncio.wait_for(scheduler._precheck_fires["schedule-1"], timeout=10)
        schedule, _, _ = await _state(factory)
        assert schedule.last_check_outcome == "idle"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_shutdown_cancels_a_running_precheck_for_a_later_retry(database: Any) -> None:
    engine, factory = await _setup(database)
    runner = _Runner(PrecheckIdle("Nothing due."))
    runner.release = asyncio.Event()
    scheduler = _scheduler(factory, runner)
    try:
        await scheduler.start()
        await asyncio.wait_for(runner.started.wait(), timeout=10)
        await asyncio.wait_for(scheduler.stop(), timeout=15)
        _, fires, tasks = await _state(factory)
    finally:
        await engine.dispose()

    assert scheduler._precheck_fires == {}  # noqa: SLF001
    assert tasks == []
    (fire,) = fires
    assert fire.status == "claimed"
    assert fire.precheck == {"attempt": 1, "writes_started": False}


@pytest.mark.asyncio
async def test_old_fires_without_a_task_are_deleted(database: Any) -> None:
    engine, factory = await _setup(database)
    now = datetime.now(UTC)
    old = now - timedelta(days=15)
    rows = {
        "idle-old": ("idle", None, old),
        "failed-old": ("failed", None, old),
        "skipped-old": ("skipped", None, old),
        "idle-recent": ("idle", None, now - timedelta(days=1)),
        "claimed-old": ("claimed", None, old),
        "dispatched-old": ("dispatched", "task-1", old),
    }
    async with factory() as session:
        await create_task(
            session,
            task_id="task-1",
            created_by="owner@example.com",
            agent_id="agent-1",
            title="Old run",
            source_type="scheduler",
            source_ref="schedule-1",
        )
        for index, (fire_id, (status, task_id, updated_at)) in enumerate(rows.items()):
            session.add(
                ScheduleFireRow(
                    fire_id=fire_id,
                    schedule_id="schedule-1",
                    scheduled_fire_at=old + timedelta(minutes=index),
                    schedule_timezone="UTC",
                    task_id=task_id,
                    status=status,
                    updated_at=updated_at,
                )
            )
        await session.commit()
    try:
        deleted = await ScheduleFireStore(factory).prune_unlinked(
            older_than=now - timedelta(days=14)
        )
        _, fires, _ = await _state(factory)
    finally:
        await engine.dispose()

    assert deleted == 3
    assert {fire.fire_id for fire in fires} == {"idle-recent", "claimed-old", "dispatched-old"}
