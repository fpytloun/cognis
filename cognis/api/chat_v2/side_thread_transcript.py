"""Event-store view of a side thread's own transcript.

A side-thread child stream begins with an exact copy of its parent's history,
followed by a controller-built first prompt. Neither belongs to the thread's
transcript: the reader below hides both for every Chat v2 read of the session
(snapshot, sync, backfill, pairing hydration), while Intaris history and the
model input stay unchanged.
"""

from __future__ import annotations

from typing import Any, Literal

from cognis.api.chat_v2.event_store import RawSessionEvent, SessionEventPage, SessionWatermark
from cognis.core.side_threads import TranscriptBoundary


class SideThreadTranscriptReader:
    """Read a side-thread stream without its copied history or its first prompt."""

    def __init__(self, delegate: Any, boundary: TranscriptBoundary) -> None:
        self._delegate = delegate
        self._boundary = boundary
        self.store_id = delegate.store_id
        self.authority_token = getattr(delegate, "authority_token", None)

    def _hidden(self, event: RawSessionEvent) -> bool:
        floor = self._boundary.boundary_seq
        if floor is None or event.seq <= floor:
            return True
        return (
            event.type == "user_message"
            and self._boundary.initial_turn_id is not None
            and event.data.get("turn_id") == self._boundary.initial_turn_id
        )

    async def read_session_events(
        self,
        *,
        session_id: str,
        after_seq: int | None = None,
        before_seq: int | None = None,
        limit: int = 500,
        direction: Literal["forward", "backward"] = "forward",
    ) -> SessionEventPage:
        """Read a page of the thread's own events, preserving the delegate's paging."""
        floor = self._boundary.boundary_seq
        if floor is None:
            return SessionEventPage(store_id=self.store_id, session_id=session_id)
        if direction == "backward":
            cursor = before_seq
            while True:
                if cursor is not None and cursor <= floor + 1:
                    return SessionEventPage(store_id=self.store_id, session_id=session_id)
                page: SessionEventPage = await self._delegate.read_session_events(
                    session_id=session_id, before_seq=cursor, limit=limit, direction=direction
                )
                kept = [event for event in page.events if not self._hidden(event)]
                reached_floor = any(event.seq <= floor for event in page.events)
                has_more_before = page.has_more_before and not reached_floor
                # A page holding only the hidden prompt would end paging with
                # more history claimed and no cursor; read further back instead.
                if kept or not page.events or not has_more_before:
                    return page.model_copy(
                        update={
                            "events": kept,
                            "first_seq": kept[0].seq if kept else None,
                            "last_seq": kept[-1].seq if kept else None,
                            "has_more_before": has_more_before,
                        }
                    )
                cursor = min(event.seq for event in page.events)
        cursor = max(after_seq or 0, floor)
        while True:
            page = await self._delegate.read_session_events(
                session_id=session_id, after_seq=cursor, limit=limit, direction=direction
            )
            kept = [event for event in page.events if not self._hidden(event)]
            # A page holding only the hidden prompt must still advance callers
            # that treat an empty page with more events as a paging failure.
            if kept or not page.events or not page.has_more_after:
                return page.model_copy(update={"events": kept})
            cursor = page.events[-1].seq

    async def read_session_high_watermark(self, *, session_id: str) -> SessionWatermark:
        """Return the delegate's watermark, or an empty one before the fork completes.

        Without a boundary every event is hidden, so a cursor or cache entry at
        the delegate's head would skip the thread's first events once the
        boundary is recorded.
        """
        if self._boundary.boundary_seq is None:
            return SessionWatermark(store_id=self.store_id, session_id=session_id, last_seq=0)
        watermark: SessionWatermark = await self._delegate.read_session_high_watermark(
            session_id=session_id
        )
        return watermark
