"""Schedule evaluator — creates Tasks when schedules fire.

The Scheduler is a task factory that runs a timer loop, evaluates
cron/interval/one-shot schedules, and creates Tasks via TaskQueue.submit()
when they become due.  It is started alongside the TaskQueue during app
startup and stopped before it during shutdown.

Schedules can set an explicit completion delivery family (default or direct)
and optionally allow silent completion when the agent finishes with nothing
user-actionable to report.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, cast
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy.exc import IntegrityError

from cognis.core.cluster_signals import ClusterSignalKind
from cognis.core.content_access import system_reads
from cognis.core.events import Event, EventBus, EventType
from cognis.core.schedule_precheck import (
    PrecheckError,
    PrecheckIdle,
    PrecheckRunner,
)
from cognis.core.workflow_management import (
    delete_materialized_workflow,
    get_attached_skill_workflow_source,
    materialize_skill_workflow,
)
from cognis.core.workflow_registry import WorkflowRegistry
from cognis.core.workflow_step_scope import GRANTING_ORIGINS
from cognis.logging import get_logger
from cognis.models.task import TaskDelivery, TaskModel, TaskStatus
from cognis.models.workflow import CompletionDeliveryPolicy, WorkflowState
from cognis.store.coordination import DatabaseLeaseStore, database_now
from cognis.store.queries import (
    count_active_tasks_for_schedule,
    delete_schedule,
    get_agent,
    get_schedule,
    get_task,
    list_due_schedules,
    list_schedules,
    list_step_runs_for_task,
    update_schedule,
    update_schedule_fire_state,
)
from cognis.store.schedule_fires import (
    ScheduleFireStore,
    schedule_fire_id,
    schedule_trigger_context,
)

logger = get_logger(__name__)

# Backoff schedule for consecutive errors (seconds).
_BACKOFF_SCHEDULE = [30, 60, 300, 900, 3600]

# Maximum sleep between timer ticks (seconds).  Prevents drift from
# long sleeps when the next fire is far in the future.
_MAX_SLEEP_SECONDS = 60

# Default settings (overridden by DB settings).
_DEFAULT_MAX_MISSED_ON_STARTUP = 5
_DEFAULT_MISSED_STAGGER_SECONDS = 5
_DEFAULT_MAX_CONSECUTIVE_ERRORS = 5

# Fires that never created a task are kept this long.
_UNLINKED_FIRE_RETENTION = timedelta(days=14)
_FIRE_RETENTION_INTERVAL_SECONDS = 3600.0
# Shutdown waits this long for prechecks to stop after cancellation.
_PRECHECK_STOP_SECONDS = 5.0


@dataclass(frozen=True)
class _PrecheckDispatch:
    """A precheck fire creates its task: from the seeded state, or bypassed without one."""

    workflow_state: WorkflowState | None
    next_wake_at: datetime | None = None


def _safe_schedule_error(value: object) -> str:
    """Return a bounded single-line schedule error without traceback content."""
    text = str(value or "Scheduled run failed").splitlines()[0].strip()
    for marker in ("api_key=", "password=", "secret=", "token=", "authorization:"):
        index = text.lower().find(marker)
        if index >= 0:
            text = f"{text[:index]}{marker}[redacted]"
    return text[:240] or "Scheduled run failed"


class Scheduler:
    """Cron/interval/one-shot schedule evaluator.

    Creates Tasks via ``TaskQueue.submit()`` when schedules become due.
    """

    def __init__(
        self,
        session_factory: Any,
        task_queue: Any,
        event_bus: EventBus,
        *,
        max_missed_on_startup: int = _DEFAULT_MAX_MISSED_ON_STARTUP,
        missed_stagger_seconds: int = _DEFAULT_MISSED_STAGGER_SECONDS,
        max_consecutive_errors: int = _DEFAULT_MAX_CONSECUTIVE_ERRORS,
        controller_owner_id: str = "simple-controller",
        notification_service: Any | None = None,
        precheck_runner: PrecheckRunner | None = None,
        workflow_registry: WorkflowRegistry | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._task_queue = task_queue
        self._event_bus = event_bus
        self._wake_event = asyncio.Event()
        self._wake_generation = 0
        self._pass_generation = 0
        self._stop_event = asyncio.Event()
        self._timer_task: asyncio.Task[None] | None = None
        self._running = False

        # Configurable limits
        self._max_missed_on_startup = max_missed_on_startup
        self._missed_stagger_seconds = missed_stagger_seconds
        self._max_consecutive_errors = max_consecutive_errors
        self._controller_owner_id = controller_owner_id
        self._notification_service = notification_service
        self._lease_store = DatabaseLeaseStore(session_factory)
        self._fire_store = ScheduleFireStore(session_factory)
        self._manual_triggers: dict[str, asyncio.Task[str | None]] = {}
        self._precheck_runner = precheck_runner
        self._workflow_registry = workflow_registry
        # Precheck fires run apart from the timer, one per schedule, so a long
        # executor check never delays other schedules.
        self._precheck_fires: dict[str, asyncio.Task[str | None]] = {}
        # Running precheck fires that advanced their schedule: the timer wakes
        # once they end (the timer skips a schedule while its fire runs).
        self._advanced_precheck_fires: set[str] = set()
        self._next_fire_retention = 0.0
        event_bus.subscribe(EventType.TASK_COMPLETED, self._handle_task_terminal_event)
        event_bus.subscribe(EventType.TASK_FAILED, self._handle_task_terminal_event)
        event_bus.subscribe(EventType.TASK_CANCELLED, self._handle_task_terminal_event)
        event_bus.subscribe(EventType.SCHEDULE_ERROR, self._handle_schedule_action_event)
        event_bus.subscribe(EventType.SCHEDULE_DISABLED, self._handle_schedule_action_event)
        # Only the committing controller requests a revision's check, so a
        # database outage must not unsubscribe it for good.
        event_bus.subscribe(
            EventType.CLUSTER_SCOPE_INVALIDATED, self._handle_lineage_change, resilient=True
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Initialise next_fire_at for all schedules, catch up missed, start timer."""
        if self._running:
            return
        self._running = True
        self._stop_event.clear()

        try:
            if self._notification_service is not None:
                await self._notification_service.reconcile_schedule_actions()
            await self._initialise_next_fire_times()
            await self._catch_up_missed()
        except Exception:
            # Gracefully handle missing columns (migration not yet applied).
            # The scheduler will still start and work once the migration runs.
            logger.warning(
                "Scheduler startup initialisation failed (migration pending?); "
                "continuing with empty schedule cache",
                exc_info=True,
            )
        self._timer_task = asyncio.create_task(self._timer_loop(), name="scheduler-timer")
        logger.info("Scheduler started")

    async def stop(self) -> None:
        """Signal the timer loop to stop and wait for it to finish."""
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        self._wake_event.set()  # unblock any sleep
        if self._timer_task is not None:
            try:
                await asyncio.wait_for(self._timer_task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                self._timer_task.cancel()
            self._timer_task = None
        fires = list(self._precheck_fires.values())
        for fire in fires:
            # An interrupted precheck is reclaimed later; see begin_precheck.
            fire.cancel()
        if fires:
            await asyncio.wait(fires, timeout=_PRECHECK_STOP_SECONDS)
        logger.info("Scheduler stopped")

    def wake(self) -> None:
        """Signal the timer loop to re-evaluate immediately."""
        self._wake_generation += 1
        self._wake_event.set()

    # ------------------------------------------------------------------
    # Timer loop
    # ------------------------------------------------------------------

    async def _timer_loop(self) -> None:
        """Main loop: sleep until next due schedule, fire, repeat."""
        while not self._stop_event.is_set():
            self._pass_generation = self._wake_generation
            try:
                await self._tick()
            except Exception:
                logger.exception("Scheduler tick error")
                # Avoid tight error loop
                await self._interruptible_sleep(5.0)

    async def _tick(self) -> None:
        """Single timer tick: fire due schedules, then sleep."""
        if hasattr(self, "_fire_store") and await self._fire_store.catchup_active():
            await self._catch_up_missed(resume_only=True)
            return
        now = datetime.now(UTC)

        async with self._db_session() as db:
            due = await list_due_schedules(db, now)

        for sched_row in due:
            if self._stop_event.is_set():
                break
            if sched_row.precheck:
                self._start_precheck_fire(sched_row.schedule_id, sched_row.next_fire_at)
                continue
            await self._fire_schedule(
                sched_row.schedule_id, expected_fire_at=sched_row.next_fire_at
            )
        await self._prune_unlinked_fires()

        # Compute sleep duration
        sleep_seconds = await self._seconds_until_next()
        sleep_seconds = min(sleep_seconds, _MAX_SLEEP_SECONDS)
        sleep_seconds = max(sleep_seconds, 1.0)

        await self._interruptible_sleep(sleep_seconds)

    async def _seconds_until_next(self) -> float:
        """Return seconds until the next enabled schedule fires."""
        async with self._db_session() as db:
            from sqlalchemy import select as sa_select

            from cognis.store.models import Schedule

            stmt = (
                sa_select(Schedule.next_fire_at)
                .where(
                    Schedule.enabled.is_(True),
                    Schedule.next_fire_at.isnot(None),
                    # A running precheck fire that advances the schedule wakes
                    # the timer when it ends.
                    Schedule.schedule_id.notin_(list(self._precheck_fires)),
                )
                .order_by(Schedule.next_fire_at)
                .limit(1)
            )
            result = await db.execute(stmt)
            row = result.scalar_one_or_none()

        if row is None:
            return _MAX_SLEEP_SECONDS
        if row.tzinfo is None:
            # SQLite returns stored UTC times without a zone.
            row = row.replace(tzinfo=UTC)

        delta = (row - datetime.now(UTC)).total_seconds()
        return float(max(delta, 0.0))

    def _start_precheck_fire(self, schedule_id: str, expected_fire_at: datetime | None) -> None:
        """Run a precheck schedule's fire apart from the timer, one at a time per schedule."""
        if schedule_id in self._precheck_fires:
            return
        fire = asyncio.create_task(
            self._fire_schedule(schedule_id, expected_fire_at=expected_fire_at),
            name=f"schedule-precheck-fire:{schedule_id}",
        )
        self._precheck_fires[schedule_id] = fire

        # A fire that advanced the schedule wakes the timer for its next fire;
        # waking it on every end would spin while another replica holds the
        # schedule's lease.
        def finished(task: asyncio.Task[str | None]) -> None:
            if self._precheck_fires.get(schedule_id) is task:
                self._precheck_fires.pop(schedule_id, None)
            if schedule_id in self._advanced_precheck_fires:
                self._advanced_precheck_fires.discard(schedule_id)
                self.wake()
            if not task.cancelled() and task.exception() is not None:
                logger.error(
                    "Schedule %s precheck fire failed",
                    schedule_id,
                    exc_info=task.exception(),
                )

        fire.add_done_callback(finished)

    def _schedule_advanced(self, schedule_id: str) -> None:
        """Wake the timer for a settled fire's next fire, once its running fire ends."""
        if schedule_id in self._precheck_fires:
            self._advanced_precheck_fires.add(schedule_id)
        else:
            self.wake()

    async def _handle_lineage_change(self, event: Event) -> None:
        """Request a precheck from schedules triggered by a new head of a lineage.

        Only the controller that committed the revision requests it, so a
        revision requests one check however many controllers hear of it; the
        others pick the request up on their next tick. A controller stopping
        between the commit and this delivery loses the request (lineage events
        are best effort); the schedule's own cadence covers it.
        """
        if (
            event.data.get("kind") != ClusterSignalKind.LINEAGE_CHANGED
            or event.data.get("committed_here") is not True
        ):
            return
        scope = event.data.get("scope")
        lineage_id = scope.get("lineage_id") if isinstance(scope, dict) else None
        revision = event.data.get("revision")
        if not isinstance(lineage_id, str) or not isinstance(revision, str):
            return
        if revision == "deleted":
            return
        if await self._fire_store.request_recheck_for_lineage(lineage_id, revision):
            self.wake()

    async def _prune_unlinked_fires(self) -> None:
        """Delete old fires without a task, at most once per interval on this replica."""
        now = time.monotonic()
        if now < self._next_fire_retention:
            return
        self._next_fire_retention = now + _FIRE_RETENTION_INTERVAL_SECONDS
        deleted = await self._fire_store.prune_unlinked(
            older_than=datetime.now(UTC) - _UNLINKED_FIRE_RETENTION
        )
        if deleted:
            logger.info("Deleted %d schedule fires without a task", deleted)

    async def _interruptible_sleep(self, seconds: float) -> None:
        """Sleep for *seconds*, but wake early if signalled or stopped."""
        if self._stop_event.is_set() or self._wake_generation != self._pass_generation:
            return
        self._wake_event.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake_event.wait(), timeout=seconds)

    # ------------------------------------------------------------------
    # Fire logic
    # ------------------------------------------------------------------

    async def trigger_now(self, schedule_id: str) -> str | None:
        """Run a schedule immediately without consuming its recurring occurrence."""
        active = self._manual_triggers.get(schedule_id)
        if active is not None:
            return await asyncio.shield(active)
        trigger = asyncio.create_task(
            self._trigger_now_owned(schedule_id),
            name=f"schedule-manual-trigger:{schedule_id}",
        )
        self._manual_triggers[schedule_id] = trigger
        try:
            return await asyncio.shield(trigger)
        finally:
            if self._manual_triggers.get(schedule_id) is trigger:
                self._manual_triggers.pop(schedule_id, None)

    async def _trigger_now_owned(self, schedule_id: str) -> str | None:
        """Own one coalesced manual trigger for this controller."""
        lease = await self._lease_store.acquire(
            f"schedule:{schedule_id}",
            self._controller_owner_id,
            ttl_seconds=60,
        )
        if lease is None:
            return None
        lease_lost = asyncio.Event()
        renew_task = asyncio.create_task(
            self._renew_fire_lease(lease, lease_lost),
            name=f"schedule-manual-fire-renew:{schedule_id}",
        )
        dispatched = False
        try:
            claim = await self._fire_store.claim_manual(
                schedule_id=schedule_id,
                lease=lease,
            )
            if claim is None:
                return None
            sched = claim.schedule
            if claim.status == "skipped":
                return None
            if claim.status == "dispatched":
                await self._activate_manual_task(claim.task_id)
                return claim.task_id

            existing = None
            async with self._db_session() as db:
                existing = await get_task(db, claim.task_id)
            if existing is None:
                if lease_lost.is_set():
                    return None
                try:
                    task = await self._dispatch_claimed_fire(
                        sched,
                        claim.scheduled_fire_at,
                        claim.task_id,
                        status="draft",
                    )
                except IntegrityError:
                    async with self._db_session() as db:
                        task = await get_task(db, claim.task_id)
                    if task is None:
                        raise
            else:
                task = existing
            if not await self._fire_store.link_manual_task(claim=claim, lease=lease):
                return None
            reconcile = getattr(self._task_queue, "reconcile_submitted", None)
            if reconcile is not None:
                reconciled = await reconcile(claim.task_id)
                if reconciled is not None:
                    task = reconciled

            task_status = getattr(task, "status", None)
            if getattr(task_status, "value", task_status) == "draft":
                task = await self._activate_manual_task(claim.task_id)
            if not await self._fire_store.settle_manual_dispatched(
                claim=claim,
                lease=lease,
                one_shot_status="success",
            ):
                return None
            dispatched = True
            await self._event_bus.publish(
                Event(
                    type=EventType.SCHEDULE_FIRED,
                    data={"schedule_id": schedule_id, "task_id": claim.task_id},
                )
            )
            return claim.task_id
        except Exception as exc:
            if "claim" in locals() and claim is not None and not dispatched:
                async with self._db_session() as db:
                    durable_task = await get_task(db, claim.task_id)
                if durable_task is None:
                    await self._fire_store.mark_manual_failed(
                        claim=claim,
                        lease=lease,
                        error=f"{type(exc).__name__}: {exc}",
                    )
            logger.exception("Schedule %s manual fire failed", schedule_id)
            return None
        finally:
            renew_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renew_task
            await self._lease_store.release(lease)

    async def _activate_manual_task(self, task_id: str) -> Any:
        async with self._db_session() as db:
            task = await get_task(db, task_id)
        if task is None:
            raise RuntimeError(f"Reserved manual task {task_id} does not exist")
        task_status = getattr(task, "status", None)
        if getattr(task_status, "value", task_status) != "draft":
            return task
        submit_existing = getattr(self._task_queue, "submit_existing", None)
        if submit_existing is None:
            raise RuntimeError("Task queue cannot activate a reserved manual task")
        return await submit_existing(task_id)

    async def _fire_schedule(
        self, schedule_id: str, *, expected_fire_at: datetime | None = None
    ) -> str | None:
        """Claim, dispatch, and settle one durable logical schedule fire."""
        if not hasattr(self, "_lease_store"):
            return await self._fire_schedule_uncoordinated(schedule_id)

        lease = await self._lease_store.acquire(
            f"schedule:{schedule_id}",
            self._controller_owner_id,
            ttl_seconds=60,
        )
        if lease is None:
            return None
        async with self._db_session() as db:
            sched = await get_schedule(db, schedule_id)
        if sched is None or not sched.enabled:
            await self._lease_store.release(lease)
            return None
        scheduled_fire_at = sched.next_fire_at
        if expected_fire_at is not None and (
            scheduled_fire_at is None
            or scheduled_fire_at.replace(tzinfo=scheduled_fire_at.tzinfo or UTC)
            != expected_fire_at.replace(tzinfo=expected_fire_at.tzinfo or UTC)
        ):
            await self._lease_store.release(lease)
            return None
        if getattr(sched, "precheck", False) and (
            scheduled_fire_at is None
            or scheduled_fire_at.replace(tzinfo=scheduled_fire_at.tzinfo or UTC) > datetime.now(UTC)
        ):
            # Not due by time: only a requested check fires it, once no task runs.
            if sched.recheck_requested_at is None or not await self._fire_store.begin_recheck(
                schedule_id=schedule_id, lease=lease
            ):
                await self._lease_store.release(lease)
                return None
            async with self._db_session() as db:
                sched = await get_schedule(db, schedule_id)
            if sched is None or sched.next_fire_at is None:
                await self._lease_store.release(lease)
                return None
            scheduled_fire_at = sched.next_fire_at
        if scheduled_fire_at is None:
            scheduled_fire_at = datetime.now(UTC)
            async with self._db_session() as db:
                updated = await update_schedule(
                    db,
                    schedule_id,
                    next_fire_at=scheduled_fire_at,
                )
                await db.commit()
            if updated is None or not updated.enabled:
                await self._lease_store.release(lease)
                return None
            async with self._db_session() as db:
                sched = await get_schedule(db, schedule_id)
            if sched is None or sched.next_fire_at is None:
                await self._lease_store.release(lease)
                return None
            scheduled_fire_at = sched.next_fire_at
        lease_lost = asyncio.Event()
        renew_task = asyncio.create_task(
            self._renew_fire_lease(lease, lease_lost),
            name=f"schedule-fire-renew:{schedule_id}",
        )
        dispatched = False
        try:
            claim = await self._fire_store.claim(
                schedule_id=schedule_id,
                scheduled_fire_at=scheduled_fire_at,
                lease=lease,
                max_consecutive_errors=self._max_consecutive_errors,
            )
            if claim is None:
                return None
            sched = claim.schedule
            for replaced_task_id in claim.replaced_paused_task_ids:
                await self._event_bus.publish(
                    Event(
                        type=EventType.TASK_FAILED,
                        data={
                            "task_id": replaced_task_id,
                            "reason": "Replaced at the next scheduled firing while still paused.",
                            "suppress_schedule_retry": True,
                        },
                    )
                )
            if claim.replaced_paused_task_ids:
                disabled_reason = str(sched.disabled_reason or "")
                auto_disabled = disabled_reason.startswith("auto_consecutive_failures:")
                await self._event_bus.publish(
                    Event(
                        type=(
                            EventType.SCHEDULE_DISABLED
                            if auto_disabled
                            else EventType.SCHEDULE_ERROR
                        ),
                        data={
                            "schedule_id": schedule_id,
                            "consecutive_errors": int(sched.consecutive_errors or 0),
                            "created_by": sched.created_by,
                            "agent_id": sched.agent_id,
                            "schedule_name": sched.name,
                            "task_id": claim.replaced_paused_task_ids[-1],
                            "error": ("Replaced at the next scheduled firing while still paused."),
                            **({"reason": disabled_reason} if auto_disabled else {}),
                        },
                    )
                )
            if claim.replaced_paused_task_ids:
                async with self._db_session() as db:
                    current_schedule = await get_schedule(db, schedule_id)
                if current_schedule is None or not current_schedule.enabled:
                    return None
            if claim.status == "skipped":
                await self._advance_claimed_fire(
                    sched,
                    scheduled_fire_at,
                    status="skipped",
                    lease=lease,
                )
                return None
            if claim.status == "idle":
                # Settled together with its schedule advance.
                return None
            if not claim.should_dispatch:
                await self._advance_claimed_fire(
                    sched,
                    scheduled_fire_at,
                    status="success",
                    lease=lease,
                )
                return claim.task_id if claim.status == "dispatched" else None

            existing = None
            async with self._db_session() as db:
                existing = await get_task(db, claim.task_id)
            precheck: _PrecheckDispatch | None = None
            if existing is None and sched.precheck:
                precheck = await self._run_fire_precheck(sched, claim, lease, lease_lost)
                if precheck is None:
                    return None
            if existing is None:
                if lease_lost.is_set():
                    return None
                try:
                    task = await self._dispatch_claimed_fire(
                        sched,
                        scheduled_fire_at,
                        claim.task_id,
                        workflow_state=precheck.workflow_state if precheck is not None else None,
                    )
                except IntegrityError:
                    async with self._db_session() as db:
                        task = await get_task(db, claim.task_id)
                    if task is None:
                        raise
            else:
                task = existing
            reconcile = getattr(self._task_queue, "reconcile_submitted", None)
            if reconcile is not None:
                reconciled = await reconcile(claim.task_id)
                if reconciled is not None:
                    task = reconciled

            if not await self._fire_store.mark_dispatched(
                claim=claim, lease=lease, record_check=bool(sched.precheck)
            ):
                return None
            dispatched = True
            await self._advance_claimed_fire(
                sched,
                scheduled_fire_at,
                status="success",
                lease=lease,
                wake=precheck.next_wake_at if precheck is not None else None,
            )
            await self._event_bus.publish(
                Event(
                    type=EventType.SCHEDULE_FIRED,
                    data={"schedule_id": schedule_id, "task_id": claim.task_id},
                )
            )
            return claim.task_id
        except Exception as exc:
            if "claim" in locals() and claim is not None and not dispatched:
                errors = int(sched.consecutive_errors or 0) + 1
                disabled = errors >= self._max_consecutive_errors
                backoff = self._compute_backoff_delay(errors)
                failure_reason = f"auto_consecutive_failures:{errors}" if disabled else None
                settled = await self._fire_store.mark_failed(
                    claim=claim,
                    lease=lease,
                    error=f"{type(exc).__name__}: {exc}",
                    next_fire_at=(
                        None if disabled else datetime.now(UTC) + timedelta(seconds=backoff)
                    ),
                    consecutive_errors=errors,
                    disabled_reason=failure_reason,
                )
                if settled:
                    await self._event_bus.publish(
                        Event(
                            type=(
                                EventType.SCHEDULE_DISABLED
                                if disabled
                                else EventType.SCHEDULE_ERROR
                            ),
                            data={
                                "schedule_id": schedule_id,
                                "consecutive_errors": errors,
                                "next_retry_seconds": backoff,
                                "created_by": sched.created_by,
                                "agent_id": sched.agent_id,
                                "schedule_name": sched.name,
                                "error": f"{type(exc).__name__}: {exc}",
                                **(
                                    {"reason": failure_reason} if failure_reason is not None else {}
                                ),
                            },
                        )
                    )
            logger.exception("Schedule %s durable fire failed", schedule_id)
            return None
        finally:
            renew_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renew_task
            await self._lease_store.release(lease)

    async def _renew_fire_lease(self, lease: Any, lease_lost: asyncio.Event) -> None:
        while True:
            await asyncio.sleep(15)
            try:
                renewed = await self._lease_store.renew(lease, ttl_seconds=60)
            except Exception:
                renewed = None
            if renewed is None:
                lease_lost.set()
                return

    @staticmethod
    def _task_fields(sched: Any) -> dict[str, Any]:
        """Fields of the task a fire of this schedule creates."""
        template: dict[str, Any] = dict(sched.task_template)
        delivery_raw = template.get("delivery")
        session_policy = template.get("session_policy")
        return {
            "created_by": sched.created_by,
            "creation_origin": getattr(sched, "creation_origin", None),
            "agent_id": sched.agent_id,
            "agent_profile_id": getattr(sched, "agent_profile_id", None),
            "title": str(template.get("title", sched.name)),
            "description": str(template.get("description", sched.description or "")),
            "expected_output": template.get("expected_output"),
            "priority": int(template.get("priority", 0)),
            "source_type": "scheduler",
            "source_ref": sched.schedule_id,
            "delivery": (
                TaskDelivery(**delivery_raw)
                if isinstance(delivery_raw, dict)
                else TaskDelivery(mode="preferred_channel")
            ),
            "completion_delivery": CompletionDeliveryPolicy(
                completion_mode_family=getattr(sched, "completion_mode_family", "default"),
                allow_silent_completion=bool(getattr(sched, "allow_silent_completion", False)),
                on_finish_instructions=getattr(sched, "on_finish_instructions", None),
            ),
            "interaction_mode_override": getattr(sched, "interaction_mode_override", None)
            or "none",
            "step_profile_id": getattr(sched, "step_profile_id", None),
            "session_policy": session_policy if isinstance(session_policy, dict) else None,
            "project_id": getattr(sched, "project_id", None),
            "workspace_root": template.get("workspace_root"),
            "working_directory": template.get("working_directory"),
            "vars": template.get("vars") or None,
        }

    async def _dispatch_claimed_fire(
        self,
        sched: Any,
        scheduled_fire_at: datetime,
        task_id: str,
        *,
        status: str = "queued",
        workflow_state: WorkflowState | None = None,
    ) -> Any:
        fields = self._task_fields(sched)
        workflow_id = sched.workflow_id
        created_workflow_id: str | None = None
        if getattr(sched, "skill_id", None):
            async with self._db_session() as db:
                agent_row = await get_agent(db, sched.agent_id)
            if agent_row is None:
                raise ValueError(f"Agent '{sched.agent_id}' not found for schedule")
            await get_attached_skill_workflow_source(
                session_factory=self._db_session,
                owner_email=sched.created_by,
                agent=agent_row,
                skill_id=str(sched.skill_id),
            )
            created_workflow = await materialize_skill_workflow(
                session_factory=self._db_session,
                owner_email=sched.created_by,
                skill_id=str(sched.skill_id),
                lifecycle="ephemeral",
                composition_source="manual",
                composition_intent=fields["description"] or fields["title"],
            )
            workflow_id = created_workflow.workflow_id
            created_workflow_id = created_workflow.workflow_id

        try:
            return await self._task_queue.submit(
                task_id=task_id,
                **fields,
                workflow_id=workflow_id,
                scheduled_for=scheduled_fire_at,
                status=status,
                workflow_state=workflow_state,
            )
        except BaseException:
            if created_workflow_id is not None:
                async with self._db_session() as db:
                    committed_task = await get_task(db, task_id)
                if committed_task is None:
                    with contextlib.suppress(Exception):
                        await delete_materialized_workflow(
                            session_factory=self._db_session,
                            workflow_id=created_workflow_id,
                        )
            raise

    def _next_fire_after(
        self, sched: Any, scheduled_fire_at: datetime, wake: datetime | None = None
    ) -> datetime | None:
        """Next fire after a fire: the next occurrence or the precheck's wake time, if earlier.

        A precheck checks the present, so missed occurrences collapse into the
        next one. A wake time that is not in the future is ignored. A trigger
        schedule without a wake time waits for its artifact triggers.
        """
        if sched.schedule_type == "one_shot":
            return None
        if not sched.precheck:
            return self._compute_next_fire(sched, scheduled_fire_at)
        if scheduled_fire_at.tzinfo is None:
            scheduled_fire_at = scheduled_fire_at.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        occurrence = self._compute_next_fire(sched, max(scheduled_fire_at, now))
        if wake is None or wake <= now:
            return occurrence
        return wake if occurrence is None else min(occurrence, wake)

    async def _run_fire_precheck(
        self,
        sched: Any,
        claim: Any,
        lease: Any,
        lease_lost: asyncio.Event,
    ) -> _PrecheckDispatch | None:
        """Run a claimed fire's precheck; None when the fire settled without a task."""
        # The fire's own record decides first: a configuration change must not
        # turn a possibly written prefix into a fresh full run of the same fire.
        state = await self._fire_store.begin_precheck(claim=claim, lease=lease)
        if state is None:
            return None
        if state.get("writes_started") and state.get("outcome") != "work":
            await self._settle_precheck_failure(
                sched,
                claim,
                lease,
                PrecheckError(
                    "interrupted",
                    "An interrupted precheck may have written; it is not run again.",
                ),
            )
            return None
        if self._precheck_runner is None or self._workflow_registry is None:
            await self._settle_precheck_failure(
                sched,
                claim,
                lease,
                PrecheckError("precheck_unavailable", "This controller cannot run prechecks."),
            )
            return None
        # The same project-aware lookup the task would use; the engine rechecks
        # the schedule's authority and this definition's digest before each call.
        workflow = (
            await self._workflow_registry.get(
                sched.workflow_id, owner_email=sched.created_by, project_id=sched.project_id
            )
            if sched.workflow_id
            else None
        )
        if state.get("outcome") == "work":
            # The precheck finished before an interruption; its task starts from it,
            # unless its workflow is no longer available to the schedule.
            if workflow is None:
                await self._settle_precheck_failure(
                    sched,
                    claim,
                    lease,
                    PrecheckError("workflow_unavailable", "The workflow is not available."),
                )
                return None
            wake = state.get("next_wake_at")
            return _PrecheckDispatch(
                WorkflowState.model_validate(state["workflow_state"]),
                datetime.fromisoformat(wake) if isinstance(wake, str) else None,
            )
        bypass = self._precheck_bypass_reason(sched) or (
            "The workflow is not available; the task runs in full." if workflow is None else None
        )
        if bypass is not None:
            # Recorded first, so a fire reclaimed after its task exists reports it.
            if not await self._fire_store.store_precheck_outcome(
                claim=claim, lease=lease, outcome="bypassed", summary=bypass
            ):
                return None
            return _PrecheckDispatch(None)
        assert workflow is not None
        fields = self._task_fields(sched)
        task_vars = fields.pop("vars")
        task = TaskModel(
            **{**fields, "session_policy": fields["session_policy"] or {}},
            result_data={"vars": task_vars} if task_vars else None,
            task_id=claim.task_id,
            status=TaskStatus.QUEUED,
            configured_by_agent_id=getattr(sched, "configured_by_agent_id", None),
            workflow_id=sched.workflow_id,
            scheduled_for=claim.scheduled_fire_at,
        )

        async def before_write() -> None:
            if not await self._fire_store.mark_precheck_writes(claim=claim, lease=lease):
                raise RuntimeError("The schedule fire lease was lost before a write.")

        started = time.monotonic()
        try:
            # A precheck is system work: the documents its steps read are not "opened".
            with system_reads():
                outcome = await self._precheck_runner(
                    task=task,
                    workflow=workflow,
                    trigger_context=schedule_trigger_context(
                        fire_id=claim.fire_id,
                        schedule_id=sched.schedule_id,
                        scheduled_fire_at=claim.scheduled_fire_at,
                        timezone=sched.timezone,
                    ),
                    fire_id=claim.fire_id,
                    attempt=int(state["attempt"]),
                    before_write=before_write,
                )
        except PrecheckError as exc:
            await self._settle_precheck_failure(sched, claim, lease, exc)
            return None
        except Exception as exc:
            logger.exception(
                "Schedule %s precheck failed unexpectedly (fire %s)",
                sched.schedule_id,
                claim.fire_id,
            )
            await self._settle_precheck_failure(
                sched, claim, lease, PrecheckError("internal", type(exc).__name__)
            )
            return None
        logger.info(
            "Schedule %s precheck %s in %.1fs (fire %s)",
            sched.schedule_id,
            "idle" if isinstance(outcome, PrecheckIdle) else "found work",
            time.monotonic() - started,
            claim.fire_id,
        )
        if lease_lost.is_set():
            return None
        if isinstance(outcome, PrecheckIdle):
            settled = await self._fire_store.settle_precheck_idle(
                claim=claim,
                lease=lease,
                summary=outcome.summary,
                next_fire_at=self._next_fire_after(
                    sched, claim.scheduled_fire_at, outcome.next_wake_at
                ),
            )
            if settled:
                self._schedule_advanced(sched.schedule_id)
            if settled and sched.delete_after_run and sched.schedule_type == "one_shot":
                async with self._db_session() as db:
                    await delete_schedule(db, sched.schedule_id)
                    await db.commit()
            return None
        if not await self._fire_store.store_precheck_outcome(
            claim=claim,
            lease=lease,
            outcome="work",
            summary=outcome.summary,
            workflow_state=outcome.workflow_state.model_dump(mode="json"),
            next_wake_at=outcome.next_wake_at,
        ):
            return None
        return _PrecheckDispatch(outcome.workflow_state, outcome.next_wake_at)

    @staticmethod
    def _precheck_bypass_reason(sched: Any) -> str | None:
        """Why a precheck schedule's fire creates its task without a precheck, if it does."""
        if sched.creation_origin not in GRANTING_ORIGINS:
            return "Not configured by the owner or the owner's own agent; the task runs in full."
        if not sched.workflow_id or sched.skill_id:
            return "Prechecks need a stored workflow; the task runs in full."
        return None

    async def _settle_precheck_failure(
        self, sched: Any, claim: Any, lease: Any, error: PrecheckError
    ) -> None:
        """Settle a failed precheck: no task, backoff, and auto-disable after repeated errors."""
        errors = int(sched.consecutive_check_errors or 0) + 1
        disabled = errors >= self._max_consecutive_errors
        backoff = self._compute_backoff_delay(errors)
        reason = f"auto_precheck_failures:{errors}" if disabled else None
        message = _safe_schedule_error(f"Precheck failed ({error.code}): {error.message}")
        logger.warning(
            "Schedule %s precheck failed with %s (fire %s, %d consecutive)",
            sched.schedule_id,
            error.code,
            claim.fire_id,
            errors,
        )
        settled = await self._fire_store.settle_precheck_failed(
            claim=claim,
            lease=lease,
            error=message,
            next_fire_at=None if disabled else datetime.now(UTC) + timedelta(seconds=backoff),
            check_errors=errors,
            disabled_reason=reason,
        )
        if not settled:
            return
        self._schedule_advanced(sched.schedule_id)
        await self._event_bus.publish(
            Event(
                type=EventType.SCHEDULE_DISABLED if disabled else EventType.SCHEDULE_ERROR,
                data={
                    "schedule_id": sched.schedule_id,
                    "consecutive_errors": errors,
                    "next_retry_seconds": backoff,
                    "created_by": sched.created_by,
                    "agent_id": sched.agent_id,
                    "schedule_name": sched.name,
                    "error": message,
                    **({"reason": reason} if reason is not None else {}),
                },
            )
        )

    async def _advance_claimed_fire(
        self,
        sched: Any,
        scheduled_fire_at: datetime,
        *,
        status: str,
        lease: Any,
        wake: datetime | None = None,
    ) -> None:
        if wake is None and sched.precheck:
            # A reclaim after the precheck settled keeps the wake time it saved.
            wake = await self._fire_store.stored_precheck_wake(
                schedule_fire_id(sched.schedule_id, scheduled_fire_at)
            )
        next_fire = self._next_fire_after(sched, scheduled_fire_at, wake)
        advanced = await self._fire_store.advance_schedule(
            schedule_id=sched.schedule_id,
            scheduled_fire_at=scheduled_fire_at,
            next_fire_at=next_fire,
            status=status,
            consecutive_errors=sched.consecutive_errors,
            lease=lease,
        )
        if advanced:
            self._schedule_advanced(sched.schedule_id)
        if advanced and sched.delete_after_run and sched.schedule_type == "one_shot":
            async with self._db_session() as db:
                await delete_schedule(db, sched.schedule_id)
                await db.commit()

    async def _fire_schedule_uncoordinated(self, schedule_id: str) -> str | None:
        """Create a task from the schedule template and return its task id."""
        now = datetime.now(UTC)

        async with self._db_session() as db:
            sched = await get_schedule(db, schedule_id)
            if sched is None or not sched.enabled:
                return None

            # Check concurrency limit
            active_count = await count_active_tasks_for_schedule(db, schedule_id)
            if active_count >= sched.max_concurrent_runs:
                logger.info(
                    "Schedule %s skipped: %d/%d active tasks",
                    schedule_id,
                    active_count,
                    sched.max_concurrent_runs,
                )
                next_fire = self._compute_next_fire(sched, now)
                await update_schedule_fire_state(
                    db,
                    schedule_id,
                    last_fired_at=now,
                    next_fire_at=next_fire,
                    last_run_status="skipped",
                    consecutive_errors=sched.consecutive_errors,
                )
                await db.commit()
                return None

        # Create the task (outside the schedule DB session)
        try:
            template: dict[str, Any] = dict(sched.task_template)
            title = template.pop("title", sched.name)
            description = template.pop("description", sched.description or "")
            expected_output = template.pop("expected_output", None)
            priority = template.pop("priority", 0)
            template.pop("workflow_id", None)
            template.pop("skill_id", None)
            workflow_id = sched.workflow_id
            skill_id = getattr(sched, "skill_id", None)
            workspace_root = template.pop("workspace_root", None)
            working_directory = template.pop("working_directory", None)
            session_policy = template.pop("session_policy", None)
            task_vars = template.pop("vars", None) or None
            template.pop("created_by_agent_id", None)
            created_workflow_id: str | None = None
            created_task_id: str | None = None

            if skill_id:
                async with self._db_session() as db:
                    agent_row = await get_agent(db, sched.agent_id)
                if agent_row is None:
                    raise ValueError(f"Agent '{sched.agent_id}' not found for schedule")
                await get_attached_skill_workflow_source(
                    session_factory=self._db_session,
                    owner_email=sched.created_by,
                    agent=agent_row,
                    skill_id=str(skill_id),
                )
                created_workflow = await materialize_skill_workflow(
                    session_factory=self._db_session,
                    owner_email=sched.created_by,
                    skill_id=str(skill_id),
                    lifecycle="ephemeral",
                    composition_source="manual",
                    composition_intent=str(description or title),
                )
                workflow_id = created_workflow.workflow_id
                created_workflow_id = created_workflow.workflow_id

            # Delivery config from template
            delivery_raw = template.pop("delivery", None)
            delivery: TaskDelivery | None = TaskDelivery(mode="preferred_channel")
            if isinstance(delivery_raw, dict):
                delivery = TaskDelivery(**delivery_raw)
            completion_delivery = CompletionDeliveryPolicy(
                completion_mode_family=getattr(sched, "completion_mode_family", "default"),
                allow_silent_completion=bool(getattr(sched, "allow_silent_completion", False)),
                on_finish_instructions=getattr(sched, "on_finish_instructions", None),
            )

            task = await self._task_queue.submit(
                created_by=sched.created_by,
                creation_origin=getattr(sched, "creation_origin", None),
                agent_id=sched.agent_id,
                agent_profile_id=getattr(sched, "agent_profile_id", None),
                title=str(title),
                description=str(description),
                expected_output=expected_output,
                priority=int(priority),
                source_type="scheduler",
                source_ref=schedule_id,
                delivery=delivery,
                completion_delivery=completion_delivery,
                interaction_mode_override=getattr(sched, "interaction_mode_override", None)
                or "none",
                step_profile_id=getattr(sched, "step_profile_id", None),
                session_policy=session_policy if isinstance(session_policy, dict) else None,
                workflow_id=workflow_id,
                project_id=getattr(sched, "project_id", None),
                workspace_root=workspace_root,
                working_directory=working_directory,
                vars=task_vars,
                scheduled_for=now,
            )
            created_task_id = task.task_id

            logger.info(
                "Schedule %s fired -> task %s",
                schedule_id,
                task.task_id,
            )

            async with self._db_session() as db:
                current_task = await get_task(db, task.task_id)
                current_task_status = (
                    str(getattr(current_task, "status", "") or "").lower()
                    if current_task is not None
                    else ""
                )
                if current_task_status not in {"completed", "failed", "cancelled"}:
                    next_fire = self._compute_next_fire(sched, now)
                    await update_schedule_fire_state(
                        db,
                        schedule_id,
                        last_fired_at=now,
                        next_fire_at=next_fire,
                        last_run_status="success",
                        consecutive_errors=sched.consecutive_errors,
                    )
                # Auto-delete one-shot schedules
                if sched.delete_after_run and sched.schedule_type == "one_shot":
                    await delete_schedule(db, schedule_id)
                    logger.info("One-shot schedule %s deleted after fire", schedule_id)
                await db.commit()

            await self._event_bus.publish(
                Event(
                    type=EventType.SCHEDULE_FIRED,
                    data={
                        "schedule_id": schedule_id,
                        "task_id": task.task_id,
                    },
                )
            )
            return str(task.task_id)

        except Exception as exc:
            if created_workflow_id is not None and created_task_id is None:
                with contextlib.suppress(Exception):
                    await delete_materialized_workflow(
                        session_factory=self._db_session,
                        workflow_id=created_workflow_id,
                    )
            logger.exception("Schedule %s fire failed", schedule_id)
            errors = sched.consecutive_errors + 1
            disabled = errors >= self._max_consecutive_errors
            backoff = self._compute_backoff_delay(errors)
            next_fire = now + timedelta(seconds=backoff)

            async with self._db_session() as db:
                await update_schedule_fire_state(
                    db,
                    schedule_id,
                    last_fired_at=now,
                    next_fire_at=next_fire if not disabled else None,
                    last_run_status="failed",
                    consecutive_errors=errors,
                    disabled_reason=(f"auto_consecutive_failures:{errors}" if disabled else None),
                    last_terminal_task_id=None,
                    enabled=False if disabled else None,
                )
                await db.commit()

            if disabled:
                logger.warning(
                    "Schedule %s auto-disabled after %d consecutive errors",
                    schedule_id,
                    errors,
                )
                await self._event_bus.publish(
                    Event(
                        type=EventType.SCHEDULE_DISABLED,
                        data={
                            "schedule_id": schedule_id,
                            "reason": f"auto_consecutive_failures:{errors}",
                            "created_by": sched.created_by,
                            "agent_id": sched.agent_id,
                            "schedule_name": sched.name,
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                )
            else:
                await self._event_bus.publish(
                    Event(
                        type=EventType.SCHEDULE_ERROR,
                        data={
                            "schedule_id": schedule_id,
                            "consecutive_errors": errors,
                            "next_retry_seconds": backoff,
                            "created_by": sched.created_by,
                            "agent_id": sched.agent_id,
                            "schedule_name": sched.name,
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                )
            return None

    async def _handle_task_terminal_event(self, event: Event) -> None:
        """Propagate terminal scheduler-created task status back to the schedule."""

        task_id = event.data.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            return

        async with self._db_session() as db:
            task = await get_task(db, task_id)
            if task is None or task.source_type != "scheduler" or not task.source_ref:
                return
            manual_fire = await self._fire_store.is_manual_task(task_id)
            schedule_id = str(task.source_ref)
            sched = await get_schedule(db, schedule_id)
            if sched is None:
                return
            repeats_effects = str(task.status).lower() == "failed" and _may_repeat_effects(
                await list_step_runs_for_task(db, task_id), task.attempt_number
            )
        if sched.precheck and sched.recheck_requested_at is not None:
            # A check requested while this task ran can run now.
            self.wake()

        fire_at = _task_fire_at(task)
        status = str(getattr(task, "status", "") or "").lower()
        recorded_fire_at = fire_at if isinstance(fire_at, datetime) else datetime.now(UTC)
        if manual_fire:
            projection = await self._fire_store.project_manual_terminal_result(
                task_id=task_id,
                status=status,
                completed_at=recorded_fire_at,
                max_consecutive_errors=self._max_consecutive_errors,
                recovery_next_fire_at=None,
            )
            if projection is not None and status == "completed":
                if projection["auto_disabled_state"]:
                    await self._update_auto_disabled_schedule_action(
                        projection=projection,
                        task_id=task_id,
                        error="Latest run succeeded, but the schedule remains automatically disabled.",
                    )
                else:
                    await self._resolve_schedule_action(
                        projection["schedule_id"],
                        projection["created_by"],
                        "schedule_recovered",
                        task_id=task_id,
                    )
            if (
                projection is not None
                and status == "cancelled"
                and projection["auto_disabled_state"]
            ):
                await self._update_auto_disabled_schedule_action(
                    projection=projection,
                    task_id=task_id,
                    error="Latest run was cancelled, and the schedule remains automatically disabled.",
                )
            if projection is None or status in {"completed", "cancelled"}:
                return
            auto_disabled = bool(projection["auto_disabled"])
            disabled_reason = projection["disabled_reason"]
            if projection["auto_disabled_state"] and not auto_disabled:
                await self._update_auto_disabled_schedule_action(
                    projection=projection,
                    task_id=task_id,
                    error=task.result_summary or f"Task {status}",
                )
                return
            await self._event_bus.publish(
                Event(
                    type=(
                        EventType.SCHEDULE_DISABLED if auto_disabled else EventType.SCHEDULE_ERROR
                    ),
                    data={
                        "schedule_id": projection["schedule_id"],
                        "consecutive_errors": projection["errors"],
                        "task_id": task_id,
                        "created_by": projection["created_by"],
                        "agent_id": projection["agent_id"],
                        "schedule_name": projection["schedule_name"],
                        "error": task.result_summary or f"Task {status}",
                        **({"reason": disabled_reason} if disabled_reason else {}),
                    },
                )
            )
            return
        if status not in {"completed", "failed", "cancelled"}:
            return

        now = datetime.now(UTC)
        errors = int(sched.consecutive_errors or 0) + 1
        disabled = errors >= self._max_consecutive_errors
        backoff = self._compute_backoff_delay(errors)
        next_fire_at = (
            now + timedelta(seconds=backoff)
            if status == "failed"
            and bool(getattr(sched, "retry_failed_tasks", False))
            and not bool(event.data.get("suppress_schedule_retry"))
            and not _failed_by_gate_decision(task)
            and not repeats_effects
            and not disabled
            else sched.next_fire_at
        )
        projection = await self._fire_store.project_recurring_terminal_result(
            task_id=task_id,
            status=status,
            next_fire_at=next_fire_at,
            max_consecutive_errors=self._max_consecutive_errors,
        )
        if projection is not None and status == "completed":
            if projection["auto_disabled_state"]:
                await self._update_auto_disabled_schedule_action(
                    projection=projection,
                    task_id=task_id,
                    error="Latest run succeeded, but the schedule remains automatically disabled.",
                )
            else:
                await self._resolve_schedule_action(
                    projection["schedule_id"],
                    projection["created_by"],
                    "schedule_recovered",
                    task_id=task_id,
                )
        if projection is not None and status == "cancelled" and projection["auto_disabled_state"]:
            await self._update_auto_disabled_schedule_action(
                projection=projection,
                task_id=task_id,
                error="Latest run was cancelled, and the schedule remains automatically disabled.",
            )
        if projection is None or status in {"completed", "cancelled"}:
            return
        auto_disabled = bool(projection["auto_disabled"])
        errors = int(projection["errors"])
        disabled_reason = projection["disabled_reason"]

        if auto_disabled:
            logger.warning(
                "Schedule %s auto-disabled after task %s failed",
                schedule_id,
                task_id,
            )
            await self._event_bus.publish(
                Event(
                    type=EventType.SCHEDULE_DISABLED,
                    data={
                        "schedule_id": schedule_id,
                        "reason": disabled_reason,
                        "created_by": sched.created_by,
                        "agent_id": sched.agent_id,
                        "schedule_name": sched.name,
                        "task_id": task_id,
                        "error": task.result_summary,
                    },
                )
            )
            return
        if projection["auto_disabled_state"]:
            await self._update_auto_disabled_schedule_action(
                projection=projection,
                task_id=task_id,
                error=task.result_summary or "Scheduled task failed",
            )
            return

        await self._event_bus.publish(
            Event(
                type=EventType.SCHEDULE_ERROR,
                data={
                    "schedule_id": schedule_id,
                    "consecutive_errors": errors,
                    "next_retry_seconds": backoff,
                    "created_by": sched.created_by,
                    "agent_id": sched.agent_id,
                    "schedule_name": sched.name,
                    "task_id": task_id,
                    "error": task.result_summary,
                },
            )
        )

    async def _update_auto_disabled_schedule_action(
        self,
        *,
        projection: dict[str, Any],
        task_id: str,
        error: str,
    ) -> None:
        """Update an existing critical incident without another external alert."""
        service = getattr(self, "_notification_service", None)
        if service is None:
            return
        await service.upsert_schedule_action(
            schedule_id=projection["schedule_id"],
            user_email=projection["created_by"],
            agent_id=projection["agent_id"],
            schedule_name=projection["schedule_name"],
            consecutive_errors=int(projection["errors"]),
            error_summary=_safe_schedule_error(error),
            auto_disabled=True,
            task_id=task_id,
        )

    async def _handle_schedule_action_event(self, event: Event) -> None:
        """Project schedule failure events into one owner-scoped notification."""
        service = getattr(self, "_notification_service", None)
        if service is None:
            return
        data = event.data
        required = ("schedule_id", "created_by", "agent_id", "schedule_name")
        if any(not isinstance(data.get(key), str) or not data.get(key) for key in required):
            return
        errors = data.get("consecutive_errors")
        if not isinstance(errors, int):
            reason = str(data.get("reason") or "")
            try:
                errors = int(reason.rsplit(":", 1)[1])
            except (IndexError, ValueError):
                errors = 1
        await service.upsert_schedule_action(
            schedule_id=data["schedule_id"],
            user_email=data["created_by"],
            agent_id=data["agent_id"],
            schedule_name=data["schedule_name"],
            consecutive_errors=errors,
            error_summary=_safe_schedule_error(data.get("error")),
            auto_disabled=event.type == EventType.SCHEDULE_DISABLED,
            task_id=data.get("task_id") if isinstance(data.get("task_id"), str) else None,
        )

    async def _resolve_schedule_action(
        self,
        schedule_id: str,
        user_email: str,
        reason: str,
        *,
        task_id: str,
    ) -> None:
        service = getattr(self, "_notification_service", None)
        if service is not None:
            await service.resolve_schedule_action(
                schedule_id,
                user_email=user_email,
                reason=reason,
                expected_terminal_task_id=task_id,
                require_canonical_success=True,
            )

    # ------------------------------------------------------------------
    # Schedule computation
    # ------------------------------------------------------------------

    def _compute_next_fire(
        self,
        sched: Any,
        after: datetime,
    ) -> datetime | None:
        """Compute the next fire time for a schedule."""
        stype = sched.schedule_type

        if stype == "cron" and sched.cron_expr:
            return self._next_cron(sched.cron_expr, sched.timezone, after)

        if stype == "interval" and sched.interval_seconds:
            return after + timedelta(seconds=sched.interval_seconds)

        if stype == "one_shot":
            # One-shot fires once; if already fired, no next
            if sched.last_fired_at is not None:
                return None
            if sched.one_shot_at and sched.one_shot_at > after:
                return cast(datetime, sched.one_shot_at)
            # Due now or in the past
            return after

        return None

    @staticmethod
    def _next_cron(expr: str, tz_name: str, after: datetime) -> datetime:
        """Compute the next cron fire time in the given timezone."""
        try:
            tz = timezone(timedelta(hours=0)) if tz_name == "UTC" else _resolve_tz(tz_name)
        except Exception:
            tz = timezone(timedelta(hours=0))

        local_after = after.astimezone(tz)
        cron = croniter(expr, local_after)
        next_local: datetime = cron.get_next(datetime)
        return next_local.astimezone(UTC).replace(tzinfo=UTC)

    @staticmethod
    def _compute_backoff_delay(consecutive_errors: int) -> int:
        """Return backoff delay in seconds for the given error count."""
        idx = min(consecutive_errors - 1, len(_BACKOFF_SCHEDULE) - 1)
        return _BACKOFF_SCHEDULE[max(idx, 0)]

    # ------------------------------------------------------------------
    # Startup helpers
    # ------------------------------------------------------------------

    async def _initialise_next_fire_times(self) -> None:
        """Ensure every enabled schedule has a next_fire_at value."""
        now = datetime.now(UTC)
        async with self._db_session() as db:
            schedules = await list_schedules(db, enabled=True)
            for sched in schedules:
                if sched.next_fire_at is not None:
                    continue
                next_fire = self._compute_next_fire(sched, now)
                if next_fire is not None:
                    await update_schedule(db, sched.schedule_id, next_fire_at=next_fire)
            await db.commit()

    async def _catch_up_missed(self, *, resume_only: bool = False) -> None:
        """Fire a bounded missed backlog, then jump recurring schedules forward."""
        catchup_lease = None
        while catchup_lease is None and not self._stop_event.is_set():
            catchup_lease = await self._lease_store.acquire(
                "scheduler:startup-catchup",
                self._controller_owner_id,
                ttl_seconds=60,
            )
            if catchup_lease is None:
                await asyncio.sleep(0.2)
        if catchup_lease is None:
            return
        lease_lost = asyncio.Event()
        renew_task = asyncio.create_task(
            self._renew_fire_lease(catchup_lease, lease_lost),
            name="scheduler-catchup-renew",
        )
        fired = 0
        try:
            async with self._db_session() as db:
                proposed_cutoff = await database_now(db)
            catchup_state = await self._fire_store.prepare_catchup(
                lease=catchup_lease,
                cutoff_at=proposed_cutoff,
                budget=self._max_missed_on_startup,
                start_new=not resume_only,
            )
            if catchup_state is None:
                if await self._fire_store.catchup_active():
                    lease_lost.set()
                else:
                    return
            cutoff, remaining_budget = catchup_state or (proposed_cutoff, 0)
            while remaining_budget > 0 and not lease_lost.is_set():
                async with self._db_session() as db:
                    # Precheck schedules are left to the timer: their next fire
                    # checks the present, which covers every missed occurrence.
                    due = [row for row in await list_due_schedules(db, cutoff) if not row.precheck]
                if not due:
                    break
                for sched_row in due:
                    if remaining_budget <= 0 or lease_lost.is_set():
                        break
                    reservation = await self._fire_store.reserve_catchup_fire(lease=catchup_lease)
                    if reservation is None:
                        lease_lost.set()
                        break
                    cutoff, remaining_budget = reservation
                    original_fire = sched_row.next_fire_at
                    if original_fire is not None and original_fire.tzinfo is None:
                        original_fire = original_fire.replace(tzinfo=UTC)
                    await self._fire_schedule(
                        sched_row.schedule_id, expected_fire_at=sched_row.next_fire_at
                    )
                    async with self._db_session() as db:
                        after_fire = await get_schedule(db, sched_row.schedule_id)
                    next_fire = after_fire.next_fire_at if after_fire is not None else None
                    if next_fire is not None and next_fire.tzinfo is None:
                        next_fire = next_fire.replace(tzinfo=UTC)
                    settled = (
                        after_fire is None or not after_fire.enabled or next_fire != original_fire
                    )
                    if settled:
                        fired += 1
                    else:
                        restored = await self._fire_store.restore_catchup_fire(lease=catchup_lease)
                        if restored is None:
                            lease_lost.set()
                            break
                        remaining_budget = restored
                        await asyncio.sleep(0.2)
                if remaining_budget > 0 and self._missed_stagger_seconds > 0:
                    await asyncio.sleep(self._missed_stagger_seconds)

            if not lease_lost.is_set():
                while not lease_lost.is_set():
                    async with self._db_session() as db:
                        fresh_now = await database_now(db)
                        remaining_due = [
                            row
                            for row in await list_due_schedules(db, fresh_now)
                            if not row.precheck
                        ]
                    pending = False
                    for sched_row in remaining_due:
                        normalized = await self._skip_missed_backlog(
                            sched_row.schedule_id, fresh_now
                        )
                        if normalized is False:
                            pending = True
                    if not pending:
                        if not await self._fire_store.complete_catchup(lease=catchup_lease):
                            lease_lost.set()
                        break
                    await asyncio.sleep(0.2)

            if fired > 0:
                logger.info("Caught up %d missed schedule(s) on startup", fired)
        finally:
            renew_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renew_task
            await self._lease_store.release(catchup_lease)
        if lease_lost.is_set() and not self._stop_event.is_set():
            await self._catch_up_missed(resume_only=True)

    async def _skip_missed_backlog(self, schedule_id: str, now: datetime) -> bool | None:
        """CAS an overdue recurring schedule to its first future occurrence."""
        lease = await self._lease_store.acquire(
            f"schedule:{schedule_id}",
            self._controller_owner_id,
            ttl_seconds=60,
        )
        if lease is None:
            return False
        try:
            async with self._db_session() as db:
                sched = await get_schedule(db, schedule_id)
            current_fire = (
                sched.next_fire_at.replace(tzinfo=UTC)
                if sched is not None
                and sched.next_fire_at is not None
                and sched.next_fire_at.tzinfo is None
                else (sched.next_fire_at if sched is not None else None)
            )
            if (
                sched is None
                or not sched.enabled
                or current_fire is None
                or current_fire > now
                or sched.schedule_type == "one_shot"
            ):
                return None if sched is None or sched.schedule_type == "one_shot" else True
            next_fire = self._compute_next_fire(sched, now)
            advanced = await self._fire_store.advance_schedule(
                schedule_id=schedule_id,
                scheduled_fire_at=current_fire,
                next_fire_at=next_fire,
                status=sched.last_run_status or "skipped",
                consecutive_errors=sched.consecutive_errors,
                lease=lease,
            )
            if advanced:
                return True
            async with self._db_session() as db:
                current = await get_schedule(db, schedule_id)
            if current is None or not current.enabled:
                return True
            current_next = current.next_fire_at
            if current_next is not None and current_next.tzinfo is None:
                current_next = current_next.replace(tzinfo=UTC)
            return bool(current_next is None or current_next > now)
        finally:
            await self._lease_store.release(lease)

    # ------------------------------------------------------------------
    # Dynamic management (called by API routes)
    # ------------------------------------------------------------------

    async def notify_schedule_changed(self, schedule_id: str) -> None:
        """Recompute next_fire_at for a schedule and wake the timer."""
        now = datetime.now(UTC)
        async with self._db_session() as db:
            sched = await get_schedule(db, schedule_id)
            if sched is None:
                self.wake()
                return
            if sched.enabled:
                next_fire = self._compute_next_fire(sched, now)
                await update_schedule(db, schedule_id, next_fire_at=next_fire)
            else:
                await update_schedule(db, schedule_id, next_fire_at=None)
            await db.commit()
        self.wake()

    # ------------------------------------------------------------------
    # DB helper
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def _db_session(self) -> AsyncIterator[Any]:
        """Yield an async DB session."""
        async with self._session_factory() as session:
            yield session


def _task_fire_at(task: Any) -> datetime | None:
    """Return the schedule fire timestamp carried by a scheduler-created task."""

    scheduled_for = getattr(task, "scheduled_for", None)
    if isinstance(scheduled_for, datetime):
        return scheduled_for
    created_at = getattr(task, "created_at", None)
    if isinstance(created_at, datetime):
        return created_at
    return None


def _failed_by_gate_decision(task: Any) -> bool:
    """Return true when the task's current attempt failed through a gate decision.

    A gate resolved as "fail" (by a person or by its timeout) is a decision about
    a paused task, not a transient error, so retrying it only repeats the question.
    """

    state = getattr(task, "workflow_state", None)
    if not isinstance(state, dict):
        return False
    return state.get("gate_failed_attempt") == getattr(task, "attempt_number", None)


def _may_repeat_effects(step_runs: list[Any], attempt_number: int | None) -> bool:
    """Return true when rerunning the failed attempt could repeat external writes.

    A fresh task replays nothing, but it runs a write-capable deterministic step
    again. Once such a step may have dispatched, only a completed step
    (``approved``) without a tool error has an outcome known to be safe to
    repeat. An error, a timeout, a crash while recording, an interrupted run or
    a write program that stopped part way (whatever ``on_error`` or
    ``fail_on_error`` did) may have applied some effects, so it needs
    reconciliation instead of an early automatic retry. The schedule still
    fires at its next regular time.
    """

    return any(
        run.attempt_number == attempt_number
        and isinstance(run.runtime_info, dict)
        and run.runtime_info.get("allow_side_effects") is True
        and run.runtime_info.get("dispatch_started") is not False
        and (run.status != "approved" or run.runtime_info.get("tool_error") is True)
        for run in step_runs
    )


def _task_terminal_event_is_stale(
    task_fire_at: Any,
    schedule_last_fired_at: Any,
) -> bool:
    """Return true when a terminal task event predates the latest schedule fire."""

    if not isinstance(task_fire_at, datetime) or not isinstance(schedule_last_fired_at, datetime):
        return False
    try:
        return task_fire_at < schedule_last_fired_at
    except TypeError:
        return False


def _resolve_tz(name: str) -> timezone | ZoneInfo:
    """Resolve a timezone name while preserving DST-aware IANA semantics."""

    try:
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=0))
