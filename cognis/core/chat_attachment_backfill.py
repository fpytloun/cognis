"""Record the chats files were attached to before ``chat_attachments`` existed.

Since migration 209 every chat a file is attached to is recorded as it happens
(a sent message, a fork's copied history). Earlier attachments exist only in the
user messages of each chat's Intaris sessions. The backfill reads them for every
live conversation and records each (file, chat) pair; recorded pairs stay as
they are, so reruns add nothing. Conversations are read in ID order, a page at a
time; the last page read without a failure is kept as a cursor, so a rerun
resumes after it. Conversations that fail are read once more at the end of the
run, so a passing Intaris error does not send the next run back to them. The
first run that reads every conversation without a failure writes the
completion marker the in-use check waits for
(:func:`cognis.core.content_references.chat_attachments_recorded`).

A conversation fails, and keeps the marker away, when any of its histories
cannot be read completely: an Intaris error or a stream that disappears while
it is read. Only a session Intaris does not know at all counts as one without
messages. A gap Intaris reports in a history is permanent: the events in it are
gone for every reader, the chat included, so the events around it are read and
the session is counted as one with a gap.

No database session is open while Intaris is read, and at most ``concurrency``
conversations are read at once, each one request at a time.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import sqlalchemy as sa

from cognis.core.attachment_utils import user_attachment_ids
from cognis.core.historical_tool_output import source_session_authority
from cognis.logging import get_logger
from cognis.providers.circuit_breaker import CircuitBreakerError
from cognis.providers.guardrails.errors import IntarisDependencyError, IntarisHTTPError
from cognis.providers.guardrails.events import EventStoreAuthority
from cognis.runtime_context import scoped_runtime_context
from cognis.store.content_trash_schema import (
    CHAT_ATTACHMENTS_BACKFILL_CURSOR_KEY,
    CHAT_ATTACHMENTS_BACKFILLED_KEY,
)
from cognis.store.models import Conversation, Session, Setting
from cognis.store.queries import (
    get_setting_value,
    insert_row_if_absent,
    record_chat_attachments,
    upsert_setting,
)

logger = get_logger(__name__)

CURSOR_KEY = CHAT_ATTACHMENTS_BACKFILL_CURSOR_KEY
_MESSAGE_TYPES = ["user_message", "message"]
_EVENTS_PAGE = 200


class IncompleteHistory(ValueError):
    """Intaris could not return a session's whole history."""


class UnreadSession(Exception):
    """One root session of a conversation could not be read completely."""

    def __init__(self, session_id: str, reason: str) -> None:
        self.session_id = session_id
        self.reason = reason
        super().__init__(f"session {session_id}: {reason}")


def _reason(exc: Exception) -> str:
    """A content-free description of why a session could not be read."""
    if isinstance(exc, IntarisHTTPError):
        return f"Intaris HTTP {exc.status_code}"
    if isinstance(exc, ValueError):
        # Incomplete history and missing session authority; no message content.
        return str(exc)
    return type(exc).__name__


@dataclass(slots=True)
class ChatAttachmentBackfillReport:
    """Outcome counts of one backfill run."""

    resumed_after: str = ""
    conversations: int = 0
    sessions: int = 0
    # Sessions Intaris does not know: they have no messages to read.
    missing_sessions: int = 0
    # Sessions whose history has a range Intaris no longer has.
    gap_sessions: int = 0
    # (file, chat) pairs found in messages, and the rows newly recorded.
    attachments: int = 0
    recorded: int = 0
    # (conversation_id, "session <id>: <reason>") of conversations not read completely.
    failed: list[tuple[str, str]] = field(default_factory=list)
    completed: bool = False


@dataclass(slots=True)
class _Read:
    sessions: int = 0
    missing: int = 0
    gaps: int = 0
    files: set[str] = field(default_factory=set)


async def backfill_chat_attachments(
    session_factory: Any,
    guardrails: Any,
    agents: Any,
    *,
    concurrency: int = 4,
    page_size: int = 100,
) -> ChatAttachmentBackfillReport:
    """Record earlier chat attachments of every live conversation; see the module."""
    report = ChatAttachmentBackfillReport()
    async with session_factory() as session:
        stored = await get_setting_value(session, CURSOR_KEY, "")
    cursor = stored if isinstance(stored, str) else ""
    report.resumed_after = cursor
    slots = asyncio.Semaphore(concurrency)
    advancing = True

    async def read(conversation_id: str) -> _Read | str:
        async with slots:
            try:
                return await _read_conversation(
                    session_factory, guardrails, agents, conversation_id
                )
            except UnreadSession as exc:
                logger.warning(
                    "chat attachments backfill could not read a conversation",
                    extra={
                        "extra_data": {
                            "conversation_id": conversation_id,
                            "session_id": exc.session_id,
                            "reason": exc.reason,
                        }
                    },
                )
                return str(exc)

    async def record(conversation_id: str, outcome: _Read) -> None:
        report.sessions += outcome.sessions
        report.missing_sessions += outcome.missing
        report.gap_sessions += outcome.gaps
        report.attachments += len(outcome.files)
        if outcome.files:
            async with session_factory() as session:
                report.recorded += await record_chat_attachments(
                    session, conversation_id, outcome.files
                )
                await session.commit()

    while True:
        async with session_factory() as session:
            page = list(
                await session.scalars(
                    sa.select(Conversation.conversation_id)
                    .where(
                        Conversation.status != "deleted",
                        Conversation.conversation_id > cursor,
                    )
                    .order_by(Conversation.conversation_id)
                    .limit(page_size)
                )
            )
        if not page:
            break
        async with asyncio.TaskGroup() as group:
            tasks = [(ref, group.create_task(read(ref))) for ref in page]
        page_failed = False
        for conversation_id, task in tasks:
            outcome = task.result()
            report.conversations += 1
            if isinstance(outcome, str):
                report.failed.append((conversation_id, outcome))
                page_failed = True
                continue
            await record(conversation_id, outcome)
        cursor = page[-1]
        # Resume from the first page with a failure; later pages are still read.
        advancing = advancing and not page_failed
        if advancing:
            async with session_factory() as session:
                await upsert_setting(session, CURSOR_KEY, cursor, "internal")
                await session.commit()
    retry, report.failed = report.failed, []
    for conversation_id, _ in retry:
        outcome = await read(conversation_id)
        if isinstance(outcome, str):
            report.failed.append((conversation_id, outcome))
        else:
            await record(conversation_id, outcome)
    if not report.failed:
        now = datetime.now(UTC)
        async with session_factory() as session:
            await insert_row_if_absent(
                session,
                cast(sa.Table, Setting.__table__),
                {
                    "key": CHAT_ATTACHMENTS_BACKFILLED_KEY,
                    "value": now.isoformat(),
                    "category": "internal",
                    "updated_at": now,
                },
                index_elements=["key"],
            )
            # A later run reads every conversation again.
            await session.execute(sa.delete(Setting).where(Setting.key == CURSOR_KEY))
            await session.commit()
        report.completed = True
    logger.info(
        "chat attachments backfill finished",
        extra={
            "extra_data": {
                "conversations": report.conversations,
                "sessions": report.sessions,
                "missing_sessions": report.missing_sessions,
                "gap_sessions": report.gap_sessions,
                "attachments": report.attachments,
                "recorded": report.recorded,
                "failed": len(report.failed),
                "completed": report.completed,
            }
        },
    )
    return report


async def _read_conversation(
    session_factory: Any, guardrails: Any, agents: Any, conversation_id: str
) -> _Read:
    """Files attached in the root sessions of one chat.

    Delegated children are not read: their user messages are instructions of the
    parent agent, and forks copy the history they show into a root session.
    """
    result = _Read()
    async with session_factory() as session:
        rows = list(
            await session.scalars(
                sa.select(Session)
                .where(
                    Session.conversation_id == conversation_id,
                    Session.parent_session_id.is_(None),
                )
                .order_by(Session.started_at, Session.session_id)
            )
        )
    for row in rows:
        storage_id = row.intaris_session_id or row.session_id
        try:
            authority = await source_session_authority(agents, row, user_email=row.user_email)
            read = await _attached_files(guardrails, authority, storage_id)
        except (IntarisDependencyError, CircuitBreakerError, ValueError) as exc:
            raise UnreadSession(storage_id, _reason(exc)) from exc
        result.sessions += 1
        if read is None:
            result.missing += 1
        else:
            files, gap = read
            result.files |= files
            result.gaps += gap
    return result


async def _attached_files(
    guardrails: Any, authority: EventStoreAuthority, storage_id: str
) -> tuple[set[str], bool] | None:
    """IDs of the files attached to the user messages of one session.

    Also whether Intaris reports a gap in the history. None when Intaris does
    not know the session; raises when the history cannot be read completely.
    """
    files: set[str] = set()
    gap = False
    after_seq = 0
    while True:
        try:
            with scoped_runtime_context(
                user_email=authority.user_email,
                agent_id=authority.agent_id,
                agent_owner_email=authority.agent_owner_email,
            ):
                page = await guardrails.read_events(
                    storage_id,
                    after_seq=after_seq,
                    limit=_EVENTS_PAGE,
                    types=_MESSAGE_TYPES,
                    allow_missing_stream=True,
                )
        except IntarisHTTPError as exc:
            # Unknown from the start: no history. Gone while reading: incomplete.
            if exc.status_code == 404 and after_seq == 0:
                return None
            raise
        if page.missing_stream_fallback_used:
            # A known session without an event stream.
            if after_seq == 0:
                return None
            raise IncompleteHistory("event stream disappeared after the first page")
        gap = gap or page.history_gap is not None
        last_seq = after_seq
        for event in page.events:
            seq = event.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                last_seq = max(last_seq, seq)
            files |= user_attachment_ids(str(event.get("type") or ""), event.get("data"))
        if not page.has_more:
            return files, gap
        if last_seq <= after_seq:
            raise IncompleteHistory("page without progress")
        after_seq = last_seq
