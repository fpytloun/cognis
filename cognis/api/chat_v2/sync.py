"""Snapshot, sync, and backfill orchestration for Chat v2."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from pydantic import Field

from cognis.api.chat_v2.cursors import (
    ChatCursorError,
    CursorLineageEntry,
    CursorSessionWatermark,
    InternalChatCursorPayload,
    encode_cursor,
    validate_cursor,
)
from cognis.api.chat_v2.event_store import (
    RawSessionEvent,
    SessionEventPage,
    SessionEventStore,
    SessionWatermark,
)
from cognis.api.chat_v2.item_keys import KIND_RANK, runtime_timeline_sort_key
from cognis.api.chat_v2.message_metadata import project_message_metadata
from cognis.api.chat_v2.normalizer import normalize_session_events
from cognis.api.chat_v2.projector import project_timeline
from cognis.api.chat_v2.schemas import (
    ChatResetReason,
    ChatSnapshot,
    ChatSyncResponse,
    ChatViewOp,
    ConversationStateView,
    ConversationSummary,
    MessageTimelineItem,
    QueueMessage,
    QueueState,
    ReplaceConversationOp,
    ReplaceQueueOp,
    ReplaceStateOp,
    RuntimeActiveTurn,
    RuntimeAuthority,
    RuntimeOverlaySnapshot,
    StrictModel,
    TimelineBackfillResponse,
    TimelineItem,
    TimelineScope,
    TimelineWindow,
    UpsertTimelineItemOp,
)
from cognis.api.chat_v2.sync_metrics import SNAPSHOT_SYNC_METRICS
from cognis.api.datetimes import utc_datetime
from cognis.models.config import GenerationPerformanceSnapshot

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2
# v13: tool-result previews are unframed on the server, including legacy wrappers.
PROJECTION_VERSION = "chat-v2-projection-v13"
_projection_version = PROJECTION_VERSION
SNAPSHOT_SESSION_EVENT_LIMIT = 5_000
SNAPSHOT_WINDOW_EVENT_LIMIT = 800
SNAPSHOT_INITIAL_SESSION_FANOUT = 1
SNAPSHOT_MAX_SESSION_FANOUT = 8
COMPACTION_SEED_WINDOW = 32
_SNAPSHOT_PROJECTION_CACHE_MAX_CONVERSATIONS = 32

# Process-scoped runtime epoch component. The runtime revision counter used for
# WebSocket runtime overlays is an in-memory, per-conversation counter that
# resets to 0 whenever the process restarts. If the epoch stayed constant
# across restarts, a client that had already applied a higher revision would
# silently drop every post-restart runtime frame (the client only accepts a
# strictly greater revision for the same epoch), freezing the live turn until a
# recovery snapshot.
#
# Binding the epoch to a per-process id makes a restart (or a reconnect to a
# different replica) produce a NEW epoch, which the client treats as a clean
# wholesale replacement of the overlay instead of a drop. This is the durable
# fix for "streaming stuck / one device ahead of another" after a restart or
# across replicas.
RUNTIME_PROCESS_EPOCH = uuid.uuid4().hex


def runtime_epoch_for(scope_key: str) -> str:
    """Return the process-scoped runtime epoch for one timeline view."""

    return f"timeline:{scope_key}:{RUNTIME_PROCESS_EPOCH}"


def current_projection_version() -> str:
    return _projection_version


def advance_projection_generation() -> str:
    global _projection_version
    _projection_version = f"{PROJECTION_VERSION}-e2e-{uuid.uuid4().hex}"
    clear_chat_v2_read_caches()
    return _projection_version


SYNC_DEFAULT_LIMIT = 500
SYNC_MIN_LIMIT = 1
SYNC_MAX_LIMIT = 1_000
BACKFILL_DEFAULT_LIMIT = 100
BACKFILL_MIN_LIMIT = 1
BACKFILL_MAX_LIMIT = 200
CURSOR_TTL = timedelta(days=30)


class ChatV2SyncError(ValueError):
    """Raised when a Chat v2 sync request is invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ConversationSessionRef(StrictModel):
    """Session lineage entry used by Chat v2 projection orchestration."""

    session_id: str
    event_store_session_id: str
    store: str = "intaris"
    role: str = "root"
    ordinal: int = Field(ge=0)
    status: str | None = None
    completion_reason: str | None = None
    previous_session_id: str | None = None
    reader: Any | None = Field(default=None, exclude=True, repr=False)
    authority_token: str | None = Field(default=None, exclude=True, repr=False)


class RuntimeOverlayInput(StrictModel):
    """Framework-neutral runtime overlay inputs collected by the route layer."""

    runtime_epoch: str
    runtime_revision: int = Field(ge=0)
    active_turn: dict[str, Any] | None = None
    authority: RuntimeAuthority | None = None
    volatile_items: list[TimelineItem] = Field(default_factory=list)
    volatile_items_complete: bool = False
    context_usage: dict[str, Any] | None = None
    last_generation: GenerationPerformanceSnapshot | None = None


class _EventWindow(StrictModel):
    events: list[RawSessionEvent] = Field(default_factory=list)
    has_more_before: bool = False
    before_positions: list[CursorSessionWatermark] = Field(default_factory=list)


EventPostProcessor = Callable[[list[RawSessionEvent]], Awaitable[list[RawSessionEvent]]]
_SnapshotProjectionKey = tuple[
    str,
    tuple[tuple[str, str, int, str | None], ...],
    tuple[tuple[str, str, int], ...],
    int,
    str,
    bool,
]
_SNAPSHOT_PROJECTION_CACHE: OrderedDict[
    _SnapshotProjectionKey,
    tuple[TimelineWindow, bool, CursorSessionWatermark | None],
] = OrderedDict()


def clear_chat_v2_read_caches() -> None:
    """Clear process-local Chat v2 read/projection caches."""

    _SNAPSHOT_PROJECTION_CACHE.clear()


def invalidate_chat_v2_snapshot_projection(scope_key: str) -> None:
    """Evict process-local snapshot projections for one conversation scope."""

    for key in tuple(_SNAPSHOT_PROJECTION_CACHE):
        if key[0] == scope_key:
            _SNAPSHOT_PROJECTION_CACHE.pop(key, None)


async def build_chat_snapshot(
    *,
    scope: TimelineScope,
    conversation: ConversationSummary | None,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    cursor_secret: str,
    queue: QueueState | None = None,
    state: ConversationStateView | None = None,
    runtime_input: RuntimeOverlayInput | None = None,
    event_post_processor: EventPostProcessor | None = None,
    event_post_processor_cache_key: str | None = None,
    session_cache: Any = None,
    initial_read_window: int | None = None,
    strict_pairing: bool = False,
    history_from_timeline: bool = False,
    now: datetime | None = None,
) -> ChatSnapshot:
    """Build an authoritative Chat v2 snapshot from current session events.

    ``history_from_timeline`` is set for scopes whose history is only the
    projected timeline (side threads), not the owning conversation's.
    """

    snapshot_started = time.perf_counter()
    current_time = now or datetime.now(UTC)
    read_window = (
        SNAPSHOT_WINDOW_EVENT_LIMIT if initial_read_window is None else initial_read_window
    )
    SNAPSHOT_SYNC_METRICS.observe_lineage(len(session_refs))
    stage_started = time.perf_counter()
    watermarks = await _read_high_watermarks(
        session_refs=session_refs,
        event_store=event_store,
        session_cache=session_cache,
    )
    SNAPSHOT_SYNC_METRICS.observe_stage("watermarks", time.perf_counter() - stage_started)
    processor_cache_key = (
        event_post_processor_cache_key
        if event_post_processor is not None and event_post_processor_cache_key is not None
        else "none"
    )
    cache_key = _snapshot_projection_cache_key(
        conversation_id=scope.key,
        session_refs=session_refs,
        watermarks=watermarks,
        limit=read_window,
        event_post_processor_cache_key=processor_cache_key,
        strict_pairing=strict_pairing,
    )
    cached_projection = (
        _snapshot_projection_cache_get(cache_key)
        if event_post_processor is None or event_post_processor_cache_key is not None
        else None
    )
    if cached_projection is not None:
        projected_window, has_more_before, before_position = cached_projection
    else:
        stage_started = time.perf_counter()
        window = await _read_latest_window(
            session_refs=session_refs,
            event_store=event_store,
            initial_read_window=read_window,
            session_cache=session_cache,
            record_metrics=True,
        )
        SNAPSHOT_SYNC_METRICS.observe_stage("window_read", time.perf_counter() - stage_started)
        before_position = _earliest_event_position(window.events)
        if event_post_processor is not None:
            stage_started = time.perf_counter()
            window = window.model_copy(update={"events": await event_post_processor(window.events)})
            SNAPSHOT_SYNC_METRICS.observe_stage("postprocess", time.perf_counter() - stage_started)
        stage_started = time.perf_counter()
        hydrated_events = await _hydrate_window_pairings(
            list(window.events),
            session_refs=session_refs,
            event_store=event_store,
            session_cache=session_cache,
            strict=strict_pairing,
        )
        SNAPSHOT_SYNC_METRICS.observe_stage("pairing", time.perf_counter() - stage_started)
        stage_started = time.perf_counter()
        projected_window = _project_window(hydrated_events)
        SNAPSHOT_SYNC_METRICS.observe_stage("projection", time.perf_counter() - stage_started)
        has_more_before = window.has_more_before
        if event_post_processor is None or event_post_processor_cache_key is not None:
            _snapshot_projection_cache_put(
                cache_key,
                (projected_window, has_more_before, before_position),
            )
    timeline = projected_window.model_copy(
        update={
            "has_more_before": has_more_before,
            "history_start_exact": True,
            "before_cursor": _encode_before_cursor(
                conversation_id=scope.key,
                session_refs=session_refs,
                source_position=before_position,
                cursor_secret=cursor_secret,
                now=current_time,
            )
            if has_more_before
            else None,
        }
    )
    cursor = _encode_cursor(
        conversation_id=scope.key,
        session_refs=session_refs,
        events=[],
        watermarks=watermarks,
        cursor_secret=cursor_secret,
        now=current_time,
    )
    if history_from_timeline and conversation is not None:
        conversation = conversation.model_copy(
            update={"has_message_history": bool(timeline.items) or has_more_before}
        )
    snapshot = ChatSnapshot(
        projection_version=current_projection_version(),
        scope=scope,
        conversation=conversation,
        timeline=timeline,
        state=state or _empty_state(current_time),
        queue=queue or QueueState(messages=[], queued_count=0),
        runtime=_runtime_overlay(runtime_input, generated_at=current_time),
        cursor=cursor,
        server_time=current_time.isoformat(),
    )
    SNAPSHOT_SYNC_METRICS.observe_stage("total", time.perf_counter() - snapshot_started)
    return snapshot


async def build_chat_sync_response(
    *,
    scope: TimelineScope,
    cursor: str,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    cursor_secret: str,
    limit: int = SYNC_DEFAULT_LIMIT,
    conversation: ConversationSummary | None = None,
    queue: QueueState | None = None,
    state: ConversationStateView | None = None,
    runtime_input: RuntimeOverlayInput | None = None,
    event_post_processor: EventPostProcessor | None = None,
    event_post_processor_cache_key: str | None = None,
    session_cache: Any = None,
    history_from_timeline: bool = False,
    now: datetime | None = None,
) -> ChatSyncResponse:
    """Build a conservative cursor-checked incremental sync response."""

    del event_post_processor_cache_key
    validated_limit = validate_sync_limit(limit)
    current_time = now or datetime.now(UTC)
    try:
        previous = validate_cursor(
            cursor,
            cursor_secret,
            scope_key=scope.key,
            projection_version=current_projection_version(),
            now=current_time,
        )
    except ChatCursorError as exc:
        if exc.code == "cursor_invalid":
            raise
        return _reset_sync_response(
            scope=scope,
            cursor_before=cursor,
            reason=_cursor_error_reason(exc),
            runtime_input=runtime_input,
            now=current_time,
        )

    if _cursor_lineage(previous) != _lineage_entries(session_refs):
        return _reset_sync_response(
            scope=scope,
            cursor_before=cursor,
            reason="lineage_changed",
            runtime_input=runtime_input,
            now=current_time,
        )

    raw_events, watermarks, range_too_large = await _read_events_after_cursor(
        session_refs=session_refs,
        event_store=event_store,
        previous=previous,
        limit=validated_limit + 1,
        session_cache=session_cache,
    )
    if range_too_large or len(raw_events) > validated_limit:
        return _reset_sync_response(
            scope=scope,
            cursor_before=cursor,
            reason="range_too_large",
            runtime_input=runtime_input,
            now=current_time,
        )
    if event_post_processor is not None:
        raw_events = await event_post_processor(raw_events)
    raw_events = await _hydrate_window_pairings(
        raw_events,
        session_refs=session_refs,
        event_store=event_store,
        session_cache=session_cache,
    )
    timeline = _project_window(raw_events)
    touched_items = timeline.items
    if len(touched_items) > validated_limit:
        return _reset_sync_response(
            scope=scope,
            cursor_before=cursor,
            reason="range_too_large",
            runtime_input=runtime_input,
            now=current_time,
        )
    cursor_after = _encode_cursor_for_watermarks(
        conversation_id=scope.key,
        session_refs=session_refs,
        watermarks=watermarks,
        cursor_secret=cursor_secret,
        now=current_time,
        view_revision=_view_revision(watermarks),
    )

    ops: list[ChatViewOp] = [UpsertTimelineItemOp(item=item) for item in touched_items]
    if history_from_timeline and conversation is not None:
        # A delta proves history only when it adds items; otherwise the
        # client keeps the value of its snapshot.
        conversation = (
            conversation.model_copy(update={"has_message_history": True}) if touched_items else None
        )
    if conversation is not None:
        ops.insert(0, ReplaceConversationOp(conversation=conversation))
    if state is not None:
        ops.append(ReplaceStateOp(state=state))
    if queue is not None:
        ops.append(ReplaceQueueOp(queue=queue))

    return ChatSyncResponse(
        projection_version=current_projection_version(),
        scope=scope,
        conversation_id=scope.conversation_id,
        cursor_before=cursor,
        cursor_after=cursor_after,
        ops=ops,
        cycle_states=timeline.cycle_states,
        runtime=_runtime_overlay(runtime_input, generated_at=current_time),
        reset_required=False,
        has_more=False,
        server_time=current_time.isoformat(),
    )


async def build_timeline_backfill_response(
    *,
    scope: TimelineScope,
    before: str | None,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    cursor_secret: str,
    limit: int = BACKFILL_DEFAULT_LIMIT,
    event_post_processor: EventPostProcessor | None = None,
    session_cache: Any = None,
    strict_pairing: bool = False,
    now: datetime | None = None,
) -> TimelineBackfillResponse:
    """Build an older timeline page.

    Phase 4 keeps this intentionally simple and deterministic by projecting the
    available canonical window and slicing before a timeline item ID. Later
    phases can optimize the source reads without changing the public response.
    """

    validated_limit = validate_backfill_limit(limit)
    current_time = now or datetime.now(UTC)
    window = await _read_backfill_window(
        conversation_id=scope.key,
        before=before,
        session_refs=session_refs,
        event_store=event_store,
        cursor_secret=cursor_secret,
        limit=validated_limit,
        session_cache=session_cache,
        now=current_time,
    )
    before_position = _earliest_event_position(window.events)
    if event_post_processor is not None:
        window = window.model_copy(update={"events": await event_post_processor(window.events)})
    hydrated_events = await _hydrate_window_pairings(
        list(window.events),
        session_refs=session_refs,
        event_store=event_store,
        session_cache=session_cache,
        strict=strict_pairing,
    )
    page = _project_window(hydrated_events)
    page_items = page.items
    return TimelineBackfillResponse(
        projection_version=current_projection_version(),
        scope=scope,
        conversation_id=scope.conversation_id,
        items=page_items,
        cycle_states=page.cycle_states,
        has_more_before=window.has_more_before,
        before_cursor=_encode_before_cursor(
            conversation_id=scope.key,
            session_refs=session_refs,
            source_position=before_position,
            cursor_secret=cursor_secret,
            now=current_time,
            before_positions=window.before_positions,
        )
        if window.has_more_before
        else None,
        history_start_exact=True,
        server_time=current_time.isoformat(),
    )


def validate_sync_limit(limit: int) -> int:
    return _validate_limit(limit, minimum=SYNC_MIN_LIMIT, maximum=SYNC_MAX_LIMIT)


def validate_backfill_limit(limit: int) -> int:
    return _validate_limit(limit, minimum=BACKFILL_MIN_LIMIT, maximum=BACKFILL_MAX_LIMIT)


def conversation_summary_from_row(row: Any) -> ConversationSummary:
    """Convert a store conversation row into a Chat v2 conversation summary."""

    created_at = getattr(row, "created_at", None)
    last_message_at = getattr(row, "last_message_at", None)
    return ConversationSummary(
        conversation_id=str(row.conversation_id),
        title=_str_or_none(getattr(row, "title", None)),
        agent_id=str(row.agent_id),
        agent_profile_id=_str_or_none(getattr(row, "agent_profile_id", None)),
        project_id=_str_or_none(getattr(row, "project_id", None)),
        status=str(getattr(row, "status", "active")),
        active_session_id=_str_or_none(getattr(row, "active_session_id", None)),
        last_message_at=_iso_or_none(last_message_at),
        last_read_at=_iso_or_none(getattr(row, "last_read_at", None)),
        has_message_history=bool(
            created_at is not None and last_message_at is not None and last_message_at > created_at
        ),
    )


def queue_state_from_messages(messages: Sequence[dict[str, Any]]) -> QueueState:
    """Convert scheduler queued-message snapshots into Chat v2 queue state."""

    queue_messages = [
        QueueMessage(
            queue_id=str(item.get("queue_id")),
            client_message_id=_str_or_none(item.get("client_message_id")),
            client_txn_id=_str_or_none(item.get("client_txn_id")),
            content=str(item.get("content") or ""),
            kind=(
                "automatic_continuation" if item.get("kind") == "automatic_continuation" else None
            ),
            continuation_reason=_str_or_none(item.get("continuation_reason")),
            attachments=list(item.get("attachments") or []),
            position=int(item.get("position") or index),
            created_at=_str_or_none(item.get("created_at")),
            updated_at=_str_or_none(item.get("updated_at")),
            status=cast(
                Literal["queued", "recoverable", "committing"],
                item.get("status")
                if item.get("status") in {"queued", "recoverable", "committing"}
                else "queued",
            ),
            cancel_requested=bool(item.get("cancel_requested")),
            can_edit=bool(item.get("can_edit")),
        )
        for index, item in enumerate(messages, start=1)
        if item.get("queue_id")
    ]
    return QueueState(messages=queue_messages, queued_count=len(queue_messages))


def state_view_from_snapshot(
    snapshot: Any, *, now: datetime | None = None
) -> ConversationStateView:
    """Convert the existing conversation-state envelope into the v2 state view."""

    current_time = now or datetime.now(UTC)
    if snapshot is None:
        return _empty_state(current_time)
    if hasattr(snapshot, "model_dump"):
        raw = snapshot.model_dump(mode="json")
    elif isinstance(snapshot, dict):
        raw = snapshot
    else:
        raw = {}
    return ConversationStateView(
        state_version=int(raw.get("state_version") or 0),
        snapshot_generated_at=str(raw.get("snapshot_generated_at") or current_time.isoformat()),
        capabilities=list(raw.get("capabilities") or []),
        active_turn=dict(raw.get("active_turn") or {}),
        pending=dict(raw.get("pending") or {}),
        active_session=dict(raw.get("active_session") or {}),
        task=dict(raw["task"]) if isinstance(raw.get("task"), dict) else None,
    )


async def runtime_input_from_scheduler(
    *,
    conversation_id: str,
    scope_key: str | None = None,
    scope_session_ids: Sequence[str] | None = None,
    active_session_id: str | None,
    turn_scheduler: Any,
    session_cache: Any = None,
) -> RuntimeOverlayInput:
    """Build minimal runtime overlay input from the current turn scheduler."""

    context_usage = (
        await session_cache.load_context_usage(active_session_id)
        if session_cache is not None and active_session_id
        else None
    )
    last_generation = (
        session_cache.get_last_generation_performance(active_session_id)
        if session_cache is not None
        and hasattr(session_cache, "get_last_generation_performance")
        and active_session_id
        else None
    )
    if turn_scheduler is None:
        return RuntimeOverlayInput(
            runtime_epoch=runtime_epoch_for(scope_key or f"conversation:{conversation_id}"),
            runtime_revision=0,
            active_turn=None,
            context_usage=context_usage,
            last_generation=last_generation,
        )
    durable_context = getattr(turn_scheduler, "durable_runtime_context", None)
    if callable(durable_context):
        context = await durable_context(conversation_id)
        running = context.get("running")
        authority = context.get("authority")
        pending_user_message = context.get("pending_user_message")
        owner_session_id = (
            context["session_id"] if "session_id" in context else (running or {}).get("session_id")
        )
    else:
        durable_running = getattr(turn_scheduler, "durable_running_turn_state", None)
        running = (
            await durable_running(conversation_id)
            if callable(durable_running)
            else turn_scheduler.running_turn_state(conversation_id)
        )
        authority = None
        pending_user_message = None
        owner_session_id = (running or {}).get("session_id")
    checkpoint = turn_scheduler.active_turn_checkpoint(conversation_id)
    # The requested session is not evidence of turn ownership. Filter the whole
    # projection, including unassigned admissions and terminal authority.
    # Verified continuation predecessors belong to the same timeline: a turn
    # admitted before compaction can execute in its successor.
    if scope_session_ids is not None and owner_session_id not in scope_session_ids:
        running = None
        authority = None
        pending_user_message = None
        checkpoint = None
    active_turn: dict[str, Any] | None = None
    if running is not None:
        active_turn = {
            "turn_id": running.get("turn_id")
            or (checkpoint or {}).get("turn_id")
            or f"active:{conversation_id}",
            "session_id": running.get("session_id")
            or (checkpoint or {}).get("session_id")
            or active_session_id
            or "",
            "status": running.get("status") or "running",
            "chat_mode": running.get("chat_mode"),
            "chat_mode_source": running.get("chat_mode_source"),
            "started_at": running.get("started_at"),
            "updated_at": running.get("updated_at"),
            **(
                {"primary_client_message_id": running["primary_client_message_id"]}
                if running.get("primary_client_message_id")
                else {}
            ),
            **(
                {
                    "retry_at": running.get("retry_at"),
                    "retry_reason": running.get("retry_reason"),
                    "provider_id": running.get("provider_id"),
                    "model": running.get("model"),
                }
                if running.get("retry_at") is not None
                else {}
            ),
        }
    volatile_items: list[TimelineItem] = []
    if isinstance(pending_user_message, dict):
        request_id = str(pending_user_message.get("request_id") or "")
        client_message_id = _str_or_none(pending_user_message.get("client_message_id"))
        if request_id:
            message_identity = client_message_id or request_id
            message_id = (
                f"client:{client_message_id}" if client_message_id else f"queue:{request_id}"
            )
            volatile_items.append(
                MessageTimelineItem(
                    id=f"user:{message_identity}",
                    sort_key=runtime_timeline_sort_key(
                        phase=0,
                        kind_rank=KIND_RANK["user_message"],
                        local=0,
                    ),
                    role="user",
                    content=str(pending_user_message.get("content") or ""),
                    message_id=message_id,
                    client_message_id=client_message_id,
                    message_metadata=project_message_metadata(pending_user_message),
                    turn_id=_str_or_none(pending_user_message.get("turn_id")),
                    attachments=list(pending_user_message.get("attachments") or []),
                    created_at=_str_or_none(pending_user_message.get("created_at")),
                    updated_at=_str_or_none(pending_user_message.get("updated_at")),
                    # Admission acknowledges delivery; stability waits for Intaris.
                    status="complete",
                    stable=False,
                )
            )
    return RuntimeOverlayInput(
        runtime_epoch=runtime_epoch_for(scope_key or f"conversation:{conversation_id}"),
        runtime_revision=1 if active_turn is not None else 0,
        active_turn=active_turn,
        authority=authority,
        volatile_items=volatile_items,
        volatile_items_complete=False,
        context_usage=context_usage,
        last_generation=last_generation,
    )


def _runtime_overlay(
    runtime_input: RuntimeOverlayInput | None,
    *,
    generated_at: datetime,
) -> RuntimeOverlaySnapshot:
    if runtime_input is None:
        runtime_input = RuntimeOverlayInput(
            runtime_epoch="none",
            runtime_revision=0,
            active_turn=None,
        )
    active_turn = None
    if runtime_input.active_turn is not None:
        active_turn = RuntimeActiveTurn.model_validate(runtime_input.active_turn)
    return RuntimeOverlaySnapshot(
        runtime_epoch=runtime_input.runtime_epoch,
        runtime_revision=runtime_input.runtime_revision,
        generated_at=generated_at.isoformat(),
        has_active_turn=active_turn is not None,
        active_turn=active_turn,
        authority=runtime_input.authority,
        volatile_items=runtime_input.volatile_items,
        volatile_items_complete=runtime_input.volatile_items_complete,
        context_usage=runtime_input.context_usage,
        last_generation=runtime_input.last_generation,
    )


def runtime_overlay_from_input(
    runtime_input: RuntimeOverlayInput | None,
    *,
    generated_at: datetime | None = None,
) -> RuntimeOverlaySnapshot:
    """Build a runtime snapshot for a mutation acknowledgement."""

    return _runtime_overlay(
        runtime_input,
        generated_at=generated_at or datetime.now(UTC),
    )


async def _read_all_events(
    *,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
) -> list[RawSessionEvent]:
    raw_events: list[RawSessionEvent] = []
    for ref in session_refs:
        reader = _reader_for_ref(ref, event_store)
        after_seq = 0
        while True:
            page = await reader.read_session_events(
                session_id=ref.event_store_session_id,
                after_seq=after_seq,
                limit=SNAPSHOT_SESSION_EVENT_LIMIT,
            )
            if not page.events and page.has_more_after:
                raise ChatV2SyncError(
                    "event_store_paging_failed",
                    "Event store reported more events without advancing the page",
                )
            for event in page.events:
                raw_events.append(
                    event.model_copy(
                        update={
                            "store_id": ref.store,
                            "data": {
                                **event.data,
                                "_lineage_index": ref.ordinal,
                                "cognis_session_id": ref.session_id,
                            },
                        }
                    )
                )
            if not page.has_more_after:
                break
            next_after_seq = page.events[-1].seq if page.events else after_seq
            if next_after_seq <= after_seq:
                raise ChatV2SyncError(
                    "event_store_paging_failed",
                    "Event store page did not advance",
                )
            after_seq = next_after_seq
    return raw_events


async def _read_high_watermarks(
    *,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    session_cache: Any = None,
) -> dict[tuple[str, str], int]:
    async def _read_one(ref: ConversationSessionRef) -> tuple[tuple[str, str], int]:
        watermark = await _read_session_high_watermark(
            ref=ref,
            event_store=event_store,
            session_cache=session_cache,
        )
        return (ref.store, ref.event_store_session_id), watermark.last_seq

    pairs = await asyncio.gather(*[_read_one(ref) for ref in session_refs])
    return dict(pairs)


async def _read_latest_window(
    *,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    initial_read_window: int | None = None,
    session_cache: Any = None,
    record_metrics: bool = False,
) -> _EventWindow:
    limit = SNAPSHOT_WINDOW_EVENT_LIMIT if initial_read_window is None else initial_read_window
    raw_events: list[RawSessionEvent] = []
    remaining = limit
    has_more_before = False
    next_index = len(session_refs)
    batch_size = SNAPSHOT_INITIAL_SESSION_FANOUT
    sessions_read = 0
    pages_read = 0
    events_fetched = 0
    rounds = 0

    while remaining > 0 and next_index > 0:
        batch_start = max(0, next_index - batch_size)
        batch_refs = session_refs[batch_start:next_index]
        pages = await asyncio.gather(
            *[
                _read_session_events(
                    ref=ref,
                    event_store=event_store,
                    limit=limit,
                    direction="backward",
                    session_cache=session_cache,
                )
                for ref in batch_refs
            ]
        )
        rounds += 1
        sessions_read += len(batch_refs)
        pages_read += len(pages)
        events_fetched += sum(len(page.events) for page in pages)

        for batch_offset in range(len(batch_refs) - 1, -1, -1):
            lineage_index = batch_start + batch_offset
            ref = batch_refs[batch_offset]
            page = pages[batch_offset]
            selected = page.events[-remaining:]
            raw_events.extend(_tag_events(selected, ref))
            remaining -= len(selected)
            # Events dropped from a complete page are older history, including
            # in the root session where no earlier lineage entry remains.
            if page.has_more_before or len(selected) < len(page.events):
                has_more_before = True
                break
            if remaining <= 0 and lineage_index > 0:
                has_more_before = True
            if remaining <= 0:
                break

        if has_more_before or remaining <= 0:
            break
        next_index = batch_start
        batch_size = min(batch_size * 2, SNAPSHOT_MAX_SESSION_FANOUT)

    selected_count = len(raw_events)
    if record_metrics:
        SNAPSHOT_SYNC_METRICS.observe_window(
            sessions_read=sessions_read,
            pages_read=pages_read,
            events_fetched=events_fetched,
            events_selected=selected_count,
            events_discarded=events_fetched - selected_count,
            rounds=rounds,
        )
    return _EventWindow(events=_sort_raw_events(raw_events), has_more_before=has_more_before)


async def _read_events_after_cursor(
    *,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    previous: InternalChatCursorPayload,
    limit: int,
    session_cache: Any = None,
) -> tuple[list[RawSessionEvent], dict[tuple[str, str], int], bool]:
    previous_watermarks = {
        (watermark.store, watermark.session_id): watermark.last_seq
        for watermark in previous.session_watermarks
    }
    current_watermarks = await _read_high_watermarks(
        session_refs=session_refs,
        event_store=event_store,
        session_cache=session_cache,
    )

    async def _read_changed(
        ref: ConversationSessionRef,
    ) -> tuple[ConversationSessionRef, SessionEventPage | None]:
        key = (ref.store, ref.event_store_session_id)
        after_seq = previous_watermarks.get(key, 0)
        if current_watermarks.get(key, 0) <= after_seq:
            return ref, None
        return ref, await _read_session_events(
            ref=ref,
            event_store=event_store,
            after_seq=after_seq,
            limit=limit,
            session_cache=session_cache,
        )

    pages = await asyncio.gather(*[_read_changed(ref) for ref in session_refs])
    raw_events: list[RawSessionEvent] = []
    range_too_large = False
    for ref, page in pages:
        if page is None:
            continue
        raw_events.extend(_tag_events(page.events, ref))
        if page.has_more_after:
            range_too_large = True
    sorted_events = _sort_raw_events(raw_events)
    if len(sorted_events) >= limit:
        range_too_large = True
        sorted_events = sorted_events[:limit]
    return sorted_events, current_watermarks, range_too_large


async def _read_backfill_window(
    *,
    conversation_id: str,
    before: str | None,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    cursor_secret: str,
    limit: int,
    now: datetime,
    session_cache: Any = None,
) -> _EventWindow:
    use_global = len(session_refs) > 1 and before is None
    if len(session_refs) > 1 and before is not None:
        try:
            candidate = validate_cursor(
                before,
                cursor_secret,
                scope_key=conversation_id,
                projection_version=current_projection_version(),
                now=now,
            )
            use_global = bool(candidate.before_positions or candidate.ordinal_frontiers)
        except ChatCursorError as exc:
            raise ChatV2SyncError(_cursor_error_reason(exc), str(exc)) from exc
    if use_global:
        return await _read_global_backfill_window(
            conversation_id=conversation_id,
            before=before,
            session_refs=session_refs,
            event_store=event_store,
            cursor_secret=cursor_secret,
            limit=limit,
            session_cache=session_cache,
            now=now,
        )
    if before is None:
        return await _read_latest_window(
            session_refs=session_refs,
            event_store=event_store,
            initial_read_window=limit,
            session_cache=session_cache,
        )

    try:
        payload = validate_cursor(
            before,
            cursor_secret,
            scope_key=conversation_id,
            projection_version=current_projection_version(),
            now=now,
        )
    except ChatCursorError as exc:
        raise ChatV2SyncError(_cursor_error_reason(exc), str(exc)) from exc
    if _cursor_lineage(payload) != _lineage_entries(session_refs):
        raise ChatV2SyncError("lineage_changed", "Timeline cursor lineage no longer matches")
    if len(payload.session_watermarks) != 1:
        raise ChatV2SyncError("invalid_before_cursor", "Timeline cursor has invalid shape")
    target = payload.session_watermarks[0]
    target_index = next(
        (
            index
            for index, ref in enumerate(session_refs)
            if ref.store == target.store and ref.event_store_session_id == target.session_id
        ),
        None,
    )
    if target_index is None:
        raise ChatV2SyncError("invalid_before_cursor", "Timeline cursor session is unknown")

    raw_events: list[RawSessionEvent] = []
    remaining = limit
    has_more_before = False
    pages = await asyncio.gather(
        *[
            _read_session_events(
                ref=ref,
                event_store=event_store,
                before_seq=target.last_seq if index == target_index else None,
                limit=limit,
                direction="backward",
                session_cache=session_cache,
            )
            for index, ref in enumerate(session_refs[: target_index + 1])
        ]
    )
    for lineage_index in range(target_index, -1, -1):
        if remaining <= 0:
            has_more_before = lineage_index >= 0
            break
        ref = session_refs[lineage_index]
        before_seq = target.last_seq if lineage_index == target_index else None
        page = pages[lineage_index]
        events = page.events
        if before_seq is not None:
            events = [event for event in events if event.seq < before_seq]
        selected = events[-remaining:]
        raw_events.extend(_tag_events(selected, ref))
        remaining -= len(selected)
        if page.has_more_before or len(selected) < len(events):
            has_more_before = True
            break
        if remaining <= 0 and lineage_index > 0:
            has_more_before = True

    return _EventWindow(events=_sort_raw_events(raw_events), has_more_before=has_more_before)


async def _read_global_backfill_window(
    *,
    conversation_id: str,
    before: str | None,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    cursor_secret: str,
    limit: int,
    now: datetime,
    session_cache: Any = None,
) -> _EventWindow:
    positions: dict[tuple[str, str], int | None] = {
        (ref.store, ref.event_store_session_id): None for ref in session_refs
    }
    if before is not None:
        try:
            payload = validate_cursor(
                before,
                cursor_secret,
                scope_key=conversation_id,
                projection_version=current_projection_version(),
                now=now,
            )
        except ChatCursorError as exc:
            raise ChatV2SyncError(_cursor_error_reason(exc), str(exc)) from exc
        if payload.lineage and _cursor_lineage(payload) != _lineage_entries(session_refs):
            raise ChatV2SyncError("lineage_changed", "Timeline cursor lineage no longer matches")
        if (
            payload.graph_fingerprint is not None
            and payload.graph_fingerprint != _lineage_fingerprint(session_refs)
        ):
            raise ChatV2SyncError(
                "lineage_changed",
                "Composite Work cursor graph fingerprint no longer matches",
            )
        if payload.ordinal_frontiers:
            if len(payload.ordinal_frontiers) != len(session_refs):
                raise ChatV2SyncError(
                    "lineage_changed",
                    "Composite Work cursor frontier count no longer matches",
                )
            positions = {
                (ref.store, ref.event_store_session_id): position
                for ref, position in zip(
                    session_refs,
                    payload.ordinal_frontiers,
                    strict=True,
                )
            }
        elif payload.before_positions:
            positions = {
                (item.store, item.session_id): item.last_seq for item in payload.before_positions
            }
        else:
            raise ChatV2SyncError(
                "invalid_before_cursor",
                "Composite Work cursor has no stream frontiers",
            )
        expected = {(ref.store, ref.event_store_session_id) for ref in session_refs}
        if set(positions) != expected:
            raise ChatV2SyncError(
                "lineage_changed",
                "Composite Work cursor stream set no longer matches",
            )

    pages = await asyncio.gather(
        *[
            _read_session_events(
                ref=ref,
                event_store=event_store,
                before_seq=positions[(ref.store, ref.event_store_session_id)],
                limit=limit,
                direction="backward",
                session_cache=session_cache,
            )
            for ref in session_refs
        ]
    )
    tagged: list[RawSessionEvent] = []
    next_positions: dict[tuple[str, str], int] = {}
    page_by_stream: dict[tuple[str, str], SessionEventPage] = {}
    for ref, page in zip(session_refs, pages, strict=True):
        stream = (ref.store, ref.event_store_session_id)
        page_by_stream[stream] = page
        events = page.events
        before_seq = positions[stream]
        if before_seq is not None:
            events = [event for event in events if event.seq < before_seq]
        tagged.extend(_tag_events(events, ref))
        if before_seq is not None:
            next_positions[stream] = before_seq
        elif events:
            next_positions[stream] = max(event.seq for event in events) + 1
        else:
            next_positions[stream] = 0

    newest = sorted(tagged, key=_global_event_key, reverse=True)[:limit]
    for event in newest:
        stream = (event.store_id, event.session_id)
        next_positions[stream] = min(next_positions[stream], event.seq)
    selected_ids = {
        (event.store_id, event.session_id, event.seq, event.event_id) for event in newest
    }
    has_more_before = any(
        page.has_more_before
        or any(
            (event.store_id, event.session_id, event.seq, event.event_id) not in selected_ids
            for event in page.events
        )
        for page in pages
    )
    ordered = sorted(newest, key=_global_event_key)
    ordered = [
        event.model_copy(
            update={
                "data": {
                    **event.data,
                    "_lineage_index": index,
                }
            }
        )
        for index, event in enumerate(ordered)
    ]
    return _EventWindow(
        events=ordered,
        has_more_before=has_more_before,
        before_positions=[
            CursorSessionWatermark(store=store, session_id=session_id, last_seq=position)
            for (store, session_id), position in sorted(next_positions.items())
        ],
    )


def _global_event_key(event: RawSessionEvent) -> tuple[datetime, int, str, int, str]:
    timestamp = event.timestamp or datetime.min.replace(tzinfo=UTC)
    return (
        timestamp,
        int(event.data.get("_lineage_index") or 0),
        event.store_id,
        event.seq,
        event.event_id or "",
    )


async def _read_session_high_watermark(
    *,
    ref: ConversationSessionRef,
    event_store: SessionEventStore,
    session_cache: Any = None,
) -> SessionWatermark:
    del session_cache
    reader = _reader_for_ref(ref, event_store)
    return await reader.read_session_high_watermark(session_id=ref.event_store_session_id)


async def _read_session_events(
    *,
    ref: ConversationSessionRef,
    event_store: SessionEventStore,
    after_seq: int | None = None,
    before_seq: int | None = None,
    limit: int,
    direction: Literal["forward", "backward"] = "forward",
    session_cache: Any = None,
) -> SessionEventPage:
    del session_cache
    reader = _reader_for_ref(ref, event_store)
    return await reader.read_session_events(
        session_id=ref.event_store_session_id,
        after_seq=after_seq,
        before_seq=before_seq,
        limit=limit,
        direction=direction,
    )


def _reader_for_ref(
    ref: ConversationSessionRef,
    fallback: SessionEventStore | None,
) -> SessionEventStore:
    reader = ref.reader if ref.reader is not None else fallback
    if reader is None:
        raise ChatV2SyncError(
            "event_store_authority_unavailable",
            f"Session event-store authority is unavailable for {ref.session_id}",
        )
    return reader


def _snapshot_projection_cache_key(
    *,
    conversation_id: str,
    session_refs: Sequence[ConversationSessionRef],
    watermarks: dict[tuple[str, str], int],
    limit: int,
    event_post_processor_cache_key: str,
    strict_pairing: bool = False,
) -> _SnapshotProjectionKey:
    lineage = tuple(
        (ref.store, ref.event_store_session_id, ref.ordinal, ref.authority_token)
        for ref in session_refs
    )
    watermark_items = tuple(
        (store, session_id, last_seq)
        for (store, session_id), last_seq in sorted(watermarks.items())
    )
    return (
        conversation_id,
        lineage,
        watermark_items,
        limit,
        event_post_processor_cache_key,
        strict_pairing,
    )


def _snapshot_projection_cache_get(
    key: _SnapshotProjectionKey,
) -> tuple[TimelineWindow, bool, CursorSessionWatermark | None] | None:
    value = _SNAPSHOT_PROJECTION_CACHE.get(key)
    if value is not None:
        _SNAPSHOT_PROJECTION_CACHE.move_to_end(key)
    return value


def _snapshot_projection_cache_put(
    key: _SnapshotProjectionKey,
    value: tuple[TimelineWindow, bool, CursorSessionWatermark | None],
) -> None:
    _SNAPSHOT_PROJECTION_CACHE[key] = value
    _bounded_lru_prune(
        _SNAPSHOT_PROJECTION_CACHE,
        _SNAPSHOT_PROJECTION_CACHE_MAX_CONVERSATIONS,
    )


def _bounded_lru_prune(cache: OrderedDict[Any, Any], max_entries: int) -> None:
    while len(cache) > max_entries:
        cache.popitem(last=False)


def _tag_events(
    events: Sequence[RawSessionEvent],
    ref: ConversationSessionRef,
) -> list[RawSessionEvent]:
    return [
        event.model_copy(
            update={
                "store_id": ref.store,
                "data": {
                    **event.data,
                    "_lineage_index": ref.ordinal,
                    "cognis_session_id": ref.session_id,
                },
            }
        )
        for event in events
    ]


def _sort_raw_events(events: Sequence[RawSessionEvent]) -> list[RawSessionEvent]:
    return sorted(
        events,
        key=lambda event: (
            int(event.data.get("_lineage_index") or 0),
            event.seq,
            event.event_id or "",
        ),
    )


def _project_window(raw_events: Sequence[RawSessionEvent]) -> TimelineWindow:
    normalization = normalize_session_events(raw_events)
    projection = project_timeline(normalization.events)
    return projection.timeline


async def project_session_window(
    raw_events: Sequence[RawSessionEvent],
    *,
    ref: ConversationSessionRef,
    event_store: SessionEventStore,
) -> TimelineWindow:
    """Project a window of one session the way the conversation timeline does.

    The window is tagged and pairing-hydrated like snapshot windows, so its item
    ids are the ids the main timeline shows.
    """
    tagged = _tag_events(_sort_raw_events(raw_events), ref)
    hydrated = await _hydrate_window_pairings(tagged, session_refs=[ref], event_store=event_store)
    return _project_window(hydrated)


# Bounded backward read used to resolve tool_call events whose pairing
# (tool_result / delegation / evaluation) landed in a later read window.
PAIRING_HYDRATION_LOOKBACK_LIMIT = 400


def _pairing_call_id(event: RawSessionEvent) -> str | None:
    """Return the tool call id a window event pairs with, if any."""

    data = event.data
    if event.type in {"tool_result", "delegation"}:
        value = data.get("call_id")
    elif event.type == "evaluation":
        value = (
            data.get("tool_call_id")
            or data.get("source_tool_call_id")
            or data.get("evaluated_tool_call_id")
            or data.get("call_id")
        )
    else:
        return None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


async def _hydrate_compaction_seeds(
    raw_events: list[RawSessionEvent],
    *,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
) -> list[RawSessionEvent]:
    """Keep a rotated session's completion seed in partial replay windows."""

    first_seqs: dict[tuple[str, str], int] = {}
    seeded: set[tuple[str, str]] = set()
    for event in raw_events:
        key = (event.store_id, event.session_id)
        first_seqs[key] = min(first_seqs.get(key, event.seq), event.seq)
        if event.type == "compaction_summary" and event.data.get("compaction_tail") is not True:
            seeded.add(key)

    async def _read_seed(ref: ConversationSessionRef) -> list[RawSessionEvent]:
        key = (ref.store, ref.event_store_session_id)
        first_seq = first_seqs[key]
        # Rotation writes the summary immediately after its lifecycle seed,
        # before copying the potentially very large retained tail. Never scan
        # arbitrary history or move paging frontiers to this injected context.
        after_seq = 0
        remaining = COMPACTION_SEED_WINDOW
        while remaining > 0 and after_seq < first_seq - 1:
            page = await _read_session_events(
                ref=ref,
                event_store=event_store,
                after_seq=after_seq,
                limit=min(remaining, first_seq - after_seq - 1),
            )
            seeds = [
                event
                for event in page.events
                if event.seq < first_seq
                and event.type == "compaction_summary"
                and event.data.get("marker_role") == "context_seed"
                and event.data.get("compaction_tail") is not True
            ]
            if seeds:
                return _tag_events(seeds, ref)
            next_seq = max((event.seq for event in page.events), default=after_seq)
            if next_seq <= after_seq or not page.has_more_after:
                break
            after_seq = next_seq
            remaining -= len(page.events)
        return []

    refs = [
        ref
        for ref in session_refs
        if ref.previous_session_id is not None
        and (key := (ref.store, ref.event_store_session_id)) in first_seqs
        and first_seqs[key] > 1
        and key not in seeded
    ]
    seeds: list[RawSessionEvent] = []
    for offset in range(0, len(refs), SNAPSHOT_MAX_SESSION_FANOUT):
        groups = await asyncio.gather(
            *[_read_seed(ref) for ref in refs[offset : offset + SNAPSHOT_MAX_SESSION_FANOUT]]
        )
        for group in groups:
            seeds.extend(group)
    return _sort_raw_events([*seeds, *raw_events]) if seeds else raw_events


async def _hydrate_window_pairings(
    raw_events: list[RawSessionEvent],
    *,
    session_refs: Sequence[ConversationSessionRef],
    event_store: SessionEventStore,
    lookback_limit: int = PAIRING_HYDRATION_LOOKBACK_LIMIT,
    session_cache: Any = None,
    strict: bool = False,
) -> list[RawSessionEvent]:
    """Backfill paired tool calls and same-turn assistant message revisions.

    Tool events are flushed incrementally per boundary, so a sync window can
    contain a ``tool_result``/``delegation``/``evaluation`` event whose
    ``tool_call`` was delivered in an earlier window. Projecting such a
    partial window degrades the tool item: it re-anchors to the RESULT's seq
    (jumping past thinking/text persisted in between), loses its name and
    arguments, emits a duplicate standalone delegation card, and swallows the
    evaluation sidecar. Reading the missing tool_call events back into the
    projection input keeps window projections self-contained.
    """

    if not raw_events:
        return list(raw_events)
    raw_events = await _hydrate_compaction_seeds(
        raw_events,
        session_refs=session_refs,
        event_store=event_store,
    )
    in_window_call_ids = {
        str(event.data.get("call_id") or "").strip()
        for event in raw_events
        if event.type == "tool_call" and event.data.get("call_id")
    }
    orphan_call_ids: dict[tuple[str, str], set[str]] = {}
    orphan_phases: dict[tuple[str, str], set[tuple[str, int]]] = {}
    seen_phases: set[tuple[str, str, str, int]] = set()
    first_phase_seqs: dict[tuple[str, str, str, int], int] = {}
    phase_boundaries: dict[tuple[str, str], int] = {}
    in_window_positions = {(event.store_id, event.session_id, event.seq) for event in raw_events}
    min_referencing_seq: dict[tuple[str, str], int] = {}
    for event in _sort_raw_events(raw_events):
        phase = _continuation_phase_key(event)
        key = (event.store_id, event.session_id)
        if phase is not None and (*key, *phase) not in seen_phases:
            seen_phases.add((*key, *phase))
            first_phase_seqs[(*key, *phase)] = event.seq
            orphan_phases.setdefault(key, set()).add(phase)
            phase_boundaries[key] = max(phase_boundaries.get(key, event.seq), event.seq)
        call_id = _pairing_call_id(event)
        if not call_id or call_id in in_window_call_ids:
            continue
        key = (event.store_id, event.session_id)
        orphan_call_ids.setdefault(key, set()).add(call_id)
        current_min = min_referencing_seq.get(key)
        if current_min is None or event.seq < current_min:
            min_referencing_seq[key] = event.seq
    if not orphan_call_ids and not orphan_phases:
        return list(raw_events)

    refs_by_key = {(ref.store, ref.event_store_session_id): ref for ref in session_refs}
    hydrated: list[RawSessionEvent] = []

    async def _hydrate_key(key: tuple[str, str], call_ids: set[str]) -> list[RawSessionEvent]:
        ref = refs_by_key.get(key)
        boundary_seq = max(min_referencing_seq.get(key, 0), phase_boundaries.get(key, 0))
        if ref is None or boundary_seq <= 1:
            return []
        remaining = set(call_ids)
        remaining_phases = set(orphan_phases.get(key, set()))
        resolved: list[RawSessionEvent] = []
        while remaining or remaining_phases:
            was_hydrating_phase = bool(remaining_phases)
            try:
                page = await _read_session_events(
                    ref=ref,
                    event_store=event_store,
                    before_seq=boundary_seq,
                    limit=lookback_limit,
                    direction="backward",
                    session_cache=session_cache,
                )
            except Exception:
                if strict:
                    raise ChatV2SyncError(
                        "event_store_paging_failed",
                        "Required history pairing could not be loaded",
                    ) from None
                logger.warning(
                    "chat_v2: pairing hydration read failed",
                    extra={"extra_data": {"session_id": ref.session_id}},
                    exc_info=True,
                )
                break
            completed_phases: set[tuple[str, int]] = set()
            for candidate in page.events:
                if candidate.seq >= boundary_seq:
                    continue
                phase = _continuation_phase_key(candidate)
                if (
                    phase in remaining_phases
                    and (key[0], key[1], candidate.seq) not in in_window_positions
                ):
                    resolved.extend(_tag_events([candidate], ref))
                # Full-text replacements can still inherit earlier attachments.
                # Read only within their originating turn, not the whole session.
                if candidate.type == "user_message" or phase is not None:
                    completed_phases.update(
                        pending
                        for pending in remaining_phases
                        if candidate.seq < first_phase_seqs[(*key, *pending)]
                        and (phase is None or pending[0] != phase[0])
                    )
                if candidate.type == "tool_call":
                    candidate_call_id = str(candidate.data.get("call_id") or "").strip()
                    if candidate_call_id in remaining:
                        resolved.extend(_tag_events([candidate], ref))
                        remaining.discard(candidate_call_id)
            remaining_phases.difference_update(completed_phases)
            if not page.events:
                break
            if not remaining_phases:
                if remaining and was_hydrating_phase:
                    boundary_seq = min(
                        min_referencing_seq[key], min(event.seq for event in page.events)
                    )
                    if boundary_seq > 1:
                        continue
                break
            previous_boundary = min(event.seq for event in page.events)
            if previous_boundary >= boundary_seq or previous_boundary <= 1:
                break
            boundary_seq = previous_boundary
        return resolved

    hydrated_groups = await asyncio.gather(
        *[
            _hydrate_key(key, orphan_call_ids.get(key, set()))
            for key in orphan_call_ids.keys() | orphan_phases.keys()
        ]
    )
    for group in hydrated_groups:
        hydrated.extend(group)
    if not hydrated:
        return list(raw_events)
    return _sort_raw_events([*hydrated, *raw_events])


def _continuation_phase_key(event: RawSessionEvent) -> tuple[str, int] | None:
    if event.type != "assistant_message":
        return None
    turn_id = event.data.get("turn_id")
    phase = event.data.get("assistant_phase_index")
    if not isinstance(turn_id, str) or not isinstance(phase, int):
        return None
    return turn_id, phase


def _encode_cursor(
    *,
    conversation_id: str,
    session_refs: Sequence[ConversationSessionRef],
    events: Sequence[RawSessionEvent],
    watermarks: dict[tuple[str, str], int] | None = None,
    cursor_secret: str,
    now: datetime,
    view_revision: int | None = None,
) -> str:
    watermarks = watermarks if watermarks is not None else _event_watermarks(events)
    payload = InternalChatCursorPayload(
        scope_key=conversation_id,
        projection_version=current_projection_version(),
        session_watermarks=[
            CursorSessionWatermark(store=store, session_id=session_id, last_seq=last_seq)
            for (store, session_id), last_seq in sorted(watermarks.items())
        ],
        lineage=_lineage_entries(session_refs),
        view_revision=view_revision if view_revision is not None else _view_revision(watermarks),
        issued_at=now.isoformat(),
        expires_at=(now + CURSOR_TTL).isoformat(),
    )
    return encode_cursor(payload, cursor_secret)


def _encode_before_cursor(
    *,
    conversation_id: str,
    session_refs: Sequence[ConversationSessionRef],
    source_position: CursorSessionWatermark | None,
    cursor_secret: str,
    now: datetime,
    before_positions: Sequence[CursorSessionWatermark] = (),
) -> str | None:
    if source_position is None and not before_positions:
        return None
    payload = InternalChatCursorPayload(
        scope_key=conversation_id,
        projection_version=current_projection_version(),
        session_watermarks=[
            CursorSessionWatermark(
                store=source_position.store,
                session_id=source_position.session_id,
                last_seq=source_position.last_seq,
            )
        ]
        if source_position is not None
        else [],
        before_positions=[],
        ordinal_frontiers=[
            {(item.store, item.session_id): item.last_seq for item in before_positions}[
                (ref.store, ref.event_store_session_id)
            ]
            for ref in session_refs
        ]
        if before_positions
        else [],
        lineage=[] if before_positions else _lineage_entries(session_refs),
        graph_fingerprint=_lineage_fingerprint(session_refs) if before_positions else None,
        view_revision=source_position.last_seq if source_position is not None else 0,
        issued_at=now.isoformat(),
        expires_at=(now + CURSOR_TTL).isoformat(),
    )
    return encode_cursor(payload, cursor_secret)


def _earliest_event_position(
    events: Sequence[RawSessionEvent],
) -> CursorSessionWatermark | None:
    if not events:
        return None
    event = min(
        events,
        key=lambda candidate: (
            int(candidate.data.get("_lineage_index") or 0),
            candidate.seq,
            candidate.event_id or "",
        ),
    )
    return CursorSessionWatermark(
        store=event.store_id,
        session_id=event.session_id,
        last_seq=event.seq,
    )


def _encode_cursor_for_watermarks(
    *,
    conversation_id: str,
    session_refs: Sequence[ConversationSessionRef],
    watermarks: dict[tuple[str, str], int],
    cursor_secret: str,
    now: datetime,
    view_revision: int,
) -> str:
    payload = InternalChatCursorPayload(
        scope_key=conversation_id,
        projection_version=current_projection_version(),
        session_watermarks=[
            CursorSessionWatermark(store=store, session_id=session_id, last_seq=last_seq)
            for (store, session_id), last_seq in sorted(watermarks.items())
        ],
        lineage=_lineage_entries(session_refs),
        view_revision=view_revision,
        issued_at=now.isoformat(),
        expires_at=(now + CURSOR_TTL).isoformat(),
    )
    return encode_cursor(payload, cursor_secret)


def _event_watermarks(events: Sequence[RawSessionEvent]) -> dict[tuple[str, str], int]:
    watermarks: dict[tuple[str, str], int] = {}
    for event in events:
        key = (event.store_id, event.session_id)
        watermarks[key] = max(watermarks.get(key, 0), event.seq)
    return watermarks


def _view_revision(watermarks: dict[tuple[str, str], int]) -> int:
    return sum(watermarks.values())


def _lineage_entries(session_refs: Sequence[ConversationSessionRef]) -> list[CursorLineageEntry]:
    return [
        CursorLineageEntry(
            store=ref.store,
            session_id=ref.event_store_session_id,
            role=ref.role,
            ordinal=ref.ordinal,
        )
        for ref in session_refs
    ]


def _lineage_fingerprint(session_refs: Sequence[ConversationSessionRef]) -> str:
    value = "|".join(
        f"{ref.ordinal}:{ref.store}:{ref.event_store_session_id}:{ref.role}" for ref in session_refs
    )
    return hashlib.sha256(value.encode()).hexdigest()


def _cursor_lineage(payload: InternalChatCursorPayload) -> list[CursorLineageEntry]:
    return payload.lineage


def _reset_sync_response(
    *,
    scope: TimelineScope,
    cursor_before: str,
    reason: ChatResetReason,
    runtime_input: RuntimeOverlayInput | None,
    now: datetime,
) -> ChatSyncResponse:
    runtime = _runtime_overlay(runtime_input, generated_at=now)
    return ChatSyncResponse(
        projection_version=current_projection_version(),
        scope=scope,
        conversation_id=scope.conversation_id,
        cursor_before=cursor_before,
        cursor_after=cursor_before,
        ops=[],
        cycle_states=runtime.cycle_states,
        runtime=runtime,
        reset_required=True,
        reset_reason=reason,
        has_more=False,
        server_time=now.isoformat(),
    )


def _cursor_error_reason(error: ChatCursorError) -> ChatResetReason:
    if error.code == "cursor_expired":
        return "cursor_expired"
    if error.code == "projection_version_changed":
        return "projection_version_changed"
    if error.code == "unsupported_cursor":
        return "unsupported_cursor"
    return "cursor_invalid"


def _find_before_index(items: Sequence[TimelineItem], before: str | None) -> int:
    if before is None:
        return len(items)
    for index, item in enumerate(items):
        if item.id == before or item.sort_key == before:
            return index
    raise ChatV2SyncError("invalid_before_cursor", "Unknown timeline before cursor")


def _validate_limit(limit: int, *, minimum: int, maximum: int) -> int:
    if limit < minimum or limit > maximum:
        raise ChatV2SyncError(
            "invalid_limit",
            f"limit must be between {minimum} and {maximum}",
        )
    return limit


def _empty_state(now: datetime) -> ConversationStateView:
    return ConversationStateView(
        state_version=0,
        snapshot_generated_at=now.isoformat(),
        capabilities=[],
        active_turn={},
        pending={},
        active_session={},
        task=None,
    )


def _iso_or_none(value: Any) -> str | None:
    if isinstance(value, datetime):
        return utc_datetime(value).isoformat()
    return value if isinstance(value, str) and value else None


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
