"""Shared helpers for forking Cognis sessions."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cognis.core.attachment_utils import user_attachment_ids
from cognis.core.canonical_history import (
    CanonicalHistoryUnavailable,
    read_complete_history,
)
from cognis.core.event_timestamps import HISTORY_SOURCE_TIMESTAMP, history_event_timestamp
from cognis.core.immutable_prefix import (
    PREFIX_EVENT_TYPES,
    ImmutablePrefixEntry,
    build_context_snapshot_event,
    build_prefix_message_events,
)
from cognis.core.session_cache import CachedEvent, drop_prompt_token_calibration_if_oversized
from cognis.core.session_event_types import INTARIS_APPENDABLE_EVENT_TYPES
from cognis.logging import get_logger
from cognis.models.session import SessionEvent
from cognis.store.queries import record_chat_attachments

logger = get_logger(__name__)

INTARIS_EVENT_APPEND_BATCH_SIZE = 1000


def _prefix_entry_from_event(raw_event: dict[str, Any]) -> ImmutablePrefixEntry | None:
    event_type = str(raw_event.get("type") or "")
    if event_type not in {"system_message", "developer_message"}:
        return None
    data = raw_event.get("data")
    if not isinstance(data, dict):
        return None
    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    role = data.get("role")
    if role not in {"system", "developer"}:
        role = "system" if event_type == "system_message" else "developer"
    source = data.get("source")
    return ImmutablePrefixEntry(
        role=role,
        source=str(source or event_type),
        content=content,
        seq=int(raw_event.get("seq", 0) or 0),
    )


def _dedupe_prefix_entries(entries: list[ImmutablePrefixEntry]) -> list[ImmutablePrefixEntry]:
    seen: set[tuple[str, str, str]] = set()
    deduped: list[ImmutablePrefixEntry] = []
    for entry in entries:
        key = (entry.role, entry.source, entry.content)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(entry)
    return deduped


async def fork_session_events(
    *,
    providers: Any,
    session_cache: Any,
    session_factory: Any,
    source_cognis_session_id: str | None,
    source_intaris_session_id: str | None,
    target_session: Any,
    source_label: str,
    snapshot_source: str = "fork",
    snapshot_extras: dict[str, Any] | None = None,
    extra_prefix_entries: list[ImmutablePrefixEntry] | None = None,
    extra_history_events: list[SessionEvent] | None = None,
    copy_prefix: bool = True,
    max_source_seq: int | None = None,
    event_filter: Callable[[CachedEvent], bool] | None = None,
    event_transform: Callable[[CachedEvent], CachedEvent | None] | None = None,
    record_source: str = "cognis:fork",
) -> bool:
    """Copy one session's event history into another session.

    Prefix events are not copied as ordinary history. They are re-emitted as
    the target session's immutable prefix with an explicit context snapshot.
    Files attached to copied user messages are recorded as attachments of the
    target's chat before the history is published, so the copy is a use of them
    a Trash sees.
    """

    target_intaris_id = target_session.intaris_session_id or target_session.session_id
    copy_started = SessionEvent(
        type="lifecycle",
        data={"event": "history_copy_started", "history_copy_id": target_session.session_id},
    )
    try:
        started_result = await providers.guardrails.record_events(
            session_id=target_intaris_id,
            events=[copy_started],
            source=record_source,
            idempotency_key=f"{target_session.session_id}:fork:started",
        )
    except Exception as exc:
        raise CanonicalHistoryUnavailable("Fork initialization could not be persisted") from exc
    if not started_result.ok:
        raise CanonicalHistoryUnavailable("Fork initialization was not acknowledged")
    source_events: list[CachedEvent] = []
    prefix_entries: list[ImmutablePrefixEntry] = []

    # Cache health does not prove freshness across controllers.
    source_id = source_intaris_session_id or source_cognis_session_id
    if source_id:
        try:
            event_read = await read_complete_history(providers.guardrails, source_id)
            # Never mix cached prefix entries with a different durable generation.
            prefix_entries = []
            ordered_events = sorted(event_read.events, key=lambda event: int(event.get("seq", 0)))
            if max_source_seq is not None:
                ordered_events = [
                    event for event in ordered_events if int(event.get("seq", 0)) <= max_source_seq
                ]
            latest_snapshot = next(
                (
                    event
                    for event in reversed(ordered_events)
                    if event.get("type") == "context_snapshot"
                ),
                None,
            )
            prefix_seqs: set[int] | None = None
            if copy_prefix and latest_snapshot is not None:
                prefix_seqs = {
                    int(item["seq"]) for item in latest_snapshot.get("data", {}).get("entries", [])
                }
                available_prefix_seqs = {
                    int(event["seq"])
                    for event in ordered_events
                    if _prefix_entry_from_event(event) is not None
                }
                if not prefix_seqs.issubset(available_prefix_seqs):
                    raise CanonicalHistoryUnavailable("Fork prefix snapshot is incomplete")
            for raw_event in ordered_events:
                event_type = str(raw_event.get("type") or "")
                if event_type in PREFIX_EVENT_TYPES:
                    if not copy_prefix:
                        continue
                    if prefix_seqs is not None and int(raw_event.get("seq", 0)) not in prefix_seqs:
                        continue
                    entry = _prefix_entry_from_event(raw_event)
                    if entry is not None:
                        prefix_entries.append(entry)
                    continue
                source_events.append(
                    CachedEvent(
                        seq=int(raw_event.get("seq", 0)),
                        type=event_type,
                        data=dict(raw_event.get("data", {})),
                        source=raw_event.get("source"),
                        ts=raw_event.get("ts"),
                    )
                )
        except Exception as exc:
            logger.warning(
                "session fork: failed to read source events",
                extra={"extra_data": {"source_label": source_label}},
                exc_info=True,
            )
            raise CanonicalHistoryUnavailable(
                "Could not read complete fork source history"
            ) from exc

    if max_source_seq is not None:
        source_events = [event for event in source_events if event.seq <= max_source_seq]
    if event_filter is not None:
        source_events = [event for event in source_events if event_filter(event)]
    if event_transform is not None:
        transformed_events: list[CachedEvent] = []
        for event in source_events:
            transformed = event_transform(event)
            if transformed is not None:
                transformed_events.append(transformed)
        source_events = transformed_events

    prefix_entries = _dedupe_prefix_entries(
        [
            ImmutablePrefixEntry(role=entry.role, source=entry.source, content=entry.content)
            for entry in prefix_entries
        ]
        + list(extra_prefix_entries or [])
    )
    if extra_history_events:
        source_events.extend(
            CachedEvent(
                seq=0,
                type=event.type,
                data=event.data,
                source="cognis:continuation",
                ts=None,
            )
            for event in extra_history_events
        )
    appendable_source_events: list[CachedEvent] = []
    skipped_event_types: dict[str, int] = {}
    for event in source_events:
        if event.type == "lifecycle" and event.data.get("event") in {
            "history_copy_started",
            "history_copy_completed",
        }:
            continue  # Copy boundaries are target-local, not inherited context.
        if event.type not in INTARIS_APPENDABLE_EVENT_TYPES:
            skipped_event_types[event.type] = skipped_event_types.get(event.type, 0) + 1
            continue
        appendable_source_events.append(event)
    if skipped_event_types:
        logger.info(
            "session fork: skipped non-appendable source events",
            extra={
                "extra_data": {
                    "source_label": source_label,
                    "skipped_count": sum(skipped_event_types.values()),
                    "skipped_types": dict(sorted(skipped_event_types.items())),
                }
            },
        )
    source_events = appendable_source_events
    attached = {
        ref for event in source_events for ref in user_attachment_ids(event.type, event.data)
    }
    if attached:
        async with session_factory() as db:
            await record_chat_attachments(db, target_session.conversation_id, attached)
            await db.commit()

    has_context = bool(source_events or prefix_entries)

    try:
        pending_batches: list[tuple[list[CachedEvent], int]] = []
        if source_events:
            last_seq = 0
            for batch_start in range(0, len(source_events), INTARIS_EVENT_APPEND_BATCH_SIZE):
                source_batch = source_events[
                    batch_start : batch_start + INTARIS_EVENT_APPEND_BATCH_SIZE
                ]
                session_events = [
                    SessionEvent(
                        type=event.type,
                        data={
                            **event.data,
                            **(
                                {HISTORY_SOURCE_TIMESTAMP: original}
                                if (original := history_event_timestamp(event.data, event.ts))
                                else {}
                            ),
                        },
                    )
                    for event in source_batch
                ]
                for session_event in session_events:
                    drop_prompt_token_calibration_if_oversized(session_event.data)
                append_result = await providers.guardrails.record_events(
                    session_id=target_intaris_id,
                    events=session_events,
                    source=record_source,
                    idempotency_key=f"{target_session.session_id}:fork:history:{batch_start}",
                )
                if not append_result.ok or (
                    append_result.last_seq - append_result.first_seq + 1 != len(source_batch)
                ):
                    raise CanonicalHistoryUnavailable("Fork history append was not acknowledged")
                remapped_events = [
                    CachedEvent(
                        seq=append_result.first_seq + index,
                        type=event.type,
                        data=session_events[index].data,
                        source=record_source,
                        ts=history_event_timestamp(session_events[index].data, event.ts),
                    )
                    for index, event in enumerate(source_batch)
                ]
                pending_batches.append((remapped_events, append_result.last_seq))
                last_seq = append_result.last_seq
        else:
            last_seq = 0

        if prefix_entries:
            message_events = build_prefix_message_events(prefix_entries)
            message_result = await providers.guardrails.record_events(
                session_id=target_intaris_id,
                events=message_events,
                source="cognis",
                idempotency_key=f"{target_session.session_id}:immutable_prefix:{snapshot_source}:messages",
            )
            if message_result.ok:
                resolved_entries = [
                    ImmutablePrefixEntry(
                        role=entry.role,
                        source=entry.source,
                        content=entry.content,
                        seq=message_result.first_seq + index,
                    )
                    for index, entry in enumerate(prefix_entries)
                ]
                extras = {"source_label": source_label, **(snapshot_extras or {})}
                snapshot_event = build_context_snapshot_event(
                    resolved_entries,
                    snapshot_source=snapshot_source,
                    extras=extras,
                )
                snapshot_events = [snapshot_event]
                snapshot_result = await providers.guardrails.record_events(
                    session_id=target_intaris_id,
                    events=snapshot_events,
                    source="cognis",
                    idempotency_key=f"{target_session.session_id}:immutable_prefix:{snapshot_source}:snapshot",
                )
                if snapshot_result.ok:
                    last_seq = snapshot_result.last_seq
                else:
                    raise CanonicalHistoryUnavailable("Fork snapshot append was not acknowledged")
            else:
                raise CanonicalHistoryUnavailable("Fork prefix append was not acknowledged")
        copy_completed = SessionEvent(
            type="lifecycle",
            data={"event": "history_copy_completed", "history_copy_id": target_session.session_id},
        )
        completed_result = await providers.guardrails.record_events(
            session_id=target_intaris_id,
            events=[copy_completed],
            source=record_source,
            idempotency_key=f"{target_session.session_id}:fork:completed",
        )
        if not completed_result.ok:
            raise CanonicalHistoryUnavailable("Fork completion was not acknowledged")
        # Publish cache state only after every durable batch is acknowledged.
        await session_cache.seed_events(
            target_session,
            [CachedEvent(seq=started_result.first_seq, type="lifecycle", data=copy_started.data)],
            started_result.last_seq,
        )
        for events, seq in pending_batches:
            await session_cache.seed_events(target_session, events, seq)
        if prefix_entries:
            await session_cache.append_recorded_events(
                target_session, message_events, message_result
            )
            await session_cache.append_recorded_events(
                target_session, snapshot_events, snapshot_result
            )
            await session_cache.store_prefix_snapshot(
                target_session.session_id,
                resolved_entries,
                snapshot_seq=snapshot_result.last_seq,
                snapshot_source=snapshot_source,
            )
        await session_cache.append_recorded_events(
            target_session, [copy_completed], completed_result
        )
        last_seq = completed_result.last_seq

        logger.info(
            "session fork: copied source session into target session",
            extra={
                "extra_data": {
                    "source_label": source_label,
                    "target_session": target_session.session_id,
                    "event_count": len(source_events),
                    "prefix_count": len(prefix_entries),
                    "last_seq": last_seq,
                }
            },
        )
        return has_context
    except Exception as exc:
        logger.warning(
            "session fork: failed to copy source session into target session",
            extra={"extra_data": {"source_label": source_label}},
            exc_info=True,
        )
        raise CanonicalHistoryUnavailable("Fork history could not be persisted completely") from exc


def _rebased_event_data(
    event_type: str, data: dict[str, Any], sequence_map: dict[int, int]
) -> dict[str, Any]:
    """Point same-session sequence references at their copies."""
    if event_type == "context_snapshot":
        entries = []
        for item in data.get("entries") or []:
            if not isinstance(item, dict):
                continue
            target = sequence_map.get(int(item.get("seq", 0)))
            if target is None:
                raise CanonicalHistoryUnavailable("Fork prefix snapshot is incomplete")
            entries.append({**item, "seq": target})
        return {**data, "entries": entries}
    anchor = data.get("before_user_seq")
    if (
        event_type == "lifecycle"
        and data.get("event") == "context_preamble"
        and anchor is not None
        # A rotation-carried anchor names a sequence in the rotated-from
        # session; the copied carried events keep those source sequences.
        and data.get("compaction_tail") is not True
    ):
        target = sequence_map.get(int(anchor))
        if target is None:
            raise CanonicalHistoryUnavailable("Fork preamble anchor is outside the copy")
        return {**data, "before_user_seq": target}
    return data


async def clone_session_history(
    *,
    providers: Any,
    source_events: list[dict[str, Any]],
    target_session: Any,
    through_seq: int,
    record_source: str = "cognis:fork",
) -> int:
    """Copy a session's history so the target renders the source's requests.

    ``source_events`` is the source's complete canonical history (any order).
    Unlike ``fork_session_events``, every appendable event keeps its order and
    payload, including transcript notices and prefix snapshots. Same-session
    sequence references (snapshot entries, event-scoped projection decisions,
    preamble user anchors) are rebased to the target's sequences, which are
    consecutive after the start marker. Appends use deterministic idempotency
    keys, so a retry reproduces the same copy. Returns the target sequence of
    the completion marker: everything up to it belongs to the source.
    """
    from cognis.core.compaction.projection import (
        carried_event_sequence_map,
        rebased_decision_groups,
        remap_projection_event_decisions,
    )
    from cognis.core.context_projection import projection_decision_batches

    target_intaris_id = target_session.intaris_session_id or target_session.session_id
    key_prefix = f"{target_session.session_id}:fork"

    async def append(events: list[SessionEvent], key: str) -> Any:
        result = await providers.guardrails.record_events(
            session_id=target_intaris_id,
            events=events,
            source=record_source,
            idempotency_key=f"{key_prefix}:{key}",
        )
        if not result.ok or result.last_seq - result.first_seq + 1 != len(events):
            raise CanonicalHistoryUnavailable("Fork history append was not acknowledged")
        return result

    started = await append(
        [
            SessionEvent(
                type="lifecycle",
                data={
                    "event": "history_copy_started",
                    "history_copy_id": target_session.session_id,
                },
            )
        ],
        "started",
    )
    ordered = sorted(
        (event for event in source_events if int(event.get("seq", 0)) <= through_seq),
        key=lambda event: int(event.get("seq", 0)),
    )
    copied: list[dict[str, Any]] = []
    decision_events: list[dict[str, Any]] = []
    for event in ordered:
        event_type = str(event.get("type") or "")
        data = event.get("data") or {}
        if event_type not in INTARIS_APPENDABLE_EVENT_TYPES or not isinstance(data, dict):
            continue
        if event_type == "lifecycle" and data.get("event") in {
            "history_copy_started",
            "history_copy_completed",
        }:
            continue  # Copy boundaries are local to the session that was copied.
        if event_type == "lifecycle" and data.get("event") == "context_projection":
            decision_events.append(data)
            continue
        copied.append(event)

    sequence_map = {
        int(event["seq"]): started.last_seq + 1 + index for index, event in enumerate(copied)
    }
    for batch_start in range(0, len(copied), INTARIS_EVENT_APPEND_BATCH_SIZE):
        batch = copied[batch_start : batch_start + INTARIS_EVENT_APPEND_BATCH_SIZE]
        events = []
        for event in batch:
            event_type = str(event["type"])
            data = _rebased_event_data(event_type, dict(event["data"]), sequence_map)
            if original := history_event_timestamp(data, event.get("ts")):
                data[HISTORY_SOURCE_TIMESTAMP] = original
            drop_prompt_token_calibration_if_oversized(data)
            events.append(SessionEvent(type=event_type, data=data))
        result = await append(events, f"history:{batch_start}")
        if result.first_seq != sequence_map[int(batch[0]["seq"])]:
            raise CanonicalHistoryUnavailable("Fork history sequence was not contiguous")

    carried = [
        CachedEvent(seq=int(event["seq"]), type=str(event["type"]), data=dict(event["data"]))
        for event in copied
    ]
    decisions: list[Any] = []
    for data in decision_events:
        raw_decisions = list(data.get("decisions") or [])
        if data.get("compaction_tail") is True:
            # Legacy rotations kept decisions in the rotated-from namespace.
            raw_decisions = remap_projection_event_decisions(
                raw_decisions, carried_event_sequence_map(carried, data.get("source_session_id"))
            )
        decisions.extend(raw_decisions)
    for index, projection_data in enumerate(
        projection_decision_batches(rebased_decision_groups(decisions, sequence_map))
    ):
        await append([SessionEvent(type="lifecycle", data=projection_data)], f"projection:{index}")

    completed = await append(
        [
            SessionEvent(
                type="lifecycle",
                data={
                    "event": "history_copy_completed",
                    "history_copy_id": target_session.session_id,
                },
            )
        ],
        "completed",
    )
    logger.info(
        "session fork: cloned source history",
        extra={
            "extra_data": {
                "target_session": target_session.session_id,
                "event_count": len(copied),
                "through_seq": through_seq,
                "boundary_seq": completed.last_seq,
            }
        },
    )
    return int(completed.last_seq)
