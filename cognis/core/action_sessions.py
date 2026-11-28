"""Deterministic step sessions shared across runs of published deliverable actions.

Consecutive deterministic steps of one task attempt already share a step
session. Runs of published deliverable actions extend that across runs: all
runs triggered by one identity (a user email or a share guest session) on one
deliverable lineage use one hidden conversation and one Cognis/Intaris session,
so a run does not create and declare a new session.

A coordination lease keyed by (lineage, triggering identity) names the task
that uses the key's session; runs of one key therefore use it one after
another. The hold does not expire; holder liveness is the holder's task state,
and a holder that is gone or terminal is taken over.

Whether a session may be continued is decided from durable state only, and
independently of step order: every task with a step run in the session, other
than the caller, must have completed. A completed task can no longer be
cancelled or resumed in place (a revision starts a new attempt, a rerun a new
task), so nothing uses or completes the session afterwards. A session that a
failed, cancelled, missing or unfinished task ever used is never continued,
whatever happened to the hold, including after a restart; the caller starts a
fresh conversation. A failed task can be retried with its step context and
then resumes its own step session without the key. Inputs of different
identities never share a session.

The session rotates to a successor in the same conversation after an idle gap
or a bounded number of step runs. Each call keeps its own declaration, events
and step run; earlier runs stay auditable through their step runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.models.session import ConversationModel, SessionModel
from cognis.store.coordination import DatabaseLeaseStore, Lease
from cognis.store.models import CoordinationLeaseRow, DeliverableActionRun, StepRun, Task

SHARED_SESSION_FLAG = "deliverable_action_session"
# Holder liveness is its task state, never the lease clock.
_HOLD_SECONDS = 10 * 365 * 24 * 3600.0
IDLE_ROTATION = timedelta(hours=24)
MAX_STEP_RUNS_PER_SESSION = 200
_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "cancelled"})
_RECENT_RUNS = 20


@dataclass(frozen=True, slots=True)
class ActionSessionKey:
    """One triggering identity on one deliverable lineage."""

    lineage_id: str
    triggered_by: str

    @property
    def resource_key(self) -> str:
        return f"deliverable-action-session:{self.lineage_id}:{self.triggered_by}"


_SETTLED_TASK_STATUSES = frozenset({"completed"})


@dataclass(frozen=True, slots=True)
class SharedSession:
    """The latest session of a key, how many step runs used it, and its users."""

    conversation: ConversationModel
    session: SessionModel
    step_runs: int
    # Every task with a step run in the session, with its status (None: gone).
    users: dict[str, str | None]

    def continuable_by(self, task_id: str) -> bool:
        """Whether ``task_id`` may continue this session (or its conversation)."""
        return all(
            status in _SETTLED_TASK_STATUSES
            for user, status in self.users.items()
            if user != task_id
        )


async def action_session_key(
    session_factory: async_sessionmaker[AsyncSession], task: Any
) -> ActionSessionKey | None:
    """Key of a deliverable action task, from its own action run."""
    if getattr(task, "source_type", None) != "deliverable_action" or not task.source_ref:
        return None
    async with session_factory() as db:
        run = await db.get(DeliverableActionRun, task.source_ref)
    if run is None or run.task_id != task.task_id:
        return None
    return ActionSessionKey(lineage_id=run.lineage_id, triggered_by=run.triggered_by)


HoldOutcome = Literal["acquired", "busy"]


async def acquire(
    session_factory: async_sessionmaker[AsyncSession], key: ActionSessionKey, task_id: str
) -> HoldOutcome:
    """Hold the key for ``task_id``; re-entrant for the same task.

    ``busy``: a live task holds it. Holding the key does not make the key's
    latest session continuable; see ``SharedSession.continuable_by``.
    """
    stale: Lease | None = None
    async with session_factory() as db:
        row = await db.get(CoordinationLeaseRow, key.resource_key)
        # A released hold has no row; a remaining row names a holder whatever
        # its lease clock says.
        if row is not None and row.owner_id != task_id:
            holder_task = await db.get(Task, row.owner_id)
            if holder_task is not None and holder_task.status not in _TERMINAL_TASK_STATUSES:
                return "busy"
            stale = Lease(row.resource_key, row.owner_id, row.fencing_token, row.lease_expires_at)
    store = DatabaseLeaseStore(session_factory)
    if stale is not None:
        # Expires only the observed holder tuple; a concurrent winner keeps it.
        await store.release(stale)
    if not await store.acquire(key.resource_key, task_id, ttl_seconds=_HOLD_SECONDS):
        return "busy"
    return "acquired"


async def holder(
    session_factory: async_sessionmaker[AsyncSession], key: ActionSessionKey
) -> str | None:
    """Task id currently holding the key, if any."""
    async with session_factory() as db:
        row = await db.get(CoordinationLeaseRow, key.resource_key)
    return row.owner_id if row is not None else None


async def release(
    session_factory: async_sessionmaker[AsyncSession], key: ActionSessionKey, task_id: str
) -> None:
    """Release the key if ``task_id`` holds it."""
    async with session_factory() as db:
        await db.execute(
            delete(CoordinationLeaseRow).where(
                CoordinationLeaseRow.resource_key == key.resource_key,
                CoordinationLeaseRow.owner_id == task_id,
            )
        )
        await db.commit()


async def shared_sessions(
    session_factory: async_sessionmaker[AsyncSession], session_ids: list[str]
) -> set[str]:
    """The sessions among ``session_ids`` that belong to an action key."""
    from cognis.core.session import _to_conversation_model
    from cognis.store.queries import get_conversation, get_session_row

    shared: set[str] = set()
    async with session_factory() as db:
        for session_id in session_ids:
            session_row = await get_session_row(db, session_id)
            conversation_row = (
                await get_conversation(db, session_row.conversation_id)
                if session_row is not None
                else None
            )
            if (
                conversation_row is not None
                and _to_conversation_model(conversation_row).context.platform_data.get(
                    SHARED_SESSION_FLAG
                )
                is True
            ):
                shared.add(session_id)
    return shared


async def latest_shared_session(
    session_factory: async_sessionmaker[AsyncSession], key: ActionSessionKey
) -> SharedSession | None:
    """The session most recently used by the key's shared conversation, if any."""
    from cognis.core.session import _to_conversation_model, _to_session_model
    from cognis.store.queries import get_conversation, get_session_row

    async with session_factory() as db:
        task_ids = list(
            await db.scalars(
                select(DeliverableActionRun.task_id)
                .where(
                    DeliverableActionRun.lineage_id == key.lineage_id,
                    DeliverableActionRun.triggered_by == key.triggered_by,
                    DeliverableActionRun.task_id.is_not(None),
                )
                .order_by(DeliverableActionRun.created_at.desc())
                .limit(_RECENT_RUNS)
            )
        )
        if not task_ids:
            return None
        session_ids = [
            session_id
            for session_id in dict.fromkeys(
                await db.scalars(
                    select(StepRun.session_id)
                    .where(
                        StepRun.task_id.in_(task_ids),
                        StepRun.step_type == "tool_call",
                        StepRun.session_id.is_not(None),
                    )
                    .order_by(StepRun.started_at.desc())
                )
            )
            if session_id is not None
        ]
        for session_id in session_ids:
            session_row = await get_session_row(db, session_id)
            conversation_row = (
                await get_conversation(db, session_row.conversation_id)
                if session_row is not None
                else None
            )
            if session_row is None or conversation_row is None:
                continue
            conversation = _to_conversation_model(conversation_row)
            if conversation.context.platform_data.get(SHARED_SESSION_FLAG) is not True:
                continue
            step_runs = await db.scalar(
                select(func.count()).select_from(StepRun).where(StepRun.session_id == session_id)
            )
            # Any task's step runs count, not only this key's recent runs.
            users = {
                task_id: status
                for task_id, status in (
                    await db.execute(
                        select(StepRun.task_id, Task.status)
                        .outerjoin(Task, Task.task_id == StepRun.task_id)
                        .where(StepRun.session_id == session_id)
                        .distinct()
                    )
                ).all()
            }
            return SharedSession(
                conversation, _to_session_model(session_row), int(step_runs or 0), users
            )
    return None


def needs_rotation(shared: SharedSession, *, now: datetime | None = None) -> bool:
    """Whether the key should continue in a successor session."""
    session = shared.session
    if shared.step_runs >= MAX_STEP_RUNS_PER_SESSION:
        return True
    last_used = session.idle_since if session.status == "idle" else session.updated_at
    if last_used is None:
        return False
    if last_used.tzinfo is None:
        last_used = last_used.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - last_used >= IDLE_ROTATION
