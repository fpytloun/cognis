"""Forked internal child sessions that share their source's prompt prefix.

A forked child holds an exact copy of its source session's history up to a
sequence number. Its requests render the source's prefix byte for byte, so
the provider reads the source's prompt cache; everything the child adds
follows that prefix. The only persisted identity is ``fork_origin`` in the
child's delegation metadata; the copy boundary is derived from the child's own
canonical history.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from cognis.core.message_markers import PROJECTION_EVENT_SEQS
from cognis.models.agent import AgentDefinition
from cognis.models.session import ConversationModel, SessionModel

FORK_ORIGIN_KEY = "fork_origin"
# Content-free field on tool-call events: the model target that emitted the call.
TOOL_CALL_SERVED_BY = "served_by"


class InternalExecutionFence(Protocol):
    """Ownership guard a caller passes to ``AgentLoop.run_internal_child_session``.

    The caller owns admission, the lease, cancellation and durable recovery
    state; the agent loop only consults it. ``HookExecutionFence`` is the
    reference implementation.
    """

    cancel_event: asyncio.Event

    async def assert_current(self, session: Any = None) -> None:
        """Raise when the caller no longer owns this execution."""

    async def checkpoint(self, phase: str, **metadata: Any) -> None:
        """Assert ownership at a named turn phase."""

    async def load_recovery_state(self) -> dict[str, Any]:
        """Return transient-retry and continuation counters saved for this execution."""

    async def save_recovery_state(self, state: dict[str, Any]) -> None:
        """Persist transient-retry and continuation counters."""

    async def recover_tool_dispatch(self) -> None:
        """Settle tool calls dispatched by an interrupted attempt before inference."""

    async def capture_assistant_event(
        self, *, session_id: str, intaris_session_id: str, seq: int, turn_id: str | None
    ) -> None:
        """Remember where a partial response was persisted; never its text."""

    async def record_tool_dispatch(
        self, *, session_id: str, turn_id: str, descriptors: list[dict[str, Any]]
    ) -> None:
        """Record calls before they reach an executor."""

    async def complete_tool_dispatch(
        self, *, session_id: str, turn_id: str, call_ids: list[str]
    ) -> None:
        """Mark recorded calls settled."""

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
        """Bind a recorded call to the executor that received it."""


@dataclass(frozen=True, slots=True)
class ForkOrigin:
    """Source prefix a forked child shares: one session's history through one seq."""

    source_session_id: str
    source_intaris_session_id: str
    through_seq: int

    def as_metadata(self) -> dict[str, Any]:
        """Return the JSON form stored in the child's delegation metadata."""
        return asdict(self)


def fork_origin(session: Any) -> ForkOrigin | None:
    """Decode a controller-written fork origin; malformed metadata fails visibly."""
    metadata = getattr(session, "delegation_metadata", None)
    raw = metadata.get(FORK_ORIGIN_KEY) if isinstance(metadata, Mapping) else None
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("Malformed fork origin")
    source_session_id = raw.get("source_session_id")
    source_intaris_session_id = raw.get("source_intaris_session_id")
    through_seq = raw.get("through_seq")
    if (
        not isinstance(source_session_id, str)
        or not isinstance(source_intaris_session_id, str)
        or not isinstance(through_seq, int)
        or isinstance(through_seq, bool)
    ):
        raise ValueError("Malformed fork origin")
    return ForkOrigin(source_session_id, source_intaris_session_id, through_seq)


@dataclass(frozen=True, slots=True)
class ServedTarget:
    """Concrete inference target that answered a model response."""

    model: str
    provider_id: str
    reasoning_effort: str | None


def boundary_served_target(
    events: Iterable[Mapping[str, Any]], through_seq: int
) -> ServedTarget | None:
    """Return the target of the last model response at or before the fork boundary.

    Assistant events carry it in ``runtime`` and tool-call events in
    ``served_by``, so a tool-only response counts. Tool-call events recorded
    before ``served_by`` existed carry none and are skipped.
    """
    served: ServedTarget | None = None
    served_seq = -1
    for event in events:
        seq = int(event.get("seq", 0))
        if seq > through_seq or seq < served_seq:
            continue
        data = event.get("data")
        if not isinstance(data, Mapping):
            continue
        if event.get("type") == "assistant_message":
            target = data.get("runtime")
        elif event.get("type") == "tool_call":
            target = data.get(TOOL_CALL_SERVED_BY)
        else:
            continue
        if not isinstance(target, Mapping):
            continue
        model, provider_id = target.get("model"), target.get("provider_id")
        effort = target.get("reasoning_effort")
        if isinstance(model, str) and model and isinstance(provider_id, str) and provider_id:
            served = ServedTarget(model, provider_id, effort if isinstance(effort, str) else None)
            served_seq = seq
    return served


def inference_affinity_kwargs(session: Any) -> dict[str, str]:
    """Name the session whose provider prompt cache a forked child shares.

    Route selection never uses it: the child's own selection is pinned to its
    source's served target. Transports that route by session (Codex) do.
    """
    origin = fork_origin(session)
    return {"cognis_affinity_session_id": origin.source_session_id} if origin else {}


def fork_boundary_seq(session: Any, events: Iterable[Any]) -> int | None:
    """Return a forked child's boundary while its session still holds the copy.

    Everything at or below the boundary is the source's copied history. After
    compaction the rotated session has no copy marker: it no longer shares the
    source's prefix and is cached like any other child session.
    """
    if fork_origin(session) is None:
        return None
    for event in events:
        data = getattr(event, "data", None)
        if (
            getattr(event, "type", None) == "lifecycle"
            and isinstance(data, Mapping)
            and data.get("event") == "history_copy_completed"
            and data.get("history_copy_id") == session.session_id
        ):
            return int(event.seq)
    return None


def source_prefix_end(
    messages: list[dict[str, Any]], *, boundary_seq: int, prefix_index: int | None
) -> int:
    """Return the message index where a forked child's own content starts.

    Messages rendered from copied events carry their event sequences; the
    immutable prefix and preamble before them belong to the source as well.
    """
    end = prefix_index + 1 if prefix_index is not None else 0
    for index, message in enumerate(messages):
        seqs = message.get(PROJECTION_EVENT_SEQS)
        if seqs and min(int(seq) for seq in seqs) <= boundary_seq:
            end = max(end, index + 1)
    return end


async def provision_forked_child(
    *,
    session_manager: Any,
    providers: Any,
    session_cache: Any,
    source_session: SessionModel,
    conversation: ConversationModel,
    agent: AgentDefinition,
    session_id: str,
    mode: str,
    task_description: str,
    intention: str,
    delegation_metadata: dict[str, Any],
    through_seq: int | None = None,
) -> SessionModel:
    """Reserve a forked child and copy its source history through ``through_seq``.

    Idempotent per ``session_id``: an existing reservation keeps its recorded
    origin and selection, and the copy's append keys reproduce the same events.
    Without ``through_seq`` the child forks at the source's current Intaris head.
    The child's own selection is pinned to the concrete model and provider that
    served the source's last response at the boundary, so context assembly and
    dispatch use the same target the source's cache lives on; the source's
    later overrides and route binding are never read or written. Before any
    response it keeps the source's overrides. ``conversation`` is the source
    conversation.
    """
    from cognis.core.canonical_history import (
        CanonicalHistoryUnavailable,
        read_complete_history,
    )
    from cognis.core.session_fork import clone_session_history
    from cognis.store.queries import get_session_row

    if source_session.parent_session_id is not None:
        raise ValueError("Only top-level conversation sessions can be forked")
    if conversation.conversation_id != source_session.conversation_id:
        raise ValueError("Fork source conversation mismatch")
    async with session_manager.session_factory() as db:
        existing = await get_session_row(db, session_id)
    origin = fork_origin(existing) if existing is not None else None
    source_intaris_id = (
        origin.source_intaris_session_id
        if origin is not None
        else source_session.intaris_session_id or source_session.session_id
    )
    try:
        source_read = await read_complete_history(providers.guardrails, source_intaris_id)
    except Exception as exc:
        raise CanonicalHistoryUnavailable("Could not read complete fork source history") from exc
    source_events = sorted(source_read.events, key=lambda event: int(event.get("seq", 0)))
    if origin is None:
        origin = ForkOrigin(
            source_session.session_id,
            source_intaris_id,
            through_seq if through_seq is not None else int(source_read.last_seq),
        )
    served = boundary_served_target(source_events, origin.through_seq)
    child: SessionModel = await session_manager.create_child_session(
        source_session,
        mode=mode,
        task_description=task_description,
        intention=intention,
        agent_id=source_session.agent_id,
        effective_agent_id=source_session.agent_id,
        agent_profile_id=source_session.agent_profile_id,
        session_id=session_id,
        delegation_metadata={**delegation_metadata, FORK_ORIGIN_KEY: origin.as_metadata()},
        parent_agent=agent,
        model_override=served.model if served else source_session.model_override,
        model_override_provider_id=(
            served.provider_id if served else source_session.model_override_provider_id
        ),
        reasoning_effort_override=(
            served.reasoning_effort if served else source_session.reasoning_effort_override
        ),
        fast_mode_override=source_session.fast_mode_override,
    )
    await clone_session_history(
        providers=providers,
        source_events=source_events,
        target_session=child,
        through_seq=origin.through_seq,
    )
    # The copy is durable in Intaris; let the canonical cold path rebuild it.
    await session_cache.invalidate_canonical(child.session_id)
    return child
