"""Private side threads: short read-only forked conversations about a chat.

A side thread is a forked internal child of the conversation's current
session (see ``core/forked_children.py``). The child ``Session`` row is the
only metadata: ``delegation_metadata["side_thread"]`` holds the immutable
requester, kind and locator, ``delegation_metadata["side_thread_state"]`` the
mutable turn state. Question and answer text live only in the child's Intaris
stream and are read from there.

Ownership: a ``side-thread:<conversation_id>:<thread_id>`` lease fences each
turn; every claim has its own owner id, so no claim can take over another live
one. Every state transition happens under the child row lock while the lease
is current, so one turn per thread runs across replicas. Admission takes the
conversation row lock and counts the conversation's live turn leases, which
makes the running cap atomic across replicas and covers reservations that are
still provisioning. ``Session.status`` is ``active`` exactly while a turn owns
the thread, which bounds the restart reconciler's scan.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select

from cognis.core.anchored_output import compact_snippet
from cognis.core.events import Event, EventBus, EventType
from cognis.core.forked_children import provision_forked_child
from cognis.core.session import _to_conversation_model, _to_session_model
from cognis.models.session import SIDE_THREAD_DELEGATION_MODE, SessionModel
from cognis.runtime_context import scoped_runtime_context
from cognis.store.coordination import database_now_expression
from cognis.store.models import Agent, Conversation, CoordinationLeaseRow, Session
from cognis.store.queries import get_conversation_for_update, get_session_for_update

if TYPE_CHECKING:
    from cognis.core.side_thread_deltas import SideThreadDeltaRelay

logger = logging.getLogger(__name__)

SideThreadKind = Literal["explain", "btw"]
SideThreadStatus = Literal["running", "completed", "failed"]

LEASE_PREFIX = "side-thread:"
LEASE_TTL_SECONDS = 30.0
LEASE_RENEW_SECONDS = 10.0
TURN_DEADLINE_SECONDS = 300.0
# At most one live answer message per thread per interval.
DELTA_INTERVAL_SECONDS = 0.12
# seq range of one turn's live answer messages.
DELTA_SEQ_PER_TURN = 1_000_000_000
RECONCILE_INTERVAL_SECONDS = 60.0
MAX_RUNNING_PER_CONVERSATION = 3
MAX_LISTED_THREADS = 50
ANSWER_PREVIEW_CHARS = 280
PROMPT_VERSION = 1
# Failures after which the child history cannot safely take another turn.
_FINAL_FAILURES = frozenset({"interrupted", "context_full", "provisioning_failed"})

_COMMON_RULES = (
    "This is a private side thread about the conversation above. It is not part of the "
    "main conversation, and nothing here changes it.\n"
    "Answer briefly and directly.\n"
    "Tools are read-only here: any tool call that changes something will be refused."
)
_HEADERS: dict[str, str] = {
    "explain": "[Side thread: explain]\n"
    + _COMMON_RULES
    + "\nExplain the selected text in the context of this conversation.",
    "btw": "[Side thread: question]\n"
    + _COMMON_RULES
    + "\nAnswer the question in the context of this conversation.",
}
_QUESTION_PREFIX = "\nQuestion: "


def _lease_key(conversation_id: str, thread_id: str) -> str:
    return f"{LEASE_PREFIX}{conversation_id}:{thread_id}"


AfterItemResolver = Callable[[SessionModel, str, int], Awaitable[str | None]]
"""Return the Chat v2 timeline item of ``source`` at ``through_seq``."""


class SideThreadError(Exception):
    """A side-thread request that cannot be served, with a transport-neutral code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _not_found() -> SideThreadError:
    return SideThreadError(404, "not_found", "Side thread not found")


@dataclass(frozen=True, slots=True)
class SideThreadAnchor:
    """Locator of an Explain selection; never the selected text itself."""

    source_item_id: str
    source_event_id: str | None
    field_path: list[str]
    start: int
    end: int
    text_digest: str

    def as_metadata(self) -> dict[str, Any]:
        """Return the JSON form stored in the child's delegation metadata."""
        return {
            "source_item_id": self.source_item_id,
            "source_event_id": self.source_event_id,
            "field_path": list(self.field_path),
            "start": self.start,
            "end": self.end,
            "text_digest": self.text_digest,
        }


@dataclass(frozen=True, slots=True)
class SideThreadView:
    """The caller-visible side thread, assembled from metadata and Intaris."""

    thread_id: str
    conversation_id: str
    requester_email: str
    kind: SideThreadKind
    status: SideThreadStatus
    anchor: dict[str, Any] | None
    after_item_id: str | None
    question: str
    answer_preview: str | None
    turn_count: int
    follow_up_allowed: bool
    created_at: datetime
    updated_at: datetime


def utf16_length(text: str) -> int:
    """Length in UTF-16 code units, the unit of browser selection offsets."""
    return len(text.encode("utf-16-le")) // 2


def build_prompt(
    kind: SideThreadKind,
    *,
    question: str,
    quote: str | None = None,
    context_before: str | None = None,
    context_after: str | None = None,
) -> str:
    """Render the first turn's instructions after the fork boundary."""
    # The question is one JSON string on a fixed line, so it parses back exactly.
    parts = [_HEADERS[kind], _QUESTION_PREFIX + json.dumps(question, ensure_ascii=False)]
    if kind == "explain":
        if context_before:
            parts.append("\n\nText before the selection:\n" + context_before)
        parts.append("\n\nSelected text:\n" + (quote or ""))
        if context_after:
            parts.append("\n\nText after the selection:\n" + context_after)
    return "".join(parts)


def parse_question(kind: str, prompt: str) -> str:
    """Recover the question from a first-turn prompt built by ``build_prompt``."""
    header = _HEADERS.get(kind)
    if header is None or not prompt.startswith(header + _QUESTION_PREFIX):
        return ""
    line = prompt[len(header) + len(_QUESTION_PREFIX) :].split("\n", 1)[0]
    with contextlib.suppress(ValueError):
        value = json.loads(line)
        if isinstance(value, str):
            return value
    return ""


def _metadata(row: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    metadata = row.delegation_metadata if isinstance(row.delegation_metadata, Mapping) else {}
    thread = metadata.get("side_thread")
    state = metadata.get("side_thread_state")
    if not isinstance(thread, Mapping) or not isinstance(state, Mapping):
        raise ValueError("Malformed side thread metadata")
    return dict(thread), dict(state)


def requester_email(row: Any) -> str | None:
    """Return the requester of a side-thread session row, or None for other rows."""
    if getattr(row, "delegation_mode", None) != SIDE_THREAD_DELEGATION_MODE:
        return None
    thread, _ = _metadata(row)
    email = thread.get("requester_email")
    return email if isinstance(email, str) else None


@dataclass(frozen=True, slots=True)
class TranscriptBoundary:
    """What a side thread's own transcript leaves out of its child stream.

    Events up to ``boundary_seq`` are the copied parent history; ``None`` means
    the copy has not completed, so nothing is the thread's own yet. The
    ``user_message`` of ``initial_turn_id`` is the controller-built first prompt.
    """

    boundary_seq: int | None
    initial_turn_id: str | None


def transcript_boundary(row: Any) -> TranscriptBoundary | None:
    """Return the transcript boundary of a side-thread session row, else None."""
    if getattr(row, "delegation_mode", None) != SIDE_THREAD_DELEGATION_MODE:
        return None
    thread, state = _metadata(row)
    seq = state.get("boundary_seq")
    turn_id = thread.get("initial_turn_id")
    return TranscriptBoundary(
        boundary_seq=seq if isinstance(seq, int) else None,
        initial_turn_id=turn_id if isinstance(turn_id, str) else None,
    )


def _with_state(row: Any, **changes: Any) -> None:
    _, state = _metadata(row)
    row.delegation_metadata = {
        **row.delegation_metadata,
        "side_thread_state": {**state, **changes},
    }


@dataclass(slots=True)
class _LeaseHolder:
    """The newest renewal of a reservation lease held while a fork is provisioned."""

    lease: Any


class SideThreadExecutionFence:
    """Lease guard for one side-thread turn.

    Mutating tools are refused at dispatch and an interrupted turn ends the
    thread for follow-ups, so there is no tool dispatch to recover and the
    retry counters only need to live for this turn.
    """

    def __init__(
        self,
        lease_store: Any,
        lease: Any,
        *,
        deadline_at: datetime,
        on_assistant_event: Callable[[], Awaitable[None]],
        on_response_abandoned: Callable[[], Awaitable[None]],
    ) -> None:
        self.lease_store = lease_store
        self.lease = lease
        self.deadline_at = deadline_at
        self.cancel_event = asyncio.Event()
        self._on_assistant_event = on_assistant_event
        self._on_response_abandoned = on_response_abandoned
        self._recovery_state: dict[str, Any] = {}

    async def assert_current(self, session: Any = None) -> None:
        """Raise when the lease is lost, the turn was cancelled or its time is up."""
        from cognis.core.task_execution import StaleTaskExecutionOwner

        valid = (
            await self.lease_store.is_current_in_session(session, self.lease)
            if session is not None
            else await self.lease_store.is_current(self.lease)
        )
        if self.cancel_event.is_set() or not valid:
            raise StaleTaskExecutionOwner("Side thread execution lease lost")
        if datetime.now(UTC) >= self.deadline_at:
            raise TimeoutError("Side thread turn deadline elapsed")

    async def checkpoint(self, phase: str, **metadata: Any) -> None:
        """Assert ownership at a named turn phase."""
        await self.assert_current()

    async def load_recovery_state(self) -> dict[str, Any]:
        """Return this turn's transient retry counters."""
        return dict(self._recovery_state)

    async def save_recovery_state(self, state: dict[str, Any]) -> None:
        """Keep transient retry counters for the rest of this turn."""
        self._recovery_state = dict(state)

    async def recover_tool_dispatch(self) -> None:
        """Nothing to settle: interrupted turns are never resumed."""

    async def capture_assistant_event(
        self, *, session_id: str, intaris_session_id: str, seq: int, turn_id: str | None
    ) -> None:
        """Tell the requester a new answer segment is readable."""
        await self._on_assistant_event()

    async def discard_streamed_response(self) -> None:
        """Drop the live text of a model response the loop abandoned for a retry."""
        await self._on_response_abandoned()

    async def record_tool_dispatch(
        self, *, session_id: str, turn_id: str, descriptors: list[dict[str, Any]]
    ) -> None:
        """Read-only calls need no dispatch journal."""

    async def complete_tool_dispatch(
        self, *, session_id: str, turn_id: str, call_ids: list[str]
    ) -> None:
        """Read-only calls need no dispatch journal."""

    async def bind_tool_dispatch(
        self,
        call_id: str,
        executor_id: str,
        executor_instance_id: str | None,
        *,
        session_id: str,
        turn_id: str,
        dispatch_state: str,
        executor_retry_attempt: int = 0,
    ) -> None:
        """Read-only calls need no dispatch journal."""


class _AnswerStream:
    """Live answer text of one side-thread turn, throttled, for its requester only.

    Each model response (turn cycle) streams its own accumulated text. A saved
    answer segment flushes the pending text first, so the requester always sees
    the deltas before the segment's ``side_thread_updated``. A response the loop
    abandons for a retry never sends its rest (``discard``).
    """

    def __init__(
        self,
        event_bus: EventBus,
        relay: SideThreadDeltaRelay | None,
        *,
        thread_id: str,
        turn_id: str,
    ) -> None:
        self._event_bus = event_bus
        self._relay = relay
        self._thread_id = thread_id
        self._turn_id = turn_id
        # (requester, conversation_id, turn number), known once the turn has
        # loaded its rows.
        self.target: tuple[str, str, int] | None = None
        self._cycle: int | None = None
        self._text = ""
        self._sent = ""
        self._sent_at = 0.0
        self._count = 0
        # seq of the newest published delta, None before the first.
        self.last_seq: int | None = None
        self._closed = False
        self._send_lock = asyncio.Lock()
        # The trailing send while it still sleeps (and may be cancelled), and
        # every trailing send until it has finished.
        self._sleeping: asyncio.Task[None] | None = None
        self._trailing: set[asyncio.Task[None]] = set()

    async def on_token(self, delta: str, turn_cycle_index: int | None = None) -> None:
        """Accumulate one text delta and publish at most once per interval."""
        cycle = turn_cycle_index or 0
        if cycle != self._cycle:
            await self.flush()
            self._cycle, self._text, self._sent = cycle, "", ""
        self._text += delta
        wait = self._sent_at + DELTA_INTERVAL_SECONDS - time.monotonic()
        if wait <= 0:
            await self.flush()
        elif self._sleeping is None:
            task = asyncio.create_task(self._send_after(wait))
            self._sleeping = task
            self._trailing.add(task)
            task.add_done_callback(self._trailing.discard)

    async def discard(self) -> None:
        """Drop the unsent text of an abandoned response; its retry starts over."""
        self._cancel_sleeping()
        async with self._send_lock:
            self._text, self._sent = "", ""

    async def flush(self) -> None:
        """Publish the current text now if the requester has not seen it."""
        self._cancel_sleeping()
        await self._send()

    async def close(self) -> None:
        """Drop unsent text and wait out any send in progress.

        Called before the turn's outcome is published, so no delta can follow it.
        """
        self._closed = True
        self._cancel_sleeping()
        if self._trailing:
            await asyncio.gather(*self._trailing, return_exceptions=True)
        async with self._send_lock:
            pass

    def _cancel_sleeping(self) -> None:
        if self._sleeping is not None:
            self._sleeping.cancel()
            self._sleeping = None

    async def _send_after(self, wait: float) -> None:
        await asyncio.sleep(wait)
        # Past its sleep the send is no longer cancelled: it may hold the lock.
        self._sleeping = None
        await self._send()

    async def _send(self) -> None:
        async with self._send_lock:
            if (
                self._closed
                or self.target is None
                or self._cycle is None
                or self._text == self._sent
            ):
                return
            requester, conversation_id, turn_number = self.target
            text, cycle = self._text, self._cycle
            self._sent, self._sent_at = text, time.monotonic()
            self._count += 1
            # The thread's turns are serialized and numbered, so seq grows per
            # thread across turns and replicas (well within 2**53).
            seq = turn_number * DELTA_SEQ_PER_TURN + self._count
            self.last_seq = seq
            data = {
                "thread_id": self._thread_id,
                "user_email": requester,
                "conversation_id": conversation_id,
                "turn_id": self._turn_id,
                "cycle": cycle,
                "text": text,
                "seq": seq,
            }
            try:
                # Other replicas get it through Redis; this replica's sockets
                # only through the local bus (the relay skips its own messages).
                if self._relay is not None:
                    self._relay.enqueue(data)
                await self._event_bus.publish(Event(type=EventType.SIDE_THREAD_DELTA, data=data))
            except Exception as exc:
                # Intentional failure isolation: live text only previews what the
                # saved segment delivers, so a lost delta must never fail the turn.
                logger.warning(
                    "side threads: answer delta not published",
                    extra={
                        "extra_data": {
                            "thread_id": self._thread_id,
                            "turn_id": self._turn_id,
                            "error": type(exc).__name__,
                        }
                    },
                )


class SideThreadService:
    """Create, continue and read side threads; owns their turn execution."""

    def __init__(
        self,
        *,
        session_factory: Any,
        session_manager: Any,
        providers: Any,
        session_cache: Any,
        agent_loop: Any,
        agent_registry: Any,
        lease_store: Any,
        event_bus: EventBus,
        after_item_resolver: AfterItemResolver | None = None,
        delta_relay: SideThreadDeltaRelay | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._session_manager = session_manager
        self._providers = providers
        self._session_cache = session_cache
        self._agent_loop = agent_loop
        self._agent_registry = agent_registry
        self._lease_store = lease_store
        self._event_bus = event_bus
        self._after_item_resolver = after_item_resolver
        # Carries live answer text to the other replicas; None without Redis.
        self._delta_relay = delta_relay
        self._owner_prefix = f"side-thread-service:{uuid.uuid4().hex}"
        # Serializes this replica's admissions; the conversation row lock
        # serializes them across replicas.
        self._admission = asyncio.Lock()
        self._turns: dict[str, asyncio.Task[None]] = {}
        # Submitted first questions of running first turns; memory only.
        self._pending_questions: dict[str, str] = {}
        # Turns this replica admitted and has not settled yet: (lease, turn_id).
        self._claims: dict[str, tuple[Any, str]] = {}
        self._settling: set[asyncio.Task[None]] = set()
        self._reconciler: asyncio.Task[None] | None = None
        # Set by the composition root once the cluster transport exists.
        self.cluster_signals: Any = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the reconciler that ends turns orphaned by a lost controller."""
        if self._reconciler is None:
            self._reconciler = asyncio.create_task(self._reconcile_forever())

    async def stop(self) -> None:
        """Stop reconciling and end running turns visibly as interrupted."""
        tasks = [task for task in (self._reconciler, *self._turns.values()) if task is not None]
        self._reconciler = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # Terminal writes that a cancelled turn shielded still run detached.
        await asyncio.gather(*list(self._settling), return_exceptions=True)
        # A turn cancelled before it started never reached its own settlement.
        for thread_id, (lease, turn_id) in list(self._claims.items()):
            self._claims.pop(thread_id, None)
            try:
                await self._finish(thread_id, lease, turn_id, "failed", "interrupted")
            except Exception:
                logger.warning(
                    "side threads: shutdown settlement failed",
                    extra={"extra_data": {"thread_id": thread_id}},
                    exc_info=True,
                )

    def _claim_owner(self) -> str:
        return f"{self._owner_prefix}:{uuid.uuid4().hex}"

    async def _reconcile_forever(self) -> None:
        while True:
            try:
                await self.reconcile_orphaned()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("side threads: reconciliation failed", exc_info=True)
            await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)

    async def reconcile_orphaned(self) -> list[str]:
        """Fail running threads whose owner lost its lease (e.g. a controller restart)."""
        async with self._session_factory() as db:
            candidates = list(
                (
                    await db.execute(
                        select(Session.session_id, Session.conversation_id).where(
                            Session.delegation_mode == SIDE_THREAD_DELEGATION_MODE,
                            Session.status == "active",
                        )
                    )
                ).all()
            )
        recovered = []
        for thread_id, conversation_id in candidates:
            if thread_id not in self._claims and await self._recover_if_orphaned(
                thread_id, conversation_id
            ):
                recovered.append(thread_id)
        return recovered

    async def _recover_if_orphaned(self, thread_id: str, conversation_id: str) -> bool:
        lease = await self._lease_store.acquire(
            _lease_key(conversation_id, thread_id),
            self._claim_owner(),
            ttl_seconds=LEASE_TTL_SECONDS,
        )
        if lease is None:
            return False  # A live owner still runs or provisions the turn.
        try:
            async with self._session_factory() as db:
                row = await get_session_for_update(db, thread_id)
                if (
                    row is None
                    or row.status != "active"
                    or not await self._lease_store.is_current_in_session(db, lease)
                ):
                    return False
                _with_state(row, status="failed", failure_reason="interrupted", turn_id=None)
                row.status = "idle"
                row.idle_since = datetime.now(UTC)
                await db.commit()
                requester, conversation_id = requester_email(row), row.conversation_id
        finally:
            await self._lease_store.release(lease)
        logger.info(
            "side threads: ended orphaned turn",
            extra={"extra_data": {"thread_id": thread_id}},
        )
        await self._publish(thread_id, requester, conversation_id)
        return True

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    async def create(
        self,
        *,
        user_email: str,
        conversation_id: str,
        kind: SideThreadKind,
        question: str,
        anchor: SideThreadAnchor | None = None,
        quote: str | None = None,
        context_before: str | None = None,
        context_after: str | None = None,
    ) -> SideThreadView:
        """Fork the conversation's current session and start the first turn."""
        if kind == "explain":
            if anchor is None or not quote:
                raise SideThreadError(422, "invalid_anchor", "Explain needs a selection")
            if anchor.end - anchor.start != utf16_length(quote):
                raise SideThreadError(422, "invalid_anchor", "Selection does not match the quote")
        elif not question.strip():
            raise SideThreadError(422, "invalid_question", "A question is required")
        thread_id = f"sess_{uuid.uuid4().hex}"
        turn_id = f"turn_{uuid.uuid4().hex}"
        async with self._admission, self._session_factory() as db:
            conversation_row = await get_conversation_for_update(db, conversation_id)
            if (
                conversation_row is None
                or conversation_row.status == "deleted"
                or conversation_row.user_email != user_email
            ):
                raise SideThreadError(404, "not_found", "Conversation not found")
            source_row = (
                await db.get(Session, conversation_row.active_session_id)
                if conversation_row.active_session_id
                else None
            )
            if source_row is None or source_row.parent_session_id is not None:
                raise SideThreadError(409, "conflict", "The conversation has no active session")
            # The lease reserves the slot until the child row is active.
            lease = await self._admit(db, conversation_id, thread_id)
            await db.commit()
        source = _to_session_model(source_row)
        conversation = _to_conversation_model(conversation_row)
        # The slot stays reserved while a slow fork copy runs.
        holder = _LeaseHolder(lease)
        renewal = asyncio.create_task(self._keep_renewed(holder))
        try:
            agent = await self._agent_registry.get(source_row.agent_id)
            if agent is None:
                raise SideThreadError(404, "not_found", "Agent not found")
            with scoped_runtime_context(
                user_email=source.user_email,
                agent_id=source.agent_id,
                agent_owner_email=agent.owner_email,
            ):
                source_intaris_id = source.intaris_session_id or source.session_id
                head = await self._providers.guardrails.read_events(
                    session_id=source_intaris_id, last_n=1, allow_missing_stream=False
                )
                through_seq = int(head.last_seq)
                after_item_id = (
                    await self._after_item_resolver(source, agent.owner_email, through_seq)
                    if kind == "btw" and self._after_item_resolver is not None
                    else None
                )
                child = await provision_forked_child(
                    session_manager=self._session_manager,
                    providers=self._providers,
                    session_cache=self._session_cache,
                    source_session=source,
                    conversation=conversation,
                    agent=agent,
                    session_id=thread_id,
                    mode=SIDE_THREAD_DELEGATION_MODE,
                    # Stored in session metadata: never the question itself.
                    task_description="Side thread",
                    intention=(
                        "Answer a private, read-only side question about the parent "
                        "conversation. Do not change anything."
                    ),
                    delegation_metadata={
                        "internal": True,
                        "side_thread": {
                            "version": PROMPT_VERSION,
                            "requester_email": user_email,
                            "kind": kind,
                            "anchor": anchor.as_metadata() if anchor is not None else None,
                            "after_item_id": after_item_id,
                            # Identifies the controller-built first prompt, which
                            # the thread's transcript does not show.
                            "initial_turn_id": turn_id,
                        },
                        "side_thread_state": {
                            "status": "running",
                            "turn_count": 1,
                            "turn_id": turn_id,
                            "failure_reason": None,
                            "boundary_seq": None,
                        },
                    },
                    through_seq=through_seq,
                )
                boundary = await self._providers.guardrails.read_events(
                    session_id=child.intaris_session_id or child.session_id,
                    last_n=1,
                    allow_missing_stream=False,
                )
            prompt = build_prompt(
                kind,
                question=question,
                quote=quote,
                context_before=context_before,
                context_after=context_after,
            )
            renewal.cancel()
            # Waits without raising the renewal's own cancellation, while a
            # cancellation of this request still propagates and fails the fork.
            await asyncio.wait({renewal})
            lease = holder.lease
            async with self._session_factory() as db:
                row = await get_session_for_update(db, thread_id)
                if row is None or not await self._lease_store.is_current_in_session(db, lease):
                    raise RuntimeError("Side thread reservation was lost")
                _with_state(row, boundary_seq=int(boundary.last_seq))
                await db.commit()
                # No await between the commit and the spawn (see follow_up).
                submitted_question = parse_question(kind, prompt)
                self._spawn_turn(thread_id, lease, turn_id, prompt, question=submitted_question)
        except BaseException:
            renewal.cancel()
            with contextlib.suppress(BaseException):
                await renewal
            if thread_id not in self._turns:
                await self._fail_reserved(thread_id, holder.lease, "provisioning_failed")
            raise
        view = await self._view_by_id(thread_id)
        await self._publish(thread_id, user_email, conversation_id)
        # The caller's own response always carries what it submitted, however
        # far the turn has progressed (or finished) meanwhile.
        return replace(view, question=submitted_question)

    async def follow_up(self, *, user_email: str, thread_id: str, content: str) -> SideThreadView:
        """Start another turn on an idle thread whose fork is still current."""
        if not content.strip():
            raise SideThreadError(422, "invalid_message", "A message is required")
        turn_id = f"turn_{uuid.uuid4().hex}"
        async with self._session_factory() as db:
            probe = await db.get(Session, thread_id)
            if probe is None or requester_email(probe) != user_email:
                raise _not_found()
            conversation_id = probe.conversation_id
        # Lock order: conversation (admission and fork source) before the child.
        async with self._admission, self._session_factory() as db:
            conversation_row = await get_conversation_for_update(db, conversation_id)
            row = await get_session_for_update(db, thread_id)
            if row is None or conversation_row is None or conversation_row.status == "deleted":
                raise _not_found()
            _, state = _metadata(row)
            if row.status == "active" or state.get("status") == "running":
                raise SideThreadError(409, "side_thread_busy", "The side thread is still running")
            if not _follow_up_allowed(row, state, conversation_row):
                raise SideThreadError(
                    409, "side_thread_stale", "The side thread can no longer be continued"
                )
            lease = await self._admit(db, conversation_id, thread_id)
            _with_state(
                row,
                status="running",
                turn_count=int(state.get("turn_count", 0)) + 1,
                turn_id=turn_id,
                failure_reason=None,
            )
            row.status = "active"
            row.idle_since = None
            # Claim before commit: if the request is cancelled after the commit,
            # stop() still settles a turn that never spawned.
            self._claims[thread_id] = (lease, turn_id)
            try:
                await db.commit()
            except BaseException:
                if self._claims.get(thread_id) == (lease, turn_id):
                    del self._claims[thread_id]
                raise
            # No await between the commit and the spawn: a cancellation during
            # session cleanup can no longer strand the claimed turn.
            self._spawn_turn(thread_id, lease, turn_id, content)
        view = await self._view_by_id(thread_id)
        await self._publish(thread_id, user_email, conversation_id)
        return view

    async def get(self, *, user_email: str, thread_id: str) -> SideThreadView:
        """Return one of the caller's threads; others' threads do not exist."""
        async with self._session_factory() as db:
            row = await db.get(Session, thread_id)
            conversation_row = await db.get(Conversation, row.conversation_id) if row else None
        if (
            row is None
            or requester_email(row) != user_email
            or conversation_row is None
            or conversation_row.status == "deleted"
        ):
            raise _not_found()
        if row.status == "active" and thread_id not in self._claims:
            await self._recover_if_orphaned(thread_id, row.conversation_id)
        return await self._view_by_id(thread_id)

    async def live_text_allowed(
        self, *, user_email: str, thread_id: str, turn_id: str, seq: int
    ) -> bool:
        """Whether relayed delta ``seq`` of ``turn_id`` may still reach ``user_email``.

        The requester and conversation predicate of ``get``, plus the turn still
        running and the delta newer than the turn's last saved segment, so
        relayed text never follows the outcome or a saved segment it belongs to.
        One metadata read; no Intaris access.
        """
        async with self._session_factory() as db:
            row = await db.get(Session, thread_id)
            conversation_row = await db.get(Conversation, row.conversation_id) if row else None
        if (
            row is None
            or requester_email(row) != user_email
            or conversation_row is None
            or conversation_row.status == "deleted"
        ):
            return False
        _, state = _metadata(row)
        seal = state.get("delta_seal")
        return (
            state.get("status") == "running"
            and state.get("turn_id") == turn_id
            and (not isinstance(seal, int) or seq > seal)
        )

    async def list_for_conversation(
        self, *, user_email: str, conversation_id: str
    ) -> list[SideThreadView]:
        """Return the caller's newest threads in one conversation."""
        async with self._session_factory() as db:
            rows = list(
                (
                    await db.scalars(
                        select(Session)
                        .where(
                            Session.conversation_id == conversation_id,
                            Session.delegation_mode == SIDE_THREAD_DELEGATION_MODE,
                            Session.user_email == user_email,
                        )
                        .order_by(Session.started_at.desc(), Session.session_id.desc())
                        .limit(MAX_LISTED_THREADS)
                    )
                ).all()
            )
        mine = [row for row in rows if requester_email(row) == user_email]
        semaphore = asyncio.Semaphore(4)

        async def view(row: Session) -> SideThreadView:
            async with semaphore:
                return await self._view_by_id(row.session_id)

        return list(await asyncio.gather(*(view(row) for row in mine)))

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    async def _admit(self, db: Any, conversation_id: str, thread_id: str) -> Any:
        """Claim a turn slot; the caller holds the conversation row lock."""
        running = await db.scalar(
            select(func.count())
            .select_from(CoordinationLeaseRow)
            .where(
                CoordinationLeaseRow.resource_key.startswith(
                    f"{LEASE_PREFIX}{conversation_id}:", autoescape=True
                ),
                CoordinationLeaseRow.lease_expires_at > database_now_expression(db),
            )
        )
        if int(running or 0) >= MAX_RUNNING_PER_CONVERSATION:
            raise SideThreadError(
                429, "side_thread_limit", "Too many side threads are running in this conversation"
            )
        lease = await self._lease_store.acquire_in_session(
            db,
            _lease_key(conversation_id, thread_id),
            self._claim_owner(),
            ttl_seconds=LEASE_TTL_SECONDS,
        )
        if lease is None:
            raise SideThreadError(409, "side_thread_busy", "The side thread is still running")
        return lease

    async def _keep_renewed(self, holder: _LeaseHolder) -> None:
        """Renew a reservation until cancelled; a lost lease is detected at commit."""
        while True:
            await asyncio.sleep(LEASE_RENEW_SECONDS)
            try:
                renewed = await self._lease_store.renew(holder.lease, ttl_seconds=LEASE_TTL_SECONDS)
            except Exception:
                logger.warning("side threads: reservation renewal failed", exc_info=True)
                return
            if renewed is None:
                return
            holder.lease = renewed

    def _spawn_turn(
        self,
        thread_id: str,
        lease: Any,
        turn_id: str,
        prompt: str,
        *,
        question: str | None = None,
    ) -> None:
        self._claims[thread_id] = (lease, turn_id)
        task = asyncio.create_task(self._own_turn(thread_id, lease, turn_id, prompt))
        self._turns[thread_id] = task
        if question is not None:
            # Shown until the turn has recorded its prompt in Intaris.
            self._pending_questions[thread_id] = question

        def forget(done: asyncio.Task[None]) -> None:
            if self._turns.get(thread_id) is done:
                del self._turns[thread_id]
                self._pending_questions.pop(thread_id, None)

        task.add_done_callback(forget)

    async def _own_turn(self, thread_id: str, lease: Any, turn_id: str, prompt: str) -> None:
        from cognis.core.task_execution import StaleTaskExecutionOwner

        stream = _AnswerStream(
            self._event_bus, self._delta_relay, thread_id=thread_id, turn_id=turn_id
        )

        async def segment_saved() -> None:
            # The streamed text first, then its seal, then the pointer to the
            # saved segment.
            await stream.flush()
            if stream.last_seq is not None:
                await self._seal_deltas(thread_id, lease, turn_id, stream.last_seq)
            await self._publish_by_id(thread_id)

        fence = SideThreadExecutionFence(
            self._lease_store,
            lease,
            deadline_at=datetime.now(UTC) + timedelta(seconds=TURN_DEADLINE_SECONDS),
            on_assistant_event=segment_saved,
            on_response_abandoned=stream.discard,
        )
        work = asyncio.create_task(self._execute(thread_id, turn_id, prompt, fence, stream))

        async def renew() -> None:
            while not work.done():
                await asyncio.sleep(LEASE_RENEW_SECONDS)
                try:
                    renewed = await self._lease_store.renew(
                        fence.lease, ttl_seconds=LEASE_TTL_SECONDS
                    )
                except Exception:
                    renewed = None
                if renewed is None:
                    fence.cancel_event.set()
                    work.cancel()
                    return
                fence.lease = renewed

        renewal = asyncio.create_task(renew())
        outcome: tuple[str, str | None] | None = None
        try:
            outcome = await work
        except StaleTaskExecutionOwner:
            outcome = None  # Another owner holds the thread; it decides the outcome.
        except asyncio.CancelledError:
            outcome = ("failed", "interrupted") if not fence.cancel_event.is_set() else None
            raise
        except TimeoutError:
            outcome = ("failed", "timeout")
        except Exception as exc:
            logger.warning(
                "side threads: turn failed",
                extra={"extra_data": {"thread_id": thread_id, "error": type(exc).__name__}},
                exc_info=True,
            )
            outcome = ("failed", type(exc).__name__)
        finally:
            renewal.cancel()
            if not work.done():
                work.cancel()
            for task in (work, renewal):
                with contextlib.suppress(BaseException):
                    await task
            # No live text may follow the outcome published below.
            with contextlib.suppress(BaseException):
                await stream.close()
            if self._claims.get(thread_id, (None, None))[1] == turn_id:
                del self._claims[thread_id]
            # The terminal write survives the cancellation that ends this task;
            # stop() awaits it through _settling.
            settle = asyncio.create_task(
                self._finish(thread_id, fence.lease, turn_id, *outcome)
                if outcome is not None
                else self._release(fence.lease)
            )
            self._settling.add(settle)
            settle.add_done_callback(self._settling.discard)
            await asyncio.shield(settle)

    async def _release(self, lease: Any) -> None:
        await self._lease_store.release(lease)

    async def _execute(
        self,
        thread_id: str,
        turn_id: str,
        prompt: str,
        fence: SideThreadExecutionFence,
        stream: _AnswerStream,
    ) -> tuple[str, str | None]:
        remaining = (fence.deadline_at - datetime.now(UTC)).total_seconds()
        async with asyncio.timeout(remaining):
            return await self._execute_within_deadline(thread_id, turn_id, prompt, fence, stream)

    async def _execute_within_deadline(
        self,
        thread_id: str,
        turn_id: str,
        prompt: str,
        fence: SideThreadExecutionFence,
        stream: _AnswerStream,
    ) -> tuple[str, str | None]:
        async with self._session_factory() as db:
            child_row = await db.get(Session, thread_id)
            parent_row = (
                await db.get(Session, child_row.parent_session_id)
                if child_row is not None and child_row.parent_session_id
                else None
            )
            conversation_row = (
                await db.get(Conversation, child_row.conversation_id) if child_row else None
            )
        if child_row is None or parent_row is None or conversation_row is None:
            raise RuntimeError("Side thread lineage is unavailable")
        agent = await self._agent_registry.get(parent_row.agent_id)
        if agent is None:
            raise RuntimeError("Side thread agent is unavailable")
        child = _to_session_model(child_row)
        requester = requester_email(child_row)
        if requester is not None:
            _, state = _metadata(child_row)
            stream.target = (
                requester,
                child_row.conversation_id,
                int(state.get("turn_count", 0)),
            )
        with scoped_runtime_context(
            user_email=child.user_email,
            agent_id=child.agent_id,
            agent_owner_email=agent.owner_email,
        ):
            output = await self._agent_loop.run_internal_child_session(
                child_session=child,
                conversation=_to_conversation_model(conversation_row),
                agent=agent,
                prompt=prompt,
                parent_session=_to_session_model(parent_row),
                cancel_event=fence.cancel_event,
                execution_fence=fence,
                session_policy={"read_only_required": True},
                # Recorded on the turn's events: the first turn's prompt is
                # found by it (see ``TranscriptBoundary``).
                turn_id=turn_id,
                on_token=stream.on_token,
            )
        if output is None:
            return "failed", "no_output"
        if output.error or (output.outcome is not None and output.outcome.status == "failed"):
            metadata = output.metadata
            full = metadata.get("context_pressure") or metadata.get("provider_context_overflow")
            return "failed", "context_full" if full else "incomplete"
        return "completed", None

    async def _finish(
        self, thread_id: str, lease: Any, turn_id: str, status: str, reason: str | None
    ) -> None:
        try:
            async with self._session_factory() as db:
                row = await get_session_for_update(db, thread_id)
                if row is None or not await self._lease_store.is_current_in_session(db, lease):
                    return
                _, state = _metadata(row)
                if state.get("turn_id") != turn_id:
                    return
                _with_state(row, status=status, failure_reason=reason, turn_id=None)
                row.status = "idle"
                row.idle_since = datetime.now(UTC)
                # Free the running slot in the same commit that ends the turn.
                await self._lease_store.release_in_session(db, lease)
                await db.commit()
                requester, conversation_id = requester_email(row), row.conversation_id
        finally:
            await self._lease_store.release(lease)
        await self._publish(thread_id, requester, conversation_id)

    async def _fail_reserved(self, thread_id: str, lease: Any, reason: str) -> None:
        """End a thread whose reservation was created but never started a turn."""
        try:
            async with self._session_factory() as db:
                row = await get_session_for_update(db, thread_id)
                if (
                    row is not None
                    and row.status == "active"
                    and await self._lease_store.is_current_in_session(db, lease)
                ):
                    _with_state(row, status="failed", failure_reason=reason, turn_id=None)
                    row.status = "idle"
                    row.idle_since = datetime.now(UTC)
                    await db.commit()
        finally:
            await self._lease_store.release(lease)

    # ------------------------------------------------------------------
    # Projection
    # ------------------------------------------------------------------

    async def _seal_deltas(self, thread_id: str, lease: Any, turn_id: str, seq: int) -> None:
        """Record that deltas up to ``seq`` are covered by a saved segment.

        Relayed deltas reach other replicas over Redis, independently of the
        saved segment's cluster signal; ``live_text_allowed`` drops any up to
        the seal that arrive late.
        """
        async with self._session_factory() as db:
            row = await get_session_for_update(db, thread_id)
            if row is None or not await self._lease_store.is_current_in_session(db, lease):
                return
            _, state = _metadata(row)
            if state.get("turn_id") != turn_id:
                return
            _with_state(row, delta_seal=seq)
            await db.commit()

    async def _publish(self, thread_id: str, requester: str | None, conversation_id: str) -> None:
        if requester is None:
            return
        # Pointers only: canonical content never travels on the event bus.
        await self._event_bus.publish(
            Event(
                type=EventType.SIDE_THREAD_UPDATED,
                data={
                    "thread_id": thread_id,
                    "user_email": requester,
                    "conversation_id": conversation_id,
                },
            )
        )
        if self.cluster_signals is not None:
            from cognis.core.cluster_signals import ClusterSignalKind, ClusterSignalScope

            await self.cluster_signals.publish(
                ClusterSignalKind.SIDE_THREAD_CHANGED,
                scope=ClusterSignalScope(
                    owner_token=self.cluster_signals.owner_token(requester),
                    session_id=thread_id,
                ),
                revision=uuid.uuid4().hex,
            )

    async def _publish_by_id(self, thread_id: str) -> None:
        async with self._session_factory() as db:
            row = await db.get(Session, thread_id)
        if row is not None:
            await self._publish(thread_id, requester_email(row), row.conversation_id)

    async def _view_by_id(self, thread_id: str) -> SideThreadView:
        async with self._session_factory() as db:
            row = await db.get(Session, thread_id)
            if row is None:
                raise _not_found()
            conversation_row = await db.get(Conversation, row.conversation_id)
            agent_row = await db.get(Agent, row.agent_id)
        thread, state = _metadata(row)
        question, answer = await self._read_texts(row, thread, state, agent_row)
        if not question:
            question = self._pending_questions.get(thread_id, "")
        status: SideThreadStatus = state.get("status", "failed")
        return SideThreadView(
            thread_id=row.session_id,
            conversation_id=row.conversation_id,
            requester_email=str(thread.get("requester_email")),
            kind=thread["kind"],
            status=status,
            anchor=thread.get("anchor"),
            after_item_id=thread.get("after_item_id"),
            question=question,
            answer_preview=answer,
            turn_count=int(state.get("turn_count", 0)),
            follow_up_allowed=status != "running"
            and conversation_row is not None
            and _follow_up_allowed(row, state, conversation_row),
            created_at=row.started_at,
            updated_at=row.updated_at or row.started_at,
        )

    async def _read_texts(
        self,
        row: Any,
        thread: Mapping[str, Any],
        state: Mapping[str, Any],
        agent_row: Any,
    ) -> tuple[str, str | None]:
        boundary = state.get("boundary_seq")
        if not isinstance(boundary, int):
            return "", None
        intaris_id = row.intaris_session_id or row.session_id
        with scoped_runtime_context(
            user_email=row.user_email,
            agent_id=row.agent_id,
            agent_owner_email=getattr(agent_row, "owner_email", None),
        ):
            first, last = await asyncio.gather(
                self._providers.guardrails.read_events(
                    session_id=intaris_id,
                    after_seq=boundary,
                    types=["user_message"],
                    limit=1,
                    allow_missing_stream=True,
                ),
                self._providers.guardrails.read_events(
                    session_id=intaris_id,
                    types=["assistant_message"],
                    last_n=1,
                    allow_missing_stream=True,
                ),
            )
        question = ""
        for event in first.events:
            content = (event.get("data") or {}).get("content")
            if int(event.get("seq", 0)) > boundary and isinstance(content, str):
                question = parse_question(str(thread.get("kind")), content)
                break
        answer = None
        for event in last.events:
            content = (event.get("data") or {}).get("content")
            if int(event.get("seq", 0)) > boundary and isinstance(content, str) and content:
                answer = compact_snippet(content, max_chars=ANSWER_PREVIEW_CHARS)
        return question, answer


def _follow_up_allowed(row: Any, state: Mapping[str, Any], conversation_row: Any) -> bool:
    return (
        state.get("failure_reason") not in _FINAL_FAILURES
        # Without a recorded boundary the fork copy never completed.
        and state.get("boundary_seq") is not None
        and conversation_row.status not in {"deleted", "archived"}
        # Compaction, /new and undo move the active session: the fork is stale.
        and conversation_row.active_session_id == row.parent_session_id
    )
