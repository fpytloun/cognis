"""Reader-visible projection of a document chat conversation from canonical events."""

from __future__ import annotations

import json
from typing import Any, Literal

from sqlalchemy.ext.asyncio import async_sessionmaker

from cognis.api.chat_v2.normalizer import normalize_session_events
from cognis.api.chat_v2.projector import project_timeline
from cognis.api.chat_v2.schemas import MessageTimelineItem, ToolCallTimelineItem
from cognis.core.document_chat_policy import (
    DOCUMENT_ACTION_RUN,
    DOCUMENT_REVISE,
)
from cognis.core.step_profiles import STEP_PROFILE_UNAVAILABLE
from cognis.models.document_chat import DocumentChatItem
from cognis.providers.guardrails.events import EventStoreAuthority
from cognis.store.models import Agent, Conversation
from cognis.store.queries import list_conversation_sessions

TRANSCRIPT_ITEMS = 100
# The document tools readers see as events, by the event they show.
EVENT_TOOLS: dict[str, Literal["revised", "action", "source"]] = {
    DOCUMENT_ACTION_RUN: "action",
    DOCUMENT_REVISE: "revised",
    "document_source_write": "source",  # Historical transcript only.
    "data_sql": "source",
    "artifact_write": "source",
}


class DocumentChatTranscript:
    """Messages and document events only: thinking, tools and context stay private."""

    def __init__(self, factory: async_sessionmaker[Any], event_store: Any) -> None:
        self.factory, self.event_store = factory, event_store

    async def __call__(self, conversation: Conversation, agent: Agent) -> list[DocumentChatItem]:
        async with self.factory() as db:
            sessions = await list_conversation_sessions(
                db, conversation.conversation_id, root_only=True, order="desc", limit=3
            )
        reader = self.event_store.bind(
            EventStoreAuthority(
                user_email=conversation.user_email,
                agent_id=conversation.agent_id,
                agent_owner_email=agent.owner_email,
            )
        )
        items: list[DocumentChatItem] = []
        for session in sessions:
            page = await reader.read_session_events(
                session_id=session.session_id, before_seq=None, limit=500, direction="backward"
            )
            events = sorted(page.events, key=lambda event: event.seq)
            timeline = project_timeline(normalize_session_events(events).events).timeline
            items = [*project_items(timeline.items), *items]
            if len(items) >= TRANSCRIPT_ITEMS:
                break
        return items[-TRANSCRIPT_ITEMS:]


def project_items(timeline: list[Any]) -> list[DocumentChatItem]:
    """Map canonical timeline items to the reader's transcript."""
    items: list[DocumentChatItem] = []
    for item in timeline:
        if isinstance(item, MessageTimelineItem):
            if item.notice_kind == STEP_PROFILE_UNAVAILABLE and item.content.strip():
                # A refused turn says why (it names only the profile and its
                # referrer); every other notice stays private.
                items.append(
                    DocumentChatItem(
                        id=item.id,
                        kind="event",
                        event="refused",
                        label=item.content[:300],
                        status="failed",
                        created_at=item.created_at,
                    )
                )
                continue
            if item.role == "system" or item.notice_kind or not item.content.strip():
                continue
            items.append(
                DocumentChatItem(
                    id=item.id,
                    kind="message",
                    role=item.role,
                    content=item.content,
                    created_at=item.created_at,
                )
            )
        elif isinstance(item, ToolCallTimelineItem) and item.tool_name in EVENT_TOOLS:
            items.append(_event(item))
    return items


def _event(item: ToolCallTimelineItem) -> DocumentChatItem:
    result: dict[str, Any] = {}
    try:
        parsed = json.loads(item.result_preview or "{}")
        result = parsed if isinstance(parsed, dict) else {}
    except ValueError:
        result = {}
    arguments = item.arguments or {}
    status: Literal["running", "completed", "failed"]
    if item.is_error or result.get("status") == "rejected":
        status = "failed"
    elif item.result_preview is None:
        status = "running"
    else:
        status = "completed"
    revision = result.get("revision")
    label = str(
        result.get("label")
        or arguments.get("action")
        or arguments.get("source")
        or arguments.get("summary")
        or ""
    )
    return DocumentChatItem(
        id=item.id,
        kind="event",
        event=EVENT_TOOLS[item.tool_name],
        label=label[:200] or None,
        revision=revision if isinstance(revision, int) else None,
        status=status,
        created_at=item.created_at,
    )
