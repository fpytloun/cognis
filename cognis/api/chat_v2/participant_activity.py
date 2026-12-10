"""Content-free activity of a sender-owned turn for an in-app channel participant.

The participant authorized by the app contact sees which tools the running turn
uses, never their arguments, output, evaluation, or delegated work.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from cognis.api.chat_v2.schemas import StrictModel, TimelineItemStatus, ToolCallTimelineItem
from cognis.api.chat_v2.snapshot_coordinator import (
    build_chat_snapshot_coordinated,
    load_conversation_snapshot_context,
)


class ParticipantToolCall(StrictModel):
    """One tool call of the running turn, reduced to what its tool group shows."""

    kind: Literal["tool_call"] = "tool_call"
    id: str
    sort_key: str
    call_id: str
    tool_name: str
    display_name: str | None = None
    parent_call_id: str | None = None
    turn_id: str | None = None
    assistant_phase_index: int | None = Field(default=None, ge=0)
    turn_cycle_index: int | None = Field(default=None, ge=0)
    status: TimelineItemStatus | None = None
    is_error: bool = False
    duration_ms: int | None = Field(default=None, ge=0)
    created_at: str | None = None
    updated_at: str | None = None


async def participant_tool_activity(
    app: Any, *, owner_email: str, conversation_id: str
) -> list[ParticipantToolCall]:
    """Project the running turn's tool calls from the owner's canonical snapshot."""
    context = await load_conversation_snapshot_context(
        app, user_email=owner_email, conversation_id=conversation_id
    )
    snapshot = await build_chat_snapshot_coordinated(app, context)
    active_turn = snapshot.runtime.active_turn
    if active_turn is None:
        return []
    calls: dict[str, ToolCallTimelineItem] = {}
    # Volatile runtime items are newer than their canonical copies.
    for item in [*snapshot.timeline.items, *snapshot.runtime.volatile_items]:
        if isinstance(item, ToolCallTimelineItem) and item.turn_id == active_turn.turn_id:
            calls[item.id] = item
    return [
        ParticipantToolCall(
            id=item.id,
            sort_key=item.sort_key,
            call_id=item.call_id,
            tool_name=item.tool_name,
            display_name=item.display_name,
            parent_call_id=item.parent_call_id,
            turn_id=item.turn_id,
            assistant_phase_index=item.assistant_phase_index,
            turn_cycle_index=item.turn_cycle_index,
            status=item.status,
            is_error=item.is_error,
            duration_ms=item.duration_ms,
            created_at=item.created_at,
            updated_at=item.updated_at,
        )
        for item in sorted(calls.values(), key=lambda item: item.sort_key)
    ]
