"""Tests for Chat v2 snapshot/sync/backfill orchestration."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from cognis.api.chat_v2 import sync as sync_module
from cognis.api.chat_v2.cursors import ChatCursorError, validate_cursor
from cognis.api.chat_v2.event_store import RawSessionEvent, SessionEventPage, SessionWatermark
from cognis.api.chat_v2.schemas import (
    ConversationStateView,
    ConversationSummary,
    MessageTimelineItem,
    TimelineScope,
    TimelineWindow,
    ToolCallTimelineItem,
    UpsertTimelineItemOp,
)
from cognis.api.chat_v2.sync import (
    PROJECTION_VERSION,
    ChatV2SyncError,
    ConversationSessionRef,
    build_chat_snapshot,
    build_chat_sync_response,
    build_timeline_backfill_response,
    conversation_summary_from_row,
    queue_state_from_messages,
    validate_backfill_limit,
    validate_sync_limit,
)

NOW = datetime(2026, 6, 29, 12, 0, tzinfo=UTC)
SECRET = "test-secret"


def _scope() -> TimelineScope:
    return TimelineScope(key="conversation:conv_1", kind="conversation", conversation_id="conv_1")


# Keep the historical orchestration cases focused on projection behavior while
# supplying the now-required first-class scope contract.
_build_chat_snapshot = build_chat_snapshot
_build_chat_sync_response = build_chat_sync_response
_build_timeline_backfill_response = build_timeline_backfill_response


async def build_chat_snapshot(**kwargs: Any) -> Any:
    kwargs.setdefault("scope", _scope())
    return await _build_chat_snapshot(**kwargs)


async def build_chat_sync_response(**kwargs: Any) -> Any:
    kwargs.pop("conversation_id", None)
    kwargs.setdefault("scope", _scope())
    return await _build_chat_sync_response(**kwargs)


async def build_timeline_backfill_response(**kwargs: Any) -> Any:
    kwargs.pop("conversation_id", None)
    kwargs.setdefault("scope", _scope())
    return await _build_timeline_backfill_response(**kwargs)


class FakeEventStore:
    def __init__(
        self,
        events_by_session: dict[str, list[RawSessionEvent]],
        *,
        page_cap: int | None = None,
        read_delay: float = 0,
    ) -> None:
        self.events_by_session = events_by_session
        self.page_cap = page_cap
        self.read_delay = read_delay
        self.calls: list[dict[str, Any]] = []
        self.watermark_calls: list[str] = []
        self.in_flight_reads = 0
        self.max_concurrent_reads = 0
        self.in_flight_watermarks = 0
        self.max_concurrent_watermarks = 0

    async def read_session_events(
        self,
        *,
        session_id: str,
        after_seq: int | None = None,
        before_seq: int | None = None,
        limit: int = 500,
        direction: Literal["forward", "backward"] = "forward",
    ) -> SessionEventPage:
        self.calls.append(
            {
                "session_id": session_id,
                "after_seq": after_seq,
                "before_seq": before_seq,
                "limit": limit,
                "direction": direction,
            }
        )
        self.in_flight_reads += 1
        self.max_concurrent_reads = max(self.max_concurrent_reads, self.in_flight_reads)
        if self.read_delay:
            await asyncio.sleep(self.read_delay)
        self.in_flight_reads -= 1
        source_events = self.events_by_session.get(session_id, [])
        effective_limit = min(limit, self.page_cap) if self.page_cap is not None else limit
        if direction == "backward":
            candidates = [
                event for event in source_events if before_seq is None or event.seq < before_seq
            ]
            events = candidates[-effective_limit:]
            return SessionEventPage(
                store_id="intaris",
                session_id=session_id,
                events=events,
                first_seq=events[0].seq if events else None,
                last_seq=max((event.seq for event in source_events), default=0),
                has_more_before=len(candidates) > len(events),
            )

        remaining = [event for event in source_events if event.seq > (after_seq or 0)]
        events = remaining[:effective_limit]
        return SessionEventPage(
            store_id="intaris",
            session_id=session_id,
            events=events,
            first_seq=events[0].seq if events else None,
            last_seq=max((event.seq for event in source_events), default=0),
            has_more_after=len(remaining) > len(events),
        )

    async def read_session_high_watermark(self, *, session_id: str) -> SessionWatermark:
        self.watermark_calls.append(session_id)
        self.in_flight_watermarks += 1
        self.max_concurrent_watermarks = max(
            self.max_concurrent_watermarks,
            self.in_flight_watermarks,
        )
        if self.read_delay:
            await asyncio.sleep(self.read_delay)
        self.in_flight_watermarks -= 1
        events = self.events_by_session.get(session_id, [])
        return SessionWatermark(
            store_id="intaris",
            session_id=session_id,
            last_seq=max((event.seq for event in events), default=0),
        )


@pytest.fixture(autouse=True)
def _clear_chat_v2_read_caches() -> None:
    sync_module.clear_chat_v2_read_caches()


@pytest.mark.asyncio
@pytest.mark.parametrize("older_delta", [False, True])
@pytest.mark.parametrize("page_cap", [1, 2, None])
async def test_attachment_hydration_keeps_multiple_turn_boundaries_independent(
    older_delta: bool,
    page_cap: int | None,
) -> None:
    events = []
    for turn in range(2):
        events.append(
            RawSessionEvent(
                store_id="intaris",
                session_id="sess-attachments",
                seq=turn * 3 + 1,
                type="user_message",
                data={"content": f"Report {turn}"},
            )
        )
        for update in range(2):
            events.append(
                RawSessionEvent(
                    store_id="intaris",
                    session_id="sess-attachments",
                    seq=turn * 3 + update + 2,
                    type="assistant_message",
                    data={
                        "turn_id": f"turn-{turn}",
                        "message_id": f"turn-{turn}",
                        "assistant_phase_index": 0,
                        "content": f"Report {turn} update {update}",
                        "content_is_delta": older_delta and turn == 0 and update == 1,
                        "attachments": [
                            {
                                "artifact_id": f"art_{turn}",
                                "filename": f"report-{turn}.csv",
                                "kind": "file",
                                "mime_type": "text/csv",
                                "size_bytes": 10,
                            }
                        ]
                        if update == 0
                        else [],
                    },
                )
            )
    hydrated = await sync_module._hydrate_window_pairings(
        [events[2], events[3], events[5]],
        session_refs=[
            ConversationSessionRef(
                session_id="sess-attachments",
                event_store_session_id="sess-attachments",
                ordinal=0,
            )
        ],
        event_store=FakeEventStore({"sess-attachments": events}, page_cap=page_cap),
        lookback_limit=2,
    )
    items = sync_module._project_window(hydrated).items
    assert [
        item.content
        for item in items
        if isinstance(item, MessageTimelineItem) and item.role == "assistant"
    ] == [
        "Report 0 update 0Report 0 update 1" if older_delta else "Report 0 update 1",
        "Report 1 update 1",
    ]
    assert [
        [attachment.artifact_id for attachment in item.attachments]
        for item in items
        if isinstance(item, MessageTimelineItem) and item.role == "assistant"
    ] == [["art_0"], ["art_1"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("page_cap", [1, 2, None])
async def test_replacement_suffix_window_retains_earlier_assistant_attachments(
    page_cap: int | None,
) -> None:
    events = [
        RawSessionEvent(
            store_id="intaris",
            session_id="sess-attachments",
            seq=1,
            type="user_message",
            data={"content": "Create a report"},
        ),
        *[
            RawSessionEvent(
                store_id="intaris",
                session_id="sess-attachments",
                seq=index + 2,
                type="assistant_message",
                data={
                    "turn_id": "turn-report",
                    "message_id": "turn-report",
                    "assistant_phase_index": 0,
                    "content": f"Report {index}",
                    "attachments": [
                        {
                            "artifact_id": "art_report",
                            "filename": "report.csv",
                            "kind": "file",
                            "mime_type": "text/csv",
                            "size_bytes": 10,
                        }
                    ]
                    if index == 0
                    else [],
                },
            )
            for index in range(3)
        ],
    ]
    store = FakeEventStore({"sess-attachments": events}, page_cap=page_cap)
    hydrated = await sync_module._hydrate_window_pairings(
        [events[-1]],
        session_refs=[
            ConversationSessionRef(
                session_id="sess-attachments",
                event_store_session_id="sess-attachments",
                ordinal=0,
            )
        ],
        event_store=store,
        lookback_limit=2,
    )
    [item] = sync_module._project_window(hydrated).items
    assert isinstance(item, MessageTimelineItem)
    assert item.content == "Report 2"
    assert [attachment.artifact_id for attachment in item.attachments] == ["art_report"]
    assert {event.seq for event in hydrated} == {2, 3, 4}


@pytest.mark.asyncio
@pytest.mark.parametrize("page_cap", [1, 2, None])
@pytest.mark.parametrize("with_tool_pair", [False, True])
async def test_continuation_suffix_window_hydrates_all_prior_segments(
    page_cap: int | None,
    with_tool_pair: bool,
) -> None:
    events = [
        RawSessionEvent(
            store_id="intaris",
            session_id="sess-segmented",
            seq=index + 1 + (2 if with_tool_pair else 0),
            type="assistant_message" if index % 2 == 0 else "developer_message",
            data={
                "content": f"segment-{index}" if index % 2 == 0 else "continue",
                "turn_id": "turn-segmented",
                "message_id": "turn-segmented",
                "assistant_phase_index": 0,
                "content_is_delta": index > 0,
            },
        )
        for index in range(7)
    ]
    if with_tool_pair:
        events = [
            RawSessionEvent(
                store_id="intaris",
                session_id="sess-segmented",
                seq=1,
                type="tool_call",
                data={"call_id": "call-segmented-read", "name": "read", "arguments": {}},
            ),
            RawSessionEvent(
                store_id="intaris",
                session_id="sess-segmented",
                seq=2,
                type="tool_result",
                data={"call_id": "call-segmented-read", "result": "read complete"},
            ),
            *events,
        ]
    store = FakeEventStore({"sess-segmented": events}, page_cap=page_cap)
    refs = [
        ConversationSessionRef(
            session_id="sess-segmented",
            event_store_session_id="sess-segmented",
            ordinal=0,
        )
    ]
    hydrated = await sync_module._hydrate_window_pairings(
        [events[1], events[-1]] if with_tool_pair else [events[-1]],
        session_refs=refs,
        event_store=store,
        lookback_limit=2,
    )
    assert [event.seq for event in hydrated] == (
        [1, 2, 3, 5, 7, 9] if with_tool_pair else [1, 3, 5, 7]
    )
    window = sync_module._project_window(hydrated)
    messages = [item for item in window.items if item.kind == "message"]
    assert len(messages) == 1
    assert messages[0].content == "segment-0segment-2segment-4segment-6"
    assert len(window.items) == (2 if with_tool_pair else 1)
    assert len(store.calls) >= 3


@pytest.mark.asyncio
async def test_multiple_orphan_continuations_do_not_duplicate_in_window_segments() -> None:
    events = [
        RawSessionEvent(
            store_id="intaris",
            session_id="sess-two-phases",
            seq=index + 1,
            type="assistant_message",
            data={
                "turn_id": "turn-two-phases",
                "message_id": "turn-two-phases",
                "assistant_phase_index": index % 2,
                "content": str(index),
                "content_is_delta": index >= 2,
            },
        )
        for index in range(6)
    ]
    hydrated = await sync_module._hydrate_window_pairings(
        events[-2:],
        session_refs=[
            ConversationSessionRef(
                session_id="sess-two-phases",
                event_store_session_id="sess-two-phases",
                ordinal=0,
            )
        ],
        event_store=FakeEventStore({"sess-two-phases": events}),
    )
    assert [event.seq for event in hydrated] == list(range(1, 7))
    assert [item.content for item in sync_module._project_window(hydrated).items] == ["024", "135"]


def test_projection_cache_key_contains_only_opaque_authority_token() -> None:
    authority_token = "f" * 64
    ref = ConversationSessionRef(
        session_id="session-1",
        event_store_session_id="intaris-1",
        ordinal=0,
        authority_token=authority_token,
    )

    key = sync_module._snapshot_projection_cache_key(  # noqa: SLF001
        conversation_id="conversation-1",
        session_refs=[ref],
        watermarks={("intaris", "intaris-1"): 3},
        limit=500,
        event_post_processor_cache_key="projection-v1",
    )
    serialized = repr(key)

    assert authority_token in serialized
    assert "user@example.com" not in serialized
    assert "agent-a" not in serialized
    assert "owner@example.com" not in serialized


def test_snapshot_builds_projection_and_cursor() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "user_message", {"content": "hello", "client_message_id": "c1"}),
                _event(2, "assistant_message", {"content": "hi", "message_id": "a1"}),
            ]
        }
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            state=_state(),
            now=NOW,
        )
    )

    assert snapshot.projection_version == PROJECTION_VERSION
    assert [item.id for item in snapshot.timeline.items] == ["user:c1", "message:a1"]
    assert snapshot.cursor
    assert snapshot.runtime.has_active_turn is False


def test_snapshot_hydrates_legacy_attachment_refs_before_projection() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(
                    1,
                    "user_message",
                    {
                        "content": "see attached",
                        "client_message_id": "c1",
                        "attachments": [{"artifact_id": "art_1"}],
                    },
                ),
            ]
        }
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            event_post_processor=_attachment_processor,
            now=NOW,
        )
    )

    item = snapshot.timeline.items[0]
    assert isinstance(item, MessageTimelineItem)
    assert item.attachments[0].artifact_id == "art_1"
    assert item.attachments[0].filename == "hydrated-art_1.txt"
    assert item.attachments[0].url == "https://artifacts.test/art_1"


def test_snapshot_parallelizes_watermark_and_window_reads() -> None:
    store = FakeEventStore(
        {
            "intaris_old": [
                _event_for(
                    "intaris_old", 1, "user_message", {"content": "old", "client_message_id": "old"}
                )
            ],
            "intaris_1": [
                _event(1, "user_message", {"content": "active", "client_message_id": "c1"})
            ],
        },
        read_delay=0.01,
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage_with_compacted_parent(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert [item.id for item in snapshot.timeline.items] == ["user:old", "user:c1"]
    assert store.max_concurrent_watermarks == 2
    assert store.max_concurrent_reads == 1


def test_snapshot_dense_eighteen_session_lineage_reads_only_newest_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_module, "SNAPSHOT_WINDOW_EVENT_LIMIT", 800)
    refs = _many_lineage(18)
    events_by_session = {
        ref.event_store_session_id: [
            _event_for(
                ref.event_store_session_id,
                seq,
                "user_message",
                {"content": str(seq), "client_message_id": f"{ref.ordinal}-{seq}"},
            )
            for seq in range(1, (801 if ref.ordinal == 17 else 3))
        ]
        for ref in refs
    }
    store = FakeEventStore(events_by_session)

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert len(snapshot.timeline.items) == 800
    assert {call["session_id"] for call in store.calls} == {"intaris_17"}
    assert len(store.watermark_calls) == 18
    cursor = validate_cursor(
        snapshot.cursor,
        SECRET,
        scope_key=_scope().key,
        projection_version=sync_module.current_projection_version(),
        now=NOW,
    )
    assert len(cursor.session_watermarks) == 18


@pytest.mark.parametrize("include_copied_start", [True, False])
@pytest.mark.parametrize("page_cap", [None, 1])
def test_snapshot_recovers_rotated_compaction_outside_latest_window(
    include_copied_start: bool,
    page_cap: int | None,
) -> None:
    events = [
        _event(1, "lifecycle", {"event": "session_created"}),
        _event(2, "lifecycle", {"event": "session_rotated", "timeline_visible": False}),
        _event(
            3,
            "compaction_summary",
            {
                "compaction_id": "compact_recovered",
                "summary": "Completed compaction",
                "method": "summary",
                "marker_role": "context_seed",
                "session_id": "sess_1",
                "source_session_id": "sess_old",
            },
        ),
        *[_event(seq, "lifecycle", {"event": "context_projection"}) for seq in range(4, 804)],
        _event(804, "user_message", {"content": "New message", "client_message_id": "after"}),
    ]
    if include_copied_start:
        events[736] = _event(
            737,
            "lifecycle",
            {
                "event": "session_compaction_started",
                "compaction_id": "compact_recovered",
                "status": "running",
                "session_id": "sess_old",
                "compaction_tail": True,
                "source_session_id": "sess_old",
                "source_seq": 1200,
            },
        )
    store = FakeEventStore({"intaris_1": events}, page_cap=page_cap)
    refs = [ref.model_copy(update={"previous_session_id": "sess_old"}) for ref in _lineage()]
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    compactions = [item for item in snapshot.timeline.items if item.kind == "compaction"]
    assert len(compactions) == 1
    assert compactions[0].status == "compacted"
    assert compactions[0].session_id == "sess_1"
    assert compactions[0].previous_session_id == "sess_old"
    assert snapshot.timeline.items[-1].id == "user:after"
    # Hydration does not rewind either paging frontier or the live cursor.
    cursor = validate_cursor(
        snapshot.cursor,
        SECRET,
        scope_key=_scope().key,
        projection_version=sync_module.current_projection_version(),
        now=NOW,
    )
    assert cursor.session_watermarks[0].last_seq == 804
    before = validate_cursor(
        snapshot.timeline.before_cursor,
        SECRET,
        scope_key=_scope().key,
        projection_version=sync_module.current_projection_version(),
        now=NOW,
    )
    # A capped backward reader supplies only its newest event; hydration must
    # retain that frontier too, rather than pretending the full page was read.
    expected_window_size = page_cap or sync_module.SNAPSHOT_WINDOW_EVENT_LIMIT
    assert before.session_watermarks[0].last_seq == 804 - expected_window_size + 1


def test_latest_window_sparse_lineage_expands_in_batches_and_caps_concurrency() -> None:
    refs = _many_lineage(18)
    events_by_session = {
        ref.event_store_session_id: [
            _event_for(
                ref.event_store_session_id,
                1,
                "user_message",
                {"client_message_id": f"message-{ref.ordinal}"},
            )
        ]
        if ref.ordinal in {0, 4, 9, 17}
        else []
        for ref in refs
    }
    store = FakeEventStore(events_by_session, read_delay=0.001)

    actual = _run(
        sync_module._read_latest_window(  # noqa: SLF001
            session_refs=refs,
            event_store=store,
            initial_read_window=20,
        )
    )

    assert [event.data["client_message_id"] for event in actual.events] == [
        "message-0",
        "message-4",
        "message-9",
        "message-17",
    ]
    assert actual.has_more_before is False
    assert [call["session_id"] for call in store.calls] == [
        "intaris_17",
        "intaris_15",
        "intaris_16",
        "intaris_11",
        "intaris_12",
        "intaris_13",
        "intaris_14",
        "intaris_3",
        "intaris_4",
        "intaris_5",
        "intaris_6",
        "intaris_7",
        "intaris_8",
        "intaris_9",
        "intaris_10",
        "intaris_0",
        "intaris_1",
        "intaris_2",
    ]
    assert store.max_concurrent_reads == 8


def test_latest_window_equal_timestamps_preserves_lineage_seq_event_id_order() -> None:
    refs = _many_lineage(3)
    events_by_session: dict[str, list[RawSessionEvent]] = {}
    for ref in refs:
        events_by_session[ref.event_store_session_id] = [
            _event_for(
                ref.event_store_session_id,
                seq,
                "user_message",
                {"client_message_id": f"{ref.ordinal}-{seq}"},
            ).model_copy(update={"timestamp": NOW, "event_id": f"event-{2 - seq}"})
            for seq in (1, 2)
        ]
    store = FakeEventStore(events_by_session)

    actual = _run(
        sync_module._read_latest_window(  # noqa: SLF001
            session_refs=refs,
            event_store=store,
            initial_read_window=5,
        )
    )

    assert [
        (event.data["_lineage_index"], event.seq, event.event_id) for event in actual.events
    ] == [
        (0, 2, "event-0"),
        (1, 1, "event-1"),
        (1, 2, "event-0"),
        (2, 1, "event-1"),
        (2, 2, "event-0"),
    ]
    # Root-session seq 1 did not fit in the five-event window.
    assert actual.has_more_before is True


@pytest.mark.parametrize("seed", range(20))
def test_latest_window_matches_eager_reference_for_randomized_lineages(seed: int) -> None:
    rng = random.Random(seed)
    session_count = rng.randint(1, 30)
    limit = rng.choice([1, 2, 7, 31, 100, 800])
    refs = _many_lineage(session_count)
    events_by_session: dict[str, list[RawSessionEvent]] = {}
    for ref in refs:
        count = rng.randint(0, min(120, limit + 20))
        seq = 0
        events: list[RawSessionEvent] = []
        for event_index in range(count):
            seq += rng.randint(1, 3)
            events.append(
                _event_for(
                    ref.event_store_session_id,
                    seq,
                    "user_message",
                    {"client_message_id": f"{ref.ordinal}-{event_index}"},
                ).model_copy(
                    update={
                        "event_id": f"event-{rng.randint(0, 2)}",
                        "timestamp": NOW,
                    }
                )
            )
        events_by_session[ref.event_store_session_id] = events
    page_cap = rng.choice([None, None, max(1, min(limit, 5))])
    eager_store = FakeEventStore(events_by_session, page_cap=page_cap)
    adaptive_store = FakeEventStore(events_by_session, page_cap=page_cap)

    expected = _run(_read_latest_window_eager(refs, eager_store, limit))
    actual = _run(
        sync_module._read_latest_window(  # noqa: SLF001
            session_refs=refs,
            event_store=adaptive_store,
            initial_read_window=limit,
        )
    )

    assert actual.model_dump(mode="json") == expected.model_dump(mode="json")
    assert adaptive_store.max_concurrent_reads <= 8


def test_latest_window_exact_session_boundary_sets_has_more_before() -> None:
    refs = _many_lineage(3)
    store = FakeEventStore(
        {
            ref.event_store_session_id: [
                _event_for(
                    ref.event_store_session_id,
                    seq,
                    "user_message",
                    {"client_message_id": f"{ref.ordinal}-{seq}"},
                )
                for seq in (1, 2)
            ]
            for ref in refs
        }
    )

    window = _run(
        sync_module._read_latest_window(  # noqa: SLF001
            session_refs=refs,
            event_store=store,
            initial_read_window=4,
        )
    )

    assert [event.data["client_message_id"] for event in window.events] == [
        "1-1",
        "1-2",
        "2-1",
        "2-2",
    ]
    assert window.has_more_before is True


def test_latest_window_records_window_metrics_only_for_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class MetricsRecorder:
        def __init__(self) -> None:
            self.windows: list[dict[str, int]] = []

        def observe_window(self, **values: int) -> None:
            self.windows.append(values)

    metrics = MetricsRecorder()
    monkeypatch.setattr(sync_module, "SNAPSHOT_SYNC_METRICS", metrics)
    store = FakeEventStore({"intaris_1": [_event(1, "user_message", {})]})

    _run(
        sync_module._read_latest_window(  # noqa: SLF001
            session_refs=_lineage(),
            event_store=store,
            initial_read_window=1,
        )
    )
    assert metrics.windows == []

    _run(
        sync_module._read_latest_window(  # noqa: SLF001
            session_refs=_lineage(),
            event_store=store,
            initial_read_window=1,
            record_metrics=True,
        )
    )
    assert metrics.windows == [
        {
            "sessions_read": 1,
            "pages_read": 1,
            "events_fetched": 1,
            "events_selected": 1,
            "events_discarded": 0,
            "rounds": 1,
        }
    ]


def test_adaptive_snapshot_before_cursor_backfills_without_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_module, "SNAPSHOT_WINDOW_EVENT_LIMIT", 2)
    refs = _many_lineage(3)
    store = FakeEventStore(
        {
            ref.event_store_session_id: [
                _event_for(
                    ref.event_store_session_id,
                    seq,
                    "user_message",
                    {"client_message_id": f"{ref.ordinal}-{seq}"},
                )
                for seq in (1, 2)
            ]
            for ref in refs
        }
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    assert [item.id for item in snapshot.timeline.items] == ["user:2-1", "user:2-2"]
    assert snapshot.timeline.has_more_before is True
    assert snapshot.timeline.before_cursor

    page = _run(
        build_timeline_backfill_response(
            before=snapshot.timeline.before_cursor,
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            limit=2,
            now=NOW,
        )
    )

    assert [item.id for item in page.items] == ["user:1-1", "user:1-2"]
    assert page.has_more_before is True
    assert page.before_cursor


def test_snapshot_window_ending_inside_root_session_backfills_its_older_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The root page fits within the read limit, so the store reports no older
    # events, but the window budget keeps only its newest event.
    monkeypatch.setattr(sync_module, "SNAPSHOT_WINDOW_EVENT_LIMIT", 3)
    refs = _many_lineage(2)
    store = FakeEventStore(
        {
            "intaris_0": [
                _event_for("intaris_0", seq, "user_message", {"client_message_id": f"0-{seq}"})
                for seq in (1, 2, 3)
            ],
            "intaris_1": [
                _event_for("intaris_1", seq, "user_message", {"client_message_id": f"1-{seq}"})
                for seq in (1, 2)
            ],
        }
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    assert [item.id for item in snapshot.timeline.items] == ["user:0-3", "user:1-1", "user:1-2"]
    assert snapshot.timeline.has_more_before is True
    assert snapshot.timeline.before_cursor
    assert snapshot.timeline.history_start_exact is True

    pages = []
    before = snapshot.timeline.before_cursor
    while before:
        page = _run(
            build_timeline_backfill_response(
                before=before,
                session_refs=refs,
                event_store=store,
                cursor_secret=SECRET,
                limit=1,
                now=NOW,
            )
        )
        pages.append(([item.id for item in page.items], page.has_more_before))
        assert page.history_start_exact is True
        before = page.before_cursor

    assert pages == [(["user:0-2"], True), (["user:0-1"], False)]


def test_child_snapshot_reads_newest_200_events_and_backfills_complete_history() -> None:
    events = [
        _event(
            seq,
            "user_message",
            {"content": f"message {seq}", "client_message_id": f"message-{seq}"},
        )
        for seq in range(1, 806)
    ]
    store = FakeEventStore({"intaris_1": events})
    scope = TimelineScope(
        key="session:sess_1",
        kind="session",
        conversation_id="conv_1",
        session_id="sess_1",
    )

    snapshot = _run(
        build_chat_snapshot(
            scope=scope,
            conversation=None,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            initial_read_window=200,
            now=NOW,
        )
    )

    assert len(snapshot.timeline.items) == 200
    assert snapshot.timeline.items[0].id == "user:message-606"
    assert snapshot.timeline.items[-1].id == "user:message-805"
    assert snapshot.timeline.has_more_before is True
    assert snapshot.timeline.before_cursor
    assert store.calls[0]["limit"] == 200

    pages = [list(snapshot.timeline.items)]
    before = snapshot.timeline.before_cursor
    while before is not None:
        page = _run(
            build_timeline_backfill_response(
                scope=scope,
                before=before,
                session_refs=_lineage(),
                event_store=store,
                cursor_secret=SECRET,
                limit=200,
                now=NOW,
            )
        )
        pages.append(list(page.items))
        before = page.before_cursor

    chronological = [item for page in reversed(pages) for item in page]
    assert [item.id for item in chronological] == [f"user:message-{seq}" for seq in range(1, 806)]
    assert len({item.id for item in chronological}) == 805


def test_filtered_snapshot_and_backfill_pages_advance_raw_event_cursors() -> None:
    events = [
        _event(
            seq,
            "user_message" if seq <= 2 else "reasoning",
            (
                {"content": f"message {seq}", "client_message_id": f"message-{seq}"}
                if seq <= 2
                else {"content": f"private {seq}"}
            ),
        )
        for seq in range(1, 9)
    ]
    store = FakeEventStore({"intaris_1": events})

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            initial_read_window=2,
            now=NOW,
        )
    )

    assert snapshot.timeline.items == []
    assert snapshot.timeline.has_more_before is True
    assert snapshot.timeline.before_cursor is not None
    first_cursor = validate_cursor(
        snapshot.timeline.before_cursor,
        SECRET,
        scope_key="conversation:conv_1",
        projection_version=PROJECTION_VERSION,
        now=NOW,
    )
    assert first_cursor.session_watermarks[0].last_seq == 7

    empty_page = _run(
        build_timeline_backfill_response(
            before=snapshot.timeline.before_cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            limit=2,
            now=NOW,
        )
    )
    assert empty_page.items == []
    assert empty_page.has_more_before is True
    assert empty_page.before_cursor is not None
    assert empty_page.before_cursor != snapshot.timeline.before_cursor
    second_cursor = validate_cursor(
        empty_page.before_cursor,
        SECRET,
        scope_key="conversation:conv_1",
        projection_version=PROJECTION_VERSION,
        now=NOW,
    )
    assert second_cursor.session_watermarks[0].last_seq == 5

    before = empty_page.before_cursor
    projected: list[MessageTimelineItem] = []
    seen_cursors = {snapshot.timeline.before_cursor, empty_page.before_cursor}
    while before is not None:
        page = _run(
            build_timeline_backfill_response(
                before=before,
                session_refs=_lineage(),
                event_store=store,
                cursor_secret=SECRET,
                limit=2,
                now=NOW,
            )
        )
        projected.extend(item for item in page.items if isinstance(item, MessageTimelineItem))
        if page.before_cursor is not None:
            assert page.before_cursor not in seen_cursors
            seen_cursors.add(page.before_cursor)
        before = page.before_cursor

    assert [item.id for item in projected] == ["user:message-1", "user:message-2"]


def test_filtered_multi_session_pages_cross_lineage_without_gaps() -> None:
    refs = _many_lineage(2)
    store = FakeEventStore(
        {
            "intaris_0": [
                _event_for(
                    "intaris_0",
                    seq,
                    "user_message" if seq == 1 else "reasoning",
                    (
                        {"content": "oldest visible", "client_message_id": "oldest-visible"}
                        if seq == 1
                        else {"content": f"private parent {seq}"}
                    ),
                )
                for seq in range(1, 5)
            ],
            "intaris_1": [
                _event_for(
                    "intaris_1",
                    seq,
                    "reasoning",
                    {"content": f"private child {seq}"},
                )
                for seq in range(1, 3)
            ],
        }
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            initial_read_window=2,
            now=NOW,
        )
    )
    assert snapshot.timeline.items == []
    assert snapshot.timeline.before_cursor is not None

    first_page = _run(
        build_timeline_backfill_response(
            before=snapshot.timeline.before_cursor,
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            limit=2,
            now=NOW,
        )
    )
    assert first_page.items == []
    assert first_page.before_cursor is not None
    assert first_page.before_cursor != snapshot.timeline.before_cursor

    final_page = _run(
        build_timeline_backfill_response(
            before=first_page.before_cursor,
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            limit=2,
            now=NOW,
        )
    )
    assert [item.id for item in final_page.items] == ["user:oldest-visible"]
    assert final_page.has_more_before is False
    assert final_page.before_cursor is None


def test_filtered_snapshot_cache_preserves_raw_event_cursor() -> None:
    sync_module.clear_chat_v2_read_caches()
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(seq, "reasoning", {"content": f"private {seq}"}) for seq in range(1, 4)
            ]
        }
    )
    kwargs = {
        "conversation": _conversation(),
        "session_refs": _lineage(),
        "event_store": store,
        "cursor_secret": SECRET,
        "initial_read_window": 2,
        "now": NOW,
    }

    first = _run(build_chat_snapshot(**kwargs))
    second = _run(build_chat_snapshot(**kwargs))

    assert first.timeline.items == second.timeline.items == []
    assert first.timeline.has_more_before is second.timeline.has_more_before is True
    assert first.timeline.before_cursor == second.timeline.before_cursor
    assert first.timeline.before_cursor is not None
    assert len(store.calls) == 1
    sync_module.clear_chat_v2_read_caches()


def test_projection_cache_invalidation_is_scoped() -> None:
    sync_module.clear_chat_v2_read_caches()
    shared = (
        (("intaris", "session-a", 1, None),),
        (("intaris", "session-a", 1),),
        200,
        "none",
    )
    first = ("conversation:conv-a", *shared)
    second = ("conversation:conv-b", *shared)
    value = (TimelineWindow(items=[], has_more_before=False), False, None)
    sync_module._SNAPSHOT_PROJECTION_CACHE[first] = value
    sync_module._SNAPSHOT_PROJECTION_CACHE[second] = value

    sync_module.invalidate_chat_v2_snapshot_projection("conversation:conv-a")

    assert first not in sync_module._SNAPSHOT_PROJECTION_CACHE
    assert second in sync_module._SNAPSHOT_PROJECTION_CACHE
    sync_module.clear_chat_v2_read_caches()


def test_snapshot_cursor_uses_raw_frontier_before_post_processing() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "user_message", {"client_message_id": "visible"}),
                _event(2, "reasoning", {"content": "filtered"}),
                _event(3, "reasoning", {"content": "filtered"}),
            ]
        }
    )

    async def drop_latest(events: list[RawSessionEvent]) -> list[RawSessionEvent]:
        return [event for event in events if event.seq != 2]

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            initial_read_window=2,
            event_post_processor=drop_latest,
            now=NOW,
        )
    )

    assert snapshot.timeline.items == []
    assert snapshot.timeline.before_cursor is not None
    cursor = validate_cursor(
        snapshot.timeline.before_cursor,
        SECRET,
        scope_key="conversation:conv_1",
        projection_version=PROJECTION_VERSION,
        now=NOW,
    )
    assert cursor.session_watermarks[0].last_seq == 2

    page = _run(
        build_timeline_backfill_response(
            before=snapshot.timeline.before_cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            limit=2,
            event_post_processor=drop_latest,
            now=NOW,
        )
    )
    assert [item.id for item in page.items] == ["user:visible"]


def test_adaptive_snapshot_hydrates_pairing_across_window_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_module, "SNAPSHOT_WINDOW_EVENT_LIMIT", 1)
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(
                    1,
                    "tool_call",
                    {"call_id": "call_boundary", "name": "bash", "arguments": {"command": "pwd"}},
                ),
                _event(
                    2,
                    "tool_result",
                    {"call_id": "call_boundary", "name": "bash", "result": "/tmp"},
                ),
            ]
        }
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert [item.id for item in snapshot.timeline.items] == ["tool:call_boundary"]
    item = snapshot.timeline.items[0]
    assert isinstance(item, ToolCallTimelineItem)
    assert item.arguments == {"command": "pwd"}
    assert item.result_preview == "/tmp"
    assert ":000000000000001:" in item.sort_key
    assert [call["before_seq"] for call in store.calls] == [None, 2]


def test_adaptive_snapshot_preserves_attachment_hydration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_module, "SNAPSHOT_WINDOW_EVENT_LIMIT", 1)
    refs = _many_lineage(18)
    store = FakeEventStore(
        {
            ref.event_store_session_id: [
                _event_for(
                    ref.event_store_session_id,
                    1,
                    "user_message",
                    {
                        "content": "attachment",
                        "client_message_id": f"attachment-{ref.ordinal}",
                        "attachments": [{"artifact_id": f"art_{ref.ordinal}"}],
                    },
                )
            ]
            for ref in refs
        }
    )

    async def hydrate(events: list[RawSessionEvent]) -> list[RawSessionEvent]:
        assert len(events) == 1
        event = events[0]
        attachment = event.data["attachments"][0]
        return [
            event.model_copy(
                update={
                    "data": {
                        **event.data,
                        "attachments": [
                            {
                                **attachment,
                                "kind": "file",
                                "filename": "latest.txt",
                                "mime_type": "text/plain",
                                "size_bytes": 1,
                            }
                        ],
                    }
                }
            )
        ]

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            event_post_processor=hydrate,
            now=NOW,
        )
    )

    item = snapshot.timeline.items[0]
    assert isinstance(item, MessageTimelineItem)
    assert item.id == "user:attachment-17"
    assert item.attachments[0].filename == "latest.txt"
    assert {call["session_id"] for call in store.calls} == {"intaris_17"}


def test_adaptive_snapshot_uses_each_session_authority_reader() -> None:
    refs: list[ConversationSessionRef] = []
    authority_stores: list[FakeEventStore] = []
    for ordinal in range(3):
        event_store_session_id = f"authority_{ordinal}"
        authority_store = FakeEventStore(
            {
                event_store_session_id: [
                    _event_for(
                        event_store_session_id,
                        1,
                        "user_message",
                        {"client_message_id": f"authority-{ordinal}"},
                    )
                ]
            }
        )
        authority_stores.append(authority_store)
        refs.append(
            ConversationSessionRef(
                session_id=f"sess_authority_{ordinal}",
                event_store_session_id=event_store_session_id,
                ordinal=ordinal,
                reader=authority_store,
                authority_token=str(ordinal) * 64,
            )
        )
    fallback = FakeEventStore({})

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=refs,
            event_store=fallback,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert [item.id for item in snapshot.timeline.items] == [
        "user:authority-0",
        "user:authority-1",
        "user:authority-2",
    ]
    assert fallback.calls == []
    assert fallback.watermark_calls == []
    for ref, authority_store in zip(refs, authority_stores, strict=True):
        assert authority_store.watermark_calls == [ref.event_store_session_id]
        assert [call["session_id"] for call in authority_store.calls] == [
            ref.event_store_session_id
        ]


def test_snapshot_reuses_projection_cache_after_canonical_watermark_read() -> None:
    store = FakeEventStore(
        {
            "intaris_old": [
                _event_for(
                    "intaris_old", 1, "user_message", {"content": "old", "client_message_id": "old"}
                )
            ]
        }
    )
    session_refs = [
        ConversationSessionRef(
            session_id="sess_old",
            event_store_session_id="intaris_old",
            ordinal=0,
            status="completed",
            completion_reason="compacted",
        )
    ]

    first = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=session_refs,
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    store.calls.clear()
    store.watermark_calls.clear()
    second = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=session_refs,
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert second.timeline.model_dump(mode="json") == first.timeline.model_dump(mode="json")
    assert store.watermark_calls == ["intaris_old"]
    assert store.calls == []

    rotated_refs = [
        *session_refs,
        ConversationSessionRef(
            session_id="sess_1",
            event_store_session_id="intaris_1",
            ordinal=1,
            status="active",
        ),
    ]
    store.events_by_session["intaris_1"] = [
        _event(1, "user_message", {"content": "new active", "client_message_id": "c1"})
    ]
    rotated = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=rotated_refs,
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert [item.id for item in rotated.timeline.items] == ["user:old", "user:c1"]
    assert store.watermark_calls == ["intaris_old", "intaris_old", "intaris_1"]
    assert [call["session_id"] for call in store.calls] == ["intaris_1", "intaris_old"]


def test_snapshot_projection_cache_invalidates_when_active_watermark_changes() -> None:
    store = FakeEventStore(
        {"intaris_1": [_event(1, "user_message", {"content": "one", "client_message_id": "c1"})]}
    )
    first = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    store.calls.clear()

    second = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert second.timeline.model_dump(mode="json") == first.timeline.model_dump(mode="json")
    assert store.calls == []

    store.events_by_session["intaris_1"].append(
        _event(2, "user_message", {"content": "two", "client_message_id": "c2"})
    )
    changed = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert [item.id for item in changed.timeline.items] == ["user:c1", "user:c2"]
    assert [call["session_id"] for call in store.calls] == ["intaris_1"]


def test_active_session_snapshot_ignores_session_cache_for_canonical_reads() -> None:
    store = FakeEventStore({"intaris_1": []})
    session_cache = SimpleNamespace(
        get_entry=lambda session_id: SimpleNamespace(
            session_id=session_id,
            intaris_session_id="intaris_1",
            initialized=True,
            last_event_seq=1,
            events=[
                SimpleNamespace(
                    seq=1,
                    type="user_message",
                    data={"content": "cached", "client_message_id": "cached"},
                )
            ],
        )
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            session_cache=session_cache,
            now=NOW,
        )
    )

    assert snapshot.timeline.items == []
    assert store.watermark_calls == ["intaris_1"]
    assert [call["session_id"] for call in store.calls] == ["intaris_1"]


def test_active_session_snapshot_falls_back_when_session_cache_is_pruned() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "user_message", {"content": "one", "client_message_id": "c1"}),
                _event(2, "assistant_message", {"content": "two", "message_id": "a1"}),
                _event(3, "user_message", {"content": "three", "client_message_id": "c2"}),
            ]
        }
    )
    session_cache = SimpleNamespace(
        get_entry=lambda session_id: SimpleNamespace(
            session_id=session_id,
            intaris_session_id="intaris_1",
            initialized=True,
            last_event_seq=3,
            last_compaction_seq=2,
            events=[
                SimpleNamespace(
                    seq=3,
                    type="user_message",
                    data={"content": "cached-after-compaction", "client_message_id": "cached"},
                )
            ],
        )
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            session_cache=session_cache,
            now=NOW,
        )
    )

    assert [item.id for item in snapshot.timeline.items] == ["user:c1", "message:a1", "user:c2"]
    assert store.watermark_calls == ["intaris_1"]
    assert [call["session_id"] for call in store.calls] == ["intaris_1"]


def test_sync_reads_only_events_after_cursor_watermark() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "tool_call", {"call_id": "call_1", "tool_name": "bash"}),
            ]
        }
    )
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    store.events_by_session["intaris_1"].append(
        _event(2, "tool_result", {"call_id": "call_1", "result": "done"})
    )
    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert response.reset_required is False
    assert response.has_more is False
    assert [op.op for op in response.ops] == ["upsert_item"]
    sync_calls = [call for call in store.calls if call["direction"] == "forward"]
    assert sync_calls == [
        {
            "session_id": "intaris_1",
            "after_seq": 1,
            "before_seq": None,
            "limit": 501,
            "direction": "forward",
        }
    ]
    op = response.ops[0]
    assert isinstance(op, UpsertTimelineItemOp)
    item = op.item
    assert item.id == "tool:call_1"
    assert isinstance(item, ToolCallTimelineItem)
    assert item.result_preview == "done"


def test_sync_hydrates_tool_result_attachment_refs_before_projection() -> None:
    store = FakeEventStore({"intaris_1": []})
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    store.events_by_session["intaris_1"] = [
        _event(1, "tool_call", {"call_id": "call_1", "tool_name": "artifact_read"}),
        _event(
            2,
            "tool_result",
            {
                "call_id": "call_1",
                "result": "attached",
                "attachments": [{"artifact_id": "art_tool"}],
            },
        ),
    ]

    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            event_post_processor=_attachment_processor,
            now=NOW,
        )
    )

    assert len(response.ops) == 1
    op = response.ops[0]
    assert isinstance(op, UpsertTimelineItemOp)
    item = op.item
    assert isinstance(item, ToolCallTimelineItem)
    assert item.attachments[0].artifact_id == "art_tool"
    assert item.attachments[0].filename == "hydrated-art_tool.txt"


def test_limited_sync_returns_range_reset_instead_of_partial_cursor() -> None:
    store = FakeEventStore({"intaris_1": []})
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    store.events_by_session["intaris_1"] = [
        _event(1, "user_message", {"content": "one", "client_message_id": "c1"}),
        _event(2, "user_message", {"content": "two", "client_message_id": "c2"}),
        _event(3, "user_message", {"content": "three", "client_message_id": "c3"}),
    ]

    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            limit=1,
            now=NOW,
        )
    )

    assert response.reset_required is True
    assert response.reset_reason == "range_too_large"
    assert response.cursor_after == snapshot.cursor
    assert response.ops == []


def test_limited_sync_with_merged_item_returns_range_reset() -> None:
    store = FakeEventStore({"intaris_1": []})
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    store.events_by_session["intaris_1"] = [
        _event(1, "tool_call", {"call_id": "call_1", "tool_name": "bash"}),
        _event(2, "user_message", {"content": "middle", "client_message_id": "c2"}),
        _event(3, "tool_result", {"call_id": "call_1", "result": "done"}),
    ]

    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            limit=1,
            now=NOW,
        )
    )

    assert response.reset_required is True
    assert response.reset_reason == "range_too_large"
    assert response.cursor_after == snapshot.cursor
    assert response.ops == []


def test_sync_returns_reset_when_event_store_page_is_partial() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "user_message", {"content": "one", "client_message_id": "c1"}),
            ]
        },
        page_cap=1,
    )
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    store.calls.clear()
    store.events_by_session["intaris_1"].extend(
        [
            _event(2, "user_message", {"content": "two", "client_message_id": "c2"}),
            _event(3, "user_message", {"content": "three", "client_message_id": "c3"}),
        ]
    )

    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            limit=500,
            now=NOW,
        )
    )

    assert response.reset_required is True
    assert response.reset_reason == "range_too_large"
    assert response.cursor_after == snapshot.cursor
    assert response.ops == []
    assert store.calls == [
        {
            "session_id": "intaris_1",
            "after_seq": 1,
            "before_seq": None,
            "limit": 501,
            "direction": "forward",
        }
    ]


def test_snapshot_reads_bounded_latest_window_with_high_watermark_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_module, "SNAPSHOT_WINDOW_EVENT_LIMIT", 2)
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "user_message", {"content": "one", "client_message_id": "c1"}),
                _event(2, "user_message", {"content": "two", "client_message_id": "c2"}),
                _event(3, "user_message", {"content": "three", "client_message_id": "c3"}),
            ]
        }
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert [item.id for item in snapshot.timeline.items] == ["user:c2", "user:c3"]
    assert snapshot.timeline.has_more_before is True
    assert snapshot.timeline.before_cursor

    store.calls.clear()
    store.events_by_session["intaris_1"].append(
        _event(4, "user_message", {"content": "four", "client_message_id": "c4"})
    )
    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert [op.op for op in response.ops] == ["upsert_item"]
    assert store.calls == [
        {
            "session_id": "intaris_1",
            "after_seq": 3,
            "before_seq": None,
            "limit": 501,
            "direction": "forward",
        }
    ]


def test_sync_rejects_malformed_cursor_with_cursor_error() -> None:
    store = FakeEventStore({"intaris_1": []})

    with pytest.raises(ChatCursorError) as exc_info:
        _run(
            build_chat_sync_response(
                conversation_id="conv_1",
                cursor="not-valid",
                session_refs=_lineage(),
                event_store=store,
                cursor_secret=SECRET,
                now=NOW,
            )
        )

    assert exc_info.value.code == "cursor_invalid"


def test_sync_requires_reset_when_lineage_changes() -> None:
    store = FakeEventStore({"intaris_1": [_event(1, "user_message", {"content": "hello"})]})
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=[
                ConversationSessionRef(
                    session_id="sess_2",
                    event_store_session_id="intaris_2",
                    ordinal=0,
                )
            ],
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    assert response.reset_required is True
    assert response.reset_reason == "lineage_changed"
    assert response.ops == []


def test_backfill_pages_before_opaque_source_cursor() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "user_message", {"content": "one", "client_message_id": "c1"}),
                _event(2, "user_message", {"content": "two", "client_message_id": "c2"}),
                _event(3, "user_message", {"content": "three", "client_message_id": "c3"}),
            ]
        }
    )

    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    before_cursor = _run(
        build_timeline_backfill_response(
            conversation_id="conv_1",
            before=None,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            limit=1,
            now=NOW,
        )
    ).before_cursor
    assert snapshot.cursor
    assert before_cursor

    response = _run(
        build_timeline_backfill_response(
            conversation_id="conv_1",
            before=before_cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            limit=1,
            now=NOW,
        )
    )

    assert [item.id for item in response.items] == ["user:c2"]
    assert response.has_more_before is True
    assert response.before_cursor
    assert response.before_cursor != before_cursor


def test_backfill_hydrates_attachment_refs_before_projection() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(
                    1,
                    "assistant_message",
                    {
                        "content": "old attachment",
                        "message_id": "a1",
                        "attachments": [{"artifact_id": "art_old"}],
                    },
                )
            ]
        }
    )

    response = _run(
        build_timeline_backfill_response(
            conversation_id="conv_1",
            before=None,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            event_post_processor=_attachment_processor,
            now=NOW,
        )
    )

    item = response.items[0]
    assert isinstance(item, MessageTimelineItem)
    assert item.attachments[0].artifact_id == "art_old"
    assert item.attachments[0].filename == "hydrated-art_old.txt"


def test_limit_validation() -> None:
    assert validate_sync_limit(1) == 1
    assert validate_backfill_limit(200) == 200
    with pytest.raises(ChatV2SyncError):
        validate_sync_limit(0)
    with pytest.raises(ChatV2SyncError):
        validate_backfill_limit(201)


def test_conversation_and_queue_conversion() -> None:
    row = type(
        "Row",
        (),
        {
            "conversation_id": "conv_1",
            "title": "Chat",
            "agent_id": "laforge",
            "agent_profile_id": None,
            "project_id": None,
            "status": "active",
            "active_session_id": "sess_1",
            "created_at": NOW - timedelta(seconds=1),
            "last_message_at": NOW,
            "last_read_at": None,
        },
    )()

    conversation = conversation_summary_from_row(row)
    assert conversation.has_message_history is True
    queue = queue_state_from_messages(
        [
            {
                "queue_id": "q1",
                "client_message_id": "c1",
                "content": "",
                "kind": "automatic_continuation",
                "continuation_reason": "tool_call_ceiling_reached",
                "attachments": [],
                "position": 1,
                "status": "committing",
            }
        ]
    )

    assert conversation == _conversation(title="Chat").model_copy(
        update={"has_message_history": True}
    )
    assert queue.queued_count == 1
    assert queue.messages[0].queue_id == "q1"
    assert queue.messages[0].kind == "automatic_continuation"
    assert queue.messages[0].continuation_reason == "tool_call_ceiling_reached"
    assert queue.messages[0].status == "committing"


def test_sync_hydrates_tool_call_for_out_of_window_tool_result() -> None:
    """A tool_result whose tool_call fell in an earlier window keeps its anchor.

    Without hydration the upserted tool item re-anchors to the RESULT's seq
    (jumping past intervening items), loses its tool name (fallback "tool"),
    and drops its arguments.
    """
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(
                    1,
                    "tool_call",
                    {"call_id": "call_1", "name": "bash", "arguments": {"command": "ls"}},
                ),
                _event(2, "assistant_message", {"content": "running", "message_id": "a1"}),
            ]
        }
    )
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    # tool_result lands in the NEXT window (different seq batch).
    store.events_by_session["intaris_1"].append(
        _event(3, "tool_result", {"call_id": "call_1", "name": "bash", "result": "file.txt"})
    )
    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    tool_ops = [
        op
        for op in response.ops
        if isinstance(op, UpsertTimelineItemOp) and op.item.id == "tool:call_1"
    ]
    assert len(tool_ops) == 1
    item = tool_ops[0].item
    assert isinstance(item, ToolCallTimelineItem)
    assert item.tool_name == "bash"
    assert item.arguments == {"command": "ls"}
    assert item.result_preview == "file.txt"
    # Anchored at the CALL's seq (1), not the result's seq (3).
    assert ":000000000000001:" in item.sort_key


def test_sync_folds_delegation_onto_hydrated_tool_call() -> None:
    """A delegation event in a later window folds onto its hydrated delegate call."""
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "tool_call", {"call_id": "call_d", "name": "delegate"}),
            ]
        }
    )
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    store.events_by_session["intaris_1"].append(
        _event(
            2,
            "delegation",
            {
                "status": "completed",
                "mode": "delegate",
                "call_id": "call_d",
                "child_session_id": "child_1",
                "result_summary": "Done.",
            },
        )
    )
    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    upserts = [op for op in response.ops if isinstance(op, UpsertTimelineItemOp)]
    # No standalone delegation card — only the folded tool item.
    assert [op.item.id for op in upserts] == ["tool:call_d"]
    item = upserts[0].item
    assert isinstance(item, ToolCallTimelineItem)
    assert item.delegation is not None
    assert item.delegation["child_session_id"] == "child_1"
    assert item.delegation["status"] == "completed"


def test_sync_attaches_evaluation_sidecar_to_hydrated_tool_call() -> None:
    store = FakeEventStore(
        {
            "intaris_1": [
                _event(1, "tool_call", {"call_id": "call_e", "name": "bash"}),
            ]
        }
    )
    snapshot = _run(
        build_chat_snapshot(
            conversation=_conversation(),
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    store.events_by_session["intaris_1"].append(
        _event(2, "evaluation", {"tool_call_id": "call_e", "decision": "allow"})
    )
    response = _run(
        build_chat_sync_response(
            conversation_id="conv_1",
            cursor=snapshot.cursor,
            session_refs=_lineage(),
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )

    upserts = [op for op in response.ops if isinstance(op, UpsertTimelineItemOp)]
    tool_items = [op.item for op in upserts if op.item.id == "tool:call_e"]
    assert len(tool_items) == 1
    assert isinstance(tool_items[0], ToolCallTimelineItem)
    assert tool_items[0].evaluation is not None
    assert tool_items[0].evaluation["decision"] == "allow"


def _conversation(title: str | None = None) -> ConversationSummary:
    return ConversationSummary(
        conversation_id="conv_1",
        title=title,
        agent_id="laforge",
        active_session_id="sess_1",
        last_message_at=NOW.isoformat() if title else None,
    )


def _state() -> ConversationStateView:
    return ConversationStateView(
        state_version=1,
        snapshot_generated_at=NOW.isoformat(),
        capabilities=[],
        active_turn={},
        pending={},
        active_session={},
    )


def _lineage() -> list[ConversationSessionRef]:
    return [
        ConversationSessionRef(
            session_id="sess_1",
            event_store_session_id="intaris_1",
            ordinal=0,
        )
    ]


def _lineage_with_compacted_parent() -> list[ConversationSessionRef]:
    return [
        ConversationSessionRef(
            session_id="sess_old",
            event_store_session_id="intaris_old",
            ordinal=0,
            status="completed",
            completion_reason="compacted",
        ),
        ConversationSessionRef(
            session_id="sess_1",
            event_store_session_id="intaris_1",
            ordinal=1,
            status="active",
        ),
    ]


def _many_lineage(count: int) -> list[ConversationSessionRef]:
    return [
        ConversationSessionRef(
            session_id=f"sess_{ordinal}",
            event_store_session_id=f"intaris_{ordinal}",
            ordinal=ordinal,
        )
        for ordinal in range(count)
    ]


async def _read_latest_window_eager(
    session_refs: list[ConversationSessionRef],
    event_store: FakeEventStore,
    limit: int,
) -> Any:
    pages = await asyncio.gather(
        *[
            event_store.read_session_events(
                session_id=ref.event_store_session_id,
                limit=limit,
                direction="backward",
            )
            for ref in session_refs
        ]
    )
    raw_events: list[RawSessionEvent] = []
    remaining = limit
    has_more_before = False
    for lineage_index in range(len(session_refs) - 1, -1, -1):
        if remaining <= 0:
            has_more_before = lineage_index >= 0
            break
        ref = session_refs[lineage_index]
        page = pages[lineage_index]
        selected = page.events[-remaining:]
        raw_events.extend(sync_module._tag_events(selected, ref))  # noqa: SLF001
        remaining -= len(selected)
        if page.has_more_before or len(selected) < len(page.events):
            has_more_before = True
            break
        if remaining <= 0 and lineage_index > 0:
            has_more_before = True
    return sync_module._EventWindow(  # noqa: SLF001
        events=sync_module._sort_raw_events(raw_events),  # noqa: SLF001
        has_more_before=has_more_before,
    )


def _event(seq: int, event_type: str, data: dict[str, object]) -> RawSessionEvent:
    return _event_for("intaris_1", seq, event_type, data)


def test_parallel_backfill_pages_by_global_event_time_without_skip_or_duplicate() -> None:
    refs = [
        ConversationSessionRef(
            session_id="root",
            event_store_session_id="root-store",
            ordinal=0,
        ),
        ConversationSessionRef(
            session_id="late-child",
            event_store_session_id="child-store",
            ordinal=1,
        ),
    ]
    base = datetime(2026, 1, 1, tzinfo=UTC)
    root_events = [
        _event_for(
            "root-store",
            seq,
            "user_message",
            {"content": f"root-{seq}", "client_message_id": f"root-{seq}"},
        ).model_copy(update={"timestamp": base + timedelta(seconds=second)})
        for seq, second in enumerate((1, 2, 5, 6), start=1)
    ]
    child_events = [
        _event_for(
            "child-store",
            seq,
            "user_message",
            {"content": f"child-{seq}", "client_message_id": f"child-{seq}"},
        ).model_copy(update={"timestamp": base + timedelta(seconds=second)})
        for seq, second in enumerate((3, 4), start=1)
    ]
    store = FakeEventStore(
        {"root-store": root_events, "child-store": child_events},
        read_delay=0.001,
    )
    cursor: str | None = None
    seen: list[str] = []
    for _ in range(3):
        response = _run(
            build_timeline_backfill_response(
                before=cursor,
                session_refs=refs,
                event_store=store,
                cursor_secret=SECRET,
                limit=2,
                now=NOW,
            )
        )
        seen.extend(item.id for item in response.items)
        cursor = response.before_cursor
    assert seen == [
        "user:root-3",
        "user:root-4",
        "user:child-1",
        "user:child-2",
        "user:root-1",
        "user:root-2",
    ]
    assert len(seen) == len(set(seen))
    assert store.max_concurrent_reads == 2


def _page_complete_history(
    *,
    scope: TimelineScope,
    refs: list[ConversationSessionRef],
    store: FakeEventStore,
    snapshot_limit: int,
    page_limit: int,
    monkeypatch: pytest.MonkeyPatch,
) -> list[Any]:
    monkeypatch.setattr(sync_module, "SNAPSHOT_WINDOW_EVENT_LIMIT", snapshot_limit)
    snapshot = _run(
        build_chat_snapshot(
            scope=scope,
            conversation=None,
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            now=NOW,
        )
    )
    pages: list[list[Any]] = [list(snapshot.timeline.items)]
    cycle_pages = [list(snapshot.timeline.cycle_states)]
    has_more = snapshot.timeline.has_more_before
    cursor = snapshot.timeline.before_cursor
    seen_cursors: set[str] = set()
    while has_more:
        assert cursor is not None
        assert cursor not in seen_cursors
        seen_cursors.add(cursor)
        page = _run(
            build_timeline_backfill_response(
                scope=scope,
                before=cursor,
                session_refs=refs,
                event_store=store,
                cursor_secret=SECRET,
                limit=page_limit,
                now=NOW,
            )
        )
        pages.append(list(page.items))
        cycle_pages.append(list(page.cycle_states))
        has_more = page.has_more_before
        cursor = page.before_cursor
        assert len(pages) < 50

    assert cursor is None
    chronological = [item for page in reversed(pages) for item in page]
    assert len({item.id for item in chronological}) == len(chronological)
    assert [item.sort_key for item in chronological] == sorted(
        item.sort_key for item in chronological
    )
    for cycle_states in cycle_pages:
        assert len({state.cycle_id for state in cycle_states}) == len(cycle_states)
    assert len(pages) > 3
    return chronological


@pytest.mark.parametrize("status", ["active", "completed", "terminated"])
def test_long_direct_delegate_history_pages_to_oldest_events(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    refs = [
        ConversationSessionRef(
            session_id="delegate",
            event_store_session_id="delegate-store",
            role="session",
            ordinal=0,
            status=status,
        )
    ]
    events = [
        _event_for(
            "delegate-store",
            1,
            "user_message",
            {"content": "oldest user", "client_message_id": "oldest-user"},
        ),
        _event_for(
            "delegate-store",
            2,
            "assistant_message",
            {"content": "oldest assistant", "message_id": "oldest-assistant"},
        ),
        _event_for(
            "delegate-store",
            3,
            "tool_call",
            {"call_id": "oldest-tool", "name": "read", "arguments": {"path": "/tmp/a"}},
        ),
        _event_for(
            "delegate-store",
            4,
            "tool_result",
            {"call_id": "oldest-tool", "result": "content"},
        ),
        *[
            _event_for(
                "delegate-store",
                seq,
                "user_message",
                {"content": f"later {seq}", "client_message_id": f"later-{seq}"},
            )
            for seq in range(5, 17)
        ],
    ]

    items = _page_complete_history(
        scope=TimelineScope(
            key="session:delegate",
            kind="session",
            conversation_id="conversation-root",
            session_id="delegate",
        ),
        refs=refs,
        store=FakeEventStore({"delegate-store": events}),
        snapshot_limit=4,
        page_limit=4,
        monkeypatch=monkeypatch,
    )

    by_id = {item.id: item for item in items}
    assert "user:oldest-user" in by_id
    assert "message:oldest-assistant" in by_id
    assert "tool:oldest-tool" in by_id


def test_compacted_delegate_successor_scope_pages_complete_logical_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refs = [
        ConversationSessionRef(
            session_id="delegate-original",
            event_store_session_id="delegate-original-store",
            role="session",
            ordinal=0,
            status="completed",
            completion_reason="compacted",
        ),
        ConversationSessionRef(
            session_id="delegate-successor",
            event_store_session_id="delegate-successor-store",
            role="session",
            ordinal=1,
            status="completed",
        ),
    ]
    events_by_session = {
        ref.event_store_session_id: [
            _event_for(
                ref.event_store_session_id,
                seq,
                "user_message",
                {
                    "content": f"{ref.session_id}-{seq}",
                    "client_message_id": f"{ref.session_id}-{seq}",
                },
            )
            for seq in range(1, 9)
        ]
        for ref in refs
    }

    items = _page_complete_history(
        scope=TimelineScope(
            key="session:delegate-successor",
            kind="session",
            conversation_id="conversation-root",
            session_id="delegate-successor",
        ),
        refs=refs,
        store=FakeEventStore(events_by_session),
        snapshot_limit=3,
        page_limit=3,
        monkeypatch=monkeypatch,
    )

    assert [item.id for item in items] == [
        *[f"user:delegate-original-{seq}" for seq in range(1, 9)],
        *[f"user:delegate-successor-{seq}" for seq in range(1, 9)],
    ]


def test_authorized_managed_target_conversation_pages_complete_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refs = [
        ConversationSessionRef(
            session_id="managed-target",
            event_store_session_id="managed-target-store",
            role="root",
            ordinal=0,
            status="completed",
        )
    ]
    items = _page_complete_history(
        scope=TimelineScope(
            key="conversation:managed-target",
            kind="conversation",
            conversation_id="managed-target",
            session_id="managed-target",
        ),
        refs=refs,
        store=FakeEventStore(
            {
                "managed-target-store": [
                    _event_for(
                        "managed-target-store",
                        seq,
                        "user_message",
                        {
                            "content": f"managed-{seq}",
                            "client_message_id": f"managed-{seq}",
                        },
                    )
                    for seq in range(1, 13)
                ]
            }
        ),
        snapshot_limit=3,
        page_limit=3,
        monkeypatch=monkeypatch,
    )

    assert [item.id for item in items] == [f"user:managed-{seq}" for seq in range(1, 13)]


def test_composite_work_cursor_is_compact_at_128_streams_and_rejects_graph_change() -> None:
    refs = [
        ConversationSessionRef(
            session_id=f"session-{index}",
            event_store_session_id=f"store-{index}",
            ordinal=index,
        )
        for index in range(128)
    ]
    store = FakeEventStore(
        {
            ref.event_store_session_id: [
                _event_for(
                    ref.event_store_session_id,
                    1,
                    "user_message",
                    {
                        "content": str(ref.ordinal),
                        "client_message_id": f"message-{ref.ordinal}",
                    },
                )
            ]
            for ref in refs
        }
    )
    first = _run(
        build_timeline_backfill_response(
            before=None,
            session_refs=refs,
            event_store=store,
            cursor_secret=SECRET,
            limit=10,
            now=NOW,
        )
    )
    assert first.before_cursor is not None
    assert len(first.before_cursor.encode()) <= 8 * 1024
    with pytest.raises(ChatV2SyncError, match="fingerprint"):
        _run(
            build_timeline_backfill_response(
                before=first.before_cursor,
                session_refs=refs[:-1],
                event_store=store,
                cursor_secret=SECRET,
                limit=10,
                now=NOW,
            )
        )


def _event_for(
    session_id: str,
    seq: int,
    event_type: str,
    data: dict[str, object],
) -> RawSessionEvent:
    return RawSessionEvent(
        store_id="intaris",
        session_id=session_id,
        seq=seq,
        type=event_type,
        data=data,
    )


async def _attachment_processor(events: list[RawSessionEvent]) -> list[RawSessionEvent]:
    processed: list[RawSessionEvent] = []
    for event in events:
        assert event.data.get("cognis_session_id") == "sess_1"
        attachments = event.data.get("attachments")
        if not isinstance(attachments, list):
            processed.append(event)
            continue
        hydrated = [
            {
                **attachment,
                "kind": "file",
                "mime_type": "text/plain",
                "filename": f"hydrated-{attachment['artifact_id']}.txt",
                "size_bytes": 12,
                "url": f"https://artifacts.test/{attachment['artifact_id']}",
            }
            for attachment in attachments
            if isinstance(attachment, dict) and isinstance(attachment.get("artifact_id"), str)
        ]
        processed.append(event.model_copy(update={"data": {**event.data, "attachments": hydrated}}))
    return processed


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)
