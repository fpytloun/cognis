"""Model-facing context projection over rich session history.

The durable transcript stays complete for audit and UI. Before a model request,
Cognis applies one rule (see ``docs/guide/context-management.md``): when the
prompt reaches ``PROJECTION_TRIGGER_FRACTION`` of the available prompt budget, the
oldest tool evidence is replaced by recoverable placeholders until the prompt
is back at the target of the current phase. If that cannot bring the prompt
below the trigger, the caller compacts the session.

Projections are pure functions of the transcript. Their call-scoped results are
persisted as ``context_projection`` decisions and replayed by
``apply_projection_decisions``, so a projected prefix stays byte-identical across
turns, replicas and cache reloads.

A turn-start projection also leaves out the native thinking of every turn before
the new user message: it rewrites the prefix anyway, and thinking after a
rewritten point fails Anthropic's prefix check. The decision is anchored to that
user event and covers everything recorded before it, so the oldest blocks go
first and the kept run of thinking never has a gap.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from cognis import json_codec as json
from cognis.core.message_markers import (
    ANCHOR_NAMES,
    AUDIT_METADATA,
    AUDIT_SOURCE,
    PRESENTATION_REFERENCE,
    PRESENTATION_REFERENCE_TEXT,
    PRESENTATION_SOURCE,
    PROJECT_CONTEXT,
    PROJECTED_COMPACTED,
    PROJECTION_EVENT_SEQS,
    PROTECTED_TOOL_OUTPUT,
    RECOVERY_CALL_ID,
    SOURCE_CALL_ID,
    TOKEN_ESTIMATE,
    TOOL_ATTACHMENT_CONTEXT,
    TOOL_CALL_ID,
    TOOL_NAME,
    TURN_BOUNDARY,
)
from cognis.core.project_context import PROJECT_CONTEXT_EXPOSURE_SOURCE, instruction_body
from cognis.core.tool_output_presentation import (
    build_recovery_hint,
)
from cognis.core.tool_output_presentation import (
    lazy_artifact_refs as build_lazy_artifact_refs,
)
from cognis.core.tool_output_recovery import (
    COMPACT_RESULT_RENDERING_POLICY_VERSION,
    NO_COPY_RESULT_RENDERING_VERSION,
    RECOVERY_KINDS,
    format_no_copy_placeholder,
    no_copy_recovery_kind,
)
from cognis.core.tool_result_context import COMPACT_ATTACHMENT_RENDERING_POLICY_VERSION
from cognis.providers.llm.anthropic.thinking_replay import THINKING_TYPES
from cognis.providers.llm.per_message_effort import REASONING_EFFORT_SETTING

# ── Policy constants (the only place they are defined) ───────────────────────

# A prompt at or above this share of the available prompt budget is projected.
PROJECTION_TRIGGER_FRACTION = 0.85
# Turn-start and cold turn-start projections aim for this share.
CROSS_TURN_TARGET_FRACTION = 0.25
# Projections between model requests of one turn aim for this share. It is kept
# higher than the cross-turn target because mid-turn evidence may still be
# needed for the current task; lower it once measured recovery stays low.
WITHIN_TURN_TARGET_FRACTION = 0.35
# A triggered projection is exhausted when it leaves the prompt above
# target + PROJECTION_EXHAUSTION_WEIGHT x (trigger - target); the turn compacts instead.
# 0.75 is three quarters of the way to the trigger: 72.5% within a turn, 70% at
# turn start. It prefers projection over compaction.
PROJECTION_EXHAUSTION_WEIGHT = 0.75
# The newest tool results stay verbatim: at least the newest
# PROTECTED_RECENT_TOOL_RESULTS_MIN, then further newest results while they fit
# in PROTECTED_RECENT_TOKENS_FRACTION of the budget, up to
# PROTECTED_RECENT_TOOL_RESULTS in total.
PROTECTED_RECENT_TOOL_RESULTS = 10
PROTECTED_RECENT_TOOL_RESULTS_MIN = 3
PROTECTED_RECENT_TOKENS_FRACTION = 0.18
# A single new tool result is truncated at ingestion (stored in full, with a
# recovery reference) above this share of the budget, within the bounds below.
# Characters per token is a deliberately conservative conversion.
TOOL_RESULT_INGESTION_FRACTION = 0.05
_TOOL_RESULT_CHARS_PER_TOKEN = 4
TOOL_RESULT_INGESTION_MIN_CHARS = 8_000
TOOL_RESULT_INGESTION_MAX_CHARS = 50_000
# Tool-call arguments longer than this (characters) are cleared by a projection.
_ARG_CLEAR_THRESHOLD = 6_000
_ARG_STRUCTURED_PREVIEW_CHARS = 500
# A recovery or re-read within this many model requests after a projection counts
# as evidence the projection removed something still needed.
RECOVERY_WINDOW_REQUESTS = 20

ProjectionPhase = Literal["cross_turn", "cold_turn_start", "within_turn"]


def default_token_estimate(text: str) -> int:
    """Cheap heuristic: 1 token ~= 3.5 chars."""

    return max(1, int(len(text) / 3.5))


# ── Placeholder builders ──────────────────────────────────────────────────────


def build_compacted_tool_result_placeholder(
    message: dict[str, Any],
    *,
    rendering_policy_version: int = COMPACT_RESULT_RENDERING_POLICY_VERSION,
) -> str:
    """Build a deterministic placeholder for a compacted tool result."""

    tool_name = str(message.get(TOOL_NAME) or "tool")
    if rendering_policy_version == NO_COPY_RESULT_RENDERING_VERSION:
        return format_no_copy_placeholder(
            tool_name,
            str(message.get("tool_call_id") or "unknown"),
            int(message.get("_compact_result_recovery_kind") or 1),
        )
    recovery_call_id = message.get(RECOVERY_CALL_ID)
    if not isinstance(recovery_call_id, str) or not recovery_call_id.strip():
        recovery_call_id = None
    original_call_id = str(message.get("tool_call_id") or "unknown")
    source_call_id = message.get(SOURCE_CALL_ID)
    if not isinstance(source_call_id, str) or not source_call_id.strip():
        source_call_id = None
    output_size = message.get("_output_size")
    size_note = ""
    if isinstance(output_size, int) and output_size > 0:
        size_label = "Original output size"
        if message.get("_agent_visible_truncated") is True:
            size_label = "Raw output size"
        size_note = f" {size_label}: {int(output_size):,} chars."
    source_note = ""
    if source_call_id is not None and source_call_id not in {original_call_id, recovery_call_id}:
        source_note = f" This helper output was derived from source call_id '{source_call_id}'."
    if recovery_call_id is None:
        producer_note = ""
        if message.get("_producer_truncated") is True:
            producer_note = (
                " Producer returned a truncated preview; this call_id is diagnostic only "
                "because no controller recovery handle is available."
            )
        return (
            "[Tool output omitted from prompt. "
            f"Tool: {tool_name}. Original call_id: {original_call_id}.{size_note}{source_note} "
            f"No saved output handle is available.{producer_note}]"
        )
    anchor_names = message.get(ANCHOR_NAMES)
    if not isinstance(anchor_names, list):
        presentation = message.get("_tool_output_presentation")
        anchor_names = presentation.get("anchors", []) if isinstance(presentation, dict) else []
    anchor_names = [name for name in anchor_names if isinstance(name, str) and name.strip()]
    recovery_hint = build_recovery_hint(
        recovery_call_id,
        anchors_available=message.get("_anchors_available") is True,
        anchor_count=message.get("_anchor_count")
        if isinstance(message.get("_anchor_count"), int)
        else None,
        anchor_names=anchor_names,
        legacy=rendering_policy_version == 1,
    )
    presentation = message.get("_tool_output_presentation")
    lazy_refs = presentation.get("lazy_artifact_refs", []) if isinstance(presentation, dict) else []
    allowed_lazy_refs = set(build_lazy_artifact_refs(recovery_call_id, anchor_names))
    lazy_refs = [
        ref
        for ref in lazy_refs
        if isinstance(ref, str) and ref.strip() and ref in allowed_lazy_refs
    ]
    lazy_note = (
        " Materialize lazy artifacts with artifact_read: " + ", ".join(lazy_refs) + "."
        if lazy_refs
        else ""
    )
    if rendering_policy_version == COMPACT_RESULT_RENDERING_POLICY_VERSION:
        return f"[Tool output omitted from prompt. {recovery_hint}{source_note}{lazy_note}]"
    return (
        "[Tool output omitted from prompt. "
        f"Tool: {tool_name}. Original call_id: {original_call_id}.{size_note}{source_note} "
        f"{recovery_hint}{lazy_note} Only recover if a specific missing detail is needed.]"
    )


def compact_tool_result(
    message: dict[str, Any],
    *,
    rendering_policy_version: int = COMPACT_RESULT_RENDERING_POLICY_VERSION,
    recovery_kind: int | None = None,
) -> dict[str, Any]:
    """Project one result while retaining its rendering version for durable replay.

    Version 3 renders a result without a saved copy; its persisted
    ``recovery_kind`` fixes the placeholder even if tool classification changes.
    """

    updated = {**message}
    if rendering_policy_version == NO_COPY_RESULT_RENDERING_VERSION:
        updated["_compact_result_recovery_kind"] = recovery_kind or no_copy_recovery_kind(
            message.get(TOOL_NAME)
        )
    updated.update(
        {
            "content": build_compacted_tool_result_placeholder(
                updated, rendering_policy_version=rendering_policy_version
            ),
            PROJECTED_COMPACTED: True,
            "_compact_result_rendering_version": rendering_policy_version,
        }
    )
    return updated


def _result_rendering_version(message: dict[str, Any]) -> int | None:
    """Return how an unprojected result can be replaced, or ``None`` when it cannot.

    A saved copy is preferred. Otherwise the recorded session event holds the
    exact model-visible text, and ``read_tool_output`` pages any recorded text
    back in full (a long line continues by column), so a textual result
    replayed from an event qualifies.
    """

    if _has_recovery_handle(message):
        return COMPACT_RESULT_RENDERING_POLICY_VERSION
    if (
        message.get(PROJECTION_EVENT_SEQS)
        and isinstance(message.get("tool_call_id"), str)
        and isinstance(message.get("content"), str)
    ):
        return NO_COPY_RESULT_RENDERING_VERSION
    return None


def compaction_shrinks_tool_result(message: dict[str, Any]) -> bool:
    """Return whether a placeholder would at least halve a textual tool result.

    Rewriting history invalidates the provider prompt cache from that point on,
    so a result is replaced only when the placeholder is materially smaller.
    Small outputs stay verbatim; non-text content keeps the existing behavior.
    """

    # Accepted renderings, including older versions, remain authoritative.
    if message.get(PROJECTED_COMPACTED):
        return False
    content = message.get("content")
    if not isinstance(content, str):
        return True
    version = _result_rendering_version(message) or COMPACT_RESULT_RENDERING_POLICY_VERSION
    placeholder = compact_tool_result(message, rendering_policy_version=version)["content"]
    return len(content) >= 2 * len(placeholder)


def build_compacted_tool_attachment_placeholder(
    message: dict[str, Any],
    *,
    rendering_policy_version: int = COMPACT_ATTACHMENT_RENDERING_POLICY_VERSION,
) -> str:
    """Build a deterministic placeholder for compacted tool attachment context."""

    if rendering_policy_version == COMPACT_ATTACHMENT_RENDERING_POLICY_VERSION:
        artifact_ids = message.get("_tool_attachment_artifact_ids") or []
        refs = ", ".join(
            f"artifact_read(artifact_id={json.dumps(ref)})"
            for ref in artifact_ids
            if isinstance(ref, str) and ref
        )
        recovery = refs or "artifact_read with the attachment's exact artifact_id"
        return (
            "[Tool attachment context cleared from view. Tool attachment context compacted "
            "from prompt; this does not mean the underlying file is unavailable or deleted. "
            f"Use {recovery} to prepare it again if its content matters.]"
        )
    recovery_call_id = message.get(RECOVERY_CALL_ID) or message.get(TOOL_CALL_ID)
    if isinstance(recovery_call_id, str) and recovery_call_id.strip():
        return (
            "[Tool attachment context cleared from view. Tool attachment context compacted from prompt. "
            f"Use read_tool_output(call_id='{recovery_call_id}') or the UI attachment viewer "
            "if the missing attachment content matters.]"
        )
    return "[Tool attachment context cleared from view. Tool attachment context compacted from prompt.]"


def compact_tool_attachment_context(
    message: dict[str, Any],
    *,
    rendering_policy_version: int = COMPACT_ATTACHMENT_RENDERING_POLICY_VERSION,
) -> dict[str, Any]:
    """Keep attachment recovery rendering stable through canonical replay."""
    if message.get(PROJECTED_COMPACTED):
        return dict(message)
    return {
        **message,
        "role": "system",
        "content": build_compacted_tool_attachment_placeholder(
            message, rendering_policy_version=rendering_policy_version
        ),
        PROJECTED_COMPACTED: True,
        "_compact_attachment_rendering_version": rendering_policy_version,
    }


def clear_large_tool_call_arguments(
    message: dict[str, Any],
    *,
    arg_clear_threshold: int = _ARG_CLEAR_THRESHOLD,
) -> dict[str, Any]:
    """Clear oversized assistant tool-call arguments in a projected message."""

    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list):
        return dict(message)
    cleared_calls: list[Any] = []
    changed = False
    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            cleared_calls.append(tool_call)
            continue
        function = tool_call.get("function")
        if not isinstance(function, dict):
            cleared_calls.append(tool_call)
            continue
        raw_args = function.get("arguments", {})
        args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, default=str)
        if len(args_str) <= arg_clear_threshold:
            cleared_calls.append(tool_call)
            continue
        changed = True
        preview: dict[str, Any] = {"_cleared": f"[Arguments cleared - {len(args_str)} chars]"}
        parsed_args: Any | None = None
        if isinstance(raw_args, dict):
            parsed_args = raw_args
        elif isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError:
                parsed_args = None
        if isinstance(parsed_args, dict):
            for key in ("file_path", "path", "source_path", "target_path"):
                value = parsed_args.get(key)
                if isinstance(value, str) and value:
                    preview[key] = value
            for key, value in parsed_args.items():
                if not isinstance(value, str) or key in preview:
                    continue
                preview[f"{key}_preview"] = value[:_ARG_STRUCTURED_PREVIEW_CHARS]
                if len(value) > _ARG_STRUCTURED_PREVIEW_CHARS:
                    preview[f"{key}_preview_truncated"] = True
                break
        else:
            preview["arguments_preview"] = args_str[:_ARG_STRUCTURED_PREVIEW_CHARS]
            if len(args_str) > _ARG_STRUCTURED_PREVIEW_CHARS:
                preview["arguments_preview_truncated"] = True
        cleared_calls.append(
            {
                **tool_call,
                "function": {
                    **function,
                    "arguments": json.dumps(preview, separators=(", ", ": ")),
                },
            }
        )
    if not changed:
        return dict(message)
    return {**message, "tool_calls": cleared_calls}


PROJECTION_RENDERING_POLICY_VERSION = 1
OMIT_PRIOR_THINKING = "omit_prior_thinking"
# Decisions that name an Intaris event sequence (``event:<seq>``), not a tool call.
EVENT_SCOPED_OPERATIONS = frozenset({"omit_event", OMIT_PRIOR_THINKING})


def _native_thinking_block_count(message: dict[str, Any]) -> int:
    envelope = message.get("_anthropic_native_envelope")
    blocks = envelope.get("native_blocks") if isinstance(envelope, dict) else None
    if not isinstance(blocks, list):
        return 0
    return sum(isinstance(block, dict) and block.get("type") in THINKING_TYPES for block in blocks)


def prior_thinking_anchor(messages: list[dict[str, Any]]) -> int | None:
    """Return the event sequence of the latest recorded user turn, if any."""
    for message in reversed(messages):
        if not message.get(TURN_BOUNDARY):
            continue
        seqs = message.get(PROJECTION_EVENT_SEQS)
        valid = [
            seq
            for seq in (seqs if isinstance(seqs, list) else [])
            if isinstance(seq, int) and not isinstance(seq, bool) and seq > 0
        ]
        if valid:
            return min(valid)
    return None


def omit_prior_thinking(
    messages: list[dict[str, Any]], anchor_seq: int
) -> tuple[list[dict[str, Any]], int]:
    """Leave out the native thinking of messages recorded before ``anchor_seq``.

    Returns the messages and the number of blocks left out. Unchanged messages
    are returned as the same objects; messages without an event sequence (the
    live turn) always keep their thinking.
    """
    removed = 0
    result: list[dict[str, Any]] = []
    for message in messages:
        seqs = message.get(PROJECTION_EVENT_SEQS)
        count = _native_thinking_block_count(message)
        if (
            count
            and isinstance(seqs, list)
            and seqs
            and all(isinstance(seq, int) and seq < anchor_seq for seq in seqs)
        ):
            envelope = dict(message["_anthropic_native_envelope"])
            envelope["native_blocks"] = [
                block
                for block in envelope["native_blocks"]
                if not (isinstance(block, dict) and block.get("type") in THINKING_TYPES)
            ]
            envelope.pop("thinking_prefix_fingerprints", None)
            message = {**message, "_anthropic_native_envelope": envelope}
            removed += count
        result.append(message)
    return result, removed


def omit_prior_thinking_decision(anchor_seq: int) -> dict[str, list[dict[str, Any]]]:
    """Return the persisted decision that leaves out thinking before ``anchor_seq``."""
    return {
        f"event:{anchor_seq}": [
            {
                "operation": OMIT_PRIOR_THINKING,
                "rendering_policy_version": PROJECTION_RENDERING_POLICY_VERSION,
                "parameters": {"event_seq": anchor_seq},
            }
        ]
    }


def _event_scoped_seqs(decisions: dict[str, list[dict[str, Any]]], operation: str) -> set[int]:
    return {
        event_seq
        for key, call_decisions in decisions.items()
        if key.startswith("event:")
        for decision in call_decisions
        if decision.get("operation") == operation
        and decision.get("rendering_policy_version") == PROJECTION_RENDERING_POLICY_VERSION
        and isinstance(
            (event_seq := decision.get("parameters", {}).get("event_seq"))
            if isinstance(decision.get("parameters"), dict)
            else None,
            int,
        )
        and not isinstance(event_seq, bool)
        and event_seq > 0
    }


def projection_decision_batches(
    decisions: dict[str, list[dict[str, Any]]],
    *,
    max_bytes: int = 64 * 1024,
) -> list[dict[str, Any]]:
    """Bound delta writes by encoded bytes without splitting a call's operations."""
    batches: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    # Leave room for the SessionEvent envelope and JSON array used by Intaris.
    size = 256
    for call_id, operations in sorted(decisions.items()):
        target: dict[str, Any] = (
            {"event_seq": int(call_id.removeprefix("event:"))}
            if call_id.startswith("event:")
            else {"call_id": call_id}
        )
        group = [{**target, **operation} for operation in operations]
        group_size = sum(
            len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
            for item in group
        )
        if group_size + 256 > max_bytes:
            raise ValueError("A projection decision group exceeds the event byte limit")
        if current and size + group_size > max_bytes:
            batches.append({"event": "context_projection", "decisions": current})
            current, size = [], 256
        current.extend(group)
        size += group_size
    if current:
        batches.append({"event": "context_projection", "decisions": current})
    return batches


def projection_decisions_from_diff(
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    *,
    arg_clear_threshold: int = _ARG_CLEAR_THRESHOLD,
) -> dict[str, list[dict[str, Any]]]:
    """Describe only deterministic, call-scoped changes made by projection."""
    if len(before) == len(after) and all(
        old is new for old, new in zip(before, after, strict=True)
    ):
        return {}
    before_calls: dict[str, str] = {}
    after_calls: dict[str, str] = {}
    for messages, destination in ((before, before_calls), (after, after_calls)):
        for message in messages:
            for call in message.get("tool_calls", []):
                if not isinstance(call, dict):
                    continue
                call_id = call.get("id") or call.get("call_id")
                function = call.get("function")
                arguments = function.get("arguments") if isinstance(function, dict) else None
                if isinstance(arguments, dict):
                    arguments = json.dumps(arguments, default=str)
                if isinstance(call_id, str) and isinstance(arguments, str):
                    destination[call_id] = arguments

    decisions: dict[str, list[dict[str, Any]]] = {}

    def add(
        call_id: Any,
        operation: str,
        parameters: dict[str, int] | None = None,
        *,
        rendering_policy_version: int = PROJECTION_RENDERING_POLICY_VERSION,
    ) -> None:
        if not isinstance(call_id, str) or not call_id:
            return
        decision = {
            "operation": operation,
            "rendering_policy_version": rendering_policy_version,
            "parameters": parameters or {},
        }
        call_decisions = decisions.setdefault(call_id, [])
        if decision not in call_decisions:
            call_decisions.append(decision)

    omitted_group_indices: set[int] = set()
    for group in _collect_tool_groups(before):
        if group.call_ids and group.call_ids.isdisjoint(after_calls):
            # One decision owns the entire parallel batch, including attachments.
            add(min(group.call_ids), "omit_tool_group")
            omitted_group_indices.update(group.message_indices)
    for call_id, arguments in before_calls.items():
        if call_id in after_calls and after_calls[call_id] != arguments:
            add(call_id, "clear_arguments", {"threshold": arg_clear_threshold})
    for message in after:
        if not message.get(PROJECTED_COMPACTED):
            continue
        if message.get("_delegation_result_replay"):
            add(message.get("_recovery_call_id"), "compact_delegation_result")
        elif message.get("role") == "tool":
            version = message.get("_compact_result_rendering_version", 1)
            add(
                message.get("tool_call_id"),
                "compact_result",
                {"recovery_kind": message["_compact_result_recovery_kind"]}
                if version == NO_COPY_RESULT_RENDERING_VERSION
                else None,
                rendering_policy_version=version,
            )
        elif message.get(TOOL_ATTACHMENT_CONTEXT):
            add(
                message.get(TOOL_CALL_ID) or message.get("tool_call_id"),
                "compact_attachment",
                rendering_policy_version=message.get("_compact_attachment_rendering_version", 1),
            )
    before_event_seqs = {
        seq
        for index, message in enumerate(before)
        if index not in omitted_group_indices
        for seq in message.get(PROJECTION_EVENT_SEQS, [])
        if isinstance(seq, int) and seq > 0
    }
    after_event_seqs = {
        seq
        for message in after
        for seq in message.get(PROJECTION_EVENT_SEQS, [])
        if isinstance(seq, int) and seq > 0
    }
    for event_seq in sorted(before_event_seqs - after_event_seqs):
        add(f"event:{event_seq}", "omit_event", {"event_seq": event_seq})
    return decisions


def apply_projection_decisions(
    messages: list[dict[str, Any]],
    decisions: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Reapply durable call-scoped projections to original event messages."""
    if not decisions:
        return messages
    omitted_calls = {
        call_id
        for call_id, operations in decisions.items()
        if any(
            operation.get("operation") == "omit_tool_group"
            and operation.get("rendering_policy_version") == PROJECTION_RENDERING_POLICY_VERSION
            for operation in operations
        )
    }
    omitted_indices = (
        {
            index
            for group in _collect_tool_groups(messages)
            if group.call_ids & omitted_calls
            for index in group.message_indices
        }
        if omitted_calls
        else set()
    )
    omitted_event_seqs = _event_scoped_seqs(decisions, "omit_event")
    projected: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if index in omitted_indices:
            continue
        source_event_seqs = message.get(PROJECTION_EVENT_SEQS)
        if (
            isinstance(source_event_seqs, list)
            and source_event_seqs
            and set(source_event_seqs).issubset(omitted_event_seqs)
        ):
            continue
        updated = dict(message)
        if message.get("_delegation_result_replay"):
            call_id = message.get("_recovery_call_id")
            for decision in decisions.get(call_id, []) if isinstance(call_id, str) else []:
                if (
                    decision.get("operation") != "compact_delegation_result"
                    or decision.get("rendering_policy_version")
                    != PROJECTION_RENDERING_POLICY_VERSION
                ):
                    continue
                updated = compact_delegation_replay(message)
        elif message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            for decision in decisions.get(call_id, []) if isinstance(call_id, str) else []:
                if decision.get("operation") != "compact_result" or updated.get(
                    PROJECTED_COMPACTED
                ):
                    continue
                version = decision.get("rendering_policy_version")
                parameters = decision.get("parameters")
                recovery_kind = (
                    parameters.get("recovery_kind") if isinstance(parameters, dict) else None
                )
                if version in (1, COMPACT_RESULT_RENDERING_POLICY_VERSION):
                    updated = compact_tool_result(message, rendering_policy_version=version)
                elif (
                    version == NO_COPY_RESULT_RENDERING_VERSION and recovery_kind in RECOVERY_KINDS
                ):
                    updated = compact_tool_result(
                        message, rendering_policy_version=version, recovery_kind=recovery_kind
                    )
        elif isinstance(message.get("tool_calls"), list):
            calls = list(message["tool_calls"])
            changed = False
            for index, call in enumerate(calls):
                if not isinstance(call, dict):
                    continue
                call_id = call.get("id") or call.get("call_id")
                for decision in decisions.get(call_id, []) if isinstance(call_id, str) else []:
                    if (
                        decision.get("operation") != "clear_arguments"
                        or decision.get("rendering_policy_version")
                        != PROJECTION_RENDERING_POLICY_VERSION
                    ):
                        continue
                    parameters = decision.get("parameters")
                    threshold = (
                        parameters.get("threshold") if isinstance(parameters, dict) else None
                    )
                    if not isinstance(threshold, int) or threshold < 1:
                        continue
                    single_call_message = clear_large_tool_call_arguments(
                        {"role": "assistant", "tool_calls": [call]},
                        arg_clear_threshold=threshold,
                    )
                    replacement = single_call_message.get("tool_calls", [call])[0]
                    if replacement != call:
                        calls[index] = replacement
                        changed = True
            if changed:
                updated["tool_calls"] = calls
        elif message.get(TOOL_ATTACHMENT_CONTEXT):
            call_id = message.get(TOOL_CALL_ID) or message.get("tool_call_id")
            for decision in decisions.get(call_id, []) if isinstance(call_id, str) else []:
                if (
                    decision.get("operation") == "compact_attachment"
                    and decision.get("rendering_policy_version")
                    in (1, COMPACT_ATTACHMENT_RENDERING_POLICY_VERSION)
                    and not updated.get(PROJECTED_COMPACTED)
                ):
                    updated = compact_tool_attachment_context(
                        message, rendering_policy_version=decision["rendering_policy_version"]
                    )
        projected.append(updated)
    projected = retain_presentation_dependencies(projected)
    # Later anchors cover earlier ones: once left out, thinking stays out.
    thinking_anchors = _event_scoped_seqs(decisions, OMIT_PRIOR_THINKING)
    if thinking_anchors:
        projected, _ = omit_prior_thinking(projected, max(thinking_anchors))
    return projected


def materialize_presentation_references(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Expose historical file references only after native batch reconstruction."""
    group_ends = {
        group.assistant_index: max(group.message_indices)
        for group in _collect_tool_groups(messages)
    }
    notices: dict[int, list[dict[str, Any]]] = {}
    for index, message in enumerate(messages):
        text = message.pop(PRESENTATION_REFERENCE_TEXT, None)
        if not isinstance(text, str):
            continue
        notice = {
            "role": "system",
            "content": text,
            PRESENTATION_REFERENCE: message[PRESENTATION_SOURCE],
            **(
                {PROJECTION_EVENT_SEQS: list(message[PROJECTION_EVENT_SEQS])}
                if PROJECTION_EVENT_SEQS in message
                else {}
            ),
        }
        notices.setdefault(group_ends.get(index, index), []).append(notice)
    result = []
    for index, message in enumerate(messages):
        result.append(message)
        result.extend(notices.get(index, []))
    return result


def retain_presentation_dependencies(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop auxiliary file references when projection removed their source."""
    sources = {
        message[PRESENTATION_SOURCE] for message in messages if PRESENTATION_SOURCE in message
    }
    return [
        message
        for message in messages
        if PRESENTATION_REFERENCE not in message or message[PRESENTATION_REFERENCE] in sources
    ]


def presentation_dependent_indices(
    messages: list[dict[str, Any]],
    indices: list[int],
) -> list[int]:
    """Include references in an atomic source-message omission."""
    sources = {
        messages[index][PRESENTATION_SOURCE]
        for index in indices
        if PRESENTATION_SOURCE in messages[index]
    }
    return sorted(
        set(indices)
        | {
            index
            for index, message in enumerate(messages)
            if PRESENTATION_REFERENCE in message and message[PRESENTATION_REFERENCE] in sources
        }
    )


# ── Superseded notices ────────────────────────────────────────────────────────

# Transient notices that describe current state: the latest instance replaces
# every earlier one. Query-specific evidence such as memory recall is not state:
# only a byte-identical later notice supersedes it.
_LATEST_STATE_NOTICE_SOURCES = frozenset(
    {
        "background_shell_reminder",
        "background_work_reminder",
        "current_policy_update",
        "edit_tool_guidance",
        "executor_pool_reminder",
        "non_primary_executor_reminder",
        "orchestration_capability_guidance",
        "routing_reminder",
        "shell_file_inspection_hint",
        "todo_freshness_reminder",
        "todos_reminder",
    }
)
# Notices whose position or provenance carries meaning even when a later
# notice repeats their text.
_POSITIONAL_NOTICE_SOURCES = frozenset(
    {
        "agent_hook",
        "compaction_summary",
        "current_turn_system_message",
        "delegation_result",
        "loaded_skill",
        "protected_tool_context",
        "workflow_prompt_contract",
        "workflow_step_context",
        "workflow_step_reminder",
    }
)


def _content_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _project_exposure_key(message: dict[str, Any]) -> str | None:
    metadata = message.get(AUDIT_METADATA)
    metadata = metadata if isinstance(metadata, dict) else {}
    repo = metadata.get("project_repo_identity")
    if isinstance(repo, str) and repo:
        return f"{PROJECT_CONTEXT_EXPOSURE_SOURCE}:repo:{repo}"
    instructions_hash = metadata.get("project_instructions_hash")
    if isinstance(instructions_hash, str) and instructions_hash:
        return f"{PROJECT_CONTEXT_EXPOSURE_SOURCE}:body:{instructions_hash}"
    content = message.get("content")
    body = instruction_body(content) if isinstance(content, str) else None
    if body is None:
        return None
    # Legacy exposures differ only in their root header when worktrees share a file.
    return f"{PROJECT_CONTEXT_EXPOSURE_SOURCE}:body:{_content_digest(body)}"


def _notice_supersession_key(message: dict[str, Any]) -> str | None:
    """Return the key under which a later notice supersedes this one, if any."""

    source = message.get(AUDIT_SOURCE)
    if (
        not isinstance(source, str)
        or message.get("role") not in {"system", "developer"}
        or source in _POSITIONAL_NOTICE_SOURCES
        # Each effort setting applies from its own position onward.
        or REASONING_EFFORT_SETTING in message
        or _is_real_turn_boundary(message)
        or message.get(TOOL_ATTACHMENT_CONTEXT)
        or message.get("_delegation_result_replay")
        or PRESENTATION_REFERENCE in message
        or PRESENTATION_SOURCE in message
    ):
        return None
    metadata = message.get(AUDIT_METADATA)
    if isinstance(metadata, dict) and (
        metadata.get("session_preamble") or metadata.get("replay_scope") == "conversation"
    ):
        return None
    if source in _LATEST_STATE_NOTICE_SOURCES:
        return source
    if source == PROJECT_CONTEXT_EXPOSURE_SOURCE:
        return _project_exposure_key(message)
    content = message.get("content")
    if not isinstance(content, str):
        return None
    return f"{source}:{_content_digest(content)}"


def _full_project_exposure_hash(message: dict[str, Any]) -> str | None:
    """Return the instruction hash of a full project exposure, notice or preamble block."""

    if message.get(AUDIT_SOURCE) != PROJECT_CONTEXT_EXPOSURE_SOURCE and not message.get(
        PROJECT_CONTEXT
    ):
        return None
    metadata = message.get(AUDIT_METADATA)
    metadata = metadata if isinstance(metadata, dict) else {}
    if metadata.get("project_exposure_kind") not in (None, "full"):
        return None
    instructions_hash = metadata.get("project_instructions_hash")
    if isinstance(instructions_hash, str) and instructions_hash:
        return instructions_hash
    content = message.get("content")
    body = instruction_body(content) if isinstance(content, str) else None
    return None if body is None else _content_digest(body)


def _project_reference_dependencies(message: dict[str, Any]) -> list[str]:
    """Return the instruction hashes of the full exposures this message refers to."""

    metadata = message.get(AUDIT_METADATA)
    if not isinstance(metadata, dict):
        return []
    hashes = metadata.get("project_reference_hashes")
    dependencies = (
        [item for item in hashes if isinstance(item, str)] if isinstance(hashes, list) else []
    )
    instructions_hash = metadata.get("project_instructions_hash")
    if (
        message.get(AUDIT_SOURCE) == PROJECT_CONTEXT_EXPOSURE_SOURCE
        and metadata.get("project_exposure_kind") == "reference"
        and isinstance(instructions_hash, str)
    ):
        dependencies.append(instructions_hash)
    return dependencies


def superseded_notice_indices(messages: list[dict[str, Any]]) -> list[int]:
    """Return durable notices before the current turn that a later notice supersedes.

    The latest notice of each kind stays, wherever it is. Only notices backed by
    a canonical event can be omitted, because replay omits them by event sequence.
    A full project exposure also stays while a surviving reference, notice or
    preamble block, points to it and no other full copy before it survives.
    """

    keys = [_notice_supersession_key(message) for message in messages]
    latest: dict[str, int] = {}
    for index, key in enumerate(keys):
        if key is not None:
            latest[key] = index
    retained = set(latest.values())
    current_turn_start = _latest_real_user_index(messages)
    omitted = {
        index
        for index, key in enumerate(keys[:current_turn_start])
        if key is not None and index not in retained and messages[index].get(PROJECTION_EVENT_SEQS)
    }
    full_exposures: dict[str, list[int]] = {}
    for index, message in enumerate(messages):
        instructions_hash = _full_project_exposure_hash(message)
        if instructions_hash is not None:
            full_exposures.setdefault(instructions_hash, []).append(index)
    # Bases are full exposures without dependencies, so one pass is enough.
    for index, message in enumerate(messages):
        if index in omitted:
            continue
        for instructions_hash in _project_reference_dependencies(message):
            bases = full_exposures.get(instructions_hash, [])
            # Prefer a copy the reference follows; frozen preamble blocks
            # render before everything else.
            bases = [base for base in bases if base < index] or bases
            if bases and all(base in omitted for base in bases):
                omitted.discard(bases[-1])
    return sorted(omitted)


# ── Tool group helpers ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _ToolGroup:
    assistant_index: int
    message_indices: tuple[int, ...]
    call_ids: frozenset[str]
    completed: bool
    protected: bool


def _collect_tool_groups(messages: list[dict[str, Any]]) -> list[_ToolGroup]:
    groups: list[_ToolGroup] = []
    for index, message in enumerate(messages):
        if message.get("role") != "assistant" or not isinstance(message.get("tool_calls"), list):
            continue
        call_ids = {
            str(tool_call.get("id") or tool_call.get("call_id") or "")
            for tool_call in message["tool_calls"]
            if isinstance(tool_call, dict)
        } - {""}
        if not call_ids:
            continue
        message_indices = [index]
        seen_results: set[str] = set()
        protected = False
        for follow_index in range(index + 1, len(messages)):
            follow = messages[follow_index]
            if follow.get("role") == "tool" and follow.get("tool_call_id") in call_ids:
                message_indices.append(follow_index)
                seen_results.add(str(follow.get("tool_call_id")))
                if follow.get(PROTECTED_TOOL_OUTPUT):
                    protected = True
                continue
            if follow.get(TOOL_ATTACHMENT_CONTEXT) and (
                follow.get(TOOL_CALL_ID) in call_ids or follow.get("tool_call_id") in call_ids
            ):
                message_indices.append(follow_index)
                continue
            break
        groups.append(
            _ToolGroup(
                assistant_index=index,
                message_indices=tuple(message_indices),
                call_ids=frozenset(call_ids),
                completed=seen_results == call_ids,
                protected=protected,
            )
        )
    return groups


# ── Token estimation ──────────────────────────────────────────────────────────


def _get_message_token_estimate(
    message: dict[str, Any],
    token_counter: Callable[[str], int] | None,
) -> int:
    """Return a cached token estimate for *message*, computing it if needed.

    The estimate is stamped onto the message dict under ``TOKEN_ESTIMATE`` so
    subsequent projection cycles reuse it without re-counting.  Only the
    content fields that actually reach the LLM are counted.
    """
    cached = message.get(TOKEN_ESTIMATE)
    if isinstance(cached, int) and cached >= 0:
        return cached
    count = token_counter or default_token_estimate
    # Estimate from the serialised content that the LLM will see.
    content = message.get("content")
    if isinstance(content, str):
        tokens = count(content)
    elif isinstance(content, list):
        # Multi-block content (vision, etc.)
        tokens = count(json.dumps(content, default=str))
    else:
        tokens = 0
    # Add tool_calls argument tokens for assistant messages.
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if isinstance(tc, dict):
                args = tc.get("function", {}).get("arguments", "")
                tokens += count(args if isinstance(args, str) else json.dumps(args, default=str))
    message[TOKEN_ESTIMATE] = tokens
    return tokens


def _estimated_messages_tokens(
    messages: list[dict[str, Any]],
    token_counter: Callable[[str], int] | None = None,
) -> int:
    return sum(_get_message_token_estimate(m, token_counter) for m in messages)


# ── Turn boundary detection ───────────────────────────────────────────────────


def _is_real_turn_boundary(message: dict[str, Any]) -> bool:
    """Return True when *message* marks the start of a real user/workflow turn.

    Uses the ``TURN_BOUNDARY`` marker (set by context assembly) instead of
    string-sniffing message content.  Falls back to ``role == "user"`` for
    messages that pre-date the marker (e.g. replayed history from old sessions).

    Tool attachment context messages are projected as user messages but are NOT
    turn boundaries.
    """
    role = message.get("role")
    # Explicit marker wins regardless of role.
    if message.get(TURN_BOUNDARY):
        return True
    if role == "user":
        return not bool(message.get(TOOL_ATTACHMENT_CONTEXT))
    return False


def _latest_real_user_index(messages: list[dict[str, Any]]) -> int:
    """Return the start index of the latest real user/workflow turn."""
    for index in range(len(messages) - 1, -1, -1):
        if _is_real_turn_boundary(messages[index]):
            return index
    return len(messages)


def _unconsumed_tool_image_indices(messages: list[dict[str, Any]]) -> set[int]:
    """Retain fresh image blocks until a subsequent assistant response exists.

    Serialized tool settlement precedes inference. Deriving this from canonical
    message order also protects retries/cold replay without a delivery flag or
    permanent tool-result pin. Text results remain prunable and hard budgets
    still decide whether the request can be admitted.
    """
    indices: set[int] = set()
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") == "assistant" or _is_real_turn_boundary(message):
            break
        content = message.get("content")
        if (
            message.get(TOOL_ATTACHMENT_CONTEXT)
            and not message.get(PROJECTED_COMPACTED)
            and isinstance(content, list)
            and any(isinstance(part, dict) and part.get("type") == "image_url" for part in content)
        ):
            indices.add(index)
    return indices


def _has_recovery_handle(message: dict[str, Any]) -> bool:
    recovery_call_id = message.get(RECOVERY_CALL_ID)
    return isinstance(recovery_call_id, str) and bool(recovery_call_id.strip())


def _group_has_recoverable_tool_result(messages: list[dict[str, Any]], group: _ToolGroup) -> bool:
    """Return true when at least one unprojected result of the group has a recovery source."""

    return any(
        messages[index].get("role") == "tool"
        and not messages[index].get(PROJECTED_COMPACTED)
        and _result_rendering_version(messages[index]) is not None
        for index in group.message_indices
    )


def compact_delegation_replay(message: dict[str, Any]) -> dict[str, Any]:
    """Replace a delegation result replay with a placeholder and recovery guidance."""

    call_id = message.get("_recovery_call_id")
    session_id = message.get("_source_session_id")
    if message.get("_delegation_partial_result"):
        # Child tool evidence is not proof that the parent tool call settled.
        guidance = "No verified recovery link is available for this partial result."
    else:
        handle_parts: list[str] = []
        if isinstance(call_id, str) and call_id:
            handle_parts.append(f"read_tool_output(call_id={call_id!r})")
        if isinstance(session_id, str) and session_id:
            handle_parts.append(f"get_subsession(session_id={session_id!r})")
        handle = " or ".join(handle_parts) or "the original delegation event"
        guidance = f"Recover the full result with {handle}."
    compacted = dict(message)
    # Preserve the prior rendering for ordinary results. Partial recoveries also
    # need the corrected text on replay of decisions persisted before the fix.
    compacted["content"] = (
        "<delegation_result_compacted>\n"
        "Prior delegation result replay was compacted under context pressure. "
        f"{guidance}\n"
        "</delegation_result_compacted>"
    )
    compacted[PROJECTED_COMPACTED] = True
    return compacted


# ── Context projection policy ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ContextProjectionPolicy:
    """The single context rule, in tokens of one model's available prompt budget.

    A request at or above ``trigger_tokens`` is projected down to the target of its
    phase. A projection that leaves the prompt above ``exhaustion_tokens`` (between
    that target and the trigger) is exhausted; the caller compacts instead of
    projecting again on every request.
    """

    available_prompt_tokens: int
    trigger_tokens: int
    cross_turn_target_tokens: int
    within_turn_target_tokens: int

    @classmethod
    def from_budget(cls, available_prompt_tokens: int) -> ContextProjectionPolicy:
        """Derive the trigger and per-phase targets from the available prompt budget."""

        available = max(1, int(available_prompt_tokens))
        return cls(
            available_prompt_tokens=available,
            trigger_tokens=int(available * PROJECTION_TRIGGER_FRACTION),
            cross_turn_target_tokens=int(available * CROSS_TURN_TARGET_FRACTION),
            within_turn_target_tokens=int(available * WITHIN_TURN_TARGET_FRACTION),
        )

    def target_tokens(self, phase: ProjectionPhase) -> int:
        """Return the prompt size a projection in ``phase`` aims for."""

        return (
            self.within_turn_target_tokens
            if phase == "within_turn"
            else self.cross_turn_target_tokens
        )

    def exhaustion_tokens(self, phase: ProjectionPhase) -> int:
        """Return the prompt size above which a triggered projection counts as exhausted."""

        target = self.target_tokens(phase)
        return target + int(PROJECTION_EXHAUSTION_WEIGHT * (self.trigger_tokens - target))

    def projection_exhausted(
        self, phase: ProjectionPhase, *, before_tokens: int, after_tokens: int
    ) -> bool:
        """Return true when a prompt at the trigger could not be projected far enough."""

        return before_tokens >= self.trigger_tokens and after_tokens > self.exhaustion_tokens(phase)

    @property
    def protected_recent_tokens(self) -> int:
        """Return the token share reserved for the newest verbatim tool results."""

        return int(self.available_prompt_tokens * PROTECTED_RECENT_TOKENS_FRACTION)

    @property
    def tool_result_cap_chars(self) -> int:
        """Return the size above which a new tool result is truncated at ingestion."""

        scaled = int(
            self.available_prompt_tokens
            * TOOL_RESULT_INGESTION_FRACTION
            * _TOOL_RESULT_CHARS_PER_TOKEN
        )
        return min(TOOL_RESULT_INGESTION_MAX_CHARS, max(TOOL_RESULT_INGESTION_MIN_CHARS, scaled))

    def as_metadata(self) -> dict[str, int]:
        """Return the content-free sizing reported in usage metadata."""

        return {
            "available_prompt_tokens": self.available_prompt_tokens,
            "trigger_tokens": self.trigger_tokens,
            "cross_turn_target_tokens": self.cross_turn_target_tokens,
            "within_turn_target_tokens": self.within_turn_target_tokens,
            "cross_turn_exhaustion_tokens": self.exhaustion_tokens("cross_turn"),
            "within_turn_exhaustion_tokens": self.exhaustion_tokens("within_turn"),
        }


@dataclass(frozen=True)
class ToolHistoryProjection:
    """Result of one projection: the rendered transcript and content-free statistics."""

    messages: list[dict[str, Any]]
    cleared_call_ids: frozenset[str]
    cleared_results: int
    cleared_tokens: int
    current_turn_cleared_tokens: int
    oldest_cleared_turns_ago: int | None
    newest_cleared_turns_ago: int | None
    cleared_call_signatures: frozenset[str]
    omitted_notices: int = 0
    omitted_notice_tokens: int = 0
    # Native thinking after the first change, which now fails the prefix check.
    invalidated_thinking_blocks: int = 0

    @property
    def changed(self) -> bool:
        """Whether the projection cleared anything."""

        return self.cleared_results > 0 or bool(self.cleared_call_ids) or self.omitted_notices > 0


def tool_call_signature(name: str, arguments: Any) -> str:
    """Return a content-free identity for a tool call, used to detect re-reads."""

    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, sort_keys=True, default=str)
    else:
        with contextlib.suppress(ValueError):
            arguments = json.dumps(json.loads(arguments), sort_keys=True, default=str)
    payload = f"{name}\0{arguments}"
    return hashlib.sha1(payload.encode(), usedforsecurity=False).hexdigest()[:16]


@dataclass(frozen=True)
class _ProjectionCandidate:
    first_index: int
    message_indices: tuple[int, ...]
    group: _ToolGroup | None
    notice: bool = False


def _result_indices(messages: list[dict[str, Any]]) -> list[int]:
    return [
        index
        for index, message in enumerate(messages)
        if message.get("role") == "tool" or message.get("_delegation_result_replay")
    ]


def _protected_result_indices(
    messages: list[dict[str, Any]],
    result_indices: list[int],
    *,
    cap: int,
    token_budget: int | None,
    token_counter: Callable[[str], int] | None,
) -> set[int]:
    protected: set[int] = set()
    used = 0
    floor = min(cap, PROTECTED_RECENT_TOOL_RESULTS_MIN)
    for index in reversed(result_indices):
        if len(protected) >= cap:
            break
        tokens = _get_message_token_estimate(dict(messages[index]), token_counter)
        if len(protected) >= floor and token_budget is not None and used + tokens > token_budget:
            break
        protected.add(index)
        used += tokens
    return protected


def _turns_after(boundaries: list[int], index: int) -> int:
    return sum(1 for boundary in boundaries if boundary > index)


def project_tool_history(
    messages: list[dict[str, Any]],
    *,
    required_savings_tokens: int,
    token_counter: Callable[[str], int] | None = None,
    protected_recent_results: int = PROTECTED_RECENT_TOOL_RESULTS,
    protected_recent_tokens: int | None = None,
    arg_clear_threshold: int = _ARG_CLEAR_THRESHOLD,
) -> ToolHistoryProjection:
    """Clear the oldest tool evidence until ``required_savings_tokens`` are saved.

    Candidates are complete tool-call groups with a recoverable result,
    delegation result replays and superseded notices, oldest first. Once a
    projection changes anything, every superseded notice after its first change
    is omitted too: that suffix is rewritten anyway, so omitting them costs no
    extra cache write. In a cleared group each
    recoverable result gets a placeholder that names its recovery path
    (results without a saved output stay verbatim), call arguments above ``arg_clear_threshold`` characters are
    replaced by a bounded preview, and attachment context is compacted. The
    newest ``protected_recent_results`` results, protected outputs, incomplete
    groups and images not yet seen by the model stay verbatim. Recent results
    are protected newest first: always ``PROTECTED_RECENT_TOOL_RESULTS_MIN``,
    then more while they fit in ``protected_recent_tokens``, up to
    ``protected_recent_results`` in total. Savings are
    estimated in ``token_counter`` units; the caller recounts the result.
    """

    required = max(0, int(required_savings_tokens))
    result = [dict(message) for message in messages]
    # Unchanged message objects let decision diffing skip a no-op projection.
    empty = ToolHistoryProjection(
        messages=list(messages),
        cleared_call_ids=frozenset(),
        cleared_results=0,
        cleared_tokens=0,
        current_turn_cleared_tokens=0,
        oldest_cleared_turns_ago=None,
        newest_cleared_turns_ago=None,
        cleared_call_signatures=frozenset(),
    )
    if required <= 0:
        return empty
    result_indices = _result_indices(result)
    protected_indices = _protected_result_indices(
        result,
        result_indices,
        cap=protected_recent_results,
        token_budget=protected_recent_tokens,
        token_counter=token_counter,
    )
    unconsumed_images = _unconsumed_tool_image_indices(result)
    boundaries = [index for index, message in enumerate(result) if _is_real_turn_boundary(message)]

    candidates: list[_ProjectionCandidate] = []
    for group in _collect_tool_groups(result):
        if not group.completed or group.protected:
            continue
        if protected_indices.intersection(group.message_indices):
            continue
        # A placeholder must name a recovery path; unrecoverable evidence is
        # left to compaction, which summarizes it instead.
        if not _group_has_recoverable_tool_result(result, group):
            continue
        candidates.append(
            _ProjectionCandidate(
                first_index=group.assistant_index,
                message_indices=group.message_indices,
                group=group,
            )
        )
    for index, message in enumerate(result):
        if (
            message.get("_delegation_result_replay")
            and not message.get(PROJECTED_COMPACTED)
            and index not in protected_indices
        ):
            candidates.append(
                _ProjectionCandidate(first_index=index, message_indices=(index,), group=None)
            )
    superseded_notices = superseded_notice_indices(result)
    candidates.extend(
        _ProjectionCandidate(first_index=index, message_indices=(index,), group=None, notice=True)
        for index in superseded_notices
    )
    candidates.sort(key=lambda candidate: candidate.first_index)

    saved = 0
    current_turn_saved = 0
    cleared_results = 0
    cleared_call_ids: set[str] = set()
    signatures: set[str] = set()
    ages: list[int] = []
    omitted_notices: set[int] = set()
    omitted_notice_tokens = 0
    first_changed_index: int | None = None
    for candidate in candidates:
        if saved >= required:
            break
        if candidate.notice:
            tokens = _get_message_token_estimate(dict(result[candidate.first_index]), token_counter)
            omitted_notices.add(candidate.first_index)
            omitted_notice_tokens += tokens
            saved += tokens
            if first_changed_index is None:
                first_changed_index = candidate.first_index
            continue
        # Count on throwaway copies so kept messages are returned unchanged.
        before_tokens = sum(
            _get_message_token_estimate(dict(result[index]), token_counter)
            for index in candidate.message_indices
        )
        changed = False
        for index in candidate.message_indices:
            message = result[index]
            if candidate.group is None:
                updated = compact_delegation_replay(message)
            elif index == candidate.group.assistant_index:
                updated = clear_large_tool_call_arguments(
                    message, arg_clear_threshold=arg_clear_threshold
                )
            elif message.get("role") == "tool":
                version = _result_rendering_version(message)
                if version is None or not compaction_shrinks_tool_result(message):
                    continue
                updated = compact_tool_result(message, rendering_policy_version=version)
                cleared_results += 1
            elif (
                message.get(TOOL_ATTACHMENT_CONTEXT)
                and not message.get(PROJECTED_COMPACTED)
                and index not in unconsumed_images
            ):
                updated = compact_tool_attachment_context(message)
            else:
                continue
            if updated == message:
                continue
            updated.pop(TOKEN_ESTIMATE, None)
            result[index] = updated
            changed = True
        if not changed:
            continue
        if first_changed_index is None:
            first_changed_index = candidate.first_index
        if candidate.group is None:
            cleared_results += 1
        after_tokens = sum(
            _get_message_token_estimate(dict(result[index]), token_counter)
            for index in candidate.message_indices
        )
        savings = max(0, before_tokens - after_tokens)
        saved += savings
        turns_ago = _turns_after(boundaries, candidate.first_index)
        ages.append(turns_ago)
        if turns_ago == 0:
            current_turn_saved += savings
        if candidate.group is not None:
            cleared_call_ids.update(candidate.group.call_ids)
            for call in messages[candidate.group.assistant_index].get("tool_calls") or []:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict) and isinstance(function.get("name"), str):
                    signatures.add(
                        tool_call_signature(function["name"], function.get("arguments", ""))
                    )
    if first_changed_index is None:
        return empty
    for index in superseded_notices:
        if index > first_changed_index and index not in omitted_notices:
            tokens = _get_message_token_estimate(dict(result[index]), token_counter)
            omitted_notices.add(index)
            omitted_notice_tokens += tokens
            saved += tokens
    # Thinking leads its message, so the first changed message keeps its blocks valid.
    invalidated_thinking_blocks = sum(
        _native_thinking_block_count(message)
        for index, message in enumerate(result)
        if index > first_changed_index
    )
    return ToolHistoryProjection(
        messages=[message for index, message in enumerate(result) if index not in omitted_notices],
        cleared_call_ids=frozenset(cleared_call_ids),
        cleared_results=cleared_results,
        cleared_tokens=saved,
        current_turn_cleared_tokens=current_turn_saved,
        oldest_cleared_turns_ago=max(ages) if ages else None,
        newest_cleared_turns_ago=min(ages) if ages else None,
        cleared_call_signatures=frozenset(signatures),
        omitted_notices=len(omitted_notices),
        omitted_notice_tokens=omitted_notice_tokens,
        invalidated_thinking_blocks=invalidated_thinking_blocks,
    )


def context_projection_log_fields(
    tool_projection: ToolHistoryProjection,
    *,
    phase: ProjectionPhase,
    policy: ContextProjectionPolicy,
    before_prompt_tokens: int,
    after_prompt_tokens: int,
    dropped_thinking_blocks: int = 0,
) -> dict[str, Any]:
    """Return the content-free fields of a ``context projection applied`` log record."""

    return {
        "dropped_thinking_blocks": dropped_thinking_blocks,
        "invalidated_thinking_blocks": tool_projection.invalidated_thinking_blocks,
        "projection_phase": phase,
        "trigger_tokens": policy.trigger_tokens,
        "target_tokens": policy.target_tokens(phase),
        "available_prompt_tokens": policy.available_prompt_tokens,
        "before_prompt_tokens": before_prompt_tokens,
        "after_prompt_tokens": after_prompt_tokens,
        "cleared_tokens": tool_projection.cleared_tokens,
        "cleared_results": tool_projection.cleared_results,
        "cleared_calls": len(tool_projection.cleared_call_ids),
        "omitted_notices": tool_projection.omitted_notices,
        "omitted_notice_tokens": tool_projection.omitted_notice_tokens,
        "oldest_cleared_turns_ago": tool_projection.oldest_cleared_turns_ago,
        "newest_cleared_turns_ago": tool_projection.newest_cleared_turns_ago,
        "current_turn_cleared_share": (
            round(tool_projection.current_turn_cleared_tokens / tool_projection.cleared_tokens, 3)
            if tool_projection.cleared_tokens
            else 0.0
        ),
    }


@dataclass(frozen=True)
class ProjectionEvidence:
    """A tool call that recovered or repeated a call cleared by a recent projection."""

    kind: Literal["recovered", "re_read"]
    projection_id: str
    phase: str
    requests_since_projection: int
    recoveries_of_source: int


@dataclass
class ContextProjectionTracker:
    """Turn-owned memory of applied projections, used only to measure evidence reuse.

    A recovery-tool call for a cleared call, or a call repeating the name and
    arguments of a cleared call, within ``RECOVERY_WINDOW_REQUESTS`` model
    requests after the projection counts as evidence the projection removed something the
    agent still needed. Nothing here changes what a projection removes, except that a
    source recovered twice is reported so its result can be protected.
    """

    request_index: int = 0
    cleared_calls: dict[str, tuple[str, str, int]] = field(default_factory=dict)
    cleared_signatures: dict[str, tuple[str, str, int]] = field(default_factory=dict)
    recoveries: dict[str, int] = field(default_factory=dict)

    def note_request(self) -> None:
        """Count one delivered model request of the turn."""

        self.request_index += 1

    def record_projection(
        self, tool_projection: ToolHistoryProjection, *, projection_id: str, phase: ProjectionPhase
    ) -> None:
        """Remember which calls a delivered projection cleared."""

        self.record_cleared(
            projection_id=projection_id,
            phase=phase,
            call_ids=tool_projection.cleared_call_ids,
            signatures=tool_projection.cleared_call_signatures,
        )

    def record_cleared(
        self,
        *,
        projection_id: str,
        phase: str,
        call_ids: Iterable[str],
        signatures: Iterable[str],
    ) -> None:
        """Remember cleared calls of a projection applied before or during this turn."""

        entry = (projection_id, phase, self.request_index)
        for call_id in call_ids:
            self.cleared_calls[call_id] = entry
        for signature in signatures:
            self.cleared_signatures[signature] = entry

    def observe_tool_call(
        self, *, signature: str, recovered_call_id: str | None
    ) -> ProjectionEvidence | None:
        """Return evidence when a tool call reuses evidence a recent projection cleared."""

        recoveries = 0
        if recovered_call_id:
            recoveries = self.recoveries.get(recovered_call_id, 0) + 1
            self.recoveries[recovered_call_id] = recoveries
        candidates: tuple[
            tuple[Literal["recovered", "re_read"], str | None, dict[str, tuple[str, str, int]]], ...
        ] = (
            ("recovered", recovered_call_id, self.cleared_calls),
            ("re_read", signature, self.cleared_signatures),
        )
        for kind, key, table in candidates:
            if not key or key not in table:
                continue
            projection_id, phase, projection_request = table[key]
            elapsed = self.request_index - projection_request
            if elapsed <= RECOVERY_WINDOW_REQUESTS:
                return ProjectionEvidence(
                    kind=kind,
                    projection_id=projection_id,
                    phase=phase,
                    requests_since_projection=elapsed,
                    recoveries_of_source=recoveries,
                )
        return None
