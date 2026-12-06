"""Database-authoritative schedule fire identity and reconciliation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.store.coordination import Lease, database_now, database_now_expression
from cognis.store.models import (
    CoordinationLeaseRow,
    Schedule,
    ScheduleCatchupStateRow,
    ScheduleFireRow,
    StepRun,
    Task,
)
from cognis.store.queries import schedule_recheck_ready


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _utc_iso(value: datetime) -> str:
    return _utc_datetime(value).isoformat()


def schedule_fire_id(schedule_id: str, scheduled_fire_at: datetime) -> str:
    normalized = _utc_iso(scheduled_fire_at)
    digest = hashlib.sha256(f"{schedule_id}\0{normalized}".encode()).hexdigest()[:32]
    return f"sfire_{digest}"


async def get_task_schedule_trigger_context(
    session: AsyncSession,
    task_id: str,
) -> dict[str, str] | None:
    """Return immutable trigger metadata for a scheduler-created task."""

    row = (
        await session.execute(
            select(ScheduleFireRow)
            .where(ScheduleFireRow.task_id == task_id)
            .order_by(ScheduleFireRow.created_at.asc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    fire = row[0]
    if fire.schedule_timezone is None:
        raise RuntimeError(
            f"Schedule fire '{fire.fire_id}' has no timezone snapshot; "
            "migration 146 insertion trigger is missing or failed"
        )
    return schedule_trigger_context(
        fire_id=str(fire.fire_id),
        schedule_id=str(fire.schedule_id),
        scheduled_fire_at=fire.scheduled_fire_at,
        timezone=fire.schedule_timezone,
    )


def schedule_trigger_context(
    *, fire_id: str, schedule_id: str, scheduled_fire_at: datetime, timezone: str
) -> dict[str, str]:
    """The ``task.trigger`` workflow context of one schedule fire."""
    return {
        "type": "schedule",
        "fire_id": fire_id,
        "schedule_id": schedule_id,
        "scheduled_fire_at": _utc_iso(scheduled_fire_at),
        "timezone": timezone,
    }


def schedule_task_id(schedule_id: str, scheduled_fire_at: datetime) -> str:
    normalized = _utc_iso(scheduled_fire_at)
    digest = hashlib.sha256(f"task\0{schedule_id}\0{normalized}".encode()).hexdigest()[:32]
    return f"task_sched_{digest}"


def manual_schedule_fire_id(schedule_id: str, scheduled_fire_at: datetime) -> str:
    normalized = _utc_iso(scheduled_fire_at)
    digest = hashlib.sha256(f"manual\0{schedule_id}\0{normalized}".encode()).hexdigest()[:32]
    return f"sfire_manual_{digest}"


def manual_schedule_task_id(schedule_id: str, scheduled_fire_at: datetime) -> str:
    normalized = _utc_iso(scheduled_fire_at)
    digest = hashlib.sha256(f"manual-task\0{schedule_id}\0{normalized}".encode()).hexdigest()[:32]
    return f"task_sched_{digest}"


async def _active_task_count(session: AsyncSession, schedule_id: str) -> int:
    """Tasks of the schedule that count against ``max_concurrent_runs``."""
    return int(
        await session.scalar(
            select(func.count(Task.task_id)).where(
                Task.source_type == "scheduler",
                Task.source_ref == schedule_id,
                Task.status.in_(["queued", "ready", "running", "paused"]),
            )
        )
        or 0
    )


async def _written_by_schedule(session: AsyncSession, revision: str) -> str | None:
    """The schedule whose own precheck or task wrote ``revision``, if any.

    Only agent-authored revisions count; a person's edit inherits the edited
    revision's conversation but is never the schedule's own. A precheck writes
    in the schedule's hidden conversation (context ref = the schedule ID); a
    task step writes in its task's conversation (context ref = the task ID) or,
    for a step deliverable, under its step run.
    """
    from cognis.store.models import ArtifactRecordRow, Conversation, DeliverableRow

    step_run_id: str | None = None
    if revision.startswith("dlv_"):
        deliverable = (
            await session.execute(
                select(
                    DeliverableRow.author_agent_id,
                    DeliverableRow.conversation_id,
                    DeliverableRow.step_run_id,
                ).where(DeliverableRow.deliverable_id == revision)
            )
        ).one_or_none()
        if deliverable is None:
            return None
        author_agent_id, conversation_id, step_run_id = deliverable
    else:
        artifact = (
            await session.execute(
                select(ArtifactRecordRow.author_agent_id, ArtifactRecordRow.conversation_id).where(
                    ArtifactRecordRow.artifact_id == revision
                )
            )
        ).one_or_none()
        if artifact is None:
            return None
        author_agent_id, conversation_id = artifact
    if author_agent_id is None:
        return None
    task_id = None
    if step_run_id is not None:
        task_id = await session.scalar(
            select(StepRun.task_id).where(StepRun.step_run_id == step_run_id)
        )
    elif conversation_id is not None:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is None or conversation.context_type != "task":
            return None
        task_id = conversation.context_ref
    if not task_id:
        return None
    task = await session.get(Task, task_id)
    if task is None:
        # A precheck conversation: its context ref is the schedule itself.
        return task_id
    return task.source_ref if task.source_type == "scheduler" else None


@dataclass(frozen=True)
class ScheduleFireClaim:
    fire_id: str
    schedule_id: str
    scheduled_fire_at: datetime
    task_id: str
    status: str
    should_dispatch: bool
    schedule: Any
    replaced_paused_task_ids: tuple[str, ...] = ()


class ScheduleFireStore:
    """Mutate schedule fire state only while holding its per-schedule lease."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def claim(
        self,
        *,
        schedule_id: str,
        scheduled_fire_at: datetime,
        lease: Lease,
        max_consecutive_errors: int = 5,
    ) -> ScheduleFireClaim | None:
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return None
            # The selection made by a timer is only a hint. Revalidate due time
            # under the lease and row lock, before touching any occurrence.
            due = Schedule.next_fire_at <= database_now_expression(session)
            if session.bind is not None and session.bind.dialect.name == "sqlite":
                due = func.julianday(Schedule.next_fire_at) <= func.julianday("now")
            schedule_stmt = select(Schedule).where(
                Schedule.schedule_id == schedule_id,
                due,
            )
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                schedule_stmt = schedule_stmt.with_for_update()
            schedule = (await session.execute(schedule_stmt)).scalar_one_or_none()
            if (
                schedule is None
                or not schedule.enabled
                or schedule.next_fire_at != scheduled_fire_at
            ):
                await session.rollback()
                return None

            fire_id = schedule_fire_id(schedule_id, scheduled_fire_at)
            task_id = schedule_task_id(schedule_id, scheduled_fire_at)
            now = database_now_expression(session)
            dialect = session.bind.dialect.name if session.bind is not None else ""
            insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
            await session.execute(
                insert(ScheduleFireRow)
                .values(
                    fire_id=fire_id,
                    schedule_id=schedule_id,
                    fire_kind="recurring",
                    scheduled_fire_at=scheduled_fire_at,
                    schedule_timezone=schedule.timezone,
                    task_id=None,
                    status="claimed",
                    attempt_count=0,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        ScheduleFireRow.schedule_id,
                        ScheduleFireRow.fire_kind,
                        ScheduleFireRow.scheduled_fire_at,
                    ]
                )
            )
            fire_stmt = select(ScheduleFireRow).where(
                ScheduleFireRow.fire_id == fire_id,
                ScheduleFireRow.fire_kind == "recurring",
            )
            if dialect == "postgresql":
                fire_stmt = fire_stmt.with_for_update()
            fire = (await session.execute(fire_stmt)).scalar_one_or_none()
            if fire is None:
                await session.rollback()
                return None
            if fire.status in {"dispatched", "skipped", "idle"}:
                await session.commit()
                return ScheduleFireClaim(
                    fire.fire_id,
                    schedule_id,
                    scheduled_fire_at,
                    fire.task_id or task_id,
                    fire.status,
                    False,
                    schedule,
                )

            existing_task = await session.get(Task, task_id)
            if existing_task is not None:
                fire.status = "claimed"
                fire.task_id = task_id
                fire.attempt_count += 1
                fire.last_error = None
                fire.updated_at = datetime.now(UTC)
                await session.commit()
                return ScheduleFireClaim(
                    fire.fire_id,
                    schedule_id,
                    scheduled_fire_at,
                    task_id,
                    "claimed",
                    True,
                    schedule,
                )

            replaced_paused_task_ids: tuple[str, ...] = ()
            if bool(getattr(schedule, "fail_paused_task_on_next_fire", True)):
                paused_tasks = list(
                    (
                        await session.execute(
                            select(Task)
                            .where(
                                Task.source_type == "scheduler",
                                Task.source_ref == schedule_id,
                                Task.status == "paused",
                            )
                            .order_by(Task.created_at.asc(), Task.task_id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                if paused_tasks:
                    reason = "Replaced at the next scheduled firing while still paused."
                    now_value = datetime.now(UTC)
                    paused_ids = [task.task_id for task in paused_tasks]
                    for paused_task in paused_tasks:
                        paused_task.status = "failed"
                        paused_task.completed_at = now_value
                        paused_task.result_summary = reason
                        state = dict(paused_task.workflow_state or {})
                        state["status"] = "failed"
                        state["current_step_status"] = None
                        paused_task.workflow_state = state
                    await session.execute(
                        update(StepRun)
                        .where(
                            StepRun.task_id.in_(paused_ids),
                            StepRun.status.in_(["pending", "running", "evaluating", "paused"]),
                        )
                        .values(status="failed", completed_at=now_value, updated_at=now_value)
                    )
                    await session.execute(
                        update(ScheduleFireRow)
                        .where(
                            ScheduleFireRow.task_id.in_(paused_ids),
                            or_(
                                ScheduleFireRow.last_error.is_(None),
                                ~ScheduleFireRow.last_error.like("terminal:%"),
                            ),
                        )
                        .values(status="failed", last_error="terminal:failed", updated_at=now_value)
                    )
                    errors = int(schedule.consecutive_errors or 0) + len(paused_ids)
                    schedule.consecutive_errors = errors
                    schedule.last_run_status = "failed"
                    schedule.last_terminal_task_id = paused_ids[-1]
                    if errors >= max_consecutive_errors:
                        schedule.enabled = False
                        schedule.next_fire_at = None
                        schedule.disabled_reason = f"auto_consecutive_failures:{errors}"
                    replaced_paused_task_ids = tuple(paused_ids)

            active = await _active_task_count(session, schedule_id)
            if active >= schedule.max_concurrent_runs:
                fire.status = "skipped"
                fire.updated_at = datetime.now(UTC)
                if schedule.precheck and schedule.recheck_requested_at is None:
                    # A precheck schedule checks again once its running task ends.
                    schedule.recheck_requested_at = datetime.now(UTC)
                await session.commit()
                return ScheduleFireClaim(
                    fire.fire_id,
                    schedule_id,
                    scheduled_fire_at,
                    task_id,
                    "skipped",
                    False,
                    schedule,
                    replaced_paused_task_ids,
                )

            fire.status = "claimed"
            fire.attempt_count += 1
            fire.last_error = None
            fire.updated_at = datetime.now(UTC)
            await session.commit()
            return ScheduleFireClaim(
                fire.fire_id,
                schedule_id,
                scheduled_fire_at,
                task_id,
                "claimed",
                True,
                schedule,
                replaced_paused_task_ids,
            )

    async def claim_manual(
        self,
        *,
        schedule_id: str,
        lease: Lease,
    ) -> ScheduleFireClaim | None:
        """Claim an immediate fire without changing the recurring fire state."""
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return None
            dialect = session.bind.dialect.name if session.bind is not None else ""
            schedule_stmt = select(Schedule).where(Schedule.schedule_id == schedule_id)
            if dialect == "postgresql":
                schedule_stmt = schedule_stmt.with_for_update()
            schedule = (await session.execute(schedule_stmt)).scalar_one_or_none()
            recovery_allowed = (
                schedule is not None
                and schedule.schedule_type != "one_shot"
                and str(schedule.disabled_reason or "").startswith("auto_consecutive_failures:")
            )
            if schedule is None or (not schedule.enabled and not recovery_allowed):
                await session.rollback()
                return None

            if schedule.schedule_type == "one_shot" and schedule.next_fire_at is None:
                dispatched_stmt = (
                    select(ScheduleFireRow)
                    .where(
                        ScheduleFireRow.schedule_id == schedule_id,
                        ScheduleFireRow.fire_kind == "manual",
                        ScheduleFireRow.status == "dispatched",
                        ScheduleFireRow.task_id.is_not(None),
                    )
                    .order_by(ScheduleFireRow.dispatched_at.desc())
                    .limit(1)
                )
                dispatched = (await session.execute(dispatched_stmt)).scalar_one_or_none()
                if dispatched is None:
                    await session.rollback()
                    return None
                await session.commit()
                return ScheduleFireClaim(
                    dispatched.fire_id,
                    schedule_id,
                    dispatched.scheduled_fire_at,
                    str(dispatched.task_id),
                    "dispatched",
                    False,
                    schedule,
                )

            pending_stmt = (
                select(ScheduleFireRow)
                .where(
                    ScheduleFireRow.schedule_id == schedule_id,
                    ScheduleFireRow.fire_kind == "manual",
                    ScheduleFireRow.status == "claimed",
                )
                .order_by(ScheduleFireRow.created_at.desc())
                .limit(1)
            )
            if dialect == "postgresql":
                pending_stmt = pending_stmt.with_for_update()
            pending = (await session.execute(pending_stmt)).scalar_one_or_none()
            if pending is not None:
                task_id = pending.task_id or manual_schedule_task_id(
                    schedule_id, pending.scheduled_fire_at
                )
                pending.attempt_count += 1
                pending.last_error = None
                pending.updated_at = database_now_expression(session)
                await session.commit()
                return ScheduleFireClaim(
                    pending.fire_id,
                    schedule_id,
                    pending.scheduled_fire_at,
                    task_id,
                    "claimed",
                    True,
                    schedule,
                )

            scheduled_fire_at = await self._manual_fire_at(
                session,
                schedule_id=schedule_id,
                recurring_fire_at=schedule.next_fire_at,
            )
            fire_id = manual_schedule_fire_id(schedule_id, scheduled_fire_at)
            task_id = manual_schedule_task_id(schedule_id, scheduled_fire_at)
            now = database_now_expression(session)
            fire = ScheduleFireRow(
                fire_id=fire_id,
                schedule_id=schedule_id,
                fire_kind="manual",
                scheduled_fire_at=scheduled_fire_at,
                schedule_timezone=schedule.timezone,
                task_id=None,
                status="claimed",
                attempt_count=0,
                created_at=now,
                updated_at=now,
            )
            session.add(fire)

            active = int(
                await session.scalar(
                    select(func.count(Task.task_id)).where(
                        Task.source_type == "scheduler",
                        Task.source_ref == schedule_id,
                        Task.status.in_(["queued", "ready", "running", "paused"]),
                    )
                )
                or 0
            )
            if active >= schedule.max_concurrent_runs:
                fire.status = "skipped"
                if schedule.schedule_type == "one_shot":
                    if schedule.delete_after_run:
                        await session.delete(schedule)
                    else:
                        schedule.last_fired_at = scheduled_fire_at
                        schedule.next_fire_at = None
                        schedule.last_run_status = "skipped"
                        schedule.updated_at = now
                await session.commit()
                return ScheduleFireClaim(
                    fire_id,
                    schedule_id,
                    scheduled_fire_at,
                    task_id,
                    "skipped",
                    False,
                    schedule,
                )

            fire.attempt_count = 1
            await session.commit()
            return ScheduleFireClaim(
                fire_id,
                schedule_id,
                scheduled_fire_at,
                task_id,
                "claimed",
                True,
                schedule,
            )

    async def is_manual_task(self, task_id: str) -> bool:
        """Return whether a task belongs to a durable manual schedule fire."""
        async with self._session_factory() as session:
            fire_id = await session.scalar(
                select(ScheduleFireRow.fire_id).where(
                    ScheduleFireRow.task_id == task_id,
                    ScheduleFireRow.fire_kind == "manual",
                )
            )
            return fire_id is not None

    async def project_manual_terminal_result(
        self,
        *,
        task_id: str,
        status: str,
        completed_at: datetime,
        max_consecutive_errors: int,
        recovery_next_fire_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Project one manual task result atomically without changing recurring cadence."""
        if status not in {"completed", "failed", "cancelled"}:
            return None
        async with self._session_factory() as session:
            dialect = session.bind.dialect.name if session.bind is not None else ""
            fire_stmt = select(ScheduleFireRow).where(
                ScheduleFireRow.task_id == task_id,
                ScheduleFireRow.fire_kind == "manual",
            )
            if dialect == "postgresql":
                fire_stmt = fire_stmt.with_for_update()
            fire = (await session.execute(fire_stmt)).scalar_one_or_none()
            if fire is None or str(fire.last_error or "").startswith("terminal:"):
                await session.rollback()
                return None

            schedule_stmt = select(Schedule).where(Schedule.schedule_id == fire.schedule_id)
            if dialect == "postgresql":
                schedule_stmt = schedule_stmt.with_for_update()
            schedule = (await session.execute(schedule_stmt)).scalar_one_or_none()
            if schedule is None:
                await session.rollback()
                return None

            fire.status = "dispatched" if status == "completed" else "failed"
            fire.last_error = f"terminal:{status}"
            fire.updated_at = database_now_expression(session)
            schedule.last_fired_at = completed_at
            schedule.last_terminal_task_id = task_id
            disabled = False
            auto_disabled_state = str(schedule.disabled_reason or "").startswith(
                "auto_consecutive_failures:"
            )
            if status == "completed":
                schedule.last_run_status = "success"
                schedule.consecutive_errors = 0
            elif status == "cancelled":
                schedule.last_run_status = "cancelled"
                schedule.consecutive_errors = 0
            else:
                errors = int(schedule.consecutive_errors or 0) + 1
                was_enabled = bool(schedule.enabled)
                auto_disable_eligible = was_enabled or auto_disabled_state
                disabled = errors >= max_consecutive_errors and auto_disable_eligible
                schedule.last_run_status = "failed"
                schedule.consecutive_errors = errors
                if disabled:
                    schedule.enabled = False
                    schedule.next_fire_at = None
                    schedule.disabled_reason = f"auto_consecutive_failures:{errors}"
                    auto_disabled_state = True
                    disabled = was_enabled
            schedule.updated_at = database_now_expression(session)
            await session.commit()
            return {
                "schedule_id": schedule.schedule_id,
                "errors": int(schedule.consecutive_errors or 0),
                "disabled": disabled,
                "auto_disabled": disabled,
                "auto_disabled_state": auto_disabled_state,
                "current_enabled": bool(schedule.enabled),
                "disabled_reason": schedule.disabled_reason,
                "re_enabled": False,
                "created_by": schedule.created_by,
                "agent_id": schedule.agent_id,
                "schedule_name": schedule.name,
            }

    async def project_recurring_terminal_result(
        self,
        *,
        task_id: str,
        status: str,
        next_fire_at: datetime | None,
        max_consecutive_errors: int,
    ) -> dict[str, Any] | None:
        """Project one recurring task result exactly once."""
        if status not in {"completed", "failed", "cancelled"}:
            return None
        async with self._session_factory() as session:
            fire = (
                await session.execute(
                    select(ScheduleFireRow).where(
                        ScheduleFireRow.task_id == task_id,
                        ScheduleFireRow.fire_kind == "recurring",
                    )
                )
            ).scalar_one_or_none()
            if fire is None:
                return None
            dialect = session.bind.dialect.name if session.bind is not None else ""
            schedule_stmt = select(Schedule).where(Schedule.schedule_id == fire.schedule_id)
            if dialect == "postgresql":
                schedule_stmt = schedule_stmt.with_for_update()
            schedule = (await session.execute(schedule_stmt)).scalar_one_or_none()
            if schedule is None:
                return None
            fire_stmt = select(ScheduleFireRow).where(ScheduleFireRow.fire_id == fire.fire_id)
            if dialect == "postgresql":
                fire_stmt = fire_stmt.with_for_update()
            fire = (await session.execute(fire_stmt)).scalar_one()
            if str(fire.last_error or "").startswith("terminal:"):
                await session.rollback()
                return None

            fire.last_error = f"terminal:{status}"
            fire.status = "dispatched" if status in {"completed", "cancelled"} else "failed"
            fire.updated_at = database_now_expression(session)
            newer_fire = await session.scalar(
                select(ScheduleFireRow.fire_id)
                .where(
                    ScheduleFireRow.schedule_id == fire.schedule_id,
                    ScheduleFireRow.fire_kind == "recurring",
                    ScheduleFireRow.scheduled_fire_at > fire.scheduled_fire_at,
                )
                .limit(1)
            )
            previous_status = schedule.last_run_status
            previous_terminal = schedule.last_terminal_task_id
            schedule.last_terminal_task_id = task_id
            disabled = False
            auto_disabled_state = str(schedule.disabled_reason or "").startswith(
                "auto_consecutive_failures:"
            )
            if status == "failed":
                errors = int(schedule.consecutive_errors or 0) + 1
                was_enabled = bool(schedule.enabled)
                auto_disable_eligible = was_enabled or auto_disabled_state
                disabled = errors >= max_consecutive_errors and auto_disable_eligible
                schedule.last_run_status = "failed"
                schedule.consecutive_errors = errors
                if disabled:
                    schedule.enabled = False
                    schedule.next_fire_at = None
                    schedule.disabled_reason = f"auto_consecutive_failures:{errors}"
                    auto_disabled_state = True
                    disabled = was_enabled
                elif schedule.enabled and newer_fire is None:
                    schedule.next_fire_at = next_fire_at
            else:
                errors = 0
                schedule.last_run_status = "success" if status == "completed" else "cancelled"
                schedule.consecutive_errors = 0
                if schedule.enabled:
                    schedule.disabled_reason = None
            if newer_fire is not None and not schedule.disabled_reason:
                schedule.last_run_status = previous_status
                schedule.last_terminal_task_id = previous_terminal
            schedule.updated_at = database_now_expression(session)
            await session.commit()
            return {
                "schedule_id": schedule.schedule_id,
                "errors": errors,
                "disabled": disabled,
                "auto_disabled": disabled,
                "auto_disabled_state": auto_disabled_state,
                "current_enabled": bool(schedule.enabled),
                "disabled_reason": schedule.disabled_reason,
                "created_by": schedule.created_by,
                "agent_id": schedule.agent_id,
                "schedule_name": schedule.name,
            }

    async def link_manual_task(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
    ) -> bool:
        """Persist manual task identity while the reserved task is not runnable."""
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return False
            result = await session.execute(
                update(ScheduleFireRow)
                .where(
                    ScheduleFireRow.fire_id == claim.fire_id,
                    ScheduleFireRow.fire_kind == "manual",
                    ScheduleFireRow.status == "claimed",
                    ScheduleFireRow.task_id.is_(None),
                )
                .values(
                    task_id=claim.task_id,
                    updated_at=database_now_expression(session),
                )
            )
            if not getattr(result, "rowcount", 0):
                linked_task_id = await session.scalar(
                    select(ScheduleFireRow.task_id).where(
                        ScheduleFireRow.fire_id == claim.fire_id,
                        ScheduleFireRow.fire_kind == "manual",
                        ScheduleFireRow.status == "claimed",
                    )
                )
                if linked_task_id != claim.task_id:
                    await session.rollback()
                    return False
            await session.commit()
            return True

    async def mark_dispatched(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
        record_check: bool = False,
    ) -> bool:
        """Link the fire to its task; ``record_check`` also records its precheck outcome.

        The outcome stored on the fire before the task was created (``work`` or
        ``bypassed``) becomes the schedule's last check, and the stored start
        state is dropped now that the task exists.
        """
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return False
            now = database_now_expression(session)
            fire_values: dict[str, Any] = {
                "status": "dispatched",
                "task_id": claim.task_id,
                "dispatched_at": now,
                "updated_at": now,
            }
            stored: dict[str, Any] = {}
            if record_check:
                fire = await session.get(ScheduleFireRow, claim.fire_id)
                stored = dict(fire.precheck or {}) if fire is not None else {}
                if "workflow_state" in stored:
                    fire_values["precheck"] = {
                        key: value for key, value in stored.items() if key != "workflow_state"
                    }
            result = await session.execute(
                update(ScheduleFireRow)
                .where(
                    ScheduleFireRow.fire_id == claim.fire_id,
                    ScheduleFireRow.status == "claimed",
                )
                .values(**fire_values)
            )
            if record_check and bool(getattr(result, "rowcount", 0)):
                outcome = "bypassed" if stored.get("outcome") == "bypassed" else "dispatched"
                summary = str(stored.get("summary") or "Started a task.")
                await session.execute(
                    update(Schedule)
                    .where(Schedule.schedule_id == claim.schedule_id)
                    .values(
                        last_checked_at=now,
                        last_check_outcome=outcome,
                        last_check_summary=summary[:240],
                        consecutive_check_errors=0,
                        idle_checks_since_run=0,
                        updated_at=now,
                    )
                )
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    async def begin_precheck(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
    ) -> dict[str, Any] | None:
        """Return the claimed fire's precheck state, starting a new attempt when one may run.

        A precheck runs again only while nothing it ran may have written. A
        stored work outcome is returned as is, so its task is created without
        running the precheck again. None means the lease or the claim is gone.
        """
        async with self._session_factory() as session:
            fire = await self._locked_claimed_fire(session, claim, lease)
            if fire is None:
                await session.rollback()
                return None
            state = dict(fire.precheck or {})
            if not state.get("outcome") and not state.get("writes_started"):
                state = {"attempt": int(state.get("attempt") or 0) + 1, "writes_started": False}
                fire.precheck = state
                fire.updated_at = datetime.now(UTC)
                # This check reads every change committed before it starts; a
                # later change requests one more. A reclaim that reuses a saved
                # outcome keeps newer requests.
                await session.execute(
                    update(Schedule)
                    .where(Schedule.schedule_id == claim.schedule_id)
                    .values(recheck_requested_at=None)
                )
            await session.commit()
            return state

    async def request_recheck_for_lineage(self, lineage_id: str, revision: str) -> int:
        """Request one precheck from each schedule triggered by a new head of ``lineage_id``.

        A schedule's own precheck or task writing the revision requests
        nothing. Requests coalesce: a schedule has at most one pending check,
        and the fire that claims it covers every change committed before it.
        Returns how many schedules got a new request.
        """
        async with self._session_factory() as session:
            candidates = [
                (schedule_id, lineages)
                for schedule_id, lineages in (
                    await session.execute(
                        select(Schedule.schedule_id, Schedule.trigger_lineages).where(
                            Schedule.enabled.is_(True),
                            Schedule.precheck.is_(True),
                            Schedule.trigger_lineages.is_not(None),
                        )
                    )
                ).all()
                if isinstance(lineages, list) and lineage_id in lineages
            ]
            if not candidates:
                return 0
            writer = await _written_by_schedule(session, revision)
            targets = [schedule_id for schedule_id, _ in candidates if schedule_id != writer]
            if not targets:
                return 0
            result = await session.execute(
                update(Schedule)
                .where(
                    Schedule.schedule_id.in_(targets),
                    Schedule.recheck_requested_at.is_(None),
                )
                .values(recheck_requested_at=database_now_expression(session))
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0)

    async def begin_recheck(self, *, schedule_id: str, lease: Lease) -> bool:
        """Make a requested check of a schedule without a running task due now.

        False while it must wait: a check requested while the schedule's task
        runs waits for the task to end (its terminal event wakes the
        scheduler), then runs once.
        """
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return False
            ready = (
                Schedule.schedule_id == schedule_id,
                Schedule.enabled.is_(True),
                schedule_recheck_ready(),
            )
            observed = (
                await session.execute(select(Schedule.next_fire_at).where(*ready))
            ).one_or_none()
            if observed is None or await _active_task_count(session, schedule_id):
                await session.rollback()
                return False
            now = datetime.now(UTC)
            (next_fire_at,) = observed
            if next_fire_at is None or _utc_datetime(next_fire_at) > now:
                # Conditional on what was read: an edit committed meanwhile (to a
                # one-shot, say) keeps its own next fire.
                moved = await session.execute(
                    update(Schedule)
                    .where(
                        *ready,
                        Schedule.next_fire_at.is_(None)
                        if next_fire_at is None
                        else Schedule.next_fire_at == next_fire_at,
                    )
                    .values(next_fire_at=now)
                )
                if not getattr(moved, "rowcount", 0):
                    await session.rollback()
                    return False
            await session.commit()
            return True

    async def mark_precheck_writes(self, *, claim: ScheduleFireClaim, lease: Lease) -> bool:
        """Record, before the call is sent, that this precheck may write."""
        return await self._update_precheck(claim, lease, writes_started=True)

    async def store_precheck_outcome(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
        outcome: str,
        summary: str,
        workflow_state: dict[str, Any] | None = None,
        next_wake_at: datetime | None = None,
    ) -> bool:
        """Record, before the task is created, why it is created and the state it starts from."""
        values: dict[str, Any] = {"outcome": outcome, "summary": summary}
        if workflow_state is not None:
            values["workflow_state"] = workflow_state
        if next_wake_at is not None:
            values["next_wake_at"] = _utc_iso(next_wake_at)
        return await self._update_precheck(claim, lease, **values)

    async def stored_precheck_wake(self, fire_id: str) -> datetime | None:
        """The wake time a fire's precheck stored with its outcome, if any."""
        async with self._session_factory() as session:
            fire = await session.get(ScheduleFireRow, fire_id)
        wake = (fire.precheck or {}).get("next_wake_at") if fire is not None else None
        return datetime.fromisoformat(wake) if isinstance(wake, str) else None

    async def settle_precheck_idle(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
        summary: str,
        next_fire_at: datetime | None,
    ) -> bool:
        """Settle a fire that found nothing to do and advance its schedule.

        False means the lease, the claim or the occurrence is gone.
        """
        async with self._session_factory() as session:
            fire = await self._locked_claimed_fire(session, claim, lease)
            if fire is None:
                await session.rollback()
                return False
            now = database_now_expression(session)
            fire.status = "idle"
            fire.precheck = {
                **dict(fire.precheck or {}),
                "outcome": "idle",
                "summary": summary,
            }
            fire.updated_at = datetime.now(UTC)
            result = await session.execute(
                update(Schedule)
                .where(
                    Schedule.schedule_id == claim.schedule_id,
                    Schedule.next_fire_at == claim.scheduled_fire_at,
                    Schedule.enabled.is_(True),
                )
                .values(
                    last_fired_at=claim.scheduled_fire_at,
                    next_fire_at=next_fire_at,
                    last_checked_at=now,
                    last_check_outcome="idle",
                    last_check_summary=summary[:240],
                    consecutive_check_errors=0,
                    idle_checks_since_run=Schedule.idle_checks_since_run + 1,
                    updated_at=now,
                )
            )
            if not getattr(result, "rowcount", 0):
                await session.rollback()
                return False
            await session.commit()
            return True

    async def settle_precheck_failed(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
        error: str,
        next_fire_at: datetime | None,
        check_errors: int,
        disabled_reason: str | None,
    ) -> bool:
        """Settle a fire whose precheck failed; the task failure counter is not touched."""
        async with self._session_factory() as session:
            fire = await self._locked_claimed_fire(session, claim, lease)
            if fire is None:
                await session.rollback()
                return False
            now = database_now_expression(session)
            fire.status = "failed"
            fire.last_error = error
            fire.updated_at = datetime.now(UTC)
            values: dict[str, Any] = {
                "last_fired_at": claim.scheduled_fire_at,
                "next_fire_at": next_fire_at,
                "last_checked_at": now,
                "last_check_outcome": "failed",
                "last_check_summary": error[:240],
                "consecutive_check_errors": check_errors,
                "updated_at": now,
            }
            if disabled_reason is not None:
                values.update(enabled=False, disabled_reason=disabled_reason)
            result = await session.execute(
                update(Schedule)
                .where(
                    Schedule.schedule_id == claim.schedule_id,
                    Schedule.next_fire_at == claim.scheduled_fire_at,
                    Schedule.enabled.is_(True),
                )
                .values(**values)
            )
            if not getattr(result, "rowcount", 0):
                await session.rollback()
                return False
            await session.commit()
            return True

    async def prune_unlinked(self, *, older_than: datetime) -> int:
        """Delete settled fires that never created a task; fires with tasks stay."""
        async with self._session_factory() as session:
            result = await session.execute(
                delete(ScheduleFireRow).where(
                    ScheduleFireRow.task_id.is_(None),
                    ScheduleFireRow.status.in_(["idle", "skipped", "failed"]),
                    ScheduleFireRow.updated_at < older_than,
                )
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0)

    async def _update_precheck(self, claim: ScheduleFireClaim, lease: Lease, **values: Any) -> bool:
        async with self._session_factory() as session:
            fire = await self._locked_claimed_fire(session, claim, lease)
            if fire is None:
                await session.rollback()
                return False
            fire.precheck = {**dict(fire.precheck or {}), **values}
            fire.updated_at = datetime.now(UTC)
            await session.commit()
            return True

    async def _locked_claimed_fire(
        self, session: AsyncSession, claim: ScheduleFireClaim, lease: Lease
    ) -> ScheduleFireRow | None:
        if not await self._lock_lease(session, lease):
            return None
        statement = select(ScheduleFireRow).where(
            ScheduleFireRow.fire_id == claim.fire_id,
            ScheduleFireRow.status == "claimed",
        )
        if session.bind is not None and session.bind.dialect.name == "postgresql":
            statement = statement.with_for_update()
        return (await session.execute(statement)).scalar_one_or_none()

    async def settle_manual_dispatched(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
        one_shot_status: str,
    ) -> bool:
        """Settle a manual fire and consume a one-shot schedule atomically."""
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return False
            now = database_now_expression(session)
            result = await session.execute(
                update(ScheduleFireRow)
                .where(
                    ScheduleFireRow.fire_id == claim.fire_id,
                    ScheduleFireRow.status == "claimed",
                )
                .values(
                    status="dispatched",
                    task_id=claim.task_id,
                    dispatched_at=now,
                    updated_at=now,
                )
            )
            fire_error: str | None = None
            if not getattr(result, "rowcount", 0):
                terminal_fire = (
                    await session.execute(
                        select(
                            ScheduleFireRow.task_id,
                            ScheduleFireRow.last_error,
                        ).where(
                            ScheduleFireRow.fire_id == claim.fire_id,
                            ScheduleFireRow.task_id == claim.task_id,
                            ScheduleFireRow.last_error.like("terminal:%"),
                        )
                    )
                ).one_or_none()
                terminal_task_id = terminal_fire[0] if terminal_fire is not None else None
                fire_error = terminal_fire[1] if terminal_fire is not None else None
                if terminal_task_id != claim.task_id:
                    await session.rollback()
                    return False

            schedule_stmt = select(Schedule).where(Schedule.schedule_id == claim.schedule_id)
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                schedule_stmt = schedule_stmt.with_for_update()
            schedule = (await session.execute(schedule_stmt)).scalar_one_or_none()
            if schedule is not None and schedule.schedule_type == "one_shot":
                if schedule.delete_after_run:
                    await session.delete(schedule)
                else:
                    schedule.last_fired_at = claim.scheduled_fire_at
                    schedule.next_fire_at = None
                    if not str(fire_error or "").startswith("terminal:"):
                        schedule.last_run_status = one_shot_status
                    schedule.updated_at = now
            await session.commit()
            return True

    async def mark_failed(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
        error: str,
        next_fire_at: datetime | None,
        consecutive_errors: int,
        disabled_reason: str | None,
    ) -> bool:
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return False
            result = await session.execute(
                update(ScheduleFireRow)
                .where(
                    ScheduleFireRow.fire_id == claim.fire_id,
                    ScheduleFireRow.status == "claimed",
                )
                .values(
                    status="failed",
                    last_error=error,
                    updated_at=database_now_expression(session),
                )
            )
            schedule_values: dict[str, Any] = {
                "last_fired_at": claim.scheduled_fire_at,
                "next_fire_at": next_fire_at,
                "last_run_status": "failed",
                "last_terminal_task_id": None,
                "consecutive_errors": consecutive_errors,
                "disabled_reason": disabled_reason,
                "updated_at": database_now_expression(session),
            }
            if disabled_reason is not None:
                schedule_values["enabled"] = False
            schedule_result = await session.execute(
                update(Schedule)
                .where(
                    Schedule.schedule_id == claim.schedule_id,
                    Schedule.next_fire_at == claim.scheduled_fire_at,
                    Schedule.enabled.is_(True),
                )
                .values(**schedule_values)
            )
            if not getattr(schedule_result, "rowcount", 0):
                await session.rollback()
                return False
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    async def mark_manual_failed(
        self,
        *,
        claim: ScheduleFireClaim,
        lease: Lease,
        error: str,
    ) -> bool:
        """Settle a manual fire failure without changing schedule cadence or health."""
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return False
            result = await session.execute(
                update(ScheduleFireRow)
                .where(
                    ScheduleFireRow.fire_id == claim.fire_id,
                    ScheduleFireRow.status == "claimed",
                )
                .values(
                    status="failed",
                    last_error=error,
                    updated_at=database_now_expression(session),
                )
            )
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    async def advance_schedule(
        self,
        *,
        schedule_id: str,
        scheduled_fire_at: datetime,
        next_fire_at: datetime | None,
        status: str,
        consecutive_errors: int,
        lease: Lease,
    ) -> bool:
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return False
            result = await session.execute(
                update(Schedule)
                .where(
                    Schedule.schedule_id == schedule_id,
                    Schedule.next_fire_at == scheduled_fire_at,
                )
                .values(
                    last_fired_at=scheduled_fire_at,
                    next_fire_at=next_fire_at,
                    last_run_status=status,
                    consecutive_errors=consecutive_errors,
                    updated_at=database_now_expression(session),
                )
            )
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    async def prepare_catchup(
        self,
        *,
        lease: Lease,
        cutoff_at: datetime,
        budget: int,
        start_new: bool = True,
    ) -> tuple[datetime, int] | None:
        """Create a catch-up epoch or continue an interrupted active epoch."""
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return None
            statement = select(ScheduleCatchupStateRow).where(
                ScheduleCatchupStateRow.catchup_id == "startup"
            )
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                statement = statement.with_for_update()
            state = (await session.execute(statement)).scalar_one_or_none()
            if state is None:
                state = ScheduleCatchupStateRow(
                    catchup_id="startup",
                    cutoff_at=cutoff_at,
                    remaining_budget=budget,
                    status="active",
                    updated_at=datetime.now(UTC),
                )
                session.add(state)
            elif state.status == "completed" and start_new:
                state.cutoff_at = cutoff_at
                state.remaining_budget = budget
                state.status = "active"
                state.updated_at = datetime.now(UTC)
            elif state.status == "completed":
                await session.commit()
                return None
            await session.commit()
            return state.cutoff_at, state.remaining_budget

    async def reserve_catchup_fire(
        self,
        *,
        lease: Lease,
    ) -> tuple[datetime, int] | None:
        """Durably consume one cluster catch-up budget slot."""
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return None
            statement = (
                select(ScheduleCatchupStateRow)
                .where(
                    ScheduleCatchupStateRow.catchup_id == "startup",
                    ScheduleCatchupStateRow.status == "active",
                )
                .with_for_update()
            )
            state = (await session.execute(statement)).scalar_one_or_none()
            if state is None or state.remaining_budget <= 0:
                await session.rollback()
                return None
            state.remaining_budget -= 1
            state.updated_at = datetime.now(UTC)
            await session.commit()
            return state.cutoff_at, state.remaining_budget

    async def restore_catchup_fire(self, *, lease: Lease) -> int | None:
        """Return an unused reservation after a contended fire attempt."""
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return None
            statement = (
                select(ScheduleCatchupStateRow)
                .where(
                    ScheduleCatchupStateRow.catchup_id == "startup",
                    ScheduleCatchupStateRow.status == "active",
                )
                .with_for_update()
            )
            state = (await session.execute(statement)).scalar_one_or_none()
            if state is None:
                await session.rollback()
                return None
            state.remaining_budget += 1
            state.updated_at = datetime.now(UTC)
            await session.commit()
            return state.remaining_budget

    async def complete_catchup(self, *, lease: Lease) -> bool:
        async with self._session_factory() as session:
            if not await self._lock_lease(session, lease):
                await session.rollback()
                return False
            result = await session.execute(
                update(ScheduleCatchupStateRow)
                .where(
                    ScheduleCatchupStateRow.catchup_id == "startup",
                    ScheduleCatchupStateRow.status == "active",
                )
                .values(
                    status="completed",
                    updated_at=database_now_expression(session),
                )
            )
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    async def catchup_active(self) -> bool:
        async with self._session_factory() as session:
            status = await session.scalar(
                select(ScheduleCatchupStateRow.status).where(
                    ScheduleCatchupStateRow.catchup_id == "startup"
                )
            )
            return status == "active"

    async def _lock_lease(self, session: AsyncSession, lease: Lease) -> bool:
        now = database_now_expression(session)
        statement: Any = (
            select(CoordinationLeaseRow)
            .where(
                CoordinationLeaseRow.resource_key == lease.resource_key,
                CoordinationLeaseRow.owner_id == lease.owner_id,
                CoordinationLeaseRow.fencing_token == lease.fencing_token,
                CoordinationLeaseRow.lease_expires_at > now,
            )
            .with_for_update()
        )
        return (await session.execute(statement)).scalar_one_or_none() is not None

    @staticmethod
    async def _manual_fire_at(
        session: AsyncSession,
        *,
        schedule_id: str,
        recurring_fire_at: datetime | None,
    ) -> datetime:
        """Create a UTC manual identity outside the recurring timestamp namespace."""
        candidate = await database_now(session)
        if candidate.microsecond == 0:
            candidate += timedelta(microseconds=1)
        collision_times = {
            _utc_datetime(value)
            for value in (
                await session.scalars(
                    select(ScheduleFireRow.scheduled_fire_at).where(
                        ScheduleFireRow.schedule_id == schedule_id
                    )
                )
            ).all()
        }
        candidate = _utc_datetime(candidate)
        if recurring_fire_at is not None:
            collision_times.add(_utc_datetime(recurring_fire_at))
        while candidate in collision_times:
            candidate += timedelta(microseconds=1)
        return candidate
