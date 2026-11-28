"""In-memory cache for Intaris-derived session state.

Supports an optional Redis L2 layer for cross-restart persistence and
future multi-replica shared state.  When ``redis_url`` is provided,
async mutators write-through to Redis after updating L1.  Sync getters
always read from L1 only (no network I/O on the hot path).

Redis failures are logged and degraded — never fatal.  On L1 miss the
cache attempts to hydrate from Redis before falling back to a cold
Intaris load.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import math
import os
import secrets
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from prometheus_client import Counter, Gauge, Histogram

from cognis import json_codec as json
from cognis.core.canonical_history import (
    CanonicalHistoryUnavailable,
    read_complete_history,
    require_completed_history_copy,
)
from cognis.core.context_projection import (
    EVENT_SCOPED_OPERATIONS,
    OMIT_PRIOR_THINKING,
    ContextProjectionPolicy,
)
from cognis.core.historical_tool_output import native_tool_input
from cognis.core.immutable_prefix import (
    PREFIX_EVENT_TYPES,
    ImmutablePrefixEntry,
    sort_prefix_entries,
)
from cognis.core.memory_aliases import MEMORY_ALIASES_METADATA, MemoryAliasState
from cognis.core.message_markers import PROJECT_CONTEXT
from cognis.core.project_context import (
    PROJECT_CONTEXT_EXPOSURE_SOURCE,
    PROJECT_CONTEXT_STATUS_LOADED,
    PROJECT_EXPOSURE_FULL,
    PROJECT_EXPOSURE_REFERENCE,
    ProjectContextEntry,
    ProjectMetadataEntry,
    normalize_project_path,
    project_context_from_event_data,
    project_metadata_from_event_data,
)
from cognis.core.prompt_cache_state import (
    PROMPT_CACHE_METADATA_KEY,
    last_model_response_at,
    prompt_cache_status,
)
from cognis.core.redis_service import RedisService
from cognis.core.tool_output_recovery import (
    COMPACT_RESULT_RENDERING_POLICY_VERSION,
    NO_COPY_RESULT_RENDERING_VERSION,
    RECOVERY_KINDS,
)
from cognis.core.tool_result_context import COMPACT_ATTACHMENT_RENDERING_POLICY_VERSION
from cognis.guardrails_redaction import redact_runtime_evidence
from cognis.logging import get_logger
from cognis.models.config import GenerationPerformanceSnapshot
from cognis.models.session import (
    EventAppendResult,
    EventReadResult,
    SessionEvent,
    SessionModel,
)

logger = get_logger(__name__)

CACHE_HITS = Counter("cognis_session_cache_hits_total", "Session cache hits")
CACHE_MISSES = Counter("cognis_session_cache_misses_total", "Session cache misses")
CACHE_EVICTIONS = Counter("cognis_session_cache_evictions_total", "Session cache evictions")
CACHE_SIZE = Gauge("cognis_session_cache_size", "Session cache entry count")
HISTORY_SHRINK_TOTAL = Counter(
    "cognis_session_cache_history_shrink_total",
    "Context assemblies whose reconstructed history shrank without a compaction",
)
REDIS_HITS = Counter("cognis_session_cache_redis_hits_total", "Redis L2 cache hits")
REDIS_MISSES = Counter("cognis_session_cache_redis_misses_total", "Redis L2 cache misses")
REDIS_ERRORS = Counter("cognis_session_cache_redis_errors_total", "Redis L2 errors")
CONTEXT_SNAPSHOT_COPY_SECONDS = Histogram(
    "cognis_context_snapshot_copy_seconds",
    "Time to detach canonical context under its snapshot boundary, before CPU admission.",
)
CONTEXT_SNAPSHOT_ITEMS = Histogram(
    "cognis_context_snapshot_items",
    "Number of top-level events and prefix entries copied per canonical snapshot, not bytes.",
    buckets=(0, 10, 100, 1000, 10000, 100000),
)


@dataclass(slots=True)
class CachedEvent:
    """Cached Intaris event with normalized fields."""

    seq: int
    type: str
    data: dict[str, Any]
    source: str | None = None
    ts: str | None = None


@dataclass(slots=True)
class DiscoveredToolHandle:
    """Session-scoped handle for a tool returned by ``search_tools``."""

    tool_id: str
    name: str
    callable_name: str
    scope: str = "session"
    category: str | None = None
    profile_group: str | None = None
    source: dict[str, Any] = field(default_factory=dict)
    capabilities: list[str] = field(default_factory=list)
    read_only: bool | None = None
    permission_scope: str | None = None
    confidence: float | None = None
    discovered_at: str | None = None
    last_used_at: str | None = None


@dataclass(slots=True)
class ActiveThinkingBlock:
    """Volatile in-flight reasoning block for live session logs."""

    block_id: str
    title: str
    content: str = ""
    source: str = "summary"
    complete: bool = False
    started_at: str | None = None
    completed_at: str | None = None
    duration_ms: int | None = None
    provider_block_index: int | None = None


@dataclass(slots=True)
class ActiveThinkingState:
    """Volatile thinking snapshot for a running session."""

    session_id: str
    message_id: str
    turn_id: str | None
    assistant_phase_index: int = 0
    turn_cycle_index: int | None = None
    blocks: dict[str, ActiveThinkingBlock] = field(default_factory=dict)
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    # Stable anchor: the block_id of the FIRST block ever added to this segment.
    # Set once on the first update_active_thinking call; never changed even as
    # completed blocks are popped.  The runtime projector uses this to form the
    # thinking item id (thinking:{message_id}:phase:{phase}:{first_block_id})
    # so the id stays stable across the entire segment lifetime and matches the
    # history projector's id (which keys on the first block in event order).
    first_block_id: str | None = None


@dataclass(frozen=True)
class AssembledHistoryDigest:
    """What one context assembly reconstructed from the cache, for drift diagnostics."""

    event_count: int
    first_seq: int
    last_seq: int
    content_bytes: int
    compaction_seq: int
    projection_revision: int
    estimator_identity: str | None
    controller_id: str | None


@dataclass(slots=True)
class CachedSessionState:
    """Cache entry for a single Cognis session."""

    session_id: str
    intaris_session_id: str
    events: list[CachedEvent] = field(default_factory=list)
    event_seqs: set[int] = field(default_factory=set)
    events_since_compaction_memo: dict[
        tuple[int, int, int, tuple[str, ...] | None], list[CachedEvent]
    ] = field(default_factory=dict)
    last_event_seq: int = 0
    last_compaction_seq: int = 0
    last_compaction_summary: str | None = None
    intention: str | None = None
    intention_updated_at: str | None = None
    touched_at: float = field(default_factory=monotonic)
    initialized: bool = False
    canonical_stale: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    redis_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    prefix_entries: list[ImmutablePrefixEntry] = field(default_factory=list)
    context_snapshot_seq: int = 0
    context_snapshot_source: str | None = None
    memory_policy_fingerprint: str | None = None
    memory_policy_mode: str | None = None
    prefix_repair_needed: bool = False
    last_repair_attempt_at: float | None = None
    # Context usage from last context assembly
    last_prompt_tokens: int = 0
    max_context_tokens: int = 0
    max_input_tokens: int = 0
    available_prompt_tokens: int = 0
    context_model: str = ""
    context_provider_id: str | None = None
    reserve_output_tokens: int = 0
    effective_reserve_output_tokens: int = 0
    last_llm_usage: dict[str, int] = field(default_factory=dict)
    last_generation_performance: dict[str, Any] | None = None
    context_metadata: dict[str, Any] = field(default_factory=dict)
    runtime_metadata_revision: int = 0
    context_reserve_clamp_warned: bool = False
    # Per-session overrides (ephemeral, set via /model, /thinking, and /fast commands)
    model_override: str | None = None
    model_override_provider_id: str | None = None
    reasoning_effort_override: str | None = None
    fast_mode_override: bool | None = None
    last_tool_runtime_info: dict[str, Any] = field(default_factory=dict)
    inference_target: dict[str, Any] = field(default_factory=dict)
    loaded_skill_ids: set[str] = field(default_factory=set)
    loaded_skill_context_hashes: dict[str, str] = field(default_factory=dict)
    loaded_skill_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    activated_skill_ids: set[str] = field(default_factory=set)
    activated_skill_tool_ids_by_skill: dict[str, set[str]] = field(default_factory=dict)
    activated_skill_tool_ids: set[str] = field(default_factory=set)
    skill_tool_classifications: dict[str, list[str]] = field(default_factory=dict)
    # Per-session memo of resolved tool classification results.
    # Keyed by ``inventory_fingerprint`` (tool IDs plus their contract hashes
    # and routing fields); value is the list of classified ToolDefinitions for
    # that exact inventory.  Invalidated on skill mutation (via
    # ``skill_epoch_stale``), executor contract rejection, or explicitly by
    # callers.
    classified_inventory: dict[str, list[Any]] = field(default_factory=dict)
    # Monotonic projection decisions derived from canonical Intaris events.
    # Keys are tool call ids; values contain only finite operation metadata.
    projection_decisions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    discovered_tool_handles: dict[str, DiscoveredToolHandle] = field(default_factory=dict)
    project_metadata_contexts: dict[str, ProjectMetadataEntry] = field(default_factory=dict)
    project_contexts: dict[str, ProjectContextEntry] = field(default_factory=dict)
    # Process-local memo of project_exposure_view keyed by the event head and
    # projection revision (not persisted).
    project_exposure_memo: tuple[tuple[int, int, int, int], ProjectExposureView] | None = None
    memory_aliases: MemoryAliasState = field(default_factory=MemoryAliasState)
    redis_generation: str = ""
    projection_revision: int = 0
    redis_projection_revision: int = -1
    redis_chain_depth: int = 0
    redis_checkpoint_at: float = 0.0
    redis_persisted_seq: int = 0
    redis_event_head: str = ""
    # Process-local diagnostics of the last assembled history (not persisted).
    last_assembled_history: AssembledHistoryDigest | None = None


# ---------------------------------------------------------------------------
# Redis L2 serialization helpers
# ---------------------------------------------------------------------------

# Each version isolates entries written by replicas that understand a newer
# projection decision: v4 compact_result rendering version 3, v5
# omit_prior_thinking. An older entry may come from a replica that dropped such
# decisions and still advanced its event watermark, so it is never read; it is
# only deleted on invalidation. Remove those deletions once no deployment runs
# a pre-v5 replica.
_REDIS_KEY_PREFIX = "cognis:session-cache:v5:"
_OLDER_REPLICA_REDIS_KEY_PREFIXES = ("cognis:session-cache:v4:", "cognis:session-cache:v3:")
_LEGACY_REDIS_KEY_PREFIX = "cognis:session-cache:v2:"
_RUNTIME_REDIS_KEY_PREFIX = "cognis:session-runtime:v1:"
_REDIS_DEFAULT_TTL = 3600  # 1 hour

# Canonical response events (assistant message or first tool call of a model
# response) carry the content-free calibration observed for that request, so a
# restarted replica or one without Redis runtime metadata still calibrates.
PROMPT_TOKEN_CALIBRATION_EVENT_FIELD = "prompt_token_calibration"
_CALIBRATION_EVENT_TYPES = frozenset({"assistant_message", "tool_call"})
# Intaris rejects an event whose data, serialized as compact JSON with ASCII
# escaping (``json.dumps(data, separators=(",", ":"))``), is longer than 1 MiB.
INTARIS_EVENT_DATA_MAX_CHARS = 1_048_576


def drop_prompt_token_calibration_if_oversized(data: dict[str, Any]) -> None:
    """Remove the optional calibration when the event would not fit Intaris with it.

    Call on the final event data, after every other field is set and before
    the append and its idempotency key are built. A response must stay
    recordable; only the calibration is lost.
    """

    if PROMPT_TOKEN_CALIBRATION_EVENT_FIELD not in data:
        return
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=True)
    if len(encoded) > INTARIS_EVENT_DATA_MAX_CHARS:
        del data[PROMPT_TOKEN_CALIBRATION_EVENT_FIELD]


def _recorded_prompt_token_calibration(events: list[CachedEvent]) -> dict[str, Any] | None:
    """Return the calibration recorded on the newest model-response event, if any.

    A compacted session starts with the copied recent history of its source,
    so its first request reuses the source's ratio for the same tokenizer.
    """

    for event in reversed(events):
        if event.type not in _CALIBRATION_EVENT_TYPES:
            continue
        recorded = event.data.get(PROMPT_TOKEN_CALIBRATION_EVENT_FIELD)
        if isinstance(recorded, dict):
            return recorded
    return None


def _serialize_entry(entry: CachedSessionState, *, include_events: bool = True) -> str:
    """Serialize the Redis-storable subset of a cache entry to JSON."""
    return json.dumps(_entry_payload(entry, include_events=include_events), separators=(",", ":"))


def _entry_payload(
    entry: CachedSessionState,
    *,
    include_events: bool = True,
) -> dict[str, Any]:
    """Build the Redis-storable subset without an encode/decode round trip."""

    return {
        "session_id": entry.session_id,
        "intaris_session_id": entry.intaris_session_id,
        "events": [
            {
                "seq": e.seq,
                "type": e.type,
                "data": e.data,
                "source": e.source,
                "ts": e.ts,
            }
            for e in entry.events
        ]
        if include_events
        else [],
        "last_event_seq": entry.last_event_seq,
        "last_compaction_seq": entry.last_compaction_seq,
        "last_compaction_summary": entry.last_compaction_summary,
        "intention": entry.intention,
        "intention_updated_at": entry.intention_updated_at,
        "initialized": entry.initialized,
        "prefix_entries": [
            {
                "role": item.role,
                "source": item.source,
                "content": item.content,
                "seq": item.seq,
            }
            for item in entry.prefix_entries
        ],
        "context_snapshot_seq": entry.context_snapshot_seq,
        "context_snapshot_source": entry.context_snapshot_source,
        "memory_policy_fingerprint": entry.memory_policy_fingerprint,
        "memory_policy_mode": entry.memory_policy_mode,
        "prefix_repair_needed": entry.prefix_repair_needed,
        "last_repair_attempt_at": entry.last_repair_attempt_at,
        "last_prompt_tokens": entry.last_prompt_tokens,
        "max_context_tokens": entry.max_context_tokens,
        "max_input_tokens": entry.max_input_tokens,
        "available_prompt_tokens": entry.available_prompt_tokens,
        "context_model": entry.context_model,
        "context_provider_id": entry.context_provider_id,
        "reserve_output_tokens": entry.reserve_output_tokens,
        "effective_reserve_output_tokens": entry.effective_reserve_output_tokens,
        "last_llm_usage": entry.last_llm_usage,
        "last_generation_performance": entry.last_generation_performance,
        "context_metadata": entry.context_metadata,
        "runtime_metadata_revision": entry.runtime_metadata_revision,
        "context_reserve_clamp_warned": entry.context_reserve_clamp_warned,
        "model_override": entry.model_override,
        "model_override_provider_id": entry.model_override_provider_id,
        "reasoning_effort_override": entry.reasoning_effort_override,
        "fast_mode_override": entry.fast_mode_override,
        "loaded_skill_ids": sorted(entry.loaded_skill_ids),
        "loaded_skill_context_hashes": dict(entry.loaded_skill_context_hashes),
        "loaded_skill_snapshots": dict(entry.loaded_skill_snapshots),
        "projection_scope_version": 1,
        "projection_decisions": {
            call_id: [dict(decision) for decision in decisions]
            for call_id, decisions in sorted(entry.projection_decisions.items())
        },
        "activated_skill_ids": sorted(entry.activated_skill_ids),
        "activated_skill_tool_ids_by_skill": {
            skill_id: sorted(tool_ids)
            for skill_id, tool_ids in sorted(entry.activated_skill_tool_ids_by_skill.items())
        },
        "activated_skill_tool_ids": sorted(entry.activated_skill_tool_ids),
        "discovered_tool_handles": [
            _serialize_discovered_tool_handle(item)
            for item in sorted(
                entry.discovered_tool_handles.values(), key=lambda item: item.tool_id
            )
        ],
        "project_contexts": [
            {
                "project_root": item.project_root,
                "status": item.status,
                "source_path": item.source_path,
                "content": item.content,
                "content_hash": item.content_hash,
                "working_directory": item.working_directory,
                "seq": item.seq,
                "repo_identity": item.repo_identity,
                "instructions_hash": item.instructions_hash,
                "exposure_kind": item.exposure_kind,
                "base_root": item.base_root,
                "turn_id": item.turn_id,
            }
            for item in sorted(
                entry.project_contexts.values(), key=lambda item: (item.seq, item.project_root)
            )
        ],
        "project_metadata_contexts": [
            {
                "project_id": item.project_id,
                "project_name": item.project_name,
                "project_root": item.project_root,
                "source_id": item.source_id,
                "content": item.content,
                "content_hash": item.content_hash,
                "working_directory": item.working_directory,
                "seq": item.seq,
            }
            for item in sorted(
                entry.project_metadata_contexts.values(),
                key=lambda item: (item.seq, item.project_id),
            )
        ],
        "memory_aliases": entry.memory_aliases.snapshot(),
    }


def _redis_generation(intaris_session_id: str) -> str:
    return hashlib.sha256(intaris_session_id.encode()).hexdigest()[:32]


def _serialize_cached_event(event: CachedEvent) -> bytes:
    return json.encode(_cached_event_payload(event))


def _cached_event_payload(event: CachedEvent) -> dict[str, Any]:
    return {
        "seq": event.seq,
        "type": event.type,
        "data": event.data,
        "source": event.source,
        "ts": event.ts,
    }


def _deserialize_cached_event(raw: bytes) -> CachedEvent:
    return _cached_event_from_payload(json.loads(raw))


def _cached_event_from_payload(event: dict[str, Any]) -> CachedEvent:
    return CachedEvent(
        seq=int(event["seq"]),
        type=str(event["type"]),
        data=dict(event.get("data") or {}),
        source=event.get("source"),
        ts=event.get("ts"),
    )


def _deserialize_entry(raw: str) -> CachedSessionState:
    """Deserialize a JSON string into a CachedSessionState (L1 entry)."""
    return _entry_from_payload(json.loads(raw))


def _entry_from_payload(data: dict[str, Any]) -> CachedSessionState:
    entry = CachedSessionState(
        session_id=data["session_id"],
        intaris_session_id=data["intaris_session_id"],
        last_event_seq=data.get("last_event_seq", 0),
        last_compaction_seq=data.get("last_compaction_seq", 0),
        last_compaction_summary=data.get("last_compaction_summary"),
        intention=data.get("intention"),
        intention_updated_at=data.get("intention_updated_at"),
        initialized=data.get("initialized", False),
        projection_decisions={
            str(call_id): [dict(decision) for decision in decisions if isinstance(decision, dict)]
            for call_id, decisions in data.get("projection_decisions", {}).items()
            if isinstance(call_id, str) and isinstance(decisions, list)
        },
        prefix_entries=[
            ImmutablePrefixEntry(
                role=str(item.get("role") or "developer"),
                source=str(item.get("source") or ""),
                content=str(item.get("content") or ""),
                seq=int(item.get("seq") or 0),
            )
            for item in data.get("prefix_entries", [])
            if isinstance(item, dict)
        ],
        context_snapshot_seq=data.get("context_snapshot_seq", 0),
        context_snapshot_source=data.get("context_snapshot_source"),
        memory_policy_fingerprint=data.get("memory_policy_fingerprint"),
        memory_policy_mode=data.get("memory_policy_mode"),
        prefix_repair_needed=bool(data.get("prefix_repair_needed", False)),
        last_repair_attempt_at=data.get("last_repair_attempt_at"),
        last_prompt_tokens=data.get("last_prompt_tokens", 0),
        max_context_tokens=data.get("max_context_tokens", 0),
        max_input_tokens=data.get("max_input_tokens", 0),
        available_prompt_tokens=data.get("available_prompt_tokens", 0),
        context_model=data.get("context_model", ""),
        context_provider_id=data.get("context_provider_id"),
        reserve_output_tokens=data.get("reserve_output_tokens", 0),
        effective_reserve_output_tokens=data.get("effective_reserve_output_tokens", 0),
        last_llm_usage={
            str(key): int(value)
            for key, value in data.get("last_llm_usage", {}).items()
            if isinstance(key, str) and isinstance(value, int | float)
        },
        last_generation_performance=(
            dict(data["last_generation_performance"])
            if isinstance(data.get("last_generation_performance"), dict)
            else None
        ),
        context_metadata=(
            dict(data.get("context_metadata", {}))
            if isinstance(data.get("context_metadata"), dict)
            else {}
        ),
        runtime_metadata_revision=int(data.get("runtime_metadata_revision") or 0),
        fast_mode_override=(
            data["fast_mode_override"] if isinstance(data.get("fast_mode_override"), bool) else None
        ),
        context_reserve_clamp_warned=bool(data.get("context_reserve_clamp_warned", False)),
        model_override=data.get("model_override"),
        model_override_provider_id=data.get("model_override_provider_id"),
        reasoning_effort_override=data.get("reasoning_effort_override"),
        loaded_skill_ids={
            str(item)
            for item in data.get("loaded_skill_ids", [])
            if isinstance(item, str) and item.strip()
        },
        loaded_skill_context_hashes={
            str(key): str(value)
            for key, value in data.get("loaded_skill_context_hashes", {}).items()
            if isinstance(key, str) and isinstance(value, str)
        },
        loaded_skill_snapshots={
            str(key): dict(value)
            for key, value in data.get("loaded_skill_snapshots", {}).items()
            if isinstance(key, str) and isinstance(value, dict)
        },
        activated_skill_ids={
            str(item)
            for item in data.get("activated_skill_ids", [])
            if isinstance(item, str) and item.strip()
        },
        activated_skill_tool_ids_by_skill={
            str(key): {str(item) for item in value if isinstance(item, str) and item.strip()}
            for key, value in data.get("activated_skill_tool_ids_by_skill", {}).items()
            if isinstance(key, str) and isinstance(value, list)
        },
        activated_skill_tool_ids={
            str(item)
            for item in data.get("activated_skill_tool_ids", [])
            if isinstance(item, str) and item.strip()
        },
        discovered_tool_handles={
            handle.tool_id: handle
            for handle in (
                _discovered_tool_handle_from_raw(item)
                for item in data.get("discovered_tool_handles", [])
                if isinstance(item, dict)
            )
            if handle is not None
        },
        project_contexts={
            entry.project_root: entry
            for entry in (
                ProjectContextEntry(
                    project_root=str(item.get("project_root") or ""),
                    status=str(item.get("status") or PROJECT_CONTEXT_STATUS_LOADED),
                    source_path=normalize_project_path(item.get("source_path")),
                    content=(
                        str(item.get("content")) if isinstance(item.get("content"), str) else None
                    ),
                    content_hash=(
                        str(item.get("content_hash"))
                        if isinstance(item.get("content_hash"), str)
                        else None
                    ),
                    working_directory=normalize_project_path(item.get("working_directory")),
                    seq=int(item.get("seq") or 0),
                    repo_identity=_optional_str(item.get("repo_identity")),
                    instructions_hash=_optional_str(item.get("instructions_hash")),
                    exposure_kind=_optional_str(item.get("exposure_kind")),
                    base_root=normalize_project_path(item.get("base_root")),
                    turn_id=_optional_str(item.get("turn_id")),
                )
                for item in data.get("project_contexts", [])
                if isinstance(item, dict) and isinstance(item.get("project_root"), str)
            )
            if entry.project_root
        },
        project_metadata_contexts={
            entry.project_id: entry
            for entry in (
                ProjectMetadataEntry(
                    project_id=str(item.get("project_id") or ""),
                    project_name=str(item.get("project_name") or ""),
                    project_root=normalize_project_path(item.get("project_root")),
                    source_id=(
                        str(item.get("source_id"))
                        if isinstance(item.get("source_id"), str)
                        else None
                    ),
                    content=(
                        str(item.get("content")) if isinstance(item.get("content"), str) else None
                    ),
                    content_hash=(
                        str(item.get("content_hash"))
                        if isinstance(item.get("content_hash"), str)
                        else None
                    ),
                    working_directory=normalize_project_path(item.get("working_directory")),
                    seq=int(item.get("seq") or 0),
                )
                for item in data.get("project_metadata_contexts", [])
                if isinstance(item, dict) and isinstance(item.get("project_id"), str)
            )
            if entry.project_id
        },
        memory_aliases=MemoryAliasState(),
    )
    # Old L2 entries may contain cross-session event-number collisions.
    # Reconstruct affected entries from Intaris once after upgrade.
    entry.canonical_stale = data.get("projection_scope_version") != 1 and any(
        key.startswith("event:") for key in entry.projection_decisions
    )
    entry.memory_aliases.apply(data.get("memory_aliases"))
    for raw_event in data.get("events", []):
        cached_event = CachedEvent(
            seq=raw_event["seq"],
            type=raw_event["type"],
            data=raw_event.get("data", {}),
            source=raw_event.get("source"),
            ts=raw_event.get("ts"),
        )
        entry.events.append(cached_event)
        entry.event_seqs.add(cached_event.seq)
    return entry


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _project_base_available(
    entry: CachedSessionState, project_context: ProjectContextEntry
) -> bool:
    """Whether a reference exposure's full base is loaded in this session.

    Rotation can carry a reference without its base; dropping it lets the next
    access to that root expose the full instructions again.
    """

    if project_context.exposure_kind != PROJECT_EXPOSURE_REFERENCE:
        return True
    base = entry.project_contexts.get(project_context.base_root or "")
    return (
        base is not None
        and base.status == PROJECT_CONTEXT_STATUS_LOADED
        and base.exposure_kind == PROJECT_EXPOSURE_FULL
    )


def _serialize_discovered_tool_handle(handle: DiscoveredToolHandle) -> dict[str, Any]:
    """Return the Redis/event JSON shape for a discovered tool handle."""

    return {
        "tool_id": handle.tool_id,
        "name": handle.name,
        "callable_name": handle.callable_name,
        "scope": handle.scope,
        "category": handle.category,
        "profile_group": handle.profile_group,
        "source": dict(handle.source),
        "capabilities": list(handle.capabilities),
        "read_only": handle.read_only,
        "permission_scope": handle.permission_scope,
        "confidence": handle.confidence,
        "discovered_at": handle.discovered_at,
        "last_used_at": handle.last_used_at,
    }


def _discovered_tool_handle_from_raw(raw: dict[str, Any]) -> DiscoveredToolHandle | None:
    """Normalize a persisted ``search_tools`` handle payload."""

    tool_id = raw.get("tool_id")
    name = raw.get("name")
    callable_name = raw.get("callable_name") or name
    if not isinstance(tool_id, str) or not tool_id.strip():
        return None
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(callable_name, str) or not callable_name.strip():
        return None
    source = raw.get("source")
    capabilities = raw.get("capabilities")
    confidence = raw.get("confidence")
    return DiscoveredToolHandle(
        tool_id=tool_id.strip(),
        name=name.strip(),
        callable_name=callable_name.strip(),
        scope=str(raw.get("scope") or "session"),
        category=raw.get("category") if isinstance(raw.get("category"), str) else None,
        profile_group=(
            raw.get("profile_group") if isinstance(raw.get("profile_group"), str) else None
        ),
        source=dict(source) if isinstance(source, dict) else {},
        capabilities=[str(item) for item in capabilities if isinstance(item, str)]
        if isinstance(capabilities, list)
        else [],
        read_only=raw.get("read_only") if isinstance(raw.get("read_only"), bool) else None,
        permission_scope=(
            raw.get("permission_scope") if isinstance(raw.get("permission_scope"), str) else None
        ),
        confidence=float(confidence) if isinstance(confidence, int | float) else None,
        discovered_at=raw.get("discovered_at")
        if isinstance(raw.get("discovered_at"), str)
        else None,
        last_used_at=raw.get("last_used_at") if isinstance(raw.get("last_used_at"), str) else None,
    )


# A stream read is only trusted when every page arrived; partial history must
# never be published into the cache.
_MAX_EVENT_PAGES = 50


def is_retry_admission_notice(event: Any) -> bool:
    """Return whether an event is a scheduler-owned retry admission notice.

    Shared with compaction so a summarized retry keeps the lineage that
    ``CanonicalContextSnapshot.require_turn`` resolves.
    """
    data = getattr(event, "data", None)
    if not isinstance(data, dict):
        return False
    return (
        getattr(event, "type", None) == "system_message"
        and data.get("event") == "system_notice"
        and data.get("kind") == "model_recovery"
        and data.get("scope") == "turn"
    )


@dataclass(frozen=True, slots=True)
class ProjectExposureView:
    """Project instructions delivered to the model, derived from canonical events."""

    # Exposure content -> seq of the still-visible delivery that introduced it:
    # an exposure notice no projection decision omits, or a project block of
    # the latest preamble revision (preamble events are never projected).
    delivered: dict[str, int]
    # Contents of every exposure notice, visible or omitted.
    noticed: frozenset[str]
    # Project blocks of the latest preamble revision.
    preamble: frozenset[str]

    def pending_redelivery(self, item: ProjectContextEntry, turn_id: str | None) -> bool:
        """Whether ``item`` was (re)discovered in ``turn_id`` and is not visible.

        Such content is delivered by this turn: preamble assembly at the turn
        start, or the exposure notice queued after a mid-turn tool batch.
        """

        return (
            turn_id is not None
            and item.turn_id == turn_id
            and bool(item.content)
            and item.content not in self.delivered
        )


def project_exposure_view(
    events: list[CachedEvent], projection_decisions: dict[str, list[dict[str, Any]]]
) -> ProjectExposureView:
    """Derive which project instructions the model still sees.

    The one definition shared by preamble assembly and tool admission, so a
    root is never counted as exposed when its delivery was projected away.
    """

    omitted = {
        decision.get("parameters", {}).get("event_seq")
        for decisions in projection_decisions.values()
        for decision in decisions
        if decision.get("operation") == "omit_event"
    }
    delivered: dict[str, int] = {}
    noticed: set[str] = set()
    preamble: dict[str, int] = {}
    for event in events:
        data = event.data
        content = data.get("content")
        source = data.get("source")
        if source == PROJECT_CONTEXT_EXPOSURE_SOURCE and isinstance(content, str):
            noticed.add(content)
            if event.seq not in omitted:
                delivered.setdefault(content, event.seq)
        elif event.type == "lifecycle" and data.get("event") == "context_preamble":
            preamble = {
                str(block["content"]): preamble.get(str(block["content"]), event.seq)
                for block in data.get("blocks") or []
                if isinstance(block, dict) and block.get(PROJECT_CONTEXT)
            }
    for content, seq in preamble.items():
        delivered[content] = min(seq, delivered.get(content, seq))
    return ProjectExposureView(
        delivered=delivered,
        noticed=frozenset(noticed),
        preamble=frozenset(preamble),
    )


@dataclass(frozen=True, slots=True)
class CanonicalContextSnapshot:
    """Detached canonical state owned by one assembly or compaction."""

    events: list[CachedEvent]
    prefix_entries: list[ImmutablePrefixEntry]
    last_compaction_summary: str | None
    last_event_seq: int
    last_compaction_seq: int
    projection_revision: int
    projection_decisions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # The session's prompt budget sizes the verbatim compaction tail; without it
    # compaction falls back to the (often much larger) compaction model window.
    available_prompt_tokens: int = 0

    def preamble_events(self) -> list[CachedEvent]:
        """Return durable preamble revisions in this Intaris session.

        Keep the event log as the only stored representation so Redis eviction
        and cold Intaris reconstruction have identical semantics.
        """
        return [
            event
            for event in self.events
            if event.type == "lifecycle" and event.data.get("event") == "context_preamble"
        ]

    def require_turn(self, turn_id: str | None, *, user_event: bool, profile_switch: bool) -> None:
        """Reject a continuation missing its durable admission or switch boundary."""
        if turn_id is None:
            if profile_switch:
                raise CanonicalHistoryUnavailable("Profile continuation has no turn identity")
            return
        events = [event for event in self.events if event.data.get("turn_id") == turn_id]
        if user_event and not self._has_admitted_user_instruction(turn_id):
            raise CanonicalHistoryUnavailable("Current user instruction is missing from history")
        if profile_switch:
            switches = [
                event
                for event in events
                if event.type == "lifecycle" and event.data.get("kind") == "agent_profile_changed"
            ]
            if not switches:
                raise CanonicalHistoryUnavailable("Profile switch is missing from history")
            call_id = switches[-1].data.get("call_id")
            if not call_id or not all(
                any(
                    event.type == event_type and event.data.get("call_id") == call_id
                    for event in events
                )
                for event_type in ("tool_call", "tool_result")
            ):
                raise CanonicalHistoryUnavailable("Profile switch tool exchange is incomplete")

    def _has_admitted_user_instruction(self, turn_id: str) -> bool:
        """Resolve retry admission using only this detached canonical history.

        Retries have distinct execution IDs and intentionally do not duplicate
        the user's message. Their scheduler-owned durable notice is the link to
        the original admission. No mutable cache or caller-supplied lineage is
        trusted here; missing, ambiguous, or non-causal links fail closed.
        """
        visited: set[str] = set()
        before_seq: int | None = None
        while turn_id not in visited:
            visited.add(turn_id)
            events = [
                event
                for event in self.events
                if event.data.get("turn_id") == turn_id
                and (before_seq is None or event.seq < before_seq)
            ]
            if any(event.type == "user_message" for event in events):
                return True
            notices = [event for event in events if is_retry_admission_notice(event)]
            sources: set[str] = set()
            for notice in notices:
                source = notice.data.get("retry_source_turn_id")
                if not isinstance(source, str) or not source:
                    return False
                if source != turn_id:
                    sources.add(source)
            if len(sources) != 1:
                return False
            source = sources.pop()
            source_notices = [
                notice for notice in notices if notice.data.get("retry_source_turn_id") == source
            ]
            turn_id, before_seq = source, min(notice.seq for notice in source_notices)
        return False


class SessionCache:
    """L1 in-memory cache for Intaris-derived session state.

    Optionally backed by Redis L2 for cross-restart persistence.
    """

    def __init__(
        self,
        guardrails: Any,
        max_entries: int = 200,
        redis_url: str = "",
        redis_ttl_seconds: int = _REDIS_DEFAULT_TTL,
        redis_service: RedisService | None = None,
    ) -> None:
        self.guardrails = guardrails
        self.max_entries = max_entries
        self._entries: dict[str, CachedSessionState] = {}
        self._entries_lock = asyncio.Lock()
        self._hydration_tasks: dict[str, asyncio.Task[CachedSessionState]] = {}
        self._local_eviction_tasks: dict[str, asyncio.Task[None]] = {}
        self._conversation_owner_by_id: dict[str, str] = {}
        self._active_thinking: dict[str, ActiveThinkingState] = {}
        # Diagnostic-only numeric cursors; never retain entries or change LRU order.
        self._resource_session_cursor = 0
        self._resource_field_cursor = 0
        # Tracks (session_id, turn_id) pairs that have been torn down via
        # clear_active_thinking so that a late thinking delta cannot re-create
        # the state after teardown.  Bounded to avoid unbounded growth.
        self._cleared_thinking_turns: set[tuple[str, str | None]] = set()
        self._redis_service = redis_service
        self._owns_redis_service = False
        self._redis_ttl = redis_ttl_seconds
        if self._redis_service is None and redis_url:
            self._redis_service = RedisService(redis_url)
            self._owns_redis_service = True

    def get_conversation_owner(self, conversation_id: str) -> str | None:
        """Return the immutable in-memory owner for a conversation, if known."""

        return self._conversation_owner_by_id.get(conversation_id)

    def remember_conversation_owner(self, conversation_id: str, owner_email: str) -> str:
        """Cache a conversation owner without mutating an existing owner mapping."""

        existing = self._conversation_owner_by_id.get(conversation_id)
        if existing is not None:
            if existing != owner_email:
                logger.warning(
                    "session_cache: conversation owner cache mismatch",
                    extra={
                        "extra_data": {
                            "conversation_id": conversation_id,
                            "cached_owner": existing,
                            "resolved_owner": owner_email,
                        }
                    },
                )
            return existing
        self._conversation_owner_by_id[conversation_id] = owner_email
        return owner_email

    async def aclose(self) -> None:
        """Close Redis connection if active."""
        eviction_tasks = list(self._local_eviction_tasks.values())
        for task in eviction_tasks:
            task.cancel()
        for task in eviction_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._local_eviction_tasks.clear()
        hydration_tasks = list(self._hydration_tasks.values())
        for hydration_task in hydration_tasks:
            hydration_task.cancel()
        for hydration_task in hydration_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await hydration_task
        self._hydration_tasks.clear()
        if self._owns_redis_service and self._redis_service is not None:
            await self._redis_service.aclose()
            self._redis_service = None

    def update_active_thinking(
        self,
        session_id: str,
        *,
        message_id: str,
        turn_id: str | None,
        block_id: str,
        delta: str,
        title: str | None,
        complete: bool,
        content: str | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
        duration_ms: int | None = None,
        source: str | None = None,
        provider_block_index: int | None = None,
        assistant_phase_index: int = 0,
        turn_cycle_index: int | None = None,
    ) -> None:
        """Store an in-memory thinking delta for live, unpersisted session logs."""

        # Guard: refuse to re-create state for a turn that has been torn down.
        # clear_active_thinking records the (session_id, turn_id) of cleared
        # states. A late thinking delta arriving after cancel teardown (due to
        # the coalesce-buffer race) would otherwise re-populate _active_thinking,
        # causing the thinking block to stream in after cancel and the runtime
        # snapshot to re-emit it as streaming:true.
        if (session_id, turn_id) in self._cleared_thinking_turns:
            return

        state = self._active_thinking.get(session_id)
        if state is None or state.message_id != message_id or state.turn_id != turn_id:
            state = ActiveThinkingState(
                session_id=session_id,
                message_id=message_id,
                turn_id=turn_id,
                assistant_phase_index=assistant_phase_index,
                turn_cycle_index=turn_cycle_index,
            )
            self._active_thinking[session_id] = state
        else:
            state.assistant_phase_index = assistant_phase_index
            state.turn_cycle_index = turn_cycle_index
        block = state.blocks.get(block_id)
        if block is None:
            block = ActiveThinkingBlock(
                block_id=block_id,
                title=title or "Thinking",
                started_at=started_at,
                source=source or "summary",
                provider_block_index=provider_block_index,
            )
            state.blocks[block_id] = block
            # Set the stable anchor on the FIRST block ever added to this state.
            # Never overwrite — this is the id anchor for the whole segment.
            if state.first_block_id is None:
                state.first_block_id = block_id
        if content is not None:
            block.content = content
        elif delta:
            block.content += delta
        if title:
            block.title = title
        if started_at:
            block.started_at = started_at
        if completed_at:
            block.completed_at = completed_at
        if duration_ms is not None:
            block.duration_ms = duration_ms
        if source:
            block.source = source
        if provider_block_index is not None:
            block.provider_block_index = provider_block_index
        block.complete = complete
        state.updated_at = datetime.now(UTC).isoformat()
        if complete:
            # Completed blocks are persisted by the agent loop; remove them from
            # the live snapshot so they are not re-sent as streaming:true.
            # Do NOT remove the state itself when blocks become empty — the state
            # retains the stable assistant_phase_index and first_block_id anchor
            # so the on_thinking finalize path (PATH B) can emit the correct
            # thinking item id (thinking:{message_id}:phase:{phase}:{anchor})
            # instead of inferring phase=0 and using the current block as anchor.
            # The state is cleared at turn teardown via clear_active_thinking().
            state.blocks.pop(block_id, None)

    def get_active_thinking_metadata(self, session_id: str) -> dict[str, Any] | None:
        """Return phase and anchor metadata for the active thinking segment.

        Unlike ``active_thinking_snapshots`` (which returns ``[]`` when all
        blocks have been popped), this method returns the stable metadata even
        when the block dict is empty.  Used by the ``on_thinking`` finalize path
        (PATH B) to emit the correct thinking item id when the last block
        completes and is removed from the live snapshot.

        Returns a dict with ``assistant_phase_index`` and ``first_block_id``,
        or ``None`` if no active thinking state exists for the session.
        """
        state = self._active_thinking.get(session_id)
        if state is None:
            return None
        return {
            "assistant_phase_index": state.assistant_phase_index,
            "turn_cycle_index": state.turn_cycle_index,
            "first_block_id": state.first_block_id,
            "message_id": state.message_id,
            "turn_id": state.turn_id,
        }

    def discard_incomplete_active_thinking(self, session_id: str) -> None:
        """Drop incomplete live thinking blocks after a mid-stream retry.

        A failed stream attempt leaves its never-completed blocks in the live
        snapshot; the retried attempt streams NEW block ids, so runtime
        snapshots would carry both attempts' blocks until turn teardown.
        Completed blocks were already popped when persisted. Unlike
        ``clear_active_thinking`` this does NOT mark the turn as cleared —
        the retried attempt's thinking deltas must keep flowing.
        """
        state = self._active_thinking.get(session_id)
        if state is None:
            return
        state.blocks = {
            block_id: block for block_id, block in state.blocks.items() if block.complete
        }
        state.updated_at = datetime.now(UTC).isoformat()

    def clear_active_thinking(self, session_id: str) -> None:
        """Remove all live thinking state for a session.

        Called at turn teardown (completion, error, cancellation) so that a
        subsequent ``conversation_runtime_snapshot`` on reconnect never
        re-emits stale ``streaming:true`` thinking items for a finished turn.

        Also records the (session_id, turn_id) of the cleared state so that
        a late thinking delta (arriving after cancel teardown due to the
        coalesce-buffer race) cannot re-create the state.
        """
        state = self._active_thinking.pop(session_id, None)
        if state is not None:
            self._cleared_thinking_turns.add((session_id, state.turn_id))
            # Bound the cleared-turns set to avoid unbounded growth.
            if len(self._cleared_thinking_turns) > 1024:
                # Discard half the set (arbitrary eviction — cleared turns are
                # only needed for the brief post-teardown race window).
                to_remove = set(list(self._cleared_thinking_turns)[:512])
                self._cleared_thinking_turns -= to_remove

    def active_thinking_snapshots(self, session_id: str) -> list[dict[str, Any]]:
        """Return live thinking snapshots for a session's currently running turn."""

        state = self._active_thinking.get(session_id)
        if state is None or not state.blocks:
            return []
        blocks = [
            {
                "block_id": block.block_id,
                "title": block.title,
                "content": block.content,
                "source": block.source,
                "complete": block.complete,
                "started_at": block.started_at,
                "completed_at": block.completed_at,
                "duration_ms": block.duration_ms,
                "provider_block_index": block.provider_block_index,
            }
            for block in state.blocks.values()
            if block.content
        ]
        if not blocks:
            return []
        snapshot = {
            "session_id": state.session_id,
            "message_id": state.message_id,
            "turn_id": state.turn_id,
            "assistant_phase_index": state.assistant_phase_index,
            "assistant_phase_authoritative": True,
            # Stable anchor: the first block_id ever added to this segment.
            # The runtime projector uses this to form the thinking item id so
            # it stays stable even after completed blocks are popped.
            "first_block_id": state.first_block_id,
            "blocks": blocks,
            "updated_at": state.updated_at,
        }
        if state.turn_cycle_index is not None:
            snapshot["turn_cycle_index"] = state.turn_cycle_index
        return [snapshot]

    # ------------------------------------------------------------------
    # Redis L2 helpers (best-effort, never raise)
    # ------------------------------------------------------------------

    async def _redis_get(self, session_id: str) -> CachedSessionState | None:
        """Try to load a session from Redis L2."""
        if self._redis_service is None:
            return None
        try:
            raw = await self._redis_service.get(f"{_REDIS_KEY_PREFIX}{session_id}")
            if raw is None:
                # Rolling upgrades can still leave a v2 snapshot, written before
                # any replica could record v3 decisions. The first successful
                # write migrates it; remove this fallback after every supported
                # deployment has written v3 or newer session entries.
                raw = await self._redis_service.get(f"{_LEGACY_REDIS_KEY_PREFIX}{session_id}")
                if raw is not None:
                    entry = _deserialize_entry(raw.decode("utf-8"))
                    REDIS_HITS.inc()
                    return entry
                if self._redis_service.configured and not self._redis_service.available:
                    REDIS_ERRORS.inc()
                else:
                    REDIS_MISSES.inc()
                return None
            metadata = json.loads(raw)
            if not isinstance(metadata, dict) or metadata.get("schema_version") != 4:
                raise ValueError("invalid Redis session cache metadata")
            generation = str(metadata.get("generation") or "")
            last_seq = int(metadata.get("last_event_seq", 0) or 0)
            event_head = str(metadata.pop("event_head", "") or "")
            loaded_event_head = event_head
            metadata.pop("schema_version", None)
            metadata.pop("generation", None)
            events: list[CachedEvent] = []
            chunks: list[list[CachedEvent]] = []
            seen_heads: set[str] = set()
            while event_head:
                if event_head in seen_heads or len(seen_heads) >= 32:
                    raise ValueError("invalid Redis session cache event chain")
                seen_heads.add(event_head)
                chunk_raw = await self._redis_service.get(event_head)
                if chunk_raw is None:
                    raise ValueError("incomplete Redis session cache event generation")
                chunk = json.loads(chunk_raw)
                if not isinstance(chunk, dict) or not isinstance(chunk.get("events"), list):
                    raise ValueError("invalid Redis session cache event chunk")
                chunks.append(
                    [
                        _cached_event_from_payload(raw_event)
                        for raw_event in chunk["events"]
                        if isinstance(raw_event, dict)
                    ]
                )
                event_head = str(chunk.get("previous") or "")
                del chunk, chunk_raw
            for chunk_events in reversed(chunks):
                events.extend(chunk_events)
            REDIS_HITS.inc()
            entry = _entry_from_payload(metadata)
            entry.events = events
            entry.event_seqs = {event.seq for event in events}
            entry.redis_generation = generation
            entry.redis_projection_revision = entry.projection_revision
            entry.redis_chain_depth = len(seen_heads)
            # Hydration cannot establish ancestor TTLs. Checkpoint on the first write.
            entry.redis_checkpoint_at = 0.0
            entry.redis_persisted_seq = last_seq
            entry.redis_event_head = loaded_event_head
            return entry
        except Exception:
            REDIS_ERRORS.inc()
            logger.warning("session_cache: Redis L2 read failed")
            return None

    async def _redis_set(
        self,
        entry: CachedSessionState,
        *,
        events: list[CachedEvent] | None = None,
    ) -> None:
        """Persist bounded metadata plus immutable event values to Redis L2."""
        if self._redis_service is None or not entry.initialized or entry.canonical_stale:
            return
        try:
            async with entry.redis_lock:
                expected_generation = entry.redis_generation
                checkpoint = (
                    entry.redis_projection_revision != entry.projection_revision
                    or entry.redis_chain_depth >= 32
                    or monotonic() - entry.redis_checkpoint_at >= self._redis_ttl / 2
                )
                projection_revision = entry.projection_revision
                generation = secrets.token_hex(16) if checkpoint else expected_generation
                persisted_seq = entry.redis_persisted_seq
                expected_head = entry.redis_event_head
                pending_by_seq = {
                    event.seq: event
                    for event in (
                        list(entry.events)
                        if checkpoint
                        else [event for event in entry.events if event.seq > persisted_seq]
                    )
                }
                pending_events = [pending_by_seq[seq] for seq in sorted(pending_by_seq)]
                persisted_watermark = entry.last_event_seq
                event_head = "" if checkpoint else expected_head
                if pending_events or checkpoint:
                    chunk_payload = {
                        "previous": event_head,
                        "events": [_cached_event_payload(event) for event in pending_events],
                    }
                    # Encode once before awaiting Redis: the wire snapshot stays detached
                    # from mutable L1 events without retaining a decoded payload copy.
                    chunk_payload_bytes = json.encode(chunk_payload)
                    chunk_digest = hashlib.sha256(chunk_payload_bytes).hexdigest()[:24]
                    event_head = (
                        f"{_REDIS_KEY_PREFIX}{entry.session_id}:{generation}:chunk:{chunk_digest}"
                    )
                    del chunk_payload
                else:
                    chunk_payload_bytes = None
                metadata = _entry_payload(entry, include_events=False)
                metadata.update(
                    {
                        "schema_version": 4,
                        "generation": generation,
                        "event_head": event_head,
                    }
                )
                metadata_bytes = json.encode(metadata)
                if chunk_payload_bytes is not None:
                    chunk_written = await self._redis_service.set(
                        event_head,
                        chunk_payload_bytes,
                        ttl_seconds=self._redis_ttl,
                    )
                    if not chunk_written:
                        return
                written = await self._redis_service.eval(
                    (
                        "local current = redis.call('GET', KEYS[1]); "
                        "if current then "
                        "local decoded = cjson.decode(current); "
                        "if decoded.generation ~= ARGV[1] then return 0 end; "
                        "local current_seq = tonumber(decoded.last_event_seq or 0); "
                        "if current_seq > tonumber(ARGV[2]) then return 0 end; "
                        "if (decoded.event_head or '') ~= ARGV[3] then return 0 end; "
                        "elseif ARGV[1] ~= '' then return 0; end; "
                        "redis.call('SET', KEYS[1], ARGV[4], 'EX', ARGV[5]); "
                        "return 1"
                    ),
                    keys=(f"{_REDIS_KEY_PREFIX}{entry.session_id}",),
                    args=(
                        expected_generation,
                        persisted_watermark,
                        expected_head,
                        metadata_bytes,
                        self._redis_ttl
                        if checkpoint
                        else max(
                            1, int(self._redis_ttl - (monotonic() - entry.redis_checkpoint_at))
                        ),
                    ),
                )
                if written == 1:
                    entry.redis_generation = generation
                    entry.redis_persisted_seq = persisted_watermark
                    entry.redis_event_head = event_head
                    entry.redis_projection_revision = projection_revision
                    entry.redis_chain_depth = (
                        1
                        if checkpoint
                        else (
                            entry.redis_chain_depth + (1 if chunk_payload_bytes is not None else 0)
                        )
                    )
                    if checkpoint:
                        entry.redis_checkpoint_at = monotonic()
        except Exception:
            REDIS_ERRORS.inc()
            logger.warning("session_cache: Redis L2 write failed")

    async def _redis_get_runtime_metadata(self, session_id: str) -> dict[str, Any] | None:
        """Read the compact cross-worker runtime diagnostics payload."""

        if self._redis_service is None:
            return None
        try:
            raw = await self._redis_service.get(f"{_RUNTIME_REDIS_KEY_PREFIX}{session_id}")
            if raw is None:
                return None
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            REDIS_ERRORS.inc()
            logger.warning("session_cache: Redis runtime metadata read failed")
            return None

    async def _redis_set_runtime_metadata(self, entry: CachedSessionState) -> int | None:
        """Atomically write compact runtime diagnostics in Redis revision order."""

        if self._redis_service is None:
            return None
        counter_key = f"{_RUNTIME_REDIS_KEY_PREFIX}{entry.session_id}:revision"
        payload_key = f"{_RUNTIME_REDIS_KEY_PREFIX}{entry.session_id}"
        try:
            # Clients keep the usage with the highest revision they have seen.
            # The counter expires with the payload, so after expiry or a Redis
            # data loss it restarts at the Redis server clock in milliseconds
            # (and above revisions this replica saw); otherwise every usage
            # after an idle hour would be dropped as older than a stale one.
            # That is not a guaranteed high-water mark: a restarted counter can
            # still land below an old revision when the Redis clock runs back
            # (failover to a host whose clock lags) or when earlier revisions
            # outpaced one per millisecond. Clients then keep the older usage
            # until the clock passes it or the page reloads.
            revision = await self._redis_service.eval(
                (
                    "local now = redis.call('TIME'); "
                    "local floor = math.max(tonumber(now[1]) * 1000 "
                    "+ math.floor(tonumber(now[2]) / 1000), tonumber(ARGV[2])); "
                    "local value = redis.call('INCR', KEYS[1]); "
                    "if value < floor then "
                    "redis.call('SET', KEYS[1], string.format('%d', floor)); value = floor end; "
                    "redis.call('EXPIRE', KEYS[1], ARGV[1]); "
                    "return value"
                ),
                keys=(counter_key,),
                args=(self._redis_ttl, str(entry.runtime_metadata_revision + 1)),
            )
            if not isinstance(revision, int):
                return None
            payload = {
                "revision": revision,
                "last_prompt_tokens": entry.last_prompt_tokens,
                "max_context_tokens": entry.max_context_tokens,
                "max_input_tokens": entry.max_input_tokens,
                "available_prompt_tokens": entry.available_prompt_tokens,
                "context_model": entry.context_model,
                "context_provider_id": entry.context_provider_id,
                "reserve_output_tokens": entry.reserve_output_tokens,
                "effective_reserve_output_tokens": entry.effective_reserve_output_tokens,
                "last_llm_usage": dict(entry.last_llm_usage),
                "last_generation_performance": entry.last_generation_performance,
                "inference_target": entry.inference_target,
                "context_metadata": dict(entry.context_metadata),
            }
            written = await self._redis_service.eval(
                (
                    "local current = redis.call('GET', KEYS[1]); "
                    "if current then "
                    "local decoded = cjson.decode(current); "
                    "if tonumber(decoded.revision or 0) >= tonumber(ARGV[1]) then return 0 end; "
                    "end; "
                    "redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3]); "
                    "return 1"
                ),
                keys=(payload_key,),
                args=(revision, json.encode(payload), self._redis_ttl),
            )
            return revision if written == 1 else None
        except Exception:
            REDIS_ERRORS.inc()
            logger.warning("session_cache: Redis runtime metadata write failed")
            return None

    async def _redis_delete(self, session_id: str) -> None:
        """Delete from Redis L2."""
        if self._redis_service is None:
            return
        try:
            await self._redis_service.delete(f"{_REDIS_KEY_PREFIX}{session_id}")
            for prefix in _OLDER_REPLICA_REDIS_KEY_PREFIXES:
                await self._redis_service.delete(f"{prefix}{session_id}")
            await self._redis_service.delete(f"{_LEGACY_REDIS_KEY_PREFIX}{session_id}")
        except Exception:
            REDIS_ERRORS.inc()

    # ------------------------------------------------------------------
    # Public API (unchanged surface)
    # ------------------------------------------------------------------

    async def refresh(self, session: SessionModel) -> CachedSessionState:
        """Load or incrementally refresh a cache entry from Intaris."""

        entry, _ = await self._refresh(session)
        return entry

    async def acquire_context_snapshot(self, session: SessionModel) -> CanonicalContextSnapshot:
        """Capture under the canonical lock, reloading invalidated history once.

        Callers still refresh at their normal boundary. This closes the gap
        between that refresh and snapshot use without another warm-cache read.
        Capture precedes Redis I/O, so later invalidation cannot erase the
        detached generation. Read failures and cancellation propagate.
        """
        _, snapshot = await self._refresh(session, capture_context=True)
        assert snapshot is not None
        return snapshot

    async def _refresh(
        self, session: SessionModel, *, capture_context: bool = False
    ) -> tuple[CachedSessionState, CanonicalContextSnapshot | None]:
        existing_entry = self.get_entry(session.session_id)
        entry = await self._ensure_entry(session)
        redis_events_to_write: list[CachedEvent] | None = None
        cache_changed = False
        snapshot = None
        async with entry.lock:
            if (
                capture_context
                and entry is existing_entry
                and entry.initialized
                and not entry.canonical_stale
            ):
                return entry, self._context_snapshot(entry)
            if not entry.initialized or entry.canonical_stale:
                await self._cold_load(entry, session)
                cache_changed = True
                logger.debug(
                    "cache: cold load complete",
                    extra={
                        "extra_data": {
                            "session_id": entry.session_id,
                            "event_count": len(entry.events),
                            "last_seq": entry.last_event_seq,
                            "prefix_entry_count": len(entry.prefix_entries),
                            "context_snapshot_seq": entry.context_snapshot_seq,
                            "context_snapshot_source": entry.context_snapshot_source,
                        }
                    },
                )
            else:
                event_read = await self._read_complete_stream(
                    entry,
                    after_seq=entry.last_event_seq,
                    reason="warm_refresh",
                )
                fetched_seqs = {
                    int(raw_event.get("seq") or 0)
                    for raw_event in event_read.events
                    if isinstance(raw_event, dict) and int(raw_event.get("seq") or 0) > 0
                }
                self._apply_intaris_events(entry, event_read.events)
                cache_changed = bool(event_read.events)
                redis_events_to_write = [
                    event for event in entry.events if event.seq in fetched_seqs
                ]
                force_prefix_rebuild = not entry.prefix_entries
                if force_prefix_rebuild:
                    logger.info(
                        "cache: warm refresh forcing full Intaris read to rebuild immutable prefix",
                        extra={
                            "extra_data": {
                                "session_id": entry.session_id,
                                "intaris_session_id": entry.intaris_session_id,
                                "after_seq": entry.last_event_seq,
                                "reason": "missing_prefix_entries",
                            }
                        },
                    )
                if force_prefix_rebuild or any(
                    str(raw_event.get("type") or "") == "context_snapshot"
                    for raw_event in event_read.events
                ):
                    full_read = await self._read_complete_stream(
                        entry,
                        after_seq=0,
                        reason=(
                            "missing_prefix_entries"
                            if force_prefix_rebuild
                            else "incremental_context_snapshot"
                        ),
                    )
                    self._replace_from_intaris_events(entry, full_read.events)
                    redis_events_to_write = None
                    cache_changed = True
                # The watermark is the highest seq actually applied (advanced
                # per event by ``_apply_cached_event``), never the server's
                # ``last_seq``: Intaris computes that after the page, so a
                # concurrent append could otherwise be skipped forever.
                logger.debug(
                    "cache: warm refresh complete",
                    extra={
                        "extra_data": {
                            "session_id": entry.session_id,
                            "new_events": len(event_read.events),
                            "last_seq": entry.last_event_seq,
                            "prefix_entry_count": len(entry.prefix_entries),
                            "context_snapshot_seq": entry.context_snapshot_seq,
                            "context_snapshot_source": entry.context_snapshot_source,
                        }
                    },
                )
            entry.canonical_stale = False
            entry.touched_at = monotonic()
            if capture_context:
                snapshot = self._context_snapshot(entry)
        if cache_changed:
            await self._redis_set(entry, events=redis_events_to_write)
        return entry, snapshot

    async def append_recorded_events(
        self,
        session: SessionModel,
        events: list[SessionEvent],
        append_result: EventAppendResult,
    ) -> CachedSessionState:
        """Append freshly recorded Intaris events to the cache."""

        entry = await self._ensure_entry(session)
        needs_gap_backfill = False
        async with entry.lock:
            was_initialized = entry.initialized
            existing_seqs = entry.event_seqs
            pre_append_tail_seq = entry.events[-1].seq if entry.events else 0
            # Gap detection: a seq jump means another writer recorded events
            # this cache has not fetched (e.g. a concurrent direct write into
            # the same session). Blindly advancing last_event_seq past the gap
            # would skip those seqs forever, because warm refresh fetches only
            # after_seq=last_event_seq. Keep last_event_seq at the contiguous
            # watermark so the next warm refresh backfills the gap; duplicate
            # re-fetches of the events appended here are dropped by seq dedup.
            has_gap = (
                was_initialized
                and entry.last_event_seq > 0
                and append_result.first_seq > entry.last_event_seq + 1
            )
            pre_append_watermark = entry.last_event_seq
            next_seq = append_result.first_seq
            recorded_events: list[CachedEvent] = []
            for event in events:
                if next_seq in existing_seqs:
                    # Intaris deduplicated this batch (idempotency-key replay)
                    # or a concurrent refresh already fetched these seqs. Do
                    # not re-append duplicates out of position.
                    next_seq += 1
                    continue
                cached_event = CachedEvent(seq=next_seq, type=event.type, data=dict(event.data))
                recorded_events.append(cached_event)
                self._apply_cached_event(entry, cached_event)
                existing_seqs.add(next_seq)
                next_seq += 1
            if any(item.type in PREFIX_EVENT_TYPES for item in recorded_events):
                self._rebuild_prefix_from_cached_events(entry, recorded_events)
            if has_gap:
                # _apply_cached_event bumps last_event_seq to each appended
                # seq; restore the pre-append watermark so an immediate warm
                # refresh (after_seq=watermark) backfills the gap before this
                # incomplete cache state is published to another replica.
                entry.last_event_seq = pre_append_watermark
                needs_gap_backfill = True
                logger.info(
                    "cache: seq gap detected on append; backfilling before publish",
                    extra={
                        "extra_data": {
                            "session_id": entry.session_id,
                            "cached_last_seq": pre_append_watermark,
                            "append_first_seq": append_result.first_seq,
                            "append_last_seq": append_result.last_seq,
                        }
                    },
                )
            else:
                entry.last_event_seq = max(entry.last_event_seq, append_result.last_seq)
            if recorded_events and recorded_events[0].seq < pre_append_tail_seq:
                entry.events.sort(key=lambda item: item.seq)
            # If the first event seen by a fresh in-memory cache has a sequence greater than
            # one, the controller restarted and recorded a new event before hydrating old
            # history. Keep the entry cold so the next refresh performs a full Intaris load.
            entry.initialized = was_initialized or append_result.first_seq <= 1
            entry.touched_at = monotonic()
        if needs_gap_backfill:
            try:
                return await self.refresh(session)
            except Exception:
                # Event recording has already succeeded. Preserve the previous
                # availability behavior if an opportunistic repair read fails;
                # the next regular refresh will retry from the contiguous
                # watermark.
                logger.warning(
                    "cache: gap backfill failed after append; retaining deferred watermark",
                    exc_info=True,
                    extra={
                        "extra_data": {
                            "session_id": entry.session_id,
                            "cached_last_seq": entry.last_event_seq,
                            "append_first_seq": append_result.first_seq,
                            "append_last_seq": append_result.last_seq,
                        }
                    },
                )
                entry.canonical_stale = True
        await self._redis_set(entry, events=recorded_events)
        return entry

    async def seed_events(
        self,
        session: SessionModel,
        events: list[CachedEvent],
        last_seq: int,
    ) -> CachedSessionState:
        """Pre-populate a session's cache with events from another session.

        Used by the workflow engine to implement ``type="full"`` fork
        behaviour: events from the source step's session are written to
        the new Intaris session and then seeded into the cache so the
        context assembler sees them as natural history without a cold load.
        """
        entry = await self._ensure_entry(session)
        async with entry.lock:
            for event in events:
                self._apply_cached_event(entry, event)
            entry.last_event_seq = max(entry.last_event_seq, last_seq)
            entry.initialized = True
            entry.touched_at = monotonic()
        await self._redis_set(entry)
        return entry

    async def apply_compaction(
        self,
        session: SessionModel,
        *,
        summary: str,
        compaction_seq: int,
    ) -> CachedSessionState:
        """Update cache state after a confirmed compaction write."""

        entry = await self._ensure_entry(session)
        async with entry.lock:
            entry.last_compaction_summary = summary
            entry.last_compaction_seq = compaction_seq
            entry.events = [event for event in entry.events if event.seq > compaction_seq]
            entry.projection_revision += 1
            entry.events_since_compaction_memo.clear()
            entry.last_event_seq = max(entry.last_event_seq, compaction_seq)
            entry.touched_at = monotonic()
        await self._redis_set(entry)
        return entry

    async def update_intention(
        self,
        session_id: str,
        intention: str | None,
        *,
        updated_at: str | None = None,
        force: bool = False,
    ) -> bool:
        """Update cached intention for an existing session entry."""

        entry = self.get_entry(session_id)
        if entry is None:
            return False
        async with entry.lock:
            if (
                not force
                and updated_at is not None
                and entry.intention_updated_at is not None
                and updated_at < entry.intention_updated_at
            ):
                return False
            entry.intention = intention
            if updated_at is not None:
                entry.intention_updated_at = updated_at
            entry.touched_at = monotonic()
        await self._redis_set(entry)
        return True

    async def evict(self, session_id: str) -> bool:
        """Evict a cache entry if present."""

        async with self._entries_lock:
            entry = self._entries.get(session_id)
            if entry is None or entry.lock.locked():
                return False
            self._entries.pop(session_id, None)
            CACHE_EVICTIONS.inc()
            CACHE_SIZE.set(len(self._entries))
        await self._redis_delete(session_id)
        return True

    async def evict_local(self, session_id: str) -> bool:
        """Evict only this controller's L1 entry, preserving shared Redis state."""

        async with self._entries_lock:
            entry = self._entries.get(session_id)
            if entry is None:
                return False
            if entry.lock.locked():
                if session_id not in self._local_eviction_tasks:
                    task = asyncio.create_task(
                        self._evict_local_after_unlock(session_id, entry),
                        name=f"session-cache-local-evict-{session_id}",
                    )
                    self._local_eviction_tasks[session_id] = task
                return False
            self._entries.pop(session_id, None)
            CACHE_EVICTIONS.inc()
            CACHE_SIZE.set(len(self._entries))
        return True

    async def invalidate_canonical(self, session_id: str) -> bool:
        """Mark canonical projections stale without dropping ephemeral overrides."""

        async with self._entries_lock:
            entry = self._entries.get(session_id)
            if entry is None:
                return False
        async with entry.lock:
            entry.events.clear()
            entry.events_since_compaction_memo.clear()
            entry.last_event_seq = 0
            entry.last_compaction_seq = 0
            entry.last_compaction_summary = None
            entry.intention = None
            entry.intention_updated_at = None
            entry.prefix_entries.clear()
            entry.context_snapshot_seq = 0
            entry.context_snapshot_source = None
            entry.memory_policy_fingerprint = None
            entry.memory_policy_mode = None
            entry.prefix_repair_needed = False
            entry.discovered_tool_handles.clear()
            entry.initialized = False
            entry.canonical_stale = True
        return True

    async def _evict_local_after_unlock(self, session_id: str, entry: CachedSessionState) -> None:
        try:
            async with entry.lock, self._entries_lock:
                if self._entries.get(session_id) is entry:
                    self._entries.pop(session_id, None)
                    CACHE_EVICTIONS.inc()
                    CACHE_SIZE.set(len(self._entries))
        finally:
            self._local_eviction_tasks.pop(session_id, None)

    def get_entry(self, session_id: str) -> CachedSessionState | None:
        """Get a cache entry without mutating it."""

        entry = self._entries.get(session_id)
        if entry is not None:
            entry.touched_at = monotonic()
        return entry

    def get_memory_aliases(self, session_id: str) -> MemoryAliasState | None:
        """Return replay-derived memory aliases for one current session."""

        entry = self.get_entry(session_id)
        return entry.memory_aliases if entry is not None else None

    async def ensure_runtime_metadata(self, session: SessionModel) -> None:
        """Hydrate cached runtime diagnostics from Redis without an Intaris refresh."""

        entry = await self._ensure_entry(session)
        payload = await self._redis_get_runtime_metadata(session.session_id)
        if payload is None:
            return
        revision = int(payload.get("revision") or 0)
        async with entry.lock:
            if revision <= entry.runtime_metadata_revision:
                return
            _apply_runtime_payload(entry, payload)

    async def persist_runtime_metadata(self, session_id: str) -> None:
        """Write the latest context and generation diagnostics through to Redis."""

        entry = self.get_entry(session_id)
        if entry is None:
            return
        await self._write_runtime_metadata(entry)

    async def _write_runtime_metadata(self, entry: CachedSessionState) -> bool:
        revision = await self._redis_set_runtime_metadata(entry)
        if revision is None:
            return False
        entry.runtime_metadata_revision = max(entry.runtime_metadata_revision, revision)
        return True

    def get_intention(self, session_id: str) -> str | None:
        """Get the cached intention for a session."""

        entry = self.get_entry(session_id)
        return None if entry is None else entry.intention

    def update_context_usage(
        self,
        session: SessionModel,
        *,
        prompt_tokens: int,
        max_context_tokens: int,
        model: str,
        max_input_tokens: int | None = None,
        available_prompt_tokens: int | None = None,
        provider_id: str | None = None,
        reasoning_effort: str | None = None,
        agent_id: str | None = None,
        agent_profile_id: str | None = None,
        requested_agent_profile_id: str | None = None,
        agent_profile_source: str | None = None,
        agent_profile_synthetic: bool | None = None,
        reserve_output_tokens: int | None = None,
        effective_reserve_output_tokens: int | None = None,
        raw_prompt_tokens: int | None = None,
        estimator_identity: str | None = None,
        prompt_token_calibration: dict[str, Any] | None = None,
        turn_id: str | None = None,
        runtime_selection_revision: int | None = None,
        explicit_prompt_cache: bool | None = None,
        prompt_cache_keepalive_turn_id: str | None = None,
    ) -> None:
        """Store the latest prompt-usage snapshot for a session.

        ``explicit_prompt_cache`` says whether the model's provider caches with
        a TTL the controller requests. ``prompt_cache_keepalive_turn_id`` names
        the running turn when it may refresh that cache between model calls.
        """

        entry = self._entries.get(session.session_id)
        if entry is not None:
            entry.last_prompt_tokens = prompt_tokens
            entry.max_context_tokens = max_context_tokens
            if max_input_tokens is not None:
                entry.max_input_tokens = max_input_tokens
            if available_prompt_tokens is not None:
                entry.available_prompt_tokens = available_prompt_tokens
            entry.context_model = model
            entry.context_provider_id = provider_id
            runtime_metadata = {
                "reasoning_effort": reasoning_effort,
                "agent_id": agent_id,
                "agent_profile_id": agent_profile_id,
                "requested_agent_profile_id": requested_agent_profile_id,
                "agent_profile_source": agent_profile_source,
                "agent_profile_synthetic": (
                    bool(agent_profile_synthetic) if agent_profile_synthetic is not None else None
                ),
                "turn_id": turn_id,
                "runtime_selection_revision": runtime_selection_revision,
                "measured_at": datetime.now(UTC).isoformat(),
                "measurement_source": "projected_prompt",
                "raw_prompt_tokens": raw_prompt_tokens,
                "estimator_identity": estimator_identity,
                "explicit_prompt_cache": explicit_prompt_cache,
                "prompt_cache_keepalive_turn_id": prompt_cache_keepalive_turn_id,
            }
            for key, value in runtime_metadata.items():
                if value is None:
                    entry.context_metadata.pop(key, None)
                else:
                    entry.context_metadata[key] = value
            if reserve_output_tokens is not None:
                entry.reserve_output_tokens = reserve_output_tokens
            if effective_reserve_output_tokens is not None:
                entry.effective_reserve_output_tokens = effective_reserve_output_tokens
            if prompt_token_calibration is None:
                entry.context_metadata.pop("applied_prompt_token_calibration", None)
            else:
                entry.context_metadata["applied_prompt_token_calibration"] = dict(
                    prompt_token_calibration
                )

    def note_context_projection(
        self,
        session_id: str,
        *,
        phase: str,
        before_prompt_tokens: int,
        after_prompt_tokens: int,
    ) -> None:
        """Record the latest delivered context projection for the context details."""

        entry = self._entries.get(session_id)
        if entry is None:
            return
        entry.context_metadata["last_projection"] = {
            "phase": phase,
            "before_prompt_tokens": int(before_prompt_tokens),
            "after_prompt_tokens": int(after_prompt_tokens),
            "at": datetime.now(UTC).isoformat(),
        }
        entry.context_metadata["projection_recoveries"] = 0

    def note_projection_recovery(self, session_id: str) -> None:
        """Count a tool call that reused evidence the latest projections cleared."""

        entry = self._entries.get(session_id)
        if entry is None:
            return
        count = entry.context_metadata.get("projection_recoveries")
        entry.context_metadata["projection_recoveries"] = count + 1 if isinstance(count, int) else 1

    async def end_prompt_cache_keepalive(self, session_id: str) -> None:
        """Mark that no turn refreshes this session's cache any more, on every replica."""

        entry = self._entries.get(session_id)
        if (
            entry is None
            or entry.context_metadata.pop("prompt_cache_keepalive_turn_id", None) is None
        ):
            return
        await self._write_runtime_metadata(entry)

    def get_context_usage(self, session_id: str) -> dict[str, Any] | None:
        """Get the cached context usage for a session.

        Returns a dict with prompt usage, effective reserve/budget values,
        and model identity, or ``None`` if no data is cached.
        """

        entry = self.get_entry(session_id)
        return None if entry is None else _context_usage(entry)

    async def load_context_usage(self, session_id: str) -> dict[str, Any] | None:
        """Return context usage, from the shared runtime metadata when not cached here.

        A replica that has not run the session since it started holds no
        entry. Runtime frames it sends must still carry the latest usage;
        otherwise clients keep showing whatever they cached earlier.
        """

        entry = self.get_entry(session_id)
        if entry is not None:
            usage = _context_usage(entry)
            if usage is not None:
                return usage
        payload = await self._redis_get_runtime_metadata(session_id)
        if payload is None:
            return None
        if entry is not None:
            # An entry kept from before another replica measured the session.
            revision = int(payload.get("revision") or 0)
            async with entry.lock:
                if revision > entry.runtime_metadata_revision:
                    _apply_runtime_payload(entry, payload)
            return _context_usage(entry)
        transient = CachedSessionState(session_id=session_id, intaris_session_id=session_id)
        _apply_runtime_payload(transient, payload)
        return _context_usage(transient)

    def note_prompt_cache_observation(
        self, session_id: str, observation: dict[str, Any] | None
    ) -> None:
        """Record the latest provider prompt-cache observation for cold-cache estimates."""

        entry = self._entries.get(session_id)
        if entry is None or observation is None:
            return
        entry.context_metadata[PROMPT_CACHE_METADATA_KEY] = dict(observation)

    async def publish_prompt_cache_observation(
        self, session_id: str, observation: dict[str, Any] | None
    ) -> bool:
        """Record an observation and write it through to the shared runtime metadata.

        Returns whether every controller replica can now read it. Without Redis
        this replica's entry is the only runtime metadata. False means the
        session is not cached here or the Redis write did not land.
        """

        entry = self.get_entry(session_id)
        if entry is None or observation is None:
            return False
        entry.context_metadata[PROMPT_CACHE_METADATA_KEY] = dict(observation)
        if self._redis_service is None:
            return True
        return await self._write_runtime_metadata(entry)

    def get_prompt_cache_observation(self, session_id: str) -> dict[str, Any] | None:
        """Return the latest prompt-cache observation, if this session has one."""

        entry = self.get_entry(session_id)
        if entry is None:
            return None
        observation = entry.context_metadata.get(PROMPT_CACHE_METADATA_KEY)
        return dict(observation) if isinstance(observation, dict) else None

    def update_last_llm_usage(self, session_id: str, usage: dict[str, int] | None) -> None:
        """Store provider-reported token usage for the latest LLM call."""

        entry = self._entries.get(session_id)
        if entry is None:
            return
        entry.last_llm_usage = dict(usage or {})

    def apply_prompt_token_calibration(
        self,
        session_id: str,
        *,
        raw_prompt_tokens: int,
        provider_id: str | None,
        model: str,
        estimator_identity: str,
    ) -> tuple[int, dict[str, Any] | None]:
        """Apply the latest compatible provider observation within one session."""

        entry = self._entries.get(session_id)
        if entry is None or raw_prompt_tokens <= 0:
            return raw_prompt_tokens, None
        # The newest response event in the canonical history decides when it
        # matches: every replica sees the same order, and it survives restarts
        # and Redis expiry. Otherwise runtime metadata may still hold a matching
        # observation, for example when the event had no room for the field.
        calibration = next(
            (
                candidate
                for candidate in (
                    _recorded_prompt_token_calibration(entry.events),
                    entry.context_metadata.get("prompt_token_calibration"),
                )
                if isinstance(candidate, dict)
                and candidate.get("provider_id") == provider_id
                and candidate.get("model") == model
                and candidate.get("estimator_identity") == estimator_identity
            ),
            None,
        )
        if calibration is None:
            return raw_prompt_tokens, None
        ratio = calibration.get("applied_ratio")
        if not isinstance(ratio, int | float) or ratio <= 0:
            return raw_prompt_tokens, None
        calibrated = max(1, math.ceil(raw_prompt_tokens * float(ratio)))
        return calibrated, dict(calibration)

    def update_prompt_token_calibration(
        self,
        session_id: str,
        *,
        provider_id: str | None,
        model: str,
        estimator_identity: str,
        raw_prompt_tokens: int,
        actual_prompt_tokens: int,
        source_request_id: str,
    ) -> dict[str, Any] | None:
        """Replace session calibration with one correlated provider observation."""

        entry = self._entries.get(session_id)
        if entry is None or raw_prompt_tokens <= 0 or actual_prompt_tokens <= 0:
            return None
        observed_ratio = actual_prompt_tokens / raw_prompt_tokens
        calibration = {
            "provider_id": provider_id,
            "model": model,
            "estimator_identity": estimator_identity,
            "observed_ratio": observed_ratio,
            "applied_ratio": max(1.0, observed_ratio),
            "raw_prompt_tokens": raw_prompt_tokens,
            "actual_prompt_tokens": actual_prompt_tokens,
            "source_request_id": source_request_id,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        entry.context_metadata["prompt_token_calibration"] = calibration
        return dict(calibration)

    def update_last_generation_performance(
        self, session_id: str, performance: dict[str, Any] | None
    ) -> None:
        """Replace the latest local or hosted generation observation for a session."""

        entry = self._entries.get(session_id)
        if entry is None:
            return
        if performance is None:
            entry.last_generation_performance = None
            return
        entry.last_generation_performance = GenerationPerformanceSnapshot.model_validate(
            performance
        ).model_dump(mode="json")

    def get_last_generation_performance(self, session_id: str) -> dict[str, Any] | None:
        entry = self.get_entry(session_id)
        if entry is None or entry.last_generation_performance is None:
            return None
        return dict(entry.last_generation_performance)

    def update_tool_runtime_info(self, session_id: str, info: dict[str, Any] | None) -> None:
        """Store the latest tool-exposure runtime metadata for a session."""

        entry = self._entries.get(session_id)
        if entry is None:
            return
        entry.last_tool_runtime_info = dict(info or {})
        if info and isinstance(info.get("inference_target"), dict):
            entry.inference_target = dict(info["inference_target"])

    def get_inference_target(self, session_id: str) -> dict[str, Any]:
        entry = self.get_entry(session_id)
        return dict(entry.inference_target) if entry else {}

    def get_tool_runtime_info(self, session_id: str) -> dict[str, Any] | None:
        """Return the latest tool-exposure runtime metadata for a session."""

        entry = self.get_entry(session_id)
        if entry is None or not entry.last_tool_runtime_info:
            return None
        return dict(entry.last_tool_runtime_info)

    async def reset_step_tool_state(self, session_id: str) -> bool:
        """Reset transient tool exposure at a reused workflow-step boundary."""

        entry = self.get_entry(session_id)
        if entry is None:
            return False
        entry.last_tool_runtime_info.clear()
        entry.activated_skill_ids.clear()
        entry.activated_skill_tool_ids_by_skill.clear()
        entry.activated_skill_tool_ids.clear()
        entry.discovered_tool_handles.clear()
        entry.skill_tool_classifications.clear()
        entry.classified_inventory.clear()
        entry.touched_at = monotonic()
        await self._redis_set(entry)
        return True

    def get_activated_skill_tool_ids(self, session_id: str) -> set[str]:
        entry = self.get_entry(session_id)
        if entry is None:
            return set()
        return set(entry.activated_skill_tool_ids)

    def get_activated_skill_ids(self, session_id: str) -> set[str]:
        entry = self.get_entry(session_id)
        if entry is None:
            return set()
        return set(entry.activated_skill_ids)

    def get_loaded_skill_ids(self, session_id: str) -> set[str]:
        entry = self.get_entry(session_id)
        if entry is None:
            return set()
        return set(entry.loaded_skill_ids)

    def get_loaded_skill_context_hash(self, session_id: str, skill_id: str) -> str | None:
        entry = self.get_entry(session_id)
        if entry is None:
            return None
        return entry.loaded_skill_context_hashes.get(skill_id)

    def get_loaded_skill_snapshots(self, session_id: str) -> dict[str, dict[str, Any]]:
        entry = self.get_entry(session_id)
        if entry is None:
            return {}
        return {
            skill_id: dict(snapshot) for skill_id, snapshot in entry.loaded_skill_snapshots.items()
        }

    def get_discovered_tool_ids(self, session_id: str) -> set[str]:
        """Return stable tool ids discovered by ``search_tools`` in this session."""

        entry = self.get_entry(session_id)
        if entry is None:
            return set()
        return set(entry.discovered_tool_handles)

    def get_discovered_tool_handles(self, session_id: str) -> dict[str, dict[str, Any]]:
        """Return serialized discovered tool handles for this session."""

        entry = self.get_entry(session_id)
        if entry is None:
            return {}
        return {
            tool_id: _serialize_discovered_tool_handle(handle)
            for tool_id, handle in entry.discovered_tool_handles.items()
        }

    def store_discovered_tool_handles(
        self,
        session_id: str,
        handles: list[dict[str, Any]],
        *,
        discovered_at: str | None = None,
    ) -> set[str]:
        """Store real handles returned by ``search_tools`` in L1 session state."""

        entry = self.get_entry(session_id)
        if entry is None:
            return set()
        stored: set[str] = set()
        for raw_handle in handles:
            handle = _discovered_tool_handle_from_raw(raw_handle)
            if handle is None:
                continue
            existing = entry.discovered_tool_handles.get(handle.tool_id)
            if handle.discovered_at is None:
                handle.discovered_at = existing.discovered_at if existing else discovered_at
            if handle.last_used_at is None and existing is not None:
                handle.last_used_at = existing.last_used_at
            entry.discovered_tool_handles[handle.tool_id] = handle
            stored.add(handle.tool_id)
        if stored:
            entry.touched_at = monotonic()
        return stored

    def note_discovered_tool_used(
        self,
        session_id: str,
        tool_id: str,
        *,
        used_at: str | None = None,
    ) -> bool:
        """Update last-used metadata for a previously discovered tool handle."""

        entry = self.get_entry(session_id)
        if entry is None:
            return False
        handle = entry.discovered_tool_handles.get(tool_id)
        if handle is None:
            return False
        handle.last_used_at = used_at
        entry.touched_at = monotonic()
        return True

    def activate_skill_tools(self, session_id: str, skill_id: str, tool_ids: set[str]) -> None:
        entry = self.get_entry(session_id)
        if entry is None:
            return
        if skill_id and tool_ids:
            entry.activated_skill_ids.add(skill_id)
            entry.activated_skill_tool_ids_by_skill[skill_id] = set(tool_ids)
        elif skill_id:
            entry.activated_skill_ids.discard(skill_id)
            entry.activated_skill_tool_ids_by_skill.pop(skill_id, None)
        self._rebuild_activated_skill_tool_union(entry)

    def store_loaded_skill_snapshot(
        self,
        session_id: str,
        skill_id: str,
        snapshot: dict[str, Any],
    ) -> None:
        entry = self.get_entry(session_id)
        if entry is None or not skill_id:
            return
        entry.loaded_skill_ids.add(skill_id)
        snapshot = dict(snapshot)
        if "description" in snapshot:
            snapshot["description"] = redact_runtime_evidence(snapshot["description"])
        entry.loaded_skill_snapshots[skill_id] = snapshot
        content_hash = snapshot.get("content_hash")
        if isinstance(content_hash, str):
            entry.loaded_skill_context_hashes[skill_id] = content_hash
        entry.touched_at = monotonic()

    def get_skill_tool_classification(self, session_id: str, cache_key: str) -> list[str] | None:
        entry = self.get_entry(session_id)
        if entry is None:
            return None
        cached = entry.skill_tool_classifications.get(cache_key)
        return list(cached) if cached is not None else None

    def set_skill_tool_classification(
        self, session_id: str, cache_key: str, tool_ids: list[str]
    ) -> None:
        entry = self.get_entry(session_id)
        if entry is None:
            return
        entry.skill_tool_classifications[cache_key] = list(tool_ids)

    def get_classified_inventory(
        self, session_id: str, inventory_fingerprint: str
    ) -> list[Any] | None:
        """Return cached classified inventory if present for the fingerprint."""

        entry = self.get_entry(session_id)
        if entry is None:
            return None
        cached = entry.classified_inventory.get(inventory_fingerprint)
        return list(cached) if cached is not None else None

    def set_classified_inventory(
        self, session_id: str, inventory_fingerprint: str, classified: list[Any]
    ) -> None:
        """Memoize a classified inventory for this session and fingerprint."""

        entry = self.get_entry(session_id)
        if entry is None:
            return
        # Keep only the latest fingerprint to bound memo size — a changed
        # inventory or tool contract makes older fingerprints stale anyway.
        entry.classified_inventory = {inventory_fingerprint: list(classified)}

    def invalidate_classified_inventory(self, session_id: str) -> None:
        """Drop any cached classification results for this session."""

        entry = self.get_entry(session_id)
        if entry is None:
            return
        entry.classified_inventory.clear()

    def get_projection_decisions(self, session_id: str) -> dict[str, list[dict[str, Any]]]:
        """Return a defensive copy of decisions reconstructed from Intaris events."""
        entry = self.get_entry(session_id)
        if entry is None:
            return {}
        return {
            call_id: [dict(decision) for decision in decisions]
            for call_id, decisions in entry.projection_decisions.items()
        }

    def note_context_reserve_clamp(self, session_id: str) -> bool:
        """Return ``True`` the first time a session clamps output reserve."""

        entry = self.get_entry(session_id)
        if entry is None or entry.context_reserve_clamp_warned:
            return False
        entry.context_reserve_clamp_warned = True
        return True

    def set_model_override(
        self,
        session_id: str,
        model: str | None,
        provider_id: str | None = None,
    ) -> None:
        """Set per-session model override (from /model command)."""
        entry = self._entries.get(session_id)
        if entry is not None:
            entry.model_override = model
            entry.model_override_provider_id = provider_id if model is not None else None

    def get_model_override(self, session_id: str) -> str | None:
        """Get per-session model override, or ``None`` for default."""
        entry = self._entries.get(session_id)
        return entry.model_override if entry is not None else None

    def get_model_override_provider_id(self, session_id: str) -> str | None:
        """Get per-session model override provider id, or ``None`` when unpinned."""
        entry = self._entries.get(session_id)
        return entry.model_override_provider_id if entry is not None else None

    def set_reasoning_effort_override(self, session_id: str, effort: str | None) -> None:
        """Set per-session reasoning effort override (from /thinking command)."""
        entry = self._entries.get(session_id)
        if entry is not None:
            entry.reasoning_effort_override = effort

    def get_reasoning_effort_override(self, session_id: str) -> str | None:
        """Get per-session reasoning effort override, or ``None`` for default."""
        entry = self._entries.get(session_id)
        return entry.reasoning_effort_override if entry is not None else None

    def set_fast_mode_override(self, session_id: str, enabled: bool | None) -> None:
        """Set per-session fast-mode override (from /fast command)."""
        entry = self._entries.get(session_id)
        if entry is not None:
            entry.fast_mode_override = enabled

    def get_fast_mode_override(self, session_id: str) -> bool | None:
        """Get per-session fast-mode override, or ``None`` for configured default."""
        entry = self._entries.get(session_id)
        return entry.fast_mode_override if entry is not None else None

    def get_compaction_summary(self, session_id: str) -> str | None:
        """Get the cached compaction summary for a session."""

        entry = self.get_entry(session_id)
        return None if entry is None else entry.last_compaction_summary

    def get_prefix_entries(self, session_id: str) -> list[ImmutablePrefixEntry]:
        """Return the current immutable prefix constituents for a session."""

        entry = self.get_entry(session_id)
        if entry is None:
            return []
        return list(sort_prefix_entries(entry.prefix_entries))

    def get_project_contexts(self, session_id: str) -> list[ProjectContextEntry]:
        """Return frozen project contexts for the session in stable load order."""

        entry = self.get_entry(session_id)
        if entry is None:
            return []
        return sorted(
            entry.project_contexts.values(), key=lambda item: (item.seq, item.project_root)
        )

    def visible_project_contexts(
        self, session_id: str, *, turn_id: str | None
    ) -> list[ProjectContextEntry]:
        """Return loaded project contexts whose instructions the model can still see.

        Visibility follows ``project_exposure_view``. Content discovered in
        the current turn also counts: preamble assembly delivers it at the
        turn start unless it is already visible, and a mid-turn discovery is
        queued as an exposure notice after the tool batch; current-turn notices
        are never projected. A reference is visible only while the full copy
        it points to is visible and older than it. Discovery
        state alone never counts as exposure.
        """

        entry = self.get_entry(session_id)
        if entry is None:
            return []
        memo_key = (
            entry.last_compaction_seq,
            entry.last_event_seq,
            len(entry.events),
            entry.projection_revision,
        )
        if entry.project_exposure_memo is None or entry.project_exposure_memo[0] != memo_key:
            entry.project_exposure_memo = (
                memo_key,
                project_exposure_view(entry.events, entry.projection_decisions),
            )
        view = entry.project_exposure_memo[1]

        def exposure(item: ProjectContextEntry) -> int | None:
            if view.pending_redelivery(item, turn_id):
                return item.seq
            return view.delivered.get(item.content or "")

        visible: list[ProjectContextEntry] = []
        for item in self.get_project_contexts(session_id):
            if item.status != PROJECT_CONTEXT_STATUS_LOADED or not item.content:
                continue
            seq = exposure(item)
            if seq is None:
                continue
            if item.exposure_kind == PROJECT_EXPOSURE_REFERENCE:
                base = entry.project_contexts.get(item.base_root or "")
                base_seq = (
                    exposure(base)
                    if base is not None and base.exposure_kind == PROJECT_EXPOSURE_FULL
                    else None
                )
                if base_seq is None or base_seq > seq:
                    continue
            visible.append(item)
        return visible

    def get_project_metadata_contexts(self, session_id: str) -> list[ProjectMetadataEntry]:
        """Return frozen DB project metadata contexts in stable load order."""

        entry = self.get_entry(session_id)
        if entry is None:
            return []
        return sorted(
            entry.project_metadata_contexts.values(), key=lambda item: (item.seq, item.project_id)
        )

    def get_project_metadata_context(
        self, session_id: str, project_id: str | None
    ) -> ProjectMetadataEntry | None:
        """Return one frozen DB project metadata context by project id."""

        if not isinstance(project_id, str) or not project_id.strip():
            return None
        entry = self.get_entry(session_id)
        if entry is None:
            return None
        return entry.project_metadata_contexts.get(project_id)

    async def store_project_metadata_context(
        self,
        session_id: str,
        project_metadata: ProjectMetadataEntry,
        *,
        replace: bool = False,
    ) -> ProjectMetadataEntry:
        """Persist one DB project metadata context in cache state.

        The first loaded context per project is frozen; ``replace`` installs a
        newer rendering after the caller recorded its durable event.
        """

        if (
            not isinstance(project_metadata.project_id, str)
            or not project_metadata.project_id.strip()
        ):
            raise ValueError("project_id is required")
        entry = self.get_entry(session_id)
        if entry is None:
            raise KeyError(f"Unknown session cache entry: {session_id}")
        normalized_context = ProjectMetadataEntry(
            project_id=project_metadata.project_id,
            project_name=project_metadata.project_name,
            project_root=normalize_project_path(project_metadata.project_root),
            source_id=project_metadata.source_id,
            content=project_metadata.content,
            content_hash=project_metadata.content_hash,
            working_directory=normalize_project_path(project_metadata.working_directory),
            seq=int(project_metadata.seq or 0),
        )
        async with entry.lock:
            existing = entry.project_metadata_contexts.get(project_metadata.project_id)
            if existing is None or existing.seq <= 0 or replace:
                if replace and existing is not None:
                    normalized_context.seq = max(normalized_context.seq, existing.seq)
                entry.project_metadata_contexts[project_metadata.project_id] = normalized_context
            entry.touched_at = monotonic()
        await self._redis_set(entry)
        return entry.project_metadata_contexts[project_metadata.project_id]

    def get_project_context(
        self, session_id: str, project_root: str | None
    ) -> ProjectContextEntry | None:
        """Return one frozen project context by canonical project root."""

        normalized = normalize_project_path(project_root)
        if normalized is None:
            return None
        entry = self.get_entry(session_id)
        if entry is None:
            return None
        return entry.project_contexts.get(normalized)

    async def store_project_context(
        self,
        session_id: str,
        project_context: ProjectContextEntry,
        *,
        replace: bool = False,
    ) -> ProjectContextEntry:
        """Persist one frozen project context in cache state.

        A loaded context stays frozen unless ``replace`` re-exposes a root
        whose instructions are no longer visible.
        """

        normalized_root = normalize_project_path(project_context.project_root)
        if normalized_root is None:
            raise ValueError("project_root is required")
        entry = self.get_entry(session_id)
        if entry is None:
            raise KeyError(f"Unknown session cache entry: {session_id}")
        normalized_context = ProjectContextEntry(
            project_root=normalized_root,
            status=project_context.status,
            source_path=normalize_project_path(project_context.source_path),
            content=project_context.content,
            content_hash=project_context.content_hash,
            working_directory=normalize_project_path(project_context.working_directory),
            seq=int(project_context.seq or 0),
            repo_identity=project_context.repo_identity,
            instructions_hash=project_context.instructions_hash,
            exposure_kind=project_context.exposure_kind,
            base_root=normalize_project_path(project_context.base_root),
            turn_id=project_context.turn_id,
        )
        async with entry.lock:
            existing = entry.project_contexts.get(normalized_root)
            if existing is None or replace:
                entry.project_contexts[normalized_root] = normalized_context
            elif existing.status != PROJECT_CONTEXT_STATUS_LOADED:
                normalized_context.seq = existing.seq or normalized_context.seq
                entry.project_contexts[normalized_root] = normalized_context
            entry.touched_at = monotonic()
        await self._redis_set(entry)
        return entry.project_contexts[normalized_root]

    def needs_prefix_repair(self, session_id: str) -> bool:
        """Return whether the cache knows the session is missing a prefix snapshot."""

        entry = self.get_entry(session_id)
        return bool(entry and entry.prefix_repair_needed)

    def get_last_repair_attempt_at(self, session_id: str) -> float | None:
        """Return the monotonic timestamp of the last repair attempt, if any."""

        entry = self.get_entry(session_id)
        return None if entry is None else entry.last_repair_attempt_at

    async def note_repair_attempt(self, session_id: str) -> None:
        """Record that a repair attempt was made for this session."""

        entry = self.get_entry(session_id)
        if entry is None:
            return
        async with entry.lock:
            entry.last_repair_attempt_at = monotonic()
            entry.touched_at = monotonic()
        await self._redis_set(entry)

    async def store_prefix_snapshot(
        self,
        session_id: str,
        entries: list[ImmutablePrefixEntry],
        *,
        snapshot_seq: int,
        snapshot_source: str,
        memory_policy_fingerprint: str | None = None,
        memory_policy_mode: str | None = None,
    ) -> None:
        """Persist the active immutable-prefix snapshot in the cache."""

        entry = self.get_entry(session_id)
        if entry is None:
            return
        async with entry.lock:
            entry.prefix_entries = sort_prefix_entries(list(entries))
            entry.context_snapshot_seq = snapshot_seq
            entry.context_snapshot_source = snapshot_source
            entry.memory_policy_fingerprint = memory_policy_fingerprint
            entry.memory_policy_mode = memory_policy_mode
            entry.prefix_repair_needed = False
            compaction_summary = entry.last_compaction_summary
            for prefix_entry in entry.prefix_entries:
                if prefix_entry.source == "compaction_summary":
                    compaction_summary = prefix_entry.content
                    break
            entry.last_compaction_summary = compaction_summary
            entry.touched_at = monotonic()
        await self._redis_set(entry)

    async def mark_prefix_repair_needed(self, session_id: str) -> None:
        """Mark a session as requiring prefix repair on the next turn."""

        entry = self.get_entry(session_id)
        if entry is None:
            return
        async with entry.lock:
            entry.prefix_repair_needed = True
            entry.touched_at = monotonic()
        await self._redis_set(entry)

    def get_events_since_compaction(
        self, session_id: str, types: list[str] | None = None
    ) -> list[CachedEvent]:
        """Return buffered events after the latest compaction.

        The returned list may be a memoized reference shared with later calls.
        Callers must treat it as read-only and never mutate it in place.
        """

        entry = self.get_entry(session_id)
        if entry is None:
            return []
        types_key = tuple(types) if types is not None else None
        memo_key = (
            entry.last_compaction_seq,
            entry.last_event_seq,
            len(entry.events),
            types_key,
        )
        memoized = entry.events_since_compaction_memo.get(memo_key)
        if memoized is not None:
            return memoized
        events: list[CachedEvent] = entry.events
        if types is not None:
            allowed = set(types)
            events = [event for event in events if event.type in allowed]
        else:
            events = list(events)
        entry.events_since_compaction_memo = {memo_key: events}
        return events

    def find_tool_event_seqs(self, session_id: str, call_id: str, kind: str) -> list[int]:
        """Locate a current-session tool event and, for calls, its native input carrier.

        Returns the ``kind`` event sequence first. For ``tool_call`` a second
        sequence names the event whose native provider envelope holds the exact
        input when that is another event of the same response. Content is never
        returned; readers verify ownership before reading the events.
        """

        primary: int | None = None
        carrier: int | None = None
        for event in self.get_events_since_compaction(session_id):
            data = event.data if isinstance(event.data, dict) else {}
            if event.type == kind and data.get("call_id") == call_id:
                primary = event.seq
            if kind == "tool_call" and carrier is None and native_tool_input(data, call_id):
                carrier = event.seq
        if primary is None:
            return []
        return [primary] if carrier is None or carrier == primary else [primary, carrier]

    def get_context_snapshot(self, session_id: str) -> CanonicalContextSnapshot:
        """Capture a complete generation without yielding to invalidation.

        Canonical cache mutations and this synchronous copy run on the event
        loop. Consumers retain the detached snapshot across awaits rather than
        holding a cache lock across model/provider I/O.
        """
        entry = self.get_entry(session_id)
        if entry is None or not entry.initialized or entry.canonical_stale:
            raise CanonicalHistoryUnavailable("Canonical context is stale; retry the turn")
        return self._context_snapshot(entry)

    @staticmethod
    def _context_snapshot(entry: CachedSessionState) -> CanonicalContextSnapshot:
        require_completed_history_copy(
            [event.data for event in entry.events if event.type == "lifecycle"]
        )
        started = monotonic()
        snapshot = CanonicalContextSnapshot(
            events=deepcopy(entry.events),
            prefix_entries=deepcopy(entry.prefix_entries),
            last_compaction_summary=entry.last_compaction_summary,
            last_event_seq=entry.last_event_seq,
            last_compaction_seq=entry.last_compaction_seq,
            projection_revision=entry.projection_revision,
            projection_decisions=deepcopy(entry.projection_decisions),
            available_prompt_tokens=entry.available_prompt_tokens,
        )
        # No serialization or recursive sizing on this event-loop critical path.
        with contextlib.suppress(Exception):
            CONTEXT_SNAPSHOT_COPY_SECONDS.observe(monotonic() - started)
            CONTEXT_SNAPSHOT_ITEMS.observe(len(entry.events) + len(entry.prefix_entries))
        return snapshot

    def record_assembled_history(
        self,
        session_id: str,
        events: list[Any],
        *,
        estimator_identity: str | None = None,
    ) -> None:
        """Log when the reconstructed history shrinks without a compaction.

        Detects the "same session, wildly different prompt" symptom: a drop of
        more than half the events or bytes, or a forward jump of the first
        seq, while ``last_compaction_seq`` did not move. Diagnostic only; the
        fail-closed rules in ``_read_complete_stream`` are the guard.
        """

        entry = self.get_entry(session_id)
        if entry is None:
            return
        seqs = [seq for event in events if isinstance((seq := getattr(event, "seq", None)), int)]
        content_bytes = 0
        for event in events:
            data = getattr(event, "data", None)
            if isinstance(data, dict):
                for value in data.values():
                    if isinstance(value, str):
                        content_bytes += len(value)
        digest = AssembledHistoryDigest(
            event_count=len(events),
            first_seq=min(seqs) if seqs else 0,
            last_seq=max(seqs) if seqs else 0,
            content_bytes=content_bytes,
            compaction_seq=entry.last_compaction_seq,
            projection_revision=entry.projection_revision,
            estimator_identity=estimator_identity,
            controller_id=os.getenv("COGNIS_CONTROLLER_ID"),
        )
        previous = entry.last_assembled_history
        entry.last_assembled_history = digest
        if previous is None or previous.compaction_seq != digest.compaction_seq:
            return
        shrunk = (
            (previous.event_count > 0 and digest.event_count < previous.event_count / 2)
            or (previous.content_bytes > 0 and digest.content_bytes < previous.content_bytes / 2)
            or (previous.first_seq > 0 and digest.first_seq > previous.first_seq)
        )
        if not shrunk:
            return
        HISTORY_SHRINK_TOTAL.inc()
        logger.warning(
            "cache: assembled history shrank without a compaction",
            extra={
                "extra_data": {
                    "session_id": session_id,
                    "intaris_session_id": entry.intaris_session_id,
                    "previous": asdict(previous),
                    "current": asdict(digest),
                    "cached_event_count": len(entry.events),
                    "last_event_seq": entry.last_event_seq,
                    "canonical_stale": entry.canonical_stale,
                }
            },
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _ensure_entry(self, session: SessionModel) -> CachedSessionState:
        expected_intaris_session_id = session.intaris_session_id or session.session_id
        async with self._entries_lock:
            entry = self._entries.get(session.session_id)
            if entry is not None:
                CACHE_HITS.inc()
                entry.intaris_session_id = expected_intaris_session_id
                entry.touched_at = monotonic()
                return entry
            CACHE_MISSES.inc()
            hydration_task = self._hydration_tasks.get(session.session_id)
            if hydration_task is None:
                hydration_task = asyncio.create_task(self._hydrate_entry(session))
                self._hydration_tasks[session.session_id] = hydration_task

                def discard_hydration(completed: asyncio.Task[CachedSessionState]) -> None:
                    if self._hydration_tasks.get(session.session_id) is completed:
                        self._hydration_tasks.pop(session.session_id, None)

                hydration_task.add_done_callback(discard_hydration)

        return await asyncio.shield(hydration_task)

    async def _hydrate_entry(self, session: SessionModel) -> CachedSessionState:
        expected_intaris_session_id = session.intaris_session_id or session.session_id
        redis_entry = await self._redis_get(session.session_id)
        async with self._entries_lock:
            entry = self._entries.get(session.session_id)
            if entry is not None:
                entry.touched_at = monotonic()
                return entry
            await self._evict_oldest_unlocked()
            if (
                redis_entry is not None
                and redis_entry.intaris_session_id == expected_intaris_session_id
            ):
                entry = redis_entry
                logger.debug(
                    "cache: hydrated from Redis L2",
                    extra={
                        "extra_data": {
                            "session_id": session.session_id,
                            "event_count": len(entry.events),
                            "initialized": entry.initialized,
                            "prefix_entry_count": len(entry.prefix_entries),
                            "context_snapshot_seq": entry.context_snapshot_seq,
                        }
                    },
                )
            else:
                entry = CachedSessionState(
                    session_id=session.session_id,
                    intaris_session_id=expected_intaris_session_id,
                )
                logger.debug(
                    "cache: entry created",
                    extra={
                        "extra_data": {
                            "session_id": session.session_id,
                            "intaris_session_id": entry.intaris_session_id,
                        }
                    },
                )
            self._entries[session.session_id] = entry
            CACHE_SIZE.set(len(self._entries))
            entry.touched_at = monotonic()
            return entry

    async def _cold_load(self, entry: CachedSessionState, session: SessionModel) -> None:
        del session
        # A brand-new session reads as an empty 200 page. A 404 on the event
        # stream while the session itself resolves is not evidence of an empty
        # history (tenant mismatch, disabled event store); ``_read_complete_stream``
        # fails closed on it instead of initialising an empty view.
        event_read = await self._read_complete_stream(entry, after_seq=0, reason="cold_load")
        self._replace_from_intaris_events(entry, event_read.events)
        entry.initialized = True

    async def _read_complete_stream(
        self,
        entry: CachedSessionState,
        *,
        after_seq: int,
        reason: str,
    ) -> EventReadResult:
        """Read every page after ``after_seq`` or raise without touching the entry.

        Partial success is never published: a missing-stream fallback, a page
        cap, a non-advancing cursor, or any page failure marks the entry
        ``canonical_stale`` and raises :class:`CanonicalHistoryUnavailable`, so
        assembly fails closed rather than running on truncated history.
        """

        try:
            return await read_complete_history(
                self.guardrails,
                entry.intaris_session_id,
                after_seq=after_seq,
                max_pages=_MAX_EVENT_PAGES,
            )
        except Exception:
            entry.canonical_stale = True
            logger.warning(
                "cache: canonical history unavailable; failing closed",
                extra={
                    "extra_data": {
                        "session_id": entry.session_id,
                        "intaris_session_id": entry.intaris_session_id,
                        "after_seq": after_seq,
                        "reason": reason,
                        "initialized": entry.initialized,
                    }
                },
                exc_info=True,
            )
            raise

    def _replace_from_intaris_events(
        self, entry: CachedSessionState, raw_events: list[dict[str, Any]]
    ) -> None:
        """Replace event-derived cache state from a full Intaris stream read."""

        frozen_project_contexts = dict(entry.project_contexts)
        frozen_project_metadata_contexts = dict(entry.project_metadata_contexts)
        entry.events = []
        entry.projection_revision += 1
        entry.event_seqs.clear()
        entry.events_since_compaction_memo.clear()
        entry.last_event_seq = 0
        entry.last_compaction_seq = 0
        entry.last_compaction_summary = None
        entry.prefix_entries = []
        entry.context_snapshot_seq = 0
        entry.context_snapshot_source = None
        entry.memory_policy_fingerprint = None
        entry.memory_policy_mode = None
        entry.prefix_repair_needed = False
        entry.memory_aliases = MemoryAliasState()
        entry.discovered_tool_handles = {}
        entry.project_contexts = {}
        entry.project_metadata_contexts = {}
        self._apply_intaris_events(entry, raw_events)
        for project_root, project_context in frozen_project_contexts.items():
            current = entry.project_contexts.get(project_root)
            if current is None or project_context.seq >= current.seq:
                entry.project_contexts[project_root] = project_context
        for project_id, project_metadata in frozen_project_metadata_contexts.items():
            metadata_current = entry.project_metadata_contexts.get(project_id)
            if metadata_current is None or project_metadata.seq >= metadata_current.seq:
                entry.project_metadata_contexts[project_id] = project_metadata
        self._rebuild_prefix_from_raw_events(entry, raw_events)

    def _apply_intaris_events(
        self, entry: CachedSessionState, raw_events: list[dict[str, Any]]
    ) -> None:
        # Seq dedup: after a gap-deferred append the warm refresh re-fetches
        # events that are already cached (see append_recorded_events). Skip
        # them so the backfill only inserts the missing seqs.
        existing_seqs = entry.event_seqs
        appended_out_of_order = False
        for raw_event in sorted(raw_events, key=lambda item: int(item.get("seq", 0))):
            seq = int(raw_event.get("seq", 0))
            if seq in existing_seqs:
                entry.last_event_seq = max(entry.last_event_seq, seq)
                continue
            cached_event = CachedEvent(
                seq=seq,
                type=str(raw_event.get("type", "")),
                data=dict(raw_event.get("data", {})),
                source=raw_event.get("source"),
                ts=raw_event.get("ts"),
            )
            previous_tail_seq = entry.events[-1].seq if entry.events else 0
            previous_length = len(entry.events)
            self._apply_cached_event(entry, cached_event)
            if len(entry.events) > previous_length and seq < previous_tail_seq:
                appended_out_of_order = True
            existing_seqs.add(seq)
        if appended_out_of_order:
            entry.events.sort(key=lambda item: item.seq)
        entry.initialized = True

    def _rebuild_prefix_from_cached_events(
        self,
        entry: CachedSessionState,
        cached_events: list[CachedEvent],
    ) -> None:
        latest_snapshot = max(
            (item for item in cached_events if item.type == "context_snapshot"),
            key=lambda item: item.seq,
            default=None,
        )
        if latest_snapshot is None:
            return

        latest_loaded_skill_seq: dict[str, int] = {}
        event_by_seq = {event.seq: event for event in cached_events}
        for event in cached_events:
            loaded_skill_id = self._loaded_skill_id_from_event(event)
            if loaded_skill_id is not None:
                latest_loaded_skill_seq[loaded_skill_id] = max(
                    latest_loaded_skill_seq.get(loaded_skill_id, 0),
                    event.seq,
                )

        existing_by_seq = {item.seq: item for item in entry.prefix_entries}
        for event in cached_events:
            if event.type in {"system_message", "developer_message"}:
                data = event.data
                content = data.get("content")
                source = data.get("source")
                role = data.get("role")
                if isinstance(content, str) and isinstance(source, str) and isinstance(role, str):
                    existing_by_seq[event.seq] = ImmutablePrefixEntry(
                        role=role,
                        source=source,
                        content=content,
                        seq=event.seq,
                    )

        snapshot_data = latest_snapshot.data
        snapshot_extras = snapshot_data.get("extras", {})
        if not isinstance(snapshot_extras, dict):
            snapshot_extras = {}
        rebuilt_entries: list[ImmutablePrefixEntry] = []
        for item in snapshot_data.get("entries", []):
            if not isinstance(item, dict):
                continue
            seq = int(item.get("seq", 0))
            referenced_event = event_by_seq.get(seq)
            loaded_skill_id = (
                self._loaded_skill_id_from_event(referenced_event)
                if referenced_event is not None
                else None
            )
            if loaded_skill_id is not None and latest_loaded_skill_seq.get(loaded_skill_id) != seq:
                continue
            prefix_entry = existing_by_seq.get(seq)
            if prefix_entry is not None:
                rebuilt_entries.append(prefix_entry)

        entry.prefix_entries = sort_prefix_entries(rebuilt_entries)
        entry.context_snapshot_seq = latest_snapshot.seq
        snapshot_source = snapshot_data.get("source")
        entry.context_snapshot_source = (
            snapshot_source if isinstance(snapshot_source, str) else None
        )
        fingerprint = snapshot_extras.get("memory_policy_fingerprint")
        entry.memory_policy_fingerprint = fingerprint if isinstance(fingerprint, str) else None
        mode = snapshot_extras.get("memory_mode")
        entry.memory_policy_mode = mode if isinstance(mode, str) else None
        entry.prefix_repair_needed = False
        compaction_summary = entry.last_compaction_summary
        for prefix_entry in entry.prefix_entries:
            if prefix_entry.source == "compaction_summary":
                compaction_summary = prefix_entry.content
                break
        entry.last_compaction_summary = compaction_summary

    def _rebuild_prefix_from_raw_events(
        self,
        entry: CachedSessionState,
        raw_events: list[dict[str, Any]],
    ) -> None:
        raw_event_type_counts = collections.Counter(
            str(raw_event.get("type") or "") for raw_event in raw_events
        )
        latest_snapshot: dict[str, Any] | None = None
        for raw_event in raw_events:
            if raw_event.get("type") != "context_snapshot":
                continue
            if latest_snapshot is None or int(raw_event.get("seq", 0)) >= int(
                latest_snapshot.get("seq", 0)
            ):
                latest_snapshot = raw_event

        if latest_snapshot is None:
            entry.prefix_entries = []
            entry.context_snapshot_seq = 0
            entry.context_snapshot_source = None
            entry.prefix_repair_needed = any(
                str(raw_event.get("type") or "")
                in {"system_message", "developer_message", "user_message", "assistant_message"}
                for raw_event in raw_events
            )
            if entry.prefix_repair_needed:
                logger.warning(
                    "cache: no Intaris context snapshot found while rebuilding immutable prefix",
                    extra={
                        "extra_data": {
                            "session_id": entry.session_id,
                            "intaris_session_id": entry.intaris_session_id,
                            "raw_event_count": len(raw_events),
                            "event_type_counts": dict(raw_event_type_counts),
                        }
                    },
                )
            return

        latest_loaded_skill_seq: dict[str, int] = {}
        seq_to_message: dict[int, dict[str, Any]] = {}
        for raw_event in raw_events:
            if raw_event.get("type") not in {"system_message", "developer_message"}:
                continue
            seq = int(raw_event.get("seq", 0))
            seq_to_message[seq] = raw_event
            data = raw_event.get("data", {})
            if not isinstance(data, dict):
                continue
            if raw_event.get("type") == "developer_message" and data.get("kind") == "loaded_skill":
                skill_id = data.get("skill_id")
                if isinstance(skill_id, str) and skill_id.strip():
                    latest_loaded_skill_seq[skill_id] = max(
                        latest_loaded_skill_seq.get(skill_id, 0),
                        seq,
                    )

        snapshot_data = latest_snapshot.get("data", {})
        snapshot_extras = snapshot_data.get("extras", {})
        if not isinstance(snapshot_extras, dict):
            snapshot_extras = {}
        rebuilt_entries: list[ImmutablePrefixEntry] = []
        missing_refs: list[int] = []
        for item in snapshot_data.get("entries", []):
            if not isinstance(item, dict):
                continue
            seq = int(item.get("seq", 0))
            message = seq_to_message.get(seq)
            if message is None:
                missing_refs.append(seq)
                continue
            data = message.get("data", {})
            if (
                isinstance(data, dict)
                and message.get("type") == "developer_message"
                and data.get("kind") == "loaded_skill"
            ):
                skill_id = data.get("skill_id")
                if (
                    isinstance(skill_id, str)
                    and skill_id.strip()
                    and latest_loaded_skill_seq.get(skill_id) != seq
                ):
                    continue
            content = data.get("content")
            source = data.get("source") or item.get("source")
            role = data.get("role") or item.get("role")
            if (
                not isinstance(content, str)
                or not isinstance(source, str)
                or not isinstance(role, str)
            ):
                continue
            rebuilt_entries.append(
                ImmutablePrefixEntry(role=role, source=source, content=content, seq=seq)
            )

        entry.prefix_entries = sort_prefix_entries(rebuilt_entries)
        entry.context_snapshot_seq = int(latest_snapshot.get("seq", 0))
        snapshot_source = snapshot_data.get("source")
        entry.context_snapshot_source = (
            snapshot_source if isinstance(snapshot_source, str) else None
        )
        fingerprint = snapshot_extras.get("memory_policy_fingerprint")
        entry.memory_policy_fingerprint = fingerprint if isinstance(fingerprint, str) else None
        mode = snapshot_extras.get("memory_mode")
        entry.memory_policy_mode = mode if isinstance(mode, str) else None
        entry.prefix_repair_needed = False
        compaction_summary = entry.last_compaction_summary
        for prefix_entry in entry.prefix_entries:
            if prefix_entry.source == "compaction_summary":
                compaction_summary = prefix_entry.content
                break
        entry.last_compaction_summary = compaction_summary
        if missing_refs:
            logger.warning(
                "cache: Intaris context snapshot references missing prefix messages",
                extra={
                    "extra_data": {
                        "session_id": entry.session_id,
                        "intaris_session_id": entry.intaris_session_id,
                        "context_snapshot_seq": entry.context_snapshot_seq,
                        "context_snapshot_source": entry.context_snapshot_source,
                        "snapshot_entry_count": len(snapshot_data.get("entries", [])),
                        "rebuilt_entry_count": len(entry.prefix_entries),
                        "missing_ref_count": len(missing_refs),
                        "missing_ref_sample": missing_refs[:10],
                        "available_prefix_message_count": len(seq_to_message),
                        "raw_event_count": len(raw_events),
                        "event_type_counts": dict(raw_event_type_counts),
                    }
                },
            )
        elif not entry.prefix_entries:
            logger.warning(
                "cache: Intaris context snapshot rebuilt zero immutable prefix entries",
                extra={
                    "extra_data": {
                        "session_id": entry.session_id,
                        "intaris_session_id": entry.intaris_session_id,
                        "context_snapshot_seq": entry.context_snapshot_seq,
                        "context_snapshot_source": entry.context_snapshot_source,
                        "snapshot_entry_count": len(snapshot_data.get("entries", [])),
                        "available_prefix_message_count": len(seq_to_message),
                        "raw_event_count": len(raw_events),
                        "event_type_counts": dict(raw_event_type_counts),
                    }
                },
            )

    def _apply_cached_event(self, entry: CachedSessionState, event: CachedEvent) -> None:
        entry.event_seqs.add(event.seq)
        alias_delta = event.data.get(MEMORY_ALIASES_METADATA)
        if alias_delta is not None and not entry.memory_aliases.apply(alias_delta):
            logger.warning(
                "session_cache: rejected invalid memory alias metadata",
                extra={
                    "extra_data": {
                        "session_id": entry.session_id,
                        "event_seq": event.seq,
                        "event_type": event.type,
                    }
                },
            )
        if event.type == "lifecycle" and event.data.get("event") == "context_projection":
            raw_decisions = event.data.get("decisions")
            if isinstance(raw_decisions, list):
                if event.data.get("compaction_tail") is True:
                    from cognis.core.compaction.projection import (
                        carried_event_sequence_map,
                        remap_projection_event_decisions,
                    )

                    # Legacy rotations copied sequence-local rules verbatim.
                    raw_decisions = remap_projection_event_decisions(
                        raw_decisions,
                        carried_event_sequence_map(
                            entry.events, event.data.get("source_session_id")
                        ),
                    )
                for raw_decision in raw_decisions:
                    if not isinstance(raw_decision, dict):
                        continue
                    call_id = raw_decision.get("call_id")
                    operation = raw_decision.get("operation")
                    version = raw_decision.get("rendering_policy_version")
                    parameters = raw_decision.get("parameters", {})
                    event_seq = raw_decision.get("event_seq")
                    if (
                        isinstance(operation, str)
                        and operation in EVENT_SCOPED_OPERATIONS
                        and isinstance(event_seq, int)
                        and not isinstance(event_seq, bool)
                        and event_seq > 0
                    ):
                        call_id = f"event:{event_seq}"
                        parameters = {"event_seq": event_seq}
                    allowed_parameter_keys = (
                        {
                            "compact_result": (
                                {"recovery_kind"}
                                if version == NO_COPY_RESULT_RENDERING_VERSION
                                else set()
                            ),
                            "compact_attachment": set(),
                            "clear_arguments": {"threshold"},
                            "compact_delegation_result": set(),
                            "omit_event": {"event_seq"},
                            OMIT_PRIOR_THINKING: {"event_seq"},
                            "omit_tool_group": set(),
                        }.get(operation)
                        if isinstance(operation, str)
                        else None
                    )
                    parameters_are_bounded_numeric = (
                        isinstance(parameters, dict)
                        and set(parameters) == allowed_parameter_keys
                        and all(
                            isinstance(value, int) and not isinstance(value, bool) and value > 0
                            for value in parameters.values()
                        )
                    )
                    if (
                        not isinstance(call_id, str)
                        or not call_id
                        or len(call_id) > 256
                        or not isinstance(operation, str)
                        or operation
                        not in {
                            "compact_result",
                            "compact_attachment",
                            "clear_arguments",
                            "compact_delegation_result",
                            "omit_event",
                            OMIT_PRIOR_THINKING,
                            "omit_tool_group",
                        }
                        or not isinstance(version, int)
                        or isinstance(version, bool)
                        or version
                        not in (
                            (
                                1,
                                COMPACT_RESULT_RENDERING_POLICY_VERSION,
                                NO_COPY_RESULT_RENDERING_VERSION,
                            )
                            if operation == "compact_result"
                            else (1, COMPACT_ATTACHMENT_RENDERING_POLICY_VERSION)
                            if operation == "compact_attachment"
                            else (1,)
                        )
                        or not parameters_are_bounded_numeric
                        or (
                            "recovery_kind" in parameters
                            and parameters["recovery_kind"] not in RECOVERY_KINDS
                        )
                        or len(json.encode(parameters)) > 512
                    ):
                        continue
                    decision = {
                        "operation": operation,
                        "rendering_policy_version": version,
                        "parameters": dict(parameters),
                    }
                    existing_decisions = entry.projection_decisions.setdefault(call_id, [])
                    if decision not in existing_decisions:
                        existing_decisions.append(decision)
        loaded_skill_id = self._loaded_skill_id_from_event(event)
        if loaded_skill_id is not None:
            if event.data.get("append_only_loaded_skill_version") != 1:
                # Preserve the rendering of legacy records without deleting new
                # canonical instruction notices that have already been exposed.
                superseded_event_seqs = {
                    existing.seq
                    for existing in entry.events
                    if self._loaded_skill_id_from_event(existing) == loaded_skill_id
                    and existing.data.get("append_only_loaded_skill_version") != 1
                }
                entry.events = [
                    existing
                    for existing in entry.events
                    if existing.seq not in superseded_event_seqs
                ]
                entry.events_since_compaction_memo.clear()
                if superseded_event_seqs:
                    entry.projection_revision += 1
                    entry.prefix_entries = [
                        item
                        for item in entry.prefix_entries
                        if item.seq not in superseded_event_seqs
                    ]
            self._apply_loaded_skill_event(entry, event, loaded_skill_id)
        if is_retry_admission_notice(event):
            # Notices are not immutable prompt-prefix entries. Retain their
            # durable lineage for admission checks on warm append and replay.
            if event.seq > entry.last_compaction_seq:
                entry.events.append(event)
            entry.last_event_seq = max(entry.last_event_seq, event.seq)
            entry.events_since_compaction_memo.clear()
            return
        if event.type in PREFIX_EVENT_TYPES:
            project_metadata = project_metadata_from_event_data(event.data, seq=event.seq)
            if project_metadata is not None:
                existing_metadata = entry.project_metadata_contexts.get(project_metadata.project_id)
                # Latest durable event wins so refreshed project instructions
                # survive replay; unsequenced warm entries are always replaced.
                if (
                    existing_metadata is None
                    or existing_metadata.seq <= 0
                    or project_metadata.seq >= existing_metadata.seq
                ):
                    entry.project_metadata_contexts[project_metadata.project_id] = project_metadata
            project_context = project_context_from_event_data(event.data, seq=event.seq)
            if project_context is not None and _project_base_available(entry, project_context):
                existing = entry.project_contexts.get(project_context.project_root)
                # A later loaded event re-exposed the root; older sessions have
                # at most one loaded event per root.
                if (
                    existing is None
                    or existing.status != PROJECT_CONTEXT_STATUS_LOADED
                    or existing.seq <= 0
                    or project_context.status == PROJECT_CONTEXT_STATUS_LOADED
                ):
                    entry.project_contexts[project_context.project_root] = project_context
            if (
                event.type == "developer_message"
                and event.data.get("context_injection") is True
                and event.data.get("replayable") is True
                and event.data.get("visibility") == "agent_context"
                and event.seq > entry.last_compaction_seq
            ):
                entry.events.append(event)
            entry.last_event_seq = max(entry.last_event_seq, event.seq)
            entry.events_since_compaction_memo.clear()
            return
        if event.type == "compaction_summary":
            summary = event.data.get("summary")
            entry.last_compaction_summary = summary if isinstance(summary, str) else None
            entry.last_compaction_seq = event.seq
            entry.events = [existing for existing in entry.events if existing.seq > event.seq]
            entry.projection_decisions.clear()
            entry.projection_revision += 1
            entry.events_since_compaction_memo.clear()
        elif event.type == "tool_discovery" or (
            event.type == "lifecycle" and event.data.get("event") == "tool_discovery"
        ):
            raw_handles = event.data.get("handles")
            if isinstance(raw_handles, list):
                for raw_handle in raw_handles:
                    if not isinstance(raw_handle, dict):
                        continue
                    handle = _discovered_tool_handle_from_raw(raw_handle)
                    if handle is None:
                        continue
                    if handle.discovered_at is None:
                        handle.discovered_at = event.ts
                    existing_handle = entry.discovered_tool_handles.get(handle.tool_id)
                    if handle.last_used_at is None and existing_handle is not None:
                        handle.last_used_at = existing_handle.last_used_at
                    entry.discovered_tool_handles[handle.tool_id] = handle
            if event.seq > entry.last_compaction_seq:
                entry.events.append(event)
        elif event.type == "tool_result":
            tool_id = event.data.get("tool_id")
            if (
                isinstance(tool_id, str)
                and not bool(event.data.get("is_error"))
                and tool_id in entry.discovered_tool_handles
            ):
                entry.discovered_tool_handles[tool_id].last_used_at = event.ts
            if event.seq > entry.last_compaction_seq:
                entry.events.append(event)
        elif event.seq > entry.last_compaction_seq:
            entry.events.append(event)
        entry.last_event_seq = max(entry.last_event_seq, event.seq)
        entry.events_since_compaction_memo.clear()

    @staticmethod
    def _loaded_skill_id_from_event(event: CachedEvent) -> str | None:
        data = event.data
        if not (
            (event.type == "developer_message" and data.get("kind") == "loaded_skill")
            or (event.type == "lifecycle" and data.get("event") == "loaded_skill_snapshot")
        ):
            return None
        skill_id = data.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id.strip():
            return None
        return skill_id

    def _apply_loaded_skill_event(
        self,
        entry: CachedSessionState,
        event: CachedEvent,
        skill_id: str,
    ) -> None:
        data = event.data
        if not skill_id:
            return
        entry.loaded_skill_ids.add(skill_id)
        content_hash = data.get("content_hash")
        if isinstance(content_hash, str):
            entry.loaded_skill_context_hashes[skill_id] = content_hash
        snapshot = {
            key: data.get(key)
            for key in (
                "skill_id",
                "skill_name",
                "name",
                "description",
                "version_id",
                "version_number",
                "content_hash",
                "contract_version",
            )
        }
        name = snapshot.pop("name") or snapshot.get("skill_name")
        snapshot.pop("skill_name", None)
        snapshot["name"] = name
        if snapshot.get("contract_version") is None and snapshot.get("name") == "daily-brief":
            from cognis.core.daily_brief_contract import daily_brief_contract_version

            legacy_content = data.get("content")
            inferred = daily_brief_contract_version(
                name="daily-brief",
                prompt_templates={
                    "legacy_loaded_skill": (
                        legacy_content if isinstance(legacy_content, str) else ""
                    )
                },
            )
            # Metadata-free loaded_skill events predate the v13 activation
            # contract. Preserve v12 rather than silently upgrading them.
            snapshot["contract_version"] = inferred or 12
        if "description" in snapshot:
            snapshot["description"] = redact_runtime_evidence(snapshot["description"])
        entry.loaded_skill_snapshots[skill_id] = snapshot
        raw_tool_ids = data.get("activated_tool_ids")
        if isinstance(raw_tool_ids, list):
            tool_ids = {item for item in raw_tool_ids if isinstance(item, str) and item.strip()}
            if tool_ids:
                entry.activated_skill_ids.add(skill_id)
                entry.activated_skill_tool_ids_by_skill[skill_id] = tool_ids
            else:
                entry.activated_skill_ids.discard(skill_id)
                entry.activated_skill_tool_ids_by_skill.pop(skill_id, None)
            self._rebuild_activated_skill_tool_union(entry)

    @staticmethod
    def _rebuild_activated_skill_tool_union(entry: CachedSessionState) -> None:
        entry.activated_skill_tool_ids = {
            tool_id
            for tool_ids in entry.activated_skill_tool_ids_by_skill.values()
            for tool_id in tool_ids
        }

    def resource_memory_summary(self) -> dict[str, Any]:
        """Estimate selected retained roots on the owner event loop, opt-in only.

        Groups deduplicate internally, not across groups. Estimates are not
        additive RSS. No mutation, I/O, cache touch or retained snapshot occurs.
        """
        from cognis.core.resource_attribution import measure_owned_objects

        groups = {
            "events": ("events", "event_seqs", "events_since_compaction_memo"),
            "prefixes": ("prefix_entries", "last_compaction_summary"),
            "skills": ("loaded_skill_snapshots",),
            "inventory": ("classified_inventory", "discovered_tool_handles"),
            "runtime": ("context_metadata", "last_tool_runtime_info", "inference_target"),
        }
        return {
            "sessions": len(self._entries),
            "groups": {
                group: measure_owned_objects(
                    getattr(entry, field) for entry in self._entries.values() for field in fields
                )
                for group, fields in groups.items()
            },
        }

    async def resource_owner_accounting(self) -> dict[str, Any]:
        """Measure fixed application roots in bounded owner-loop slices.

        Only numeric sampling cursors survive this invocation. No entry is
        touched, hydrated, copied, serialized or evicted. Each slice releases
        graph references before yielding; cancellation belongs to the capture.
        Roots may change between slices and shared roots are non-additive.
        """
        from itertools import chain, islice

        from cognis.core.resource_attribution import measure_owned_objects

        started = monotonic()
        fields = (
            "events",
            "event_seqs",
            "events_since_compaction_memo",
            "prefix_entries",
            "last_compaction_summary",
            "loaded_skill_snapshots",
            "classified_inventory",
            "discovered_tool_handles",
            "context_metadata",
            "last_tool_runtime_info",
            "inference_target",
            "project_contexts",
            "memory_aliases",
            "skill_tool_classifications",
            "projection_decisions",
            "project_metadata_contexts",
        )
        total_sessions = len(self._entries)
        start_session = self._resource_session_cursor % max(1, total_sessions)
        start_field = self._resource_field_cursor % len(fields)
        selected = list(
            islice(
                chain(islice(self._entries, start_session, None), self._entries),
                min(64, total_sessions),
            )
        )
        counts = {
            name: {
                "estimated_bytes": 0,
                "visited_objects": 0,
                "shallow_only_objects": 0,
                "roots_measured": 0,
                "roots_truncated": 0,
                "roots_complete": 0,
                "container_items_observed": 0,
                "largest_root_items": 0,
                "largest_root_estimated_bytes": 0,
            }
            for name in fields
        }
        work = largest_slice = 0.0
        slice_started = monotonic()
        cache_roots = {
            "active_thinking": measure_owned_objects(
                (self._active_thinking,), max_nodes=2000, budget_seconds=0.002
            )
        }
        work = largest_slice = monotonic() - slice_started
        await asyncio.sleep(0)
        missing: set[int] = set()
        reason = None
        visited: dict[int, int] = {}
        complete: dict[int, int] = {}
        observed_identities: dict[int, int] = {}
        replacement_seen = False
        root_visits = 0
        for offset in range(len(selected) * len(fields)):
            if work >= 0.100 or monotonic() - started >= 5:
                reason = "work" if work >= 0.100 else "wall"
                break
            position = start_field + offset
            index, field_index = divmod(position, len(fields))
            index %= len(selected)
            name = fields[field_index]
            # Advance before yielding, including when the capture is cancelled.
            next_session, next_field = divmod(position + 1, len(fields))
            self._resource_session_cursor = (start_session + next_session) % max(1, total_sessions)
            self._resource_field_cursor = next_field
            slice_started = monotonic()
            entry = self._entries.get(selected[index])
            if entry is None:
                missing.add(index)
                continue
            identity = id(entry)
            replacement_seen |= observed_identities.setdefault(index, identity) != identity
            root = getattr(entry, name)
            items = len(root) if type(root) in (dict, list, tuple, set, frozenset) else 0
            measured = measure_owned_objects((root,), max_nodes=2000, budget_seconds=0.002)
            root = None
            entry = None
            row = counts[name]
            for key in ("estimated_bytes", "visited_objects", "shallow_only_objects"):
                row[key] += int(measured[key])
            row["roots_measured"] += 1
            row["roots_truncated"] += int(measured["truncated"])
            row["container_items_observed"] += items
            row["largest_root_items"] = max(row["largest_root_items"], items)
            row["largest_root_estimated_bytes"] = max(
                row["largest_root_estimated_bytes"], int(measured["estimated_bytes"])
            )
            root_visits += 1
            visited[index] = visited.get(index, 0) + 1
            if not measured["truncated"] and not measured["shallow_only_objects"]:
                complete[index] = complete.get(index, 0) + 1
                row["roots_complete"] += 1
            elapsed = monotonic() - slice_started
            work += elapsed
            largest_slice = max(largest_slice, elapsed)
            await asyncio.sleep(0)
        population_changed = (
            replacement_seen
            or len(self._entries) != total_sessions
            or any(key not in self._entries for key in selected)
            or any(
                id(self._entries.get(selected[index])) != identity
                for index, identity in observed_identities.items()
            )
        )
        return {
            "sessions": len(self._entries),
            "cache_counts": {
                "active_thinking": len(self._active_thinking),
                "hydration_tasks": len(self._hydration_tasks),
                "eviction_tasks": len(self._local_eviction_tasks),
                "conversation_owners": len(self._conversation_owner_by_id),
            },
            "accounting": {
                "schema_version": 2,
                "kind": "non_additive_reachable_estimates",
                "truncated_roots_are_lower_bounds": True,
                "fields": counts,
                "cache_roots": cache_roots,
                "selected_sessions": len(selected),
                "visited_sessions": len(visited),
                "fully_measured_sessions": sum(n == len(fields) for n in complete.values()),
                "root_visits": root_visits,
                "expected_root_visits": len(selected) * len(fields),
                "selection_start": start_session,
                "field_start": start_field,
                "population_changed": population_changed,
                "coverage_complete": (
                    not population_changed
                    and len(selected) == total_sessions
                    and sum(n == len(fields) for n in complete.values()) == total_sessions
                    and all(
                        not row["truncated"] and not row["shallow_only_objects"]
                        for row in cache_roots.values()
                    )
                ),
                "unselected_sessions": max(0, len(self._entries) - len(selected)),
                "missing_sessions": len(missing),
                "work_seconds": work,
                "wall_seconds": monotonic() - started,
                "largest_slice_seconds": largest_slice,
                "slice_budget_seconds": 0.002,
                "stopped_reason": reason,
            },
        }

    async def resize(self, max_entries: int) -> None:
        """Apply a new L1 bound and evict unlocked excess entries immediately."""

        async with self._entries_lock:
            self.max_entries = max(1, int(max_entries))
            while len(self._entries) > self.max_entries:
                if not self._evict_one_unlocked():
                    break

    async def mark_all_prefix_repairs_needed(self) -> None:
        """Schedule immutable-prefix regeneration for cached sessions."""

        async with self._entries_lock:
            session_ids = list(self._entries)
        for session_id in session_ids:
            await self.mark_prefix_repair_needed(session_id)

    async def _evict_oldest_unlocked(self) -> None:
        while self.max_entries > 0 and len(self._entries) >= self.max_entries:
            if not self._evict_one_unlocked():
                return

    def _evict_one_unlocked(self) -> bool:
        eviction_candidates = [entry for entry in self._entries.values() if not entry.lock.locked()]
        if not eviction_candidates:
            return False
        oldest_entry = min(eviction_candidates, key=lambda entry: entry.touched_at)
        self._entries.pop(oldest_entry.session_id, None)
        CACHE_EVICTIONS.inc()
        CACHE_SIZE.set(len(self._entries))
        return True


def _context_usage(entry: CachedSessionState) -> dict[str, Any] | None:
    """Build the context usage reported to clients from one cache entry."""

    if entry.max_context_tokens <= 0:
        return None
    effective_prompt_budget = entry.available_prompt_tokens
    if effective_prompt_budget <= 0:
        effective_prompt_budget = max(
            0, entry.max_context_tokens - entry.effective_reserve_output_tokens
        )
    return {
        # Lets clients tell which session a conversation-scoped overlay measured.
        "session_id": entry.session_id,
        "runtime_metadata_revision": entry.runtime_metadata_revision,
        "prompt_tokens": entry.last_prompt_tokens,
        "max_context_tokens": entry.max_context_tokens,
        "max_input_tokens": entry.max_input_tokens,
        "available_prompt_tokens": effective_prompt_budget,
        "percentage": round(entry.last_prompt_tokens / entry.max_context_tokens * 100, 1),
        "model": entry.context_model,
        "provider_id": entry.context_provider_id,
        "reasoning_effort": entry.context_metadata.get(
            "reasoning_effort", entry.reasoning_effort_override
        ),
        "agent_id": entry.context_metadata.get("agent_id"),
        "agent_profile_id": entry.context_metadata.get("agent_profile_id"),
        "requested_agent_profile_id": entry.context_metadata.get("requested_agent_profile_id"),
        "agent_profile_source": entry.context_metadata.get("agent_profile_source"),
        "agent_profile_synthetic": entry.context_metadata.get("agent_profile_synthetic"),
        "reserve_output_tokens": entry.reserve_output_tokens,
        "effective_reserve_output_tokens": entry.effective_reserve_output_tokens,
        "reserve_output_tokens_clamped": (
            entry.reserve_output_tokens != entry.effective_reserve_output_tokens
        ),
        "effective_prompt_budget": effective_prompt_budget,
        "context_projection_policy": (
            ContextProjectionPolicy.from_budget(effective_prompt_budget).as_metadata()
            if effective_prompt_budget > 0
            else None
        ),
        "turn_id": entry.context_metadata.get("turn_id"),
        "runtime_selection_revision": entry.context_metadata.get("runtime_selection_revision"),
        "measured_at": entry.context_metadata.get("measured_at"),
        "measurement_source": entry.context_metadata.get("measurement_source"),
        "raw_prompt_tokens": entry.context_metadata.get("raw_prompt_tokens"),
        "estimator_identity": entry.context_metadata.get("estimator_identity"),
        "prompt_token_calibration": entry.context_metadata.get("applied_prompt_token_calibration"),
        "last_llm_usage": dict(entry.last_llm_usage),
        "prompt_cache": _prompt_cache_usage(entry),
        "last_projection": entry.context_metadata.get("last_projection"),
        "projection_recoveries": entry.context_metadata.get("projection_recoveries"),
    }


def _prompt_cache_usage(entry: CachedSessionState) -> dict[str, Any] | None:
    explicit = entry.context_metadata.get("explicit_prompt_cache")
    if explicit is None:
        return None
    observation = entry.context_metadata.get(PROMPT_CACHE_METADATA_KEY)
    status = prompt_cache_status(
        observation if isinstance(observation, dict) else None,
        last_response_at=last_model_response_at(entry.events),
        explicit_cache=bool(explicit),
    )
    status["keepalive_active"] = bool(entry.context_metadata.get("prompt_cache_keepalive_turn_id"))
    return status


def _apply_runtime_payload(entry: CachedSessionState, payload: dict[str, Any]) -> None:
    """Load the shared runtime diagnostics written by ``_redis_set_runtime_metadata``."""

    entry.last_prompt_tokens = int(payload.get("last_prompt_tokens") or 0)
    entry.max_context_tokens = int(payload.get("max_context_tokens") or 0)
    entry.max_input_tokens = int(payload.get("max_input_tokens") or 0)
    entry.available_prompt_tokens = int(payload.get("available_prompt_tokens") or 0)
    entry.context_model = str(payload.get("context_model") or "")
    entry.context_provider_id = payload.get("context_provider_id")
    entry.reserve_output_tokens = int(payload.get("reserve_output_tokens") or 0)
    entry.effective_reserve_output_tokens = int(payload.get("effective_reserve_output_tokens") or 0)
    entry.last_llm_usage = {
        str(key): int(value)
        for key, value in (payload.get("last_llm_usage") or {}).items()
        if isinstance(key, str) and isinstance(value, int | float)
    }
    entry.last_generation_performance = (
        dict(payload["last_generation_performance"])
        if isinstance(payload.get("last_generation_performance"), dict)
        else None
    )
    entry.context_metadata = (
        dict(payload["context_metadata"])
        if isinstance(payload.get("context_metadata"), dict)
        else {}
    )
    entry.runtime_metadata_revision = int(payload.get("revision") or 0)
    entry.inference_target = dict(payload.get("inference_target") or {})
