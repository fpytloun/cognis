"""The reader's Chat v2 view of their document chat.

The panel reuses the Chat v2 snapshot, sync and backfill projections of the
owner's conversation, read with the owner's authority as a shared reader (durable
history only: no queue, pending state or runtime overlay). Before a response
leaves, it is narrowed to what the reader may see: their messages, the agent's
replies, the document tool events, the reason a turn was refused and compaction
markers. Thinking, other tools,
notices and model details stay with the owner, whose main chat shows everything.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from cognis.api.chat_v2.cursors import ChatCursorError
from cognis.api.chat_v2.event_store import SessionEventStore
from cognis.api.chat_v2.schemas import (
    ChatSnapshot,
    ChatSyncResponse,
    CompactionTimelineItem,
    MessageTimelineItem,
    QueueState,
    TimelineBackfillResponse,
    ToolCallTimelineItem,
    UpsertTimelineItemOp,
)
from cognis.api.chat_v2.snapshot_coordinator import (
    build_chat_snapshot_coordinated,
    load_conversation_snapshot_context,
)
from cognis.api.chat_v2.sync import (
    ChatV2SyncError,
    build_chat_sync_response,
    build_timeline_backfill_response,
)
from cognis.api.common import api_exception
from cognis.core.document_chat_policy import (
    DOCUMENT_ACTION_RUN,
    DOCUMENT_REVISE,
    DOCUMENT_SOURCE_TOOLS,
)
from cognis.core.step_profiles import STEP_PROFILE_UNAVAILABLE
from cognis.providers.circuit_breaker import CircuitBreakerError
from cognis.store.models import Conversation

READER_TOOLS = frozenset(
    {DOCUMENT_ACTION_RUN, DOCUMENT_REVISE, *DOCUMENT_SOURCE_TOOLS, "document_source_write"}
)
# The arguments that name a document event (the action run, the source written,
# the revision summary).
EVENT_ARGUMENTS = ("action", "source", "summary")


def reader_item(item: Any) -> Any | None:
    """The reader-visible form of one timeline item, or None when it stays private."""
    if isinstance(item, MessageTimelineItem):
        if item.notice_kind == STEP_PROFILE_UNAVAILABLE and item.content.strip():
            # A refused turn says why, as in the standalone transcript; it names only
            # the profile and its referrer.
            return item.model_copy(
                update={
                    "content": item.content[:300],
                    "message_metadata": None,
                    "provider_id": None,
                    "model": None,
                }
            )
        if item.role == "system" or item.notice_kind or item.retry_reason:
            return None
        # One conversation per reader: every user message is the reader's own, so
        # the panel shows it as theirs, not as a named participant.
        metadata = item.message_metadata if item.role == "assistant" else None
        return item.model_copy(
            update={"message_metadata": metadata, "provider_id": None, "model": None}
        )
    if isinstance(item, ToolCallTimelineItem) and item.tool_name in READER_TOOLS:
        # The event only, as the standalone transcript shows it: which action or
        # revision, whether it worked, the revision it made. Inputs, patches and
        # results stay with the owner.
        return ToolCallTimelineItem(
            id=item.id,
            sort_key=item.sort_key,
            source_refs=item.source_refs,
            created_at=item.created_at,
            updated_at=item.updated_at,
            stable=item.stable,
            call_id=item.call_id,
            tool_name=item.tool_name,
            turn_id=item.turn_id,
            status=item.status,
            is_error=item.is_error,
            arguments=_event_arguments(item.arguments),
        )
    if isinstance(item, CompactionTimelineItem):
        # A marker: the summary is written from the owner's full history.
        return CompactionTimelineItem(
            id=item.id,
            sort_key=item.sort_key,
            source_refs=item.source_refs,
            created_at=item.created_at,
            updated_at=item.updated_at,
            stable=item.stable,
            status=item.status,
            summary_preview="",
            method=item.method,
        )
    return None


def _event_arguments(arguments: dict[str, Any] | None) -> dict[str, Any] | None:
    # Recorded before validation: keep only values the tool schema would accept as
    # one line (a declared action name, a revision summary of at most 200 characters).
    kept = {
        key: value
        for key in EVENT_ARGUMENTS
        if isinstance(value := (arguments or {}).get(key), str) and 0 < len(value) <= 200
    }
    return kept or None


@contextmanager
def reader_errors() -> Iterator[None]:
    """The Chat v2 routes' error contract for the panel's reads."""
    try:
        yield
    except (ChatCursorError, ChatV2SyncError) as exc:
        raise api_exception(400, exc.code, str(exc)) from exc
    except CircuitBreakerError as exc:
        raise api_exception(
            503, "event_store_unavailable", "Session event store is temporarily unavailable"
        ) from exc


def _items(items: list[Any]) -> list[Any]:
    return [visible for item in items if (visible := reader_item(item)) is not None]


async def _context(app: Any, conversation: Conversation) -> Any:
    return await load_conversation_snapshot_context(
        app,
        user_email=conversation.user_email,
        conversation_id=conversation.conversation_id,
        shared_reader=True,
    )


async def reader_snapshot(app: Any, conversation: Conversation) -> ChatSnapshot:
    """The reader's snapshot of their conversation."""
    snapshot = await build_chat_snapshot_coordinated(app, await _context(app, conversation))
    timeline = snapshot.timeline.model_copy(update={"items": _items(snapshot.timeline.items)})
    return snapshot.model_copy(
        update={
            "timeline": timeline,
            "queue": QueueState(messages=[], queued_count=0),
            "activity_overview": None,
        }
    )


async def reader_sync(
    app: Any, conversation: Conversation, *, cursor: str, limit: int
) -> ChatSyncResponse:
    """Incremental updates after ``cursor``, narrowed like the snapshot."""
    context = await _context(app, conversation)
    result = await build_chat_sync_response(
        cursor=cursor,
        limit=limit,
        scope=context.scope,
        conversation=context.conversation,
        session_refs=context.session_refs,
        event_store=cast(SessionEventStore, context.event_store),
        cursor_secret=context.cursor_secret,
        queue=context.queue,
        state=context.state,
        runtime_input=context.runtime_input,
        event_post_processor=context.event_post_processor,
        session_cache=context.session_cache,
    )
    ops: list[Any] = []
    for op in result.ops:
        if isinstance(op, UpsertTimelineItemOp):
            visible = reader_item(op.item)
            if visible is not None:
                ops.append(op.model_copy(update={"item": visible}))
        elif op.op != "replace_queue":
            ops.append(op)
    return result.model_copy(update={"ops": ops})


async def reader_backfill(
    app: Any, conversation: Conversation, *, before: str | None, limit: int
) -> TimelineBackfillResponse:
    """An older page of the reader's history, for scrollback."""
    context = await _context(app, conversation)
    result = await build_timeline_backfill_response(
        scope=context.scope,
        before=before,
        limit=limit,
        session_refs=context.session_refs,
        event_store=cast(SessionEventStore, context.event_store),
        cursor_secret=context.cursor_secret,
        event_post_processor=context.event_post_processor,
        session_cache=context.session_cache,
        strict_pairing=True,
    )
    return result.model_copy(update={"items": _items(result.items)})
