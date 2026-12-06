"""Artifact triggers, coalesced re-checks and wake times of precheck schedules."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from cognis.core.cluster_signals import ClusterSignalKind
from cognis.core.events import Event, EventType
from cognis.core.schedule_management import validated_trigger_lineages
from cognis.core.schedule_precheck import PrecheckIdle, PrecheckWork
from cognis.store.models import DeliverableRow, Schedule, Task
from cognis.store.queries import (
    create_artifact_record,
    create_conversation,
    create_schedule,
    create_step_run,
    create_task,
    list_due_schedules,
    update_schedule,
)
from tests.unit.test_schedule_precheck import (  # noqa: F401 - shared fixture
    FIRE_AT,
    _Runner,
    _scheduler,
    _setup,
    _state,
    _work_state,
    database,
)

LINEAGE = "art_" + "a" * 32
YEARLY = "0 0 1 1 *"
OTHER_LINEAGE = "art_" + "b" * 32
OWNER = "owner@example.com"


@pytest.fixture
def db(database: Any) -> Any:  # noqa: F811 - the shared SQLite/PostgreSQL engine
    return database


def _hex(seed: int) -> str:
    return f"art_{seed:032x}"


async def _trigger_setup(db: Any, **schedule: Any) -> tuple[Any, Any]:
    """The precheck schedule of test_schedule_precheck, listening to the journal lineage."""
    schedule.setdefault("next_fire_at", datetime.now(UTC) + timedelta(hours=1))
    engine, factory = await _setup(db, **schedule)
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id=LINEAGE,
            namespace="artifacts",
            object_id=LINEAGE,
            filename="journal.duckdb",
            owner_email=OWNER,
            owner_agent_id="agent-1",
            purpose="artifact_write",
            kind="file",
            mime_type="application/x-duckdb",
            size_bytes=1,
            status="attached",
            lineage_id=LINEAGE,
        )
        # A trigger names a document that exists.
        await update_schedule(session, "schedule-1", trigger_lineages=[LINEAGE])
        await session.commit()
    return engine, factory


async def _revision(
    factory: Any, seed: int, *, conversation_id: str | None = None, human: bool = False
) -> str:
    """A new head revision of the journal an agent (or a person) wrote in ``conversation_id``."""
    revision = _hex(seed)
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id=revision,
            namespace="artifacts",
            object_id=revision,
            filename="journal.duckdb",
            owner_email=OWNER,
            owner_agent_id="agent-1",
            purpose="artifact_write",
            kind="file",
            mime_type="application/x-duckdb",
            size_bytes=1,
            status="attached",
            conversation_id=conversation_id,
            author_email=OWNER,
            author_agent_id=None if human else "agent-1",
            lineage_id=LINEAGE,
            revision=seed,
        )
        await session.commit()
    return revision


def _changed(revision: str, lineage: str = LINEAGE, *, committed_here: bool = True) -> Event:
    """The event a committed lineage head publishes; only its own controller marks it."""
    data: dict[str, Any] = {
        "kind": ClusterSignalKind.LINEAGE_CHANGED,
        "scope": {"lineage_id": lineage},
        "revision": revision,
    }
    if committed_here:
        data["committed_here"] = True
    return Event(type=EventType.CLUSTER_SCOPE_INVALIDATED, data=data)


async def _pending(factory: Any, schedule_id: str = "schedule-1") -> datetime | None:
    async with factory() as session:
        row = await session.get(Schedule, schedule_id)
    assert row is not None
    return row.recheck_requested_at


@pytest.mark.asyncio
async def test_a_new_revision_of_a_trigger_lineage_runs_the_precheck(db: Any) -> None:
    engine, factory = await _trigger_setup(db, cron_expr="0 * * * *", schedule_type="cron")
    runner = _Runner(PrecheckIdle("Nothing due."))
    scheduler = _scheduler(factory, runner)

    await scheduler._handle_lineage_change(_changed(await _revision(factory, 2)))
    await scheduler._handle_lineage_change(_changed(_hex(3), lineage=OTHER_LINEAGE))
    assert await _pending(factory) is not None
    scheduler.wake()  # the tick must not sleep
    await asyncio.wait_for(scheduler._tick(), timeout=10)
    await asyncio.wait_for(scheduler._precheck_fires["schedule-1"], timeout=10)
    schedule, fires, tasks = await _state(factory)

    assert len(runner.calls) == 1
    assert tasks == []
    assert [fire.status for fire in fires] == ["idle"]
    assert schedule.recheck_requested_at is None
    # Back on its hourly occurrence.
    next_fire = schedule.next_fire_at.replace(tzinfo=UTC)
    assert next_fire.minute == 0 and next_fire > datetime.now(UTC)


@pytest.mark.asyncio
async def test_a_schedules_own_precheck_and_tasks_do_not_trigger_it(db: Any) -> None:
    engine, factory = await _trigger_setup(db)
    async with factory() as session:
        await create_schedule(
            session,
            schedule_id="schedule-2",
            name="Other handler",
            schedule_type="trigger",
            agent_id="agent-1",
            workflow_id="wf-check",
            task_template={},
            created_by=OWNER,
            creation_origin="owner_delegated",
            precheck=True,
            trigger_lineages=[LINEAGE],
        )
        own_check = await create_conversation(session, OWNER, "agent-1", "task")
        own_check.context_ref = "schedule-1"
        await create_task(
            session,
            task_id="task-own",
            created_by=OWNER,
            agent_id="agent-1",
            title="Journal",
            source_type="scheduler",
            source_ref="schedule-1",
        )
        own_task_step = await create_conversation(session, OWNER, "agent-1", "task")
        own_task_step.context_ref = "task-own"
        await session.commit()
        own_check_id, own_task_step_id = own_check.conversation_id, own_task_step.conversation_id
        step_run = await create_step_run(
            session,
            task_id="task-own",
            step_name="act",
            step_type="run",
            agent_id="agent-1",
            attempt=1,
            attempt_number=1,
        )
        await session.commit()
        step_run_id = step_run.step_run_id
    scheduler = _scheduler(factory, _Runner(PrecheckIdle("Nothing due.")))
    own_writes = [
        await _revision(factory, 2, conversation_id=own_check_id),
        await _revision(factory, 3, conversation_id=own_task_step_id),
        # A task step's deliverable has no conversation, only its step run.
        await _step_deliverable(factory, step_run_id),
    ]

    for revision in own_writes:
        await scheduler._handle_lineage_change(_changed(revision))
        assert await _pending(factory, "schedule-1") is None
        # The schedule's writes still trigger the other schedules on the lineage.
        assert await _pending(factory, "schedule-2") is not None
        async with factory() as session:
            await update_schedule(session, "schedule-2", recheck_requested_at=None)
            await session.commit()

    # The owner editing the journal in the task's conversation is not the schedule.
    await scheduler._handle_lineage_change(
        _changed(await _revision(factory, 4, conversation_id=own_task_step_id, human=True))
    )
    assert await _pending(factory, "schedule-1") is not None


async def _step_deliverable(factory: Any, step_run_id: str) -> str:
    deliverable_id = "dlv_" + "d" * 32
    async with factory() as session:
        session.add(
            DeliverableRow(
                deliverable_id=deliverable_id,
                lineage_id=deliverable_id,
                revision=1,
                step_run_id=step_run_id,
                title="Handled items",
                format="markdown",
                storage_object_id=deliverable_id,
                content_mime="text/markdown",
                content_hash="stored",
                status="delivered",
                owner_email=OWNER,
                author_email=OWNER,
                author_agent_id="agent-1",
            )
        )
        await session.commit()
    return deliverable_id


@pytest.mark.asyncio
async def test_one_revision_requests_one_check_across_controllers(db: Any) -> None:
    engine, factory = await _trigger_setup(db)
    runner = _Runner(PrecheckIdle("Nothing due."))
    committing, other = _scheduler(factory, runner), _scheduler(factory, runner)
    revision = await _revision(factory, 2)

    await committing._handle_lineage_change(_changed(revision))
    await committing._fire_schedule("schedule-1")
    # The same revision reaches the other controller after the check claimed it.
    await other._handle_lineage_change(_changed(revision, committed_here=False))

    assert len(runner.calls) == 1
    assert await _pending(factory) is None


@pytest.mark.asyncio
async def test_a_burst_of_changes_runs_one_precheck(db: Any) -> None:
    engine, factory = await _trigger_setup(db)
    runner = _Runner(PrecheckIdle("Nothing due."))
    scheduler = _scheduler(factory, runner)

    requested = [
        await scheduler._fire_store.request_recheck_for_lineage(
            LINEAGE, await _revision(factory, seed)
        )
        for seed in range(2, 12)
    ]
    await scheduler._fire_schedule("schedule-1")
    await scheduler._fire_schedule("schedule-1")

    assert requested == [1] + [0] * 9
    assert len(runner.calls) == 1


@pytest.mark.asyncio
async def test_changes_during_a_precheck_collapse_into_one_check_after_it(db: Any) -> None:
    engine, factory = await _trigger_setup(db)
    runner = _Runner(PrecheckIdle("Nothing due."))
    runner.release = asyncio.Event()
    scheduler = _scheduler(factory, runner)
    await scheduler._handle_lineage_change(_changed(await _revision(factory, 2)))

    running = asyncio.create_task(scheduler._fire_schedule("schedule-1"))
    await asyncio.wait_for(runner.started.wait(), timeout=10)
    for seed in (3, 4, 5):
        await scheduler._handle_lineage_change(_changed(await _revision(factory, seed)))
    runner.release.set()
    await asyncio.wait_for(running, timeout=10)
    assert await _pending(factory) is not None
    await scheduler._fire_schedule("schedule-1")
    await scheduler._fire_schedule("schedule-1")
    _, fires, _ = await _state(factory)

    assert len(runner.calls) == 2
    assert [fire.status for fire in fires] == ["idle", "idle"]


@pytest.mark.asyncio
async def test_a_check_requested_while_its_task_runs_waits_for_the_task(db: Any) -> None:
    engine, factory = await _trigger_setup(db)
    runner = _Runner(PrecheckWork(_work_state(), "Work for step 'act'."))
    scheduler = _scheduler(factory, runner)
    await scheduler._handle_lineage_change(_changed(await _revision(factory, 2)))
    task_id = await scheduler._fire_schedule("schedule-1")

    runner.outcome = PrecheckIdle("Nothing due.")
    for seed in (3, 4):
        await scheduler._handle_lineage_change(_changed(await _revision(factory, seed)))
    # The task is still running: nothing fires and nothing is skipped.
    assert await scheduler._fire_schedule("schedule-1") is None
    _, fires, _ = await _state(factory)
    assert [fire.status for fire in fires] == ["dispatched"]
    assert len(runner.calls) == 1

    async with factory() as session:
        task = await session.get(Task, task_id)
        task.status = "completed"
        await session.commit()
    await scheduler._handle_task_terminal_event(
        Event(type=EventType.TASK_COMPLETED, data={"task_id": task_id})
    )
    await scheduler._fire_schedule("schedule-1")
    _, fires, _ = await _state(factory)

    assert len(runner.calls) == 2
    assert sorted(fire.status for fire in fires) == ["dispatched", "idle"]
    assert await _pending(factory) is None


@pytest.mark.asyncio
async def test_a_regular_fire_during_a_task_becomes_one_check_after_it(db: Any) -> None:
    engine, factory = await _setup(db, idle_checks=0)
    async with factory() as session:
        await create_task(
            session,
            task_id="task-running",
            created_by=OWNER,
            agent_id="agent-1",
            title="Journal",
            source_type="scheduler",
            source_ref="schedule-1",
            status="running",
        )
        await session.commit()
    runner = _Runner(PrecheckIdle("Nothing due."))
    scheduler = _scheduler(factory, runner)

    await scheduler._fire_schedule("schedule-1")
    _, fires, _ = await _state(factory)

    assert [fire.status for fire in fires] == ["skipped"]
    assert runner.calls == []
    assert await _pending(factory) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome_kind", ["idle", "work"])
async def test_a_wake_time_earlier_than_the_next_occurrence_is_the_next_fire(
    db: Any, outcome_kind: str
) -> None:
    # Its next occurrence is next New Year, well after the wake time.
    engine, factory = await _setup(db, schedule_type="cron", cron_expr=YEARLY)
    wake = (datetime.now(UTC) + timedelta(minutes=10)).replace(microsecond=0)
    outcome = (
        PrecheckIdle("Nothing due.", wake)
        if outcome_kind == "idle"
        else PrecheckWork(_work_state(), "Work for step 'act'.", wake)
    )
    await _scheduler(factory, _Runner(outcome))._fire_schedule("schedule-1")
    schedule, _, _ = await _state(factory)

    assert schedule.next_fire_at.replace(tzinfo=UTC) == wake


@pytest.mark.asyncio
async def test_a_reclaim_keeps_the_saved_wake_time_and_newer_requests(db: Any) -> None:
    engine, factory = await _trigger_setup(db, schedule_type="cron", cron_expr=YEARLY)
    async with factory() as session:
        await update_schedule(session, "schedule-1", next_fire_at=FIRE_AT)
        await session.commit()
    wake = (datetime.now(UTC) + timedelta(minutes=10)).replace(microsecond=0)
    runner = _Runner(PrecheckWork(_work_state(), "Work for step 'act'.", wake))
    scheduler = _scheduler(factory, runner)
    # The controller stops right after the precheck saved its outcome.
    scheduler._task_queue.fail_next = asyncio.CancelledError()  # noqa: SLF001
    with pytest.raises(asyncio.CancelledError):
        await scheduler._fire_schedule("schedule-1")
    # A change after the check read the journal.
    await scheduler._handle_lineage_change(_changed(await _revision(factory, 2)))

    await scheduler._fire_schedule("schedule-1")
    schedule, fires, tasks = await _state(factory)

    assert len(runner.calls) == 1 and len(tasks) == 1
    assert [fire.status for fire in fires] == ["dispatched"]
    assert schedule.next_fire_at.replace(tzinfo=UTC) == wake
    # The saved outcome did not read that change: it is still to be checked.
    assert schedule.recheck_requested_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schedule_type", "wake_offset", "expected"),
    [
        # A wake time that already passed is ignored: back to the hourly occurrence.
        ("cron", timedelta(minutes=-5), "occurrence"),
        # A trigger schedule without a wake time waits for its triggers.
        ("trigger", None, None),
        ("trigger", timedelta(minutes=20), "wake"),
    ],
)
async def test_without_a_future_wake_time_the_schedule_keeps_its_own_cadence(
    db: Any, schedule_type: str, wake_offset: timedelta | None, expected: str | None
) -> None:
    timing = {"cron_expr": "0 * * * *"} if schedule_type == "cron" else {}
    engine, factory = await _trigger_setup(
        db, schedule_type=schedule_type, next_fire_at=FIRE_AT, **timing
    )
    wake = (
        (datetime.now(UTC) + wake_offset).replace(microsecond=0)
        if wake_offset is not None
        else None
    )
    await _scheduler(factory, _Runner(PrecheckIdle("Nothing due.", wake)))._fire_schedule(
        "schedule-1"
    )
    schedule, _, _ = await _state(factory)

    next_fire = (
        schedule.next_fire_at.replace(tzinfo=UTC) if schedule.next_fire_at is not None else None
    )
    if expected is None:
        assert next_fire is None
    elif expected == "wake":
        assert next_fire == wake
    else:
        assert next_fire is not None and next_fire.minute == 0 and next_fire > datetime.now(UTC)


@pytest.mark.asyncio
async def test_a_trigger_schedule_waits_without_a_request(db: Any) -> None:
    engine, factory = await _trigger_setup(db, schedule_type="trigger")
    async with factory() as session:
        await update_schedule(session, "schedule-1", next_fire_at=None)
        await session.commit()
    runner = _Runner(PrecheckIdle("Nothing due."))

    assert await _scheduler(factory, runner)._fire_schedule("schedule-1") is None
    _, fires, _ = await _state(factory)

    assert runner.calls == [] and fires == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held_by",
    [
        # Converted to a one-shot after a change requested a check.
        {"schedule_type": "one_shot", "trigger_lineages": None},
        # Retrying a failed check later; changes must not hurry the retry.
        {"consecutive_check_errors": 1},
    ],
    ids=["one_shot", "check_backoff"],
)
async def test_a_pending_request_waits_for_the_scheduled_fire(
    db: Any, held_by: dict[str, Any]
) -> None:
    engine, factory = await _trigger_setup(db, schedule_type="cron", cron_expr=YEARLY)
    scheduled = (datetime.now(UTC) + timedelta(minutes=30)).replace(microsecond=0)
    if "schedule_type" in held_by:
        held_by = {**held_by, "cron_expr": None, "one_shot_at": scheduled}
    async with factory() as session:
        await update_schedule(
            session,
            "schedule-1",
            next_fire_at=scheduled,
            recheck_requested_at=datetime.now(UTC),
            **held_by,
        )
        await session.commit()
    runner = _Runner(PrecheckIdle("Nothing due."))
    scheduler = _scheduler(factory, runner)

    async with factory() as session:
        due = await list_due_schedules(session, datetime.now(UTC))
    assert await scheduler._fire_schedule("schedule-1") is None
    schedule, fires, _ = await _state(factory)

    assert due == [] and runner.calls == [] and fires == []
    assert schedule.next_fire_at.replace(tzinfo=UTC) == scheduled


@pytest.mark.asyncio
async def test_a_conversion_to_a_one_shot_during_promotion_keeps_its_time(
    db: Any, monkeypatch: Any
) -> None:
    if db.dialect.name == "sqlite":
        pytest.skip("SQLite serializes the writers; the race needs concurrent transactions")
    from cognis.store import schedule_fires

    engine, factory = await _trigger_setup(db, schedule_type="cron", cron_expr=YEARLY)
    planned = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0)
    one_shot_at = (datetime.now(UTC) + timedelta(minutes=30)).replace(microsecond=0)
    async with factory() as session:
        await update_schedule(
            session, "schedule-1", next_fire_at=planned, recheck_requested_at=datetime.now(UTC)
        )
        await session.commit()
    active_task_count = schedule_fires._active_task_count
    edits: list[str] = []

    async def converted_meanwhile(session: Any, schedule_id: str) -> int:
        if edits:
            return await active_task_count(session, schedule_id)
        edits.append(schedule_id)
        # The owner's edit commits after the scheduler read the schedule.
        async with factory() as edit:
            await update_schedule(
                edit,
                schedule_id,
                schedule_type="one_shot",
                cron_expr=None,
                one_shot_at=one_shot_at,
                trigger_lineages=None,
                next_fire_at=one_shot_at,
            )
            await edit.commit()
        return await active_task_count(session, schedule_id)

    monkeypatch.setattr(schedule_fires, "_active_task_count", converted_meanwhile)
    runner = _Runner(PrecheckIdle("Nothing due."))

    assert await _scheduler(factory, runner)._fire_schedule("schedule-1") is None
    schedule, fires, _ = await _state(factory)

    assert runner.calls == [] and fires == []
    assert schedule.next_fire_at.replace(tzinfo=UTC) == one_shot_at


@pytest.mark.asyncio
async def test_a_conversion_read_before_a_promotion_still_writes_its_time(db: Any) -> None:
    if db.dialect.name == "sqlite":
        pytest.skip("SQLite serializes the writers; the race needs concurrent transactions")
    engine, factory = await _trigger_setup(db, schedule_type="cron", cron_expr=YEARLY)
    occurrence = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0)
    async with factory() as session:
        await update_schedule(session, "schedule-1", next_fire_at=occurrence)
        await session.commit()

    async with factory() as edit:
        # The owner's edit reads the schedule ...
        existing = await edit.get(Schedule, "schedule-1")
        assert existing is not None
        # ... a requested check moves its next fire to now ...
        async with factory() as scheduler_session:
            await update_schedule(scheduler_session, "schedule-1", next_fire_at=datetime.now(UTC))
            await scheduler_session.commit()
        # ... and the edit makes it a one-shot at the occurrence it read.
        await update_schedule(
            edit,
            "schedule-1",
            schedule_type="one_shot",
            cron_expr=None,
            one_shot_at=occurrence,
            trigger_lineages=None,
            next_fire_at=occurrence,
        )
        await edit.commit()
    schedule, _, _ = await _state(factory)

    assert schedule.schedule_type == "one_shot"
    assert schedule.next_fire_at.replace(tzinfo=UTC) == occurrence


@pytest.mark.asyncio
async def test_trigger_lineages_need_a_precheck_and_a_readable_lineage(db: Any) -> None:
    engine, factory = await _trigger_setup(db)
    stranger = "art_" + "c" * 32
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id=stranger,
            namespace="artifacts",
            object_id=stranger,
            filename="private.duckdb",
            owner_email="someone@example.com",
            owner_agent_id=None,
            purpose="artifact_write",
            kind="file",
            mime_type="application/x-duckdb",
            size_bytes=1,
            status="attached",
            lineage_id=stranger,
        )
        await session.commit()

    async def validate(lineages: Any, *, schedule_type: str = "cron", precheck: bool = True) -> Any:
        async with factory() as session:
            return await validated_trigger_lineages(
                session,
                lineages,
                schedule_type=schedule_type,
                precheck=precheck,
                owner_email=OWNER,
                agent_id="agent-1",
            )

    assert await validate([LINEAGE, LINEAGE]) == [LINEAGE]
    # A later revision's ID names the same document.
    assert await validate([await _revision(factory, 2), LINEAGE]) == [LINEAGE]
    assert await validate([]) is None
    for lineages, kwargs, message in (
        ([LINEAGE], {"precheck": False}, "require precheck"),
        ([LINEAGE], {"schedule_type": "one_shot"}, "one_shot schedules cannot"),
        ([], {"schedule_type": "trigger"}, "need trigger_lineages"),
        (["journal"], {}, "Not an artifact or deliverable lineage"),
        ([stranger], {}, "Lineage not found"),
    ):
        with pytest.raises(ValueError, match=message):
            await validate(lineages, **kwargs)


@pytest.mark.asyncio
async def test_an_agent_clears_triggers_with_an_empty_list(db: Any) -> None:
    from cognis.tools.builtin.schedule import handle_schedule_tool

    engine, factory = await _trigger_setup(db)

    async def update(**arguments: Any) -> Any:
        return await handle_schedule_tool(
            "manage_schedules",
            {"action": "update", "schedule_id": "schedule-1", **arguments},
            session_factory=factory,
            scheduler=None,
            user_email=OWNER,
            agent_id="agent-1",
        )

    refused = await update(precheck=False)
    assert refused.is_error and "require precheck" in refused.output
    cleared = await update(trigger_lineages=[])
    assert not cleared.is_error, cleared.output
    schedule, _, _ = await _state(factory)
    assert (schedule.precheck, schedule.trigger_lineages) == (True, None)

    await update(trigger_lineages=[LINEAGE])
    backed_out = await update(precheck=False, trigger_lineages=[])
    assert not backed_out.is_error, backed_out.output
    schedule, _, _ = await _state(factory)
    assert (schedule.precheck, schedule.trigger_lineages) == (False, None)


@pytest.mark.asyncio
async def test_listed_schedules_show_whether_their_precheck_is_granted(db: Any) -> None:
    from cognis.tools.builtin.schedule import handle_schedule_tool

    engine, factory = await _trigger_setup(db)

    async def call(origin: str | None, **arguments: Any) -> Any:
        result = await handle_schedule_tool(
            "manage_schedules",
            arguments,
            session_factory=factory,
            scheduler=None,
            user_email=OWNER,
            agent_id="agent-1",
            creation_origin=origin,
        )
        assert not result.is_error, result.output
        return result

    async def listed_origin() -> str:
        [row] = json.loads((await call(None, action="list")).output)
        return row["creation_origin"]

    assert await listed_origin() == "owner_delegated"
    # A change from a chat that does not act for the owner bypasses the precheck ...
    await call(None, action="update", schedule_id="schedule-1", precheck=True)
    assert await listed_origin() == "agent_composed"
    # ... and the same update from the owner's chat grants it again.
    await call("owner_delegated", action="update", schedule_id="schedule-1", precheck=True)
    assert await listed_origin() == "owner_delegated"
