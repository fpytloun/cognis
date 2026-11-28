"""Conversation drivers: timers that start ordinary turns in one conversation.

``/loop`` is the only driver kind. A due loop posts a typed ``LOOP`` follow-up into
its conversation through the turn scheduler's follow-up admission. The turn that
follows is an ordinary turn of that conversation: policy, approvals, executor,
profile, project and channel all come from the conversation. The driver only
decides when to fire next.

Ownership and lifetime:

- ``ConversationDriverService`` owns every ``conversation_drivers`` transition.
- A fire is admitted only while the conversation is idle (no active or queued turn,
  no pending approval, question, credential or auth request). Otherwise it is
  deferred, re-checked on the next conversation state change, and recorded as
  skipped when the next slot passes first. Fires never overlap or queue.
- HA: a per-row CAS claim (``claim_owner``/``claim_expires_at``) serializes the fire
  decision across replicas, and the fire itself is a CAS on ``fire_seq``. The
  follow-up id ``loop:{driver_id}:{fire_seq}`` reuses the follow-up dedupe.
- An iteration ends when the conversation has no active or queued turn after it
  started. Database sessions are released before admission and Intaris writes.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import aliased

from cognis.core.events import Event, EventBus, EventType
from cognis.core.followups import (
    FollowUpMetadata,
    FollowUpMode,
    FollowUpOriginKind,
    FollowUpRelevanceHint,
    FollowUpRequiredAction,
    FollowUpStatus,
    LoopFollowUp,
    format_loop_duration,
    loop_follow_up_id,
    loop_iteration_identity,
)
from cognis.logging import get_logger
from cognis.models.session import SessionEvent
from cognis.store.models import (
    Conversation,
    ConversationDriverRow,
    DirectTurnRequestRow,
    StepRun,
)

logger = get_logger(__name__)

LOOP_KIND = "loop"
MAX_ACTIVE_LOOPS_PER_CONVERSATION = 5
MIN_INTERVAL_SECONDS = 60
MAX_CONSECUTIVE_FAILURES = 3
MAX_PROMPT_CHARS = 8000
DEFAULT_EXPIRY_DAYS = 7
MAX_EXPIRY_DAYS = 30
DEFAULT_SELF_PACED_DELAY_SECONDS = 300
FIVE_MINUTE_TTL_SECONDS = 300
ONE_HOUR_TTL_SECONDS = 3600

CLAIM_TTL_SECONDS = 120
_MAX_SLEEP_SECONDS = 60.0
_JITTER_FRACTION = 0.02
# Intervals up to 10% above a cache TTL are pulled just below it.
_SNAP_WINDOW_FRACTION = 0.1
_SNAP_MARGIN_SECONDS = {FIVE_MINUTE_TTL_SECONDS: 15, ONE_HOUR_TTL_SECONDS: 120}
# An iteration still marked running this long after its start with an idle
# conversation lost its turn (for example a crash before admission).
_STALE_ITERATION_SECONDS = 300
_RECONCILE_INTERVAL_SECONDS = 300
# How long settlement waits for the running replica's outcome report before it
# falls back to the durable turn status.
_OUTCOME_GRACE_SECONDS = 60
_TERMINAL_TURN_STATUSES = frozenset({"completed", "failed", "cancelled", "absorbed", "ambiguous"})
# Expired, its notice not stored yet; posted once the conversation is idle.
_EXPIRED_UNNOTIFIED = "expired_unnotified"
_RACE_RECHECK_SECONDS = 10
_MAX_BACKOFF_SECONDS = 6 * 3600

_ACTIVE = "active"
_STATUSES_LISTED = ("active", "failed")
_BLOCKED_OUTCOMES = frozenset({"deferred_blocked", "skipped_blocked"})
_CANCELLED_CODES = frozenset({"cancelled", "queued_turn_cancelled", "turn_cancelled"})
_UNRECOVERABLE_CODES = frozenset({"executor_configuration_invalid"})

LoopWorkStatus = Literal["waiting", "running", "blocked", "failed"]
_DispatchOutcome = Literal["admitted", "unknown", "rejected", "lost_race", "reserved_elsewhere"]
_Outcome = Literal["completed", "failed", "unrecoverable", "cancelled"]
CacheTtlResolver = Callable[[str], Awaitable[int]]


class LoopError(Exception):
    """A user-correctable loop request failure with a concise message."""

    def __init__(self, message: str, *, code: str = "invalid_loop") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass(frozen=True, slots=True)
class LoopView:
    """Plain loop state for commands and tool results."""

    driver_id: str
    conversation_id: str
    status: str
    trigger: str
    prompt: str
    interval_seconds: int | None
    effective_interval_seconds: int | None
    iterations: int
    max_iterations: int | None
    next_fire_at: datetime | None
    expires_at: datetime
    running: bool
    deferred: bool
    last_outcome: str | None
    last_outcome_reason: str | None


@dataclass(frozen=True, slots=True)
class LoopWorkItem:
    """One active loop as plain data for the Ongoing work drawer."""

    driver_id: str
    conversation_id: str
    # The conversation's current session: a loop belongs to its chat across rotation.
    session_id: str | None
    agent_id: str
    title: str
    status: LoopWorkStatus
    subtitle: str
    next_fire_at: datetime | None
    expires_at: datetime
    last_outcome: str | None
    last_outcome_reason: str | None
    # Controls the owner may apply now; run_now waits while an iteration runs.
    actions: tuple[str, ...]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class LoopTurnScope:
    """The loop iteration a turn belongs to; it gates the loop controller tools."""

    driver_id: str
    trigger: str
    fire_seq: int
    cache_ttl_seconds: int


@dataclass(frozen=True, slots=True)
class LoopCommand:
    """A parsed ``/loop`` command."""

    action: Literal["list", "create", "stop", "run"]
    target: str | None = None
    prompt: str | None = None
    interval_seconds: int | None = None
    expires_in_seconds: int | None = None
    max_iterations: int | None = None


@dataclass(frozen=True, slots=True)
class _Activity:
    state: Literal["idle", "busy", "blocked", "gone"]
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class _TurnOutcome:
    outcome: _Outcome
    reason: str | None

    def encode(self) -> str:
        return f"{self.outcome}:{self.reason}"[:64] if self.reason else self.outcome

    @classmethod
    def decode(cls, value: str) -> _TurnOutcome:
        outcome, _, reason = value.partition(":")
        if outcome not in {"completed", "failed", "unrecoverable", "cancelled"}:
            return cls("failed", value[:64])
        return cls(outcome, reason or None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Pure policy
# ---------------------------------------------------------------------------

_DURATION_PART = re.compile(r"(\d+)([dhms])")
_DURATION = re.compile(r"^(?:\d+[dhms])+$")
_EVERY = re.compile(
    r"\s+every\s+(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)\s*[.!]?$",
    re.IGNORECASE,
)
_LOOP_ID = re.compile(r"^loop_[0-9a-f]{10}$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration_seconds(value: str) -> int | None:
    """Parse ``90s``, ``30m``, ``2h``, ``1d`` or combinations such as ``1h30m``."""
    text = value.strip().lower()
    if not _DURATION.match(text):
        return None
    return sum(int(amount) * _UNIT_SECONDS[unit] for amount, unit in _DURATION_PART.findall(text))


def parse_loop_command(argument: str) -> LoopCommand:
    """Parse the text after ``/loop``.

    ``/loop`` and ``/loop list`` list loops; ``/loop stop [id|all]`` and
    ``/loop run [id]`` act on loops. Otherwise leading ``--for <dur>``,
    ``--max N`` and ``<interval>`` tokens are options, the rest is the prompt,
    and a trailing ``every <n><unit>`` also sets the interval. Without an
    interval the loop is self-paced.
    """
    text = argument.strip()
    tokens = text.split()
    if not tokens or (len(tokens) == 1 and tokens[0].lower() == "list"):
        return LoopCommand(action="list")
    head = tokens[0].lower()
    if head in {"stop", "run"} and len(tokens) <= 2:
        target = tokens[1] if len(tokens) == 2 else None
        if target is None or _LOOP_ID.match(target) or (head == "stop" and target == "all"):
            return LoopCommand(action=head, target=target)  # type: ignore[arg-type]

    interval: int | None = None
    expires_in: int | None = None
    max_iterations: int | None = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--for":
            if index + 1 >= len(tokens):
                raise LoopError("--for needs a duration such as 3d.")
            expires_in = parse_duration_seconds(tokens[index + 1])
            if expires_in is None or expires_in <= 0:
                raise LoopError(f"Invalid --for duration: {tokens[index + 1]}")
            index += 2
            continue
        if token == "--max":
            if index + 1 >= len(tokens) or not tokens[index + 1].isdigit():
                raise LoopError("--max needs a positive number of iterations.")
            max_iterations = int(tokens[index + 1])
            if max_iterations < 1:
                raise LoopError("--max needs a positive number of iterations.")
            index += 2
            continue
        if interval is None and (seconds := parse_duration_seconds(token)) is not None:
            interval = seconds
            index += 1
            continue
        break
    prompt = " ".join(tokens[index:])
    if interval is None and (match := _EVERY.search(prompt)) is not None:
        amount, unit = int(match.group(1)), match.group(2).lower()[0]
        interval = amount * _UNIT_SECONDS[unit]
        prompt = prompt[: match.start()].strip()
    if not prompt:
        raise LoopError("Usage: /loop [interval] [--for 3d] [--max N] <prompt>")
    if interval is not None and interval < MIN_INTERVAL_SECONDS:
        raise LoopError("The minimum loop interval is 1m.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise LoopError(f"The loop prompt is limited to {MAX_PROMPT_CHARS} characters.")
    return LoopCommand(
        action="create",
        prompt=prompt,
        interval_seconds=interval,
        expires_in_seconds=expires_in,
        max_iterations=max_iterations,
    )


def snap_interval_to_cache_ttl(interval_seconds: int, cache_ttl_seconds: int) -> int:
    """Pull an interval just above the prompt-cache TTL to just below it.

    With a 5-minute cache, ``5m`` runs 4m45s after the previous iteration ended;
    with a 1-hour cache, ``1h`` runs after 58m. Intervals farther away stay as set.
    """
    margin = _SNAP_MARGIN_SECONDS.get(cache_ttl_seconds, max(15, cache_ttl_seconds // 30))
    upper = cache_ttl_seconds * (1 + _SNAP_WINDOW_FRACTION)
    if cache_ttl_seconds <= interval_seconds <= upper:
        return cache_ttl_seconds - margin
    return interval_seconds


def failure_backoff_seconds(cadence_seconds: int, consecutive_errors: int) -> int:
    """Exponential retry delay after failed iterations, relative to the loop cadence."""
    base = max(MIN_INTERVAL_SECONDS, cadence_seconds)
    return int(min(_MAX_BACKOFF_SECONDS, base * 2**consecutive_errors))


def classify_turn_error(data: dict[str, Any]) -> tuple[_Outcome, str | None]:
    """Map a TURN_ERROR payload to a loop iteration outcome."""
    code = str(data.get("error_code") or "turn_failed")
    if code in _CANCELLED_CODES:
        return "cancelled", code
    if data.get("recoverable") is False or code in _UNRECOVERABLE_CODES:
        return "unrecoverable", code
    return "failed", code


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _fire_turn_key(row: ConversationDriverRow) -> str:
    """Idempotency key of the direct turn that the current fire admitted."""
    return f"follow-up:{loop_follow_up_id(row.driver_id, int(row.fire_seq))}"


def _cadence_seconds(row: ConversationDriverRow) -> int:
    if row.trigger == "interval":
        return int(row.effective_interval_seconds or row.interval_seconds or MIN_INTERVAL_SECONDS)
    return int(row.interval_seconds or DEFAULT_SELF_PACED_DELAY_SECONDS)


def describe_cadence(view: LoopView | ConversationDriverRow) -> str:
    """Return ``every 30m``, ``every ~4m45s`` (snapped) or ``self-paced``."""
    if view.trigger != "interval" or not view.interval_seconds:
        if view.interval_seconds:
            return f"self-paced · last {format_loop_duration(view.interval_seconds)}"
        return "self-paced"
    effective = view.effective_interval_seconds or view.interval_seconds
    if effective != view.interval_seconds:
        return f"every ~{format_loop_duration(effective)}"
    return f"every {format_loop_duration(effective)}"


def _view(row: ConversationDriverRow) -> LoopView:
    expires_at = _aware(row.expires_at)
    assert expires_at is not None
    return LoopView(
        driver_id=row.driver_id,
        conversation_id=row.conversation_id,
        status=row.status,
        trigger=row.trigger,
        prompt=row.prompt,
        interval_seconds=row.interval_seconds,
        effective_interval_seconds=row.effective_interval_seconds,
        iterations=int(row.iterations or 0),
        max_iterations=row.max_iterations,
        next_fire_at=_aware(row.next_fire_at),
        expires_at=expires_at,
        running=row.iteration_started_at is not None,
        deferred=row.deferred_since is not None,
        last_outcome=row.last_outcome,
        last_outcome_reason=row.last_outcome_reason,
    )


async def list_loop_work_items(db: Any, user_email: str) -> list[LoopWorkItem]:
    """Read the user's active and failed loops as drawer items in session ``db``."""
    result = await db.execute(
        select(ConversationDriverRow, Conversation.active_session_id, Conversation.agent_id)
        .join(
            Conversation,
            Conversation.conversation_id == ConversationDriverRow.conversation_id,
        )
        .where(
            ConversationDriverRow.owner_email == user_email,
            ConversationDriverRow.status.in_(_STATUSES_LISTED),
            Conversation.status != "deleted",
        )
        .order_by(ConversationDriverRow.created_at, ConversationDriverRow.driver_id)
    )
    items: list[LoopWorkItem] = []
    for row, session_id, agent_id in result.all():
        view = _view(row)
        status: LoopWorkStatus
        if view.status == "failed":
            status = "failed"
        elif view.running:
            status = "running"
        elif view.last_outcome in _BLOCKED_OUTCOMES:
            status = "blocked"
        else:
            status = "waiting"
        limit = f"/{view.max_iterations}" if view.max_iterations else ""
        created_at = _aware(row.created_at)
        updated_at = _aware(row.updated_at) or created_at
        assert created_at is not None and updated_at is not None
        items.append(
            LoopWorkItem(
                driver_id=view.driver_id,
                conversation_id=view.conversation_id,
                session_id=session_id,
                agent_id=agent_id,
                title=view.prompt,
                status=status,
                subtitle=f"{describe_cadence(view)} · #{view.iterations}{limit}",
                next_fire_at=view.next_fire_at,
                expires_at=view.expires_at,
                last_outcome=view.last_outcome,
                last_outcome_reason=view.last_outcome_reason,
                actions=("stop",) if status == "running" else ("stop", "run_now"),
                created_at=created_at,
                updated_at=updated_at,
            )
        )
    return items


def _bounded_reason(value: str | None) -> str | None:
    if value is None:
        return None
    text = " ".join(value.split())
    return text[:240] or None


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class ConversationDriverService:
    """Owns loop creation, firing, iteration settlement, and user/agent control."""

    def __init__(
        self,
        *,
        session_factory: Any,
        turn_scheduler: Any,
        event_bus: EventBus,
        providers: Any,
        session_cache: Any,
        owner_id: str,
        cache_ttl_resolver: CacheTtlResolver | None = None,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._turn_scheduler = turn_scheduler
        self._event_bus = event_bus
        self._providers = providers
        self._session_cache = session_cache
        self._owner_id = f"{owner_id}:{uuid.uuid4().hex[:8]}"
        self._cache_ttl_resolver = cache_ttl_resolver
        self._clock = clock or (lambda: datetime.now(UTC))
        self._rng = rng or random.Random()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._timer_task: asyncio.Task[None] | None = None
        self._running = False
        self._watched: set[str] = set()
        self._evaluations: dict[str, asyncio.Task[None]] = {}
        self._rerun: set[str] = set()
        # Loops whose last fire lost the admission race; their re-checks are delayed.
        self._race_rechecks: set[str] = set()
        self._delayed_evaluations: dict[str, asyncio.Task[None]] = {}
        self._last_reconcile: datetime | None = None
        self._subscribed = False

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        """Subscribe to conversation state changes and start the fire timer."""
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        if not self._subscribed:
            self._event_bus.subscribe(EventType.TURN_COMPLETED, self._on_turn_completed)
            self._event_bus.subscribe(EventType.TURN_ERROR, self._on_turn_error)
            self._event_bus.subscribe(EventType.CLUSTER_SCOPE_INVALIDATED, self._on_scope_changed)
            self._event_bus.subscribe(EventType.NOTIFICATION_RESOLVED, self._on_scope_changed)
            self._subscribed = True
        # Iterations that were running before a restart settle on the first pass.
        self._last_reconcile = None
        self._timer_task = asyncio.create_task(self._timer_loop(), name="conversation-drivers")
        logger.info("conversation drivers started")

    async def shutdown(self) -> None:
        """Stop firing; in-flight iterations are ordinary turns and keep running."""
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        self._wake_event.set()
        if self._subscribed:
            self._event_bus.unsubscribe(EventType.TURN_COMPLETED, self._on_turn_completed)
            self._event_bus.unsubscribe(EventType.TURN_ERROR, self._on_turn_error)
            self._event_bus.unsubscribe(EventType.CLUSTER_SCOPE_INVALIDATED, self._on_scope_changed)
            self._event_bus.unsubscribe(EventType.NOTIFICATION_RESOLVED, self._on_scope_changed)
            self._subscribed = False
        tasks = [
            task
            for task in (
                self._timer_task,
                *self._evaluations.values(),
                *self._delayed_evaluations.values(),
            )
            if task
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._timer_task = None
        self._evaluations.clear()
        self._delayed_evaluations.clear()
        logger.info("conversation drivers stopped")

    def wake(self) -> None:
        """Re-evaluate due drivers now."""
        self._wake_event.set()

    # -- user operations -----------------------------------------------------

    async def create_loop(
        self,
        *,
        conversation_id: str,
        owner_email: str,
        prompt: str,
        interval_seconds: int | None,
        expires_in_seconds: int | None = None,
        max_iterations: int | None = None,
    ) -> LoopView:
        """Create a loop whose first iteration starts as soon as the chat is idle."""
        from cognis.store.queries import get_setting_value

        if interval_seconds is not None and interval_seconds < MIN_INTERVAL_SECONDS:
            raise LoopError("The minimum loop interval is 1m.")
        now = self._clock()
        async with self._session_factory() as db:
            conversation = await db.get(Conversation, conversation_id)
            if conversation is None or conversation.status in {"archived", "deleted"}:
                raise LoopError("This conversation is not active.", code="not_found")
            if conversation.user_email != owner_email:
                raise LoopError("Only the conversation owner can start loops.", code="forbidden")
            task_step = await db.scalar(
                select(StepRun.step_run_id)
                .where(StepRun.conversation_id == conversation_id)
                .limit(1)
            )
            if task_step is not None or conversation.context_type == "task":
                raise LoopError("Loops run in chats, not in task conversations.")
            max_days = _positive_int(
                await get_setting_value(db, "loop.max_expiry_days", MAX_EXPIRY_DAYS),
                MAX_EXPIRY_DAYS,
            )
            default_days = _positive_int(
                await get_setting_value(db, "loop.default_expiry_days", DEFAULT_EXPIRY_DAYS),
                DEFAULT_EXPIRY_DAYS,
            )
        max_seconds = max_days * 86400
        if expires_in_seconds is not None and expires_in_seconds > max_seconds:
            raise LoopError(f"--for is limited to {max_days}d (loop.max_expiry_days).")
        lifetime = expires_in_seconds or min(default_days, max_days) * 86400
        effective: int | None = None
        if interval_seconds is not None:
            effective = snap_interval_to_cache_ttl(
                interval_seconds, await self.cache_ttl_seconds(conversation_id)
            )
        row = ConversationDriverRow(
            driver_id=f"loop_{uuid.uuid4().hex[:10]}",
            conversation_id=conversation_id,
            owner_email=owner_email,
            kind=LOOP_KIND,
            trigger="interval" if interval_seconds is not None else "self_paced",
            prompt=prompt,
            interval_seconds=interval_seconds,
            effective_interval_seconds=effective,
            status=_ACTIVE,
            next_fire_at=now,
            fire_seq=0,
            iterations=0,
            consecutive_errors=0,
            max_iterations=max_iterations,
            expires_at=now + timedelta(seconds=lifetime),
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as db:
            await self._lock_conversation(db, conversation_id)
            db.add(row)
            await db.flush()
            await self._assert_active_capacity(db, conversation_id)
            await db.commit()
            await db.refresh(row)
            view = _view(row)
        self._watched.add(conversation_id)
        logger.info(
            "loop created",
            extra={
                "extra_data": {
                    "driver_id": view.driver_id,
                    "conversation_id": conversation_id,
                    "trigger": view.trigger,
                    "interval_seconds": interval_seconds,
                    "effective_interval_seconds": effective,
                }
            },
        )
        self.wake()
        return view

    @staticmethod
    async def _lock_conversation(db: Any, conversation_id: str) -> None:
        # Serializes loop activations per conversation on PostgreSQL. SQLite has one
        # writer, and callers write before they count, so its count is current too.
        await db.execute(
            select(Conversation.conversation_id)
            .where(Conversation.conversation_id == conversation_id)
            .with_for_update()
        )

    @staticmethod
    async def _assert_active_capacity(db: Any, conversation_id: str) -> None:
        """Fail when this transaction's activation exceeds the per-chat loop limit."""
        active = int(
            await db.scalar(
                select(func.count())
                .select_from(ConversationDriverRow)
                .where(
                    ConversationDriverRow.conversation_id == conversation_id,
                    ConversationDriverRow.status == _ACTIVE,
                )
            )
            or 0
        )
        if active > MAX_ACTIVE_LOOPS_PER_CONVERSATION:
            await db.rollback()
            raise LoopError(
                f"This chat already has {MAX_ACTIVE_LOOPS_PER_CONVERSATION} active loops. "
                "Stop one with /loop stop <id> first.",
                code="limit",
            )

    async def list_loops(self, conversation_id: str, owner_email: str) -> list[LoopView]:
        """Return this conversation's active and failed loops."""
        async with self._session_factory() as db:
            rows = (
                await db.scalars(
                    select(ConversationDriverRow)
                    .where(
                        ConversationDriverRow.conversation_id == conversation_id,
                        ConversationDriverRow.owner_email == owner_email,
                        ConversationDriverRow.status.in_(_STATUSES_LISTED),
                    )
                    .order_by(ConversationDriverRow.created_at, ConversationDriverRow.driver_id)
                )
            ).all()
            return [_view(row) for row in rows]

    async def list_work_items(self, user_email: str) -> list[LoopWorkItem]:
        """Return the user's active and failed loops for the Ongoing work drawer."""
        async with self._session_factory() as db:
            return await list_loop_work_items(db, user_email)

    async def owned_loop(self, driver_id: str, user_email: str) -> LoopView:
        """Return one of the user's loops, or raise ``LoopError(code='not_found')``."""
        async with self._session_factory() as db:
            return _view(await self._owned(db, driver_id, user_email))

    async def stop(self, driver_id: str, user_email: str) -> LoopView:
        """Stop an active or failed loop; a running iteration finishes as an ordinary turn.

        Raises ``LoopError(code='not_running')`` when the loop already ended.
        """
        return await self._set_terminal_by_user(driver_id, user_email)

    async def stop_all(self, conversation_id: str, user_email: str) -> list[LoopView]:
        """Stop every active or failed loop of a conversation."""
        stopped = []
        for view in await self.list_loops(conversation_id, user_email):
            try:
                stopped.append(await self._set_terminal_by_user(view.driver_id, user_email))
            except LoopError as exc:
                if exc.code != "not_running":
                    raise
        return stopped

    async def run_now(self, driver_id: str, user_email: str) -> LoopView:
        """Fire a waiting loop now, or resume a failed one."""
        now = self._clock()
        async with self._session_factory() as db:
            row = await self._owned(db, driver_id, user_email)
            status = row.status
            resume = status == "failed"
            if resume:
                await self._lock_conversation(db, row.conversation_id)
                values: dict[str, Any] = {"status": _ACTIVE, "consecutive_errors": 0}
            elif status != _ACTIVE:
                raise LoopError(f"Loop {driver_id} is {status}; start a new one with /loop.")
            elif row.iteration_started_at is not None:
                raise LoopError(f"Loop {driver_id} is already running.", code="running")
            else:
                values = {}
            result = await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == driver_id,
                    ConversationDriverRow.status == status,
                    ConversationDriverRow.iteration_started_at.is_(None),
                )
                .values(next_fire_at=now, deferred_since=None, updated_at=now, **values)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                raise LoopError(f"Loop {driver_id} changed meanwhile; try again.", code="conflict")
            if resume:
                await self._assert_active_capacity(db, row.conversation_id)
            await db.commit()
            row = await self._load(db, driver_id)
            view = _view(row)
        self._watched.add(view.conversation_id)
        self.wake()
        return view

    # -- agent operations (loop turns only) --------------------------------

    async def scope_for_follow_up(
        self, conversation_id: str, follow_up: FollowUpMetadata | None
    ) -> LoopTurnScope | None:
        """Return the loop iteration a turn belongs to, or ``None``.

        Only a loop fire and the automatic successors of its own turn carry the
        iteration identity; any other turn (a user turn, a ``/goal`` continuation)
        gets no loop scope, even while an iteration of this chat is running.
        """
        identity = loop_iteration_identity(follow_up)
        if identity is None:
            return None
        driver_id, fire_seq = identity
        async with self._session_factory() as db:
            row = await db.scalar(
                select(ConversationDriverRow).where(
                    ConversationDriverRow.driver_id == driver_id,
                    ConversationDriverRow.conversation_id == conversation_id,
                    ConversationDriverRow.fire_seq == fire_seq,
                    ConversationDriverRow.status == _ACTIVE,
                    ConversationDriverRow.iteration_started_at.is_not(None),
                )
            )
            if row is None:
                return None
            trigger = row.trigger
        return LoopTurnScope(
            driver_id=driver_id,
            trigger=trigger,
            fire_seq=fire_seq,
            cache_ttl_seconds=await self.cache_ttl_seconds(conversation_id),
        )

    async def is_fire_current(self, conversation_id: str, follow_up: FollowUpMetadata) -> bool:
        """Admission check: a loop fire is current while its exact reservation holds.

        A loop stopped (or a reservation settled) after the fire was reserved
        admits no turn. Turns already admitted finish normally.
        """
        if not isinstance(follow_up, LoopFollowUp):
            return True
        async with self._session_factory() as db:
            current = await db.scalar(
                select(ConversationDriverRow.driver_id).where(
                    ConversationDriverRow.driver_id == follow_up.driver_id,
                    ConversationDriverRow.conversation_id == conversation_id,
                    ConversationDriverRow.fire_seq == follow_up.fire_seq,
                    ConversationDriverRow.status == _ACTIVE,
                    ConversationDriverRow.iteration_started_at.is_not(None),
                )
            )
        return current is not None

    async def request_next(
        self,
        *,
        conversation_id: str,
        driver_id: str,
        fire_seq: int,
        delay_seconds: int,
        reason: str,
        notify: bool,
    ) -> LoopView:
        """Record ``loop_next`` for iteration ``fire_seq`` of a self-paced loop."""
        async with self._session_factory() as db:
            row = await self._running_row(db, conversation_id, driver_id, fire_seq)
            if row.trigger != "self_paced":
                raise LoopError(
                    "This loop runs on a fixed interval; loop_next is only for self-paced loops. "
                    "Use loop_stop to end it."
                )
            await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == row.driver_id,
                    ConversationDriverRow.fire_seq == row.fire_seq,
                )
                .values(
                    pending_delay_seconds=int(delay_seconds),
                    notify_next=bool(notify),
                    last_outcome_reason=_bounded_reason(reason),
                    updated_at=self._clock(),
                )
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            return _view(await self._load(db, row.driver_id))

    async def request_stop(
        self, *, conversation_id: str, driver_id: str, fire_seq: int, reason: str
    ) -> LoopView:
        """Record ``loop_stop`` from iteration ``fire_seq``: no further iterations."""
        now = self._clock()
        async with self._session_factory() as db:
            row = await self._running_row(db, conversation_id, driver_id, fire_seq)
            await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == row.driver_id,
                    ConversationDriverRow.fire_seq == fire_seq,
                    ConversationDriverRow.status == _ACTIVE,
                )
                .values(
                    status="stopped",
                    next_fire_at=None,
                    deferred_since=None,
                    last_outcome="stopped_by_agent",
                    last_outcome_reason=_bounded_reason(reason),
                    last_outcome_at=now,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            return _view(await self._load(db, row.driver_id))

    async def cache_ttl_seconds(self, conversation_id: str) -> int:
        """Return the effective prompt-cache TTL of the conversation's primary model."""
        if self._cache_ttl_resolver is None:
            return FIVE_MINUTE_TTL_SECONDS
        try:
            return int(await self._cache_ttl_resolver(conversation_id))
        except Exception:
            # Snapping is an optimization; the 5-minute TTL only shortens 5m intervals.
            logger.warning(
                "loop cache TTL resolution failed; assuming 5m",
                extra={"extra_data": {"conversation_id": conversation_id}},
                exc_info=True,
            )
            return FIVE_MINUTE_TTL_SECONDS

    # -- event intake ------------------------------------------------------

    async def _on_turn_completed(self, event: Event) -> None:
        conversation_id = event.data.get("conversation_id")
        if not isinstance(conversation_id, str):
            return
        if not event.data.get("managed_continuation_pending"):
            # Stop with partial output completes the turn, but only cancels the iteration.
            outcome = (
                _TurnOutcome("cancelled", "user_cancelled")
                if event.data.get("finish_reason") == "user_cancelled"
                else _TurnOutcome("completed", None)
            )
            await self._record_turn_outcome(conversation_id, event.data.get("loop_fire"), outcome)
        self._schedule_evaluation(conversation_id)

    async def _on_turn_error(self, event: Event) -> None:
        conversation_id = event.data.get("conversation_id")
        if not isinstance(conversation_id, str):
            return
        outcome, reason = classify_turn_error(event.data)
        await self._record_turn_outcome(
            conversation_id, event.data.get("loop_fire"), _TurnOutcome(outcome, reason)
        )
        self._schedule_evaluation(conversation_id)

    async def _record_turn_outcome(
        self, conversation_id: str, loop_fire: object, outcome: _TurnOutcome
    ) -> None:
        """Persist how a turn of a loop iteration ended, as the replica running it saw it.

        ``loop_fire`` is the iteration identity the turn scheduler reports for a
        loop fire's turn and its automatic successors; the latest of them decides.
        The turn's terminal state change reaches other replicas only after this
        handler returns, so whichever replica settles the iteration reads it.
        Other turns (user turns, ``/goal`` continuations) never classify it.
        """
        if not isinstance(loop_fire, dict):
            return
        driver_id, fire_seq = loop_fire.get("driver_id"), loop_fire.get("fire_seq")
        if not isinstance(driver_id, str) or not isinstance(fire_seq, int):
            return
        async with self._session_factory() as db:
            result = await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == driver_id,
                    ConversationDriverRow.conversation_id == conversation_id,
                    ConversationDriverRow.fire_seq == fire_seq,
                    ConversationDriverRow.iteration_started_at.is_not(None),
                )
                .values(iteration_outcome=outcome.encode())
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        if result.rowcount:
            self._watched.add(conversation_id)

    async def _on_scope_changed(self, event: Event) -> None:
        conversation_id = event.data.get("conversation_id")
        scope = event.data.get("scope")
        if conversation_id is None and isinstance(scope, dict):
            conversation_id = scope.get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id in self._watched:
            self._schedule_evaluation(conversation_id)

    def _schedule_evaluation(self, conversation_id: str) -> None:
        if not self._running or conversation_id not in self._watched:
            return
        current = self._evaluations.get(conversation_id)
        if current is not None and not current.done():
            self._rerun.add(conversation_id)
            return
        task = asyncio.create_task(
            self._evaluate_repeatedly(conversation_id),
            name=f"conversation-drivers:{conversation_id}",
        )
        self._evaluations[conversation_id] = task

    async def _evaluate_repeatedly(self, conversation_id: str) -> None:
        try:
            while True:
                self._rerun.discard(conversation_id)
                try:
                    await self.evaluate_conversation(conversation_id)
                except Exception:
                    logger.exception(
                        "loop evaluation failed",
                        extra={"extra_data": {"conversation_id": conversation_id}},
                    )
                if conversation_id not in self._rerun:
                    return
        finally:
            if self._evaluations.get(conversation_id) is asyncio.current_task():
                self._evaluations.pop(conversation_id, None)

    # -- timer -------------------------------------------------------------

    async def _timer_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                delay = await self.run_due()
            except Exception:
                logger.exception("loop timer pass failed")
                delay = 5.0
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=delay)

    async def run_due(self) -> float:
        """Fire due drivers, settle lost iterations, and return seconds until the next pass."""
        now = self._clock()
        async with self._session_factory() as db:
            due = (
                await db.scalars(
                    select(ConversationDriverRow.driver_id)
                    .where(
                        ConversationDriverRow.status == _ACTIVE,
                        ConversationDriverRow.iteration_started_at.is_(None),
                        # next_fire_at never passes expires_at, so expiry is due here too.
                        ConversationDriverRow.next_fire_at <= now,
                        or_(
                            ConversationDriverRow.claim_owner.is_(None),
                            ConversationDriverRow.claim_expires_at <= now,
                        ),
                    )
                    .order_by(ConversationDriverRow.next_fire_at)
                    .limit(100)
                )
            ).all()
            watched = (
                await db.scalars(
                    select(ConversationDriverRow.conversation_id)
                    .where(
                        or_(
                            ConversationDriverRow.status == _ACTIVE,
                            ConversationDriverRow.iteration_started_at.is_not(None),
                            ConversationDriverRow.last_outcome == _EXPIRED_UNNOTIFIED,
                        )
                    )
                    .distinct()
                )
            ).all()
        self._watched = set(watched)
        for driver_id in due:
            if self._stop_event.is_set():
                break
            await self._fire(driver_id, idle_signal=False)
        if (
            self._last_reconcile is None
            or (now - self._last_reconcile).total_seconds() >= _RECONCILE_INTERVAL_SECONDS
        ):
            await self._reconcile_running(startup=self._last_reconcile is None)
            self._last_reconcile = now
        return await self._seconds_until_next()

    async def _seconds_until_next(self) -> float:
        now = self._clock()
        async with self._session_factory() as db:
            next_fire = await db.scalar(
                select(func.min(ConversationDriverRow.next_fire_at)).where(
                    ConversationDriverRow.status == _ACTIVE,
                    ConversationDriverRow.iteration_started_at.is_(None),
                )
            )
        if next_fire is None:
            return _MAX_SLEEP_SECONDS
        delta = (_aware(next_fire) - now).total_seconds()  # type: ignore[operator]
        return min(_MAX_SLEEP_SECONDS, max(1.0, delta))

    async def _reconcile_running(self, *, startup: bool) -> None:
        """Settle iterations whose turns ended without a signal reaching any replica."""
        cutoff = self._clock() - timedelta(seconds=0 if startup else _STALE_ITERATION_SECONDS)
        async with self._session_factory() as db:
            conversations = (
                await db.scalars(
                    select(ConversationDriverRow.conversation_id)
                    .where(
                        or_(
                            and_(
                                ConversationDriverRow.iteration_started_at.is_not(None),
                                ConversationDriverRow.iteration_started_at <= cutoff,
                            ),
                            ConversationDriverRow.last_outcome == _EXPIRED_UNNOTIFIED,
                        )
                    )
                    .distinct()
                )
            ).all()
        for conversation_id in conversations:
            await self.evaluate_conversation(conversation_id)

    # -- evaluation --------------------------------------------------------

    async def evaluate_conversation(self, conversation_id: str) -> None:
        """Settle a finished iteration, then fire a deferred or due loop if idle."""
        notified = await self._post_pending_expiry_notices(conversation_id)
        rows = await self._conversation_rows(conversation_id)
        if not rows:
            if notified:
                self._watched.discard(conversation_id)
            return
        running = [row for row in rows if row.iteration_started_at is not None]
        if running:
            if await self._turn_busy(conversation_id):
                return
            unsettled = False
            for row in running:
                outcome = await self._iteration_outcome(row)
                if outcome is None:
                    unsettled = True
                    continue
                await self._finish_iteration(row, outcome)
            if unsettled:
                return  # an iteration is still being admitted or reported
            rows = await self._conversation_rows(conversation_id)
        now = self._clock()
        candidates = sorted(
            (
                row
                for row in rows
                if row.status == _ACTIVE
                and row.iteration_started_at is None
                and (
                    row.deferred_since is not None
                    or (row.next_fire_at is not None and _aware(row.next_fire_at) <= now)  # type: ignore[operator]
                )
            ),
            key=lambda row: _aware(row.deferred_since or row.next_fire_at) or now,
        )
        for row in candidates:
            if await self._fire(row.driver_id, idle_signal=True):
                return

    async def _post_pending_expiry_notices(self, conversation_id: str) -> bool:
        """Post notices of loops that expired during a turn; False while any waits."""
        async with self._session_factory() as db:
            pending = list(
                (
                    await db.scalars(
                        select(ConversationDriverRow).where(
                            ConversationDriverRow.conversation_id == conversation_id,
                            ConversationDriverRow.status == "expired",
                            ConversationDriverRow.last_outcome == _EXPIRED_UNNOTIFIED,
                        )
                    )
                ).all()
            )
        if not pending:
            return True
        if await self._turn_busy(conversation_id):
            return False
        delivered = True
        for row in pending:
            # The notice write is idempotent; the marker clears only once it landed.
            if not await self._post_notice(
                row, f"expired:{row.fire_seq}", f"Loop {row.driver_id} expired."
            ):
                delivered = False
                continue
            async with self._session_factory() as db:
                await db.execute(
                    update(ConversationDriverRow)
                    .where(
                        ConversationDriverRow.driver_id == row.driver_id,
                        ConversationDriverRow.last_outcome == _EXPIRED_UNNOTIFIED,
                    )
                    .values(last_outcome="expired", updated_at=self._clock())
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
        return delivered

    async def _conversation_rows(self, conversation_id: str) -> list[ConversationDriverRow]:
        async with self._session_factory() as db:
            return list(
                (
                    await db.scalars(
                        select(ConversationDriverRow).where(
                            ConversationDriverRow.conversation_id == conversation_id,
                            or_(
                                ConversationDriverRow.status == _ACTIVE,
                                ConversationDriverRow.iteration_started_at.is_not(None),
                            ),
                        )
                    )
                ).all()
            )

    async def _fire(self, driver_id: str, *, idle_signal: bool) -> bool:
        """Claim one driver and fire, defer, or expire it. Returns True when fired."""
        now = self._clock()
        row = await self._claim(driver_id, now=now, idle_signal=idle_signal)
        if row is None:
            return False
        recheck = False
        delayed_recheck = False
        try:
            activity = await self._activity(row.conversation_id, row.owner_email)
            if activity.state == "gone":
                await self._end(
                    row, status="stopped", outcome="conversation_unavailable", reason=None
                )
                return False
            if _aware(row.expires_at) <= now:  # type: ignore[operator]
                # Expire at the deadline; the notice follows between turns, and its
                # marker clears only once the notice is stored.
                await self._end(row, status="expired", outcome=_EXPIRED_UNNOTIFIED, reason=None)
                await self._post_pending_expiry_notices(row.conversation_id)
                recheck = True  # a turn ending meanwhile still gets the notice
                return False
            if activity.state == "idle" and await self._other_iteration_running(row):
                activity = _Activity("busy", "loop")
            if activity.state != "idle":
                recheck = await self._defer(row, activity, now)
                return False
            outcome = await self._dispatch(row, now)
            if outcome == "reserved_elsewhere":
                recheck = await self._defer(row, _Activity("busy", "loop"), now)
                return False
            if outcome == "lost_race":
                # The winning turn may end before this claim is released. The first
                # lost race re-checks right away; while races keep losing, one
                # re-check per cooldown, so they can neither spin nor be dropped.
                if driver_id in self._race_rechecks:
                    delayed_recheck = True
                else:
                    self._race_rechecks.add(driver_id)
                    recheck = True
                return False
            self._race_rechecks.discard(driver_id)
            recheck = outcome in {"admitted", "unknown"}
            return outcome != "rejected"
        finally:
            await self._release(driver_id)
            # Re-checks start only once the claim is free, or they would find it held.
            if recheck:
                # The turn may have ended, or the chat gone idle, while this claim
                # hid the row from that signal: look once more with the claim free.
                self._schedule_evaluation(row.conversation_id)
            elif delayed_recheck:
                self._schedule_delayed_evaluation(row.conversation_id)

    def _schedule_delayed_evaluation(self, conversation_id: str) -> None:
        """Re-evaluate once after the race cooldown; pending re-checks coalesce."""
        pending = self._delayed_evaluations.get(conversation_id)
        if not self._running or (pending is not None and not pending.done()):
            return

        async def evaluate_later() -> None:
            await asyncio.sleep(_RACE_RECHECK_SECONDS)
            self._schedule_evaluation(conversation_id)

        self._delayed_evaluations[conversation_id] = asyncio.create_task(
            evaluate_later(), name=f"conversation-drivers:recheck:{conversation_id}"
        )

    async def _other_iteration_running(self, row: ConversationDriverRow) -> bool:
        """Whether another loop of the conversation still has an unsettled iteration."""
        async with self._session_factory() as db:
            other = await db.scalar(
                select(ConversationDriverRow.driver_id)
                .where(
                    ConversationDriverRow.conversation_id == row.conversation_id,
                    ConversationDriverRow.driver_id != row.driver_id,
                    ConversationDriverRow.iteration_started_at.is_not(None),
                )
                .limit(1)
            )
        return other is not None

    async def _claim(
        self, driver_id: str, *, now: datetime, idle_signal: bool
    ) -> ConversationDriverRow | None:
        due = ConversationDriverRow.next_fire_at <= now
        if idle_signal:
            due = or_(due, ConversationDriverRow.deferred_since.is_not(None))
        async with self._session_factory() as db:
            result = await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == driver_id,
                    ConversationDriverRow.status == _ACTIVE,
                    ConversationDriverRow.iteration_started_at.is_(None),
                    or_(
                        ConversationDriverRow.claim_owner.is_(None),
                        ConversationDriverRow.claim_expires_at <= now,
                    ),
                    due,
                )
                .values(
                    claim_owner=self._owner_id,
                    claim_expires_at=now + timedelta(seconds=CLAIM_TTL_SECONDS),
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                return None
            await db.commit()
            return await self._load(db, driver_id)

    async def _release(self, driver_id: str) -> None:
        async with self._session_factory() as db:
            await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == driver_id,
                    ConversationDriverRow.claim_owner == self._owner_id,
                )
                .values(claim_owner=None, claim_expires_at=None)
                .execution_options(synchronize_session=False)
            )
            await db.commit()

    async def _dispatch(self, row: ConversationDriverRow, now: datetime) -> _DispatchOutcome:
        seq = int(row.fire_seq) + 1
        iteration = int(row.iterations or 0) + 1
        notify = bool(row.notify_next)
        other = aliased(ConversationDriverRow)
        async with self._session_factory() as db:
            # One unsettled iteration per conversation, also across replicas firing
            # different loops: the row lock serializes reservations on PostgreSQL.
            await self._lock_conversation(db, row.conversation_id)
            result = await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == row.driver_id,
                    ConversationDriverRow.fire_seq == row.fire_seq,
                    ConversationDriverRow.claim_owner == self._owner_id,
                    ConversationDriverRow.status == _ACTIVE,
                    ~select(other.driver_id)
                    .where(
                        other.conversation_id == row.conversation_id,
                        other.driver_id != row.driver_id,
                        other.iteration_started_at.is_not(None),
                    )
                    .exists(),
                )
                .values(
                    fire_seq=seq,
                    iterations=iteration,
                    iteration_started_at=now,
                    iteration_outcome=None,
                    next_fire_at=None,
                    deferred_since=None,
                    pending_delay_seconds=None,
                    notify_next=False,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                return "reserved_elsewhere"
            await db.commit()
        # Quiet iterations continue the thread (the event block is the active
        # instruction); the task-outcome guidance of HANDLE would treat it as data.
        follow_up = LoopFollowUp(
            follow_up_id=loop_follow_up_id(row.driver_id, seq),
            mode=FollowUpMode.NOTIFY if notify else FollowUpMode.INTEGRATE,
            origin_kind=FollowUpOriginKind.LOOP,
            relevance_hint=FollowUpRelevanceHint.SAME_THREAD,
            required_action=(
                FollowUpRequiredAction.PRESENT_UPDATE
                if notify
                else FollowUpRequiredAction.INTEGRATE_RESULT
            ),
            topic_ref=row.driver_id,
            status=FollowUpStatus.COMPLETED,
            driver_id=row.driver_id,
            fire_seq=seq,
            trigger=row.trigger,
            prompt=row.prompt,
            iteration=iteration,
            max_iterations=row.max_iterations,
            interval_seconds=row.effective_interval_seconds or row.interval_seconds,
            expires_at=_aware(row.expires_at).isoformat() if row.expires_at else None,  # type: ignore[union-attr]
        )
        try:
            error = await self._turn_scheduler.request_follow_up_turn(
                row.conversation_id, follow_up
            )
        except Exception:
            # The admission outcome is unknown: keep the iteration marked running so
            # nothing fires twice. Settlement or the stale sweep releases it.
            logger.exception(
                "loop fire admission outcome unknown",
                extra={"extra_data": {"driver_id": row.driver_id, "fire_seq": seq}},
            )
            return "unknown"
        if error is None:
            logger.info(
                "loop fired",
                extra={
                    "extra_data": {
                        "driver_id": row.driver_id,
                        "conversation_id": row.conversation_id,
                        "fire_seq": seq,
                        "iteration": iteration,
                    }
                },
            )
            return "admitted"
        code = str(getattr(error, "code", "") or "not_admitted")
        # stale_follow_up: the admission check (is_fire_current) found the loop
        # stopped meanwhile; the fences below keep that stop and release the fire.
        retry = bool(
            getattr(error, "transient", False)
            or getattr(error, "recoverable", False)
            or code == "stale_follow_up"
        )
        logger.info(
            "loop fire not admitted",
            extra={
                "extra_data": {
                    "driver_id": row.driver_id,
                    "fire_seq": seq,
                    "code": code,
                    "retry": retry,
                }
            },
        )
        # A turn that won the race to the conversation defers the fire until that
        # turn ends. Other retryable rejections wait for the next slot, never for an
        # idle signal they could keep re-triggering. Anything else cannot succeed.
        values: dict[str, Any] = (
            {
                "next_fire_at": min(
                    now + timedelta(seconds=_cadence_seconds(row)),
                    _aware(row.expires_at),  # type: ignore[type-var]
                ),
                "deferred_since": now if code == "queueing_not_allowed" else None,
                "last_outcome": "deferred_busy" if code == "queueing_not_allowed" else "rejected",
            }
            if retry
            else {"status": "failed", "next_fire_at": None, "last_outcome": "unrecoverable"}
        )
        release = {
            "iterations": iteration - 1,
            "iteration_started_at": None,
            "notify_next": notify,
            "updated_at": now,
        }
        iteration_fence = (
            ConversationDriverRow.driver_id == row.driver_id,
            ConversationDriverRow.fire_seq == seq,
            ConversationDriverRow.iteration_started_at.is_not(None),
        )
        async with self._session_factory() as db:
            result = await db.execute(
                update(ConversationDriverRow)
                .where(*iteration_fence, ConversationDriverRow.status == _ACTIVE)
                .values(**release, last_outcome_reason=code, last_outcome_at=now, **values)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                # Stopped while admission ran: keep that decision, release the fire only.
                await db.execute(
                    update(ConversationDriverRow)
                    .where(*iteration_fence)
                    .values(**release)
                    .execution_options(synchronize_session=False)
                )
            await db.commit()
        if not retry and result.rowcount == 1:
            await self._post_notice(
                row,
                f"failed:{seq}",
                f"Loop {row.driver_id} stopped: this chat cannot start its turn ({code}).",
            )
        return "lost_race" if code == "queueing_not_allowed" else "rejected"

    async def _defer(self, row: ConversationDriverRow, activity: _Activity, now: datetime) -> bool:
        """Record a deferred or skipped fire; return whether the row changed."""
        blocked = activity.state == "blocked"
        next_fire_at = _aware(row.next_fire_at) or now
        cadence = timedelta(seconds=_cadence_seconds(row))
        if row.deferred_since is None:
            outcome = "deferred_blocked" if blocked else "deferred_busy"
            deferred_since = next_fire_at
            next_check = max(next_fire_at + cadence, now + timedelta(seconds=MIN_INTERVAL_SECONDS))
        elif now < next_fire_at:
            return False  # still inside the deferred slot; wait for the chat to go idle
        else:
            outcome = "skipped_blocked" if blocked else "skipped_busy"
            deferred_since = now
            next_check = now + cadence
        return await self._write_claimed(
            row,
            next_fire_at=min(next_check, _aware(row.expires_at)),  # type: ignore[type-var]
            deferred_since=deferred_since,
            last_outcome=outcome,
            last_outcome_reason=activity.reason,
            last_outcome_at=now,
            updated_at=now,
        )

    async def _write_claimed(self, row: ConversationDriverRow, **values: Any) -> bool:
        async with self._session_factory() as db:
            result = await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == row.driver_id,
                    ConversationDriverRow.claim_owner == self._owner_id,
                    ConversationDriverRow.status == _ACTIVE,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        return bool(result.rowcount)

    async def _finish_iteration(self, row: ConversationDriverRow, outcome: _TurnOutcome) -> None:
        """Settle one iteration and schedule, fail, or end the loop."""
        now = self._clock()
        values: dict[str, Any] = {
            "iteration_started_at": None,
            "iteration_outcome": None,
            "pending_delay_seconds": None,
            "updated_at": now,
        }
        notice: tuple[str, str] | None = None
        status = row.status
        max_reached = bool(
            row.max_iterations and int(row.iterations or 0) >= int(row.max_iterations)
        )
        if status != _ACTIVE:
            if row.last_outcome == "stopped_by_agent":
                reason = f": {row.last_outcome_reason}" if row.last_outcome_reason else "."
                notice = ("stopped", f"Loop {row.driver_id} stopped by the agent{reason}")
        elif outcome.outcome == "unrecoverable" and not max_reached:
            values.update(
                status="failed",
                next_fire_at=None,
                last_outcome="unrecoverable",
                last_outcome_reason=outcome.reason,
                last_outcome_at=now,
            )
            notice = (
                "failed",
                f"Loop {row.driver_id} stopped: the iteration cannot succeed ({outcome.reason}). "
                f"Fix the cause, then /loop run {row.driver_id} resumes it.",
            )
        elif outcome.outcome == "failed":
            errors = int(row.consecutive_errors or 0) + 1
            values.update(
                consecutive_errors=errors,
                last_outcome="failed",
                last_outcome_reason=outcome.reason,
                last_outcome_at=now,
            )
            if errors >= MAX_CONSECUTIVE_FAILURES and not max_reached:
                values.update(status="failed", next_fire_at=None)
                notice = (
                    "failed",
                    f"Loop {row.driver_id} stopped after {errors} failed iterations in a row. "
                    f"/loop run {row.driver_id} resumes it.",
                )
            else:
                values["next_fire_at"] = now + timedelta(
                    seconds=failure_backoff_seconds(_cadence_seconds(row), errors)
                )
        else:
            values.update(
                last_outcome=outcome.outcome,
                last_outcome_at=now,
                **({"consecutive_errors": 0} if outcome.outcome == "completed" else {}),
            )
            if outcome.outcome == "completed" and row.trigger == "interval":
                values["last_outcome_reason"] = None
            delay: int | None
            if row.trigger == "interval":
                if row.interval_seconds:
                    effective = snap_interval_to_cache_ttl(
                        int(row.interval_seconds),
                        await self.cache_ttl_seconds(row.conversation_id),
                    )
                    values["effective_interval_seconds"] = effective
                    delay = effective
                else:
                    delay = MIN_INTERVAL_SECONDS
            elif row.pending_delay_seconds:
                delay = int(row.pending_delay_seconds)
                values["interval_seconds"] = delay
            elif outcome.outcome == "cancelled":
                delay = int(row.interval_seconds or DEFAULT_SELF_PACED_DELAY_SECONDS)
            else:
                delay = None
            if delay is None:
                values.update(status="completed", next_fire_at=None, last_outcome="no_next")
                notice = (
                    "completed",
                    f"Loop {row.driver_id} ended: the iteration did not schedule a next run.",
                )
            else:
                jitter = self._rng.uniform(0, _JITTER_FRACTION * delay)
                values["next_fire_at"] = now + timedelta(seconds=delay - jitter)
        if values.get("status", status) == _ACTIVE:
            next_fire_at = values.get("next_fire_at")
            if max_reached:
                values.update(status="completed", next_fire_at=None, last_outcome="max_iterations")
                notice = (
                    "completed",
                    f"Loop {row.driver_id} finished its {row.max_iterations} iterations.",
                )
            elif isinstance(next_fire_at, datetime) and next_fire_at >= _aware(row.expires_at):  # type: ignore[operator]
                values.update(status="expired", next_fire_at=None, last_outcome=_EXPIRED_UNNOTIFIED)
                notice = None  # posted below through the retried pending-notice path
        async with self._session_factory() as db:
            result = await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == row.driver_id,
                    ConversationDriverRow.fire_seq == row.fire_seq,
                    ConversationDriverRow.iteration_started_at.is_not(None),
                    # A concurrent stop wins over this snapshot's decision.
                    ConversationDriverRow.status == status,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                fresh = await db.scalar(
                    select(ConversationDriverRow)
                    .where(
                        ConversationDriverRow.driver_id == row.driver_id,
                        ConversationDriverRow.fire_seq == row.fire_seq,
                        ConversationDriverRow.iteration_started_at.is_not(None),
                    )
                    .execution_options(populate_existing=True)
                )
                if fresh is not None and fresh.status != status:
                    await self._finish_iteration(fresh, outcome)
                return
            await db.commit()
        logger.info(
            "loop iteration settled",
            extra={
                "extra_data": {
                    "driver_id": row.driver_id,
                    "fire_seq": row.fire_seq,
                    "outcome": outcome.outcome,
                    "status": values.get("status", status),
                }
            },
        )
        if notice is not None:
            await self._post_notice(row, f"{notice[0]}:{row.fire_seq}", notice[1])
        if values.get("last_outcome") == _EXPIRED_UNNOTIFIED:
            await self._post_pending_expiry_notices(row.conversation_id)

    async def _end(
        self,
        row: ConversationDriverRow,
        *,
        status: str,
        outcome: str,
        reason: str | None,
    ) -> None:
        now = self._clock()
        async with self._session_factory() as db:
            result = await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == row.driver_id,
                    ConversationDriverRow.claim_owner == self._owner_id,
                    ConversationDriverRow.status == _ACTIVE,
                )
                .values(
                    status=status,
                    next_fire_at=None,
                    deferred_since=None,
                    last_outcome=outcome,
                    last_outcome_reason=reason,
                    last_outcome_at=now,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                return
            await db.commit()

    async def _set_terminal_by_user(self, driver_id: str, user_email: str) -> LoopView:
        now = self._clock()
        async with self._session_factory() as db:
            await self._owned(db, driver_id, user_email)
            # Conditional, so an iteration that just completed or expired the loop
            # keeps its outcome and the caller learns that nothing was stopped.
            result = await db.execute(
                update(ConversationDriverRow)
                .where(
                    ConversationDriverRow.driver_id == driver_id,
                    ConversationDriverRow.status.in_(_STATUSES_LISTED),
                )
                .values(
                    status="stopped",
                    next_fire_at=None,
                    deferred_since=None,
                    last_outcome="stopped_by_user",
                    last_outcome_reason=None,
                    last_outcome_at=now,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                current = await self._load(db, driver_id)
                raise LoopError(
                    f"Loop {driver_id} is already {current.status}.", code="not_running"
                )
            await db.commit()
            return _view(await self._load(db, driver_id))

    # -- conversation state --------------------------------------------------

    async def _turn_busy(self, conversation_id: str) -> bool:
        scheduler = self._turn_scheduler
        if scheduler.has_active_turn(conversation_id):
            return True
        if await scheduler.durable_running_turn_state(conversation_id) is not None:
            return True
        return bool(await scheduler.get_queued_messages(conversation_id))

    async def _activity(self, conversation_id: str, owner_email: str) -> _Activity:
        from cognis.core.conversation_state import snapshot_for_conversation

        async with self._session_factory() as db:
            snapshot = await snapshot_for_conversation(
                db,
                user_email=owner_email,
                conversation_id=conversation_id,
                turn_scheduler=self._turn_scheduler,
            )
            conversation_status = await db.scalar(
                select(Conversation.status).where(Conversation.conversation_id == conversation_id)
            )
        if snapshot is None or conversation_status in {"archived", "deleted"}:
            return _Activity("gone")
        pending = snapshot.pending
        for reason, item in (
            ("approval", pending.escalation),
            ("question", pending.pending_input),
            ("credential", pending.credential_request),
            ("auth", pending.auth_challenge),
        ):
            if item is not None:
                return _Activity("blocked", reason)
        if snapshot.active_turn.has_active_turn or await self._turn_busy(conversation_id):
            return _Activity("busy", "turn")
        return _Activity("idle")

    async def _iteration_outcome(self, row: ConversationDriverRow) -> _TurnOutcome | None:
        """Return how a running iteration ended, or None while it may still be live.

        Callers have already seen the conversation without an active or queued turn.
        """
        now = self._clock()
        claim_expires_at = _aware(row.claim_expires_at)
        if row.claim_owner is not None and claim_expires_at is not None and claim_expires_at > now:
            return None  # the fire is still being admitted
        async with self._session_factory() as db:
            turn = (
                await db.execute(
                    select(DirectTurnRequestRow.status, DirectTurnRequestRow.terminal_at).where(
                        DirectTurnRequestRow.conversation_id == row.conversation_id,
                        DirectTurnRequestRow.idempotency_key == _fire_turn_key(row),
                    )
                )
            ).first()
        if turn is not None and turn[0] not in _TERMINAL_TURN_STATUSES:
            return None  # the fire's turn waits for a retry or another owner
        if turn is not None and row.iteration_outcome:
            return _TurnOutcome.decode(row.iteration_outcome)
        grace = timedelta(seconds=_OUTCOME_GRACE_SECONDS)
        started = _aware(row.iteration_started_at) or now
        if turn is None:
            # Admission never created the turn (for example a crash in between). An
            # admission slower than its claim lease still gets the stale window.
            lost = now - started >= timedelta(seconds=_STALE_ITERATION_SECONDS)
            return _TurnOutcome("failed", "not_admitted") if lost else None
        status, terminal_at = turn
        # The replica that ran the turn records its classified outcome before the
        # turn's state change reaches others; fall back to the durable status only
        # when that report did not arrive.
        if now - (_aware(terminal_at) or started) < grace:
            return None
        if status in {"failed", "ambiguous"}:
            return _TurnOutcome("failed", str(status))
        if status == "cancelled":
            return _TurnOutcome("cancelled", "cancelled")
        return _TurnOutcome("completed", None)

    # -- persistence helpers -------------------------------------------------

    @staticmethod
    async def _load(db: Any, driver_id: str) -> ConversationDriverRow:
        row = await db.scalar(
            select(ConversationDriverRow)
            .where(ConversationDriverRow.driver_id == driver_id)
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise LoopError(f"Loop {driver_id} was not found.", code="not_found")
        return row  # type: ignore[no-any-return]

    async def _owned(self, db: Any, driver_id: str, user_email: str) -> ConversationDriverRow:
        row = await db.scalar(
            select(ConversationDriverRow).where(
                ConversationDriverRow.driver_id == driver_id,
                ConversationDriverRow.owner_email == user_email,
            )
        )
        if row is None:
            raise LoopError(f"Loop {driver_id} was not found.", code="not_found")
        return row  # type: ignore[no-any-return]

    @staticmethod
    async def _running_row(
        db: Any, conversation_id: str, driver_id: str, fire_seq: int
    ) -> ConversationDriverRow:
        row = await db.scalar(
            select(ConversationDriverRow).where(
                ConversationDriverRow.driver_id == driver_id,
                ConversationDriverRow.conversation_id == conversation_id,
                ConversationDriverRow.fire_seq == fire_seq,
                ConversationDriverRow.iteration_started_at.is_not(None),
            )
        )
        if row is None:
            raise LoopError("This turn does not belong to a running iteration of that loop.")
        if row.status != _ACTIVE:
            raise LoopError(f"Loop {driver_id} is already {row.status}.")
        return row  # type: ignore[no-any-return]

    async def _post_notice(self, row: ConversationDriverRow, key: str, text: str) -> bool:
        """Persist a loop lifecycle notice in the conversation and publish it live.

        Returns False when the notice could not be persisted and may be retried;
        a conversation without an active session has nowhere to show it.
        """
        from cognis.core.session import _to_session_model
        from cognis.store.queries import get_agent, get_conversation, get_session_row

        async with self._session_factory() as db:
            conversation = await get_conversation(db, row.conversation_id)
            if conversation is None or not conversation.active_session_id:
                return True
            session_row = await get_session_row(db, conversation.active_session_id)
            agent = await get_agent(db, conversation.agent_id)
        if session_row is None or agent is None:
            return True
        session = _to_session_model(session_row)
        notice_id = f"loop:{row.driver_id}:{key}"
        data = {
            "event": "system_notice",
            "message": text,
            "content": text,
            "text": text,
            "notice_id": notice_id,
            "kind": "loop",
            "scope": "session",
            "session_id": session.session_id,
            "loop_id": row.driver_id,
        }
        intaris_session_id = session.intaris_session_id or session.session_id
        try:
            event = SessionEvent(type="lifecycle", data=data)
            result = await self._providers.guardrails.record_events(
                session_id=intaris_session_id,
                events=[event],
                source="cognis",
                idempotency_key=f"{intaris_session_id}:loop_notice:{notice_id}",
                user_email=conversation.user_email,
                agent_id=agent.agent_id,
                agent_owner_email=agent.owner_email,
            )
            if not result.ok:
                raise RuntimeError("Intaris did not persist the loop notice")
            if result.count > 0 and self._session_cache is not None:
                await self._session_cache.append_recorded_events(session, [event], result)
        except Exception:
            logger.warning(
                "loop notice persistence failed",
                extra={"extra_data": {"driver_id": row.driver_id, "notice_id": notice_id}},
                exc_info=True,
            )
            return False
        await self._event_bus.publish(
            Event(
                type=EventType.SYSTEM_NOTICE,
                data={"conversation_id": row.conversation_id, **data},
            )
        )
        return True


def _positive_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


async def resolve_conversation_cache_ttl(
    session_factory: Any, providers: Any, conversation_id: str
) -> int:
    """Resolve the effective prompt-cache TTL (seconds) of a conversation's primary model."""
    from cognis.api.serializers import agent_to_response
    from cognis.core.runtime_selection import resolve_runtime_selection
    from cognis.core.session import _to_conversation_model, _to_session_model
    from cognis.models.agent import AgentDefinition
    from cognis.providers.llm.cache_policy import effective_cache_ttl
    from cognis.store.queries import get_agent, get_conversation, get_session_row

    async with session_factory() as db:
        conversation_row = await get_conversation(db, conversation_id)
        if conversation_row is None:
            return FIVE_MINUTE_TTL_SECONDS
        agent_row = await get_agent(db, conversation_row.agent_id)
        session_row = (
            await get_session_row(db, conversation_row.active_session_id)
            if conversation_row.active_session_id
            else None
        )
    if agent_row is None or session_row is None:
        return FIVE_MINUTE_TTL_SECONDS
    agent = AgentDefinition.model_validate(agent_to_response(agent_row).model_dump())
    selection = resolve_runtime_selection(
        agent, _to_session_model(session_row), _to_conversation_model(conversation_row)
    )
    model, provider_id = selection.model, selection.provider_id
    if not (model and provider_id):
        model, provider_id = await providers.llm.resolve_model_target(
            explicit_model=model,
            explicit_provider_id=provider_id,
            acting_user_email=conversation_row.user_email,
        )
    info = await providers.llm.get_model_info(model, provider_id=provider_id) if model else None
    # Loop turns are primary-chat turns of the conversation, never task steps.
    ttl = effective_cache_ttl(info, primary_conversation=agent.agent_type == "primary")
    return ONE_HOUR_TTL_SECONDS if ttl == "1h" else FIVE_MINUTE_TTL_SECONDS
