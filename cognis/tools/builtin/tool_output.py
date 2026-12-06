"""Built-in tools for exploring full tool outputs.

When tool results are truncated or pruned from the LLM context, the
LLM can use these tools to read or search the full output stored on
disk by the :class:`~cognis.core.tool_output_store.ToolOutputStore`.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cognis import json_codec as json
from cognis.core.agent_registry import AgentRegistry
from cognis.core.historical_tool_output import (
    exact_tool_arguments,
    read_owned_session_events,
    resolve_historical_tool_event,
    tool_event_storage_id,
)
from cognis.core.history_replay import recorded_tool_output
from cognis.core.tool_output_recovery import (
    EVENT_PAGE_BYTES,
    EVENT_PAGE_CHARS,
    RECOVERY_PAGE_CHARS,
)
from cognis.core.tool_output_store import ToolOutputStore
from cognis.core.untrusted_content import untrusted_frame_max_overhead
from cognis.logging import get_logger
from cognis.models.tool import NativeToolDefinition as ToolDefinition
from cognis.models.tool import ToolResult, ToolSource

logger = get_logger(__name__)
_SOURCE = ToolSource(type="builtin")

TOOL_OUTPUT_TOOL_NAMES = frozenset(
    {
        "read_tool_output",
        "search_tool_output",
        "list_tool_output_anchors",
        "read_tool_output_anchor",
    }
)

READ_TOOL_OUTPUT = ToolDefinition(
    name="read_tool_output",
    description=(
        "Read the full output of a previous tool call by its call_id. "
        "Use when a tool result was truncated or cleared from context and you "
        "need the omitted sections in order. Supports pagination via offset "
        "(1-indexed line number) and limit. Returns line-numbered content "
        "similar to the file read tool. For structured outputs with anchors, "
        "prefer list_tool_output_anchors and read_tool_output_anchor first. "
        "Only call this when you have a real call_id from a prior tool_call "
        "event; never invent or use placeholder values. Calls from the current "
        "session need only call_id; part=arguments returns their recorded arguments. "
        "For older sessions, pass reference from read_conversation_messages and "
        "part=arguments (tool_call) or result (tool_result). When the metadata says "
        "original_arguments_exact, the recovered arguments have exactly the original "
        "values, shown as indented JSON (not the original bytes); otherwise they can be "
        "bounded."
    ),
    parameters={
        "type": "object",
        "properties": {
            "reference": {
                "type": "object",
                "description": "Historical event locator, verified again on every read.",
                "properties": {
                    "conversation_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "seq": {"type": "integer", "minimum": 1},
                    "kind": {"type": "string", "enum": ["tool_call", "tool_result"]},
                    "call_id": {"type": "string"},
                },
                "required": ["conversation_id", "session_id", "seq", "kind", "call_id"],
                "additionalProperties": False,
            },
            "part": {"type": "string", "enum": ["arguments", "result"], "default": "result"},
            "call_id": {
                "type": "string",
                "description": (
                    "Exact call_id string from a prior tool_call event. "
                    "Must not be empty or a placeholder such as 'dummy'."
                ),
            },
            "offset": {
                "type": "integer",
                "minimum": 1,
                "description": "Line number to start from (1-indexed). Default: 1.",
                "default": 1,
            },
            "column": {
                "type": "integer",
                "minimum": 0,
                "description": (
                    "Character position within the offset line to start from, as given by a "
                    "'continues' hint for a line longer than one page. Recorded events only. "
                    "Default: 0."
                ),
                "default": 0,
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "description": "Maximum lines to return. Default: 200.",
                "default": 200,
            },
        },
        "required": ["call_id"],
    },
    source=_SOURCE,
    category="context",
    read_only=True,
    timeout_seconds=10,
    max_result_size=50_000,
)

SEARCH_TOOL_OUTPUT = ToolDefinition(
    name="search_tool_output",
    description=(
        "Search within the full output of a previous tool call using a "
        "regex pattern. Returns matching lines with surrounding context. "
        "Use this before read_tool_output when you need to locate a specific "
        "error, URL, symbol, heading, date, or keyword inside a large or "
        "cleared tool output. Only call this when you have a real call_id "
        "from a prior tool_call event; never invent or use placeholder "
        "values."
    ),
    parameters={
        "type": "object",
        "properties": {
            "call_id": {
                "type": "string",
                "description": (
                    "Exact call_id string from a prior tool_call event. "
                    "Must not be empty or a placeholder such as 'dummy'."
                ),
            },
            "pattern": {
                "type": "string",
                "description": "Regex pattern to search for (case-insensitive).",
            },
            "context_lines": {
                "type": "integer",
                "minimum": 0,
                "description": "Lines of context around each match. Default: 3.",
                "default": 3,
            },
        },
        "required": ["call_id", "pattern"],
    },
    source=_SOURCE,
    category="context",
    read_only=True,
    timeout_seconds=10,
    max_result_size=50_000,
)

LIST_TOOL_OUTPUT_ANCHORS = ToolDefinition(
    name="list_tool_output_anchors",
    description=(
        "List named anchors for a previous tool output when it contains structured "
        "sections such as search results. Use this before read_tool_output_anchor "
        "when you need to inspect a specific saved section without regex search. "
        "Only call this when you have a real call_id from a prior tool_call "
        "event; never invent or use placeholder values."
    ),
    parameters={
        "type": "object",
        "properties": {
            "call_id": {
                "type": "string",
                "description": (
                    "Exact call_id string from a prior tool_call event. "
                    "Must not be empty or a placeholder such as 'dummy'."
                ),
            }
        },
        "required": ["call_id"],
    },
    source=_SOURCE,
    category="context",
    read_only=True,
    timeout_seconds=10,
    max_result_size=20_000,
)

READ_TOOL_OUTPUT_ANCHOR = ToolDefinition(
    name="read_tool_output_anchor",
    description=(
        "Read a named anchored section from a previous tool output. Use this for "
        "structured outputs such as saved search results when you want one section "
        "without reloading the entire output. Only call this when you have a "
        "real call_id from a prior tool_call event; never invent or use "
        "placeholder values."
    ),
    parameters={
        "type": "object",
        "properties": {
            "call_id": {
                "type": "string",
                "description": (
                    "Exact call_id string from a prior tool_call event. "
                    "Must not be empty or a placeholder such as 'dummy'."
                ),
            },
            "anchor": {
                "type": "string",
                "description": "Exact anchor name to read, e.g. 'result:3'.",
            },
            "before_lines": {
                "type": "integer",
                "minimum": 0,
                "description": "Optional lines to include before the anchored section.",
                "default": 0,
            },
            "after_lines": {
                "type": "integer",
                "minimum": 0,
                "description": "Optional lines to include after the anchored section.",
                "default": 0,
            },
        },
        "required": ["call_id", "anchor"],
    },
    source=_SOURCE,
    category="context",
    read_only=True,
    timeout_seconds=10,
    max_result_size=30_000,
)


def tool_output_tools() -> list[ToolDefinition]:
    """Return tool output exploration tool definitions."""
    return [
        READ_TOOL_OUTPUT,
        SEARCH_TOOL_OUTPUT,
        LIST_TOOL_OUTPUT_ANCHORS,
        READ_TOOL_OUTPUT_ANCHOR,
    ]


def is_tool_output_tool(name: str) -> bool:
    """Check if a tool name is a tool output exploration tool."""
    return name in TOOL_OUTPUT_TOOL_NAMES


def _recovery_metadata(call_id: str, output: str) -> dict[str, Any]:
    """Metadata that records which source output a helper result came from."""

    return {
        "source_call_id": call_id,
        "original_size": len(output),
    }


async def handle_tool_output_tool(
    tool_name: str,
    arguments: dict[str, Any],
    store: ToolOutputStore | None,
    *,
    session_factory: Any = None,
    intaris: Any = None,
    user_email: str | None = None,
    current_session: CurrentSessionEvents | None = None,
    conversation_id: str,
) -> ToolResult:
    """Dispatch a tool output exploration call.

    ``conversation_id`` is the caller's conversation: a saved output is found
    only in its lineage, so a reused call ID never reads another one's output.

    ``current_session`` locates the requested call in the caller's current
    session. It lets ``read_tool_output`` fall back to the recorded event when
    no saved copy exists, and serves recorded arguments.
    """

    if tool_name == "read_tool_output" and "reference" in arguments:
        return await _handle_historical_read(
            arguments,
            store,
            session_factory=session_factory,
            intaris=intaris,
            user_email=user_email,
        )
    if tool_name == "read_tool_output":
        part = arguments.get("part", "result")
        # ``column`` is the cursor of a recorded-event page: continue on the
        # event even when this replica has a saved copy.
        if part == "result" and store is not None and "column" not in arguments:
            stored = await _handle_read(arguments, store, conversation_id)
            if not stored.is_error or current_session is None or not current_session.seqs:
                return stored
        if current_session is not None and current_session.seqs:
            return await _handle_current_session_read(
                arguments,
                current_session,
                session_factory=session_factory,
                intaris=intaris,
                user_email=user_email,
            )
        if part != "result":
            return ToolResult(
                output="No recorded call with this call_id in the current session; "
                "pass a historical reference for arguments.",
                is_error=True,
            )
        if "column" in arguments:
            # A saved copy has other line breaks; it cannot continue an event page.
            return ToolResult(
                output="The recorded event this continuation reads is not in the current "
                "session. Pass its reference from read_conversation_messages "
                "(kinds=['tool_result']) to read_tool_output to continue, or restart "
                "with offset=1 and no column.",
                is_error=True,
            )
    if store is None:
        return ToolResult(output="Tool output store not available.", is_error=True)
    if tool_name == "read_tool_output":
        return await _handle_read(arguments, store, conversation_id)
    if tool_name == "search_tool_output":
        return await _handle_search(arguments, store, conversation_id)
    if tool_name == "list_tool_output_anchors":
        return await _handle_list_anchors(arguments, store, conversation_id)
    if tool_name == "read_tool_output_anchor":
        return await _handle_read_anchor(arguments, store, conversation_id)
    return ToolResult(output=f"Unknown tool output tool: {tool_name}", is_error=True)


@dataclass(frozen=True)
class CurrentSessionEvents:
    """Location of a call's events in the caller's current session."""

    conversation_id: str
    session_id: str
    seqs: list[int]


async def _handle_current_session_read(
    arguments: dict[str, Any],
    current: CurrentSessionEvents,
    *,
    session_factory: Any,
    intaris: Any,
    user_email: str | None,
) -> ToolResult:
    if session_factory is None or intaris is None or not user_email:
        return ToolResult(output="Historical reader is unavailable.", is_error=True)
    call_id = arguments.get("call_id")
    part = arguments.get("part", "result")
    kind = "tool_call" if part == "arguments" else "tool_result"
    if not isinstance(call_id, str) or not call_id or part not in ("arguments", "result"):
        return ToolResult(output="call_id and a valid part are required.", is_error=True)
    # The router validated the arguments against the tool schema; JSON Schema
    # integers include integral floats such as 2.0.
    offset = int(arguments.get("offset", 1))
    limit = min(2000, int(arguments.get("limit", 200)))
    column = int(arguments.get("column", 0))
    try:
        events = await read_owned_session_events(
            conversation_id=current.conversation_id,
            session_id=current.session_id,
            seqs=current.seqs,
            user_email=user_email,
            session_factory=session_factory,
            registry=AgentRegistry(session_factory),
            intaris=intaris,
        )
    except (ValueError, TypeError):
        return ToolResult(output="Recorded event not found or unavailable.", is_error=True)
    primary = next(
        (
            event["data"]
            for event in events
            if event.get("seq") == current.seqs[0]
            and event.get("type") == kind
            and isinstance(event.get("data"), dict)
            and event["data"].get("call_id") == call_id
        ),
        None,
    )
    if primary is None:
        return ToolResult(output="Recorded event not found or unavailable.", is_error=True)
    metadata: dict[str, Any] = {
        "source_call_id": call_id,
        "part": part,
        "content_trust": "untrusted",
    }
    return _event_value_page(
        primary,
        [event["data"] for event in events if isinstance(event.get("data"), dict)],
        call_id=call_id,
        part=part,
        offset=offset,
        limit=limit,
        metadata=metadata,
        column=column,
    )


def _event_value_page(
    data: dict[str, Any],
    related: list[dict[str, Any]],
    *,
    call_id: str,
    part: str,
    offset: int,
    limit: int,
    metadata: dict[str, Any],
    column: int = 0,
) -> ToolResult:
    """Page a recorded result, or the most exact recorded arguments, of one call."""

    exact = exact_tool_arguments(related, call_id) if part == "arguments" else None
    if exact is not None:
        value, exact_source = exact
        metadata.update(source=exact_source, original_arguments_exact=True)
    elif part == "arguments":
        value = data.get("arguments")
    else:
        # The decoder replay uses, so legacy output-only events read back too.
        value = recorded_tool_output(data)
        if value is None:
            value = data.get("result")
    if value is None:
        metadata.update(source="unavailable", available=False)
        return ToolResult(
            output="Requested persisted content is unavailable.", metadata=metadata, is_error=True
        )
    decoded = value
    if isinstance(value, str) and part == "arguments":
        with contextlib.suppress(ValueError):
            decoded = json.loads(value)
    if exact is not None:
        text = json.dumps(decoded, ensure_ascii=False, indent=2)
    else:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    lines = text.splitlines() or [""]
    if exact is not None:
        persisted_truncated = False
        notice = "Recorded original arguments."
    elif part == "arguments":
        persisted_truncated = isinstance(decoded, dict) and bool(decoded.get("_truncated"))
        metadata.update(source="persisted_arguments", original_arguments_exact=False)
        notice = "Persisted arguments (possibly bounded; not original exact arguments)."
    else:
        persisted_truncated = bool(data.get("truncated") or data.get("agent_visible_truncated"))
        if data.get("has_full_output") or persisted_truncated:
            metadata["source"] = "event_preview"
            notice = "Persisted event preview (not recovered full output)."
        else:
            # Without a saved copy the recorded result is the complete output.
            metadata["source"] = "event_result"
            notice = "Recorded tool result."
    metadata.update(available=True, persisted_truncated=persisted_truncated)
    return _event_page(
        lines, offset=offset, column=column, limit=limit, metadata=metadata, notice=notice
    )


def _event_page(
    lines: list[str],
    *,
    offset: int,
    column: int,
    limit: int,
    metadata: dict[str, Any],
    notice: str,
) -> ToolResult:
    """Return one page of recorded text that every downstream cap delivers whole.

    The page plus the largest untrusted framing the router can add (including
    an injection alert) stays within EVENT_PAGE_CHARS characters and
    EVENT_PAGE_BYTES UTF-8 bytes. A line that
    does not fit is split at a character boundary and the hint names the
    ``column`` where it continues, so every character of every line can be
    read back. ``lines`` come from ``str.splitlines``, so line separators and
    a trailing newline are not reproduced.
    """

    wrapper = untrusted_frame_max_overhead("tool_result")

    def cost(text: str) -> tuple[int, int]:
        """Characters and UTF-8 bytes of a line and its newline."""

        return len(text) + 1, len(text.encode("utf-8")) + 1

    hint_room = 120
    notice_chars, notice_bytes = cost(notice)
    char_room = EVENT_PAGE_CHARS - wrapper - hint_room - notice_chars
    byte_room = EVENT_PAGE_BYTES - wrapper - hint_room - notice_bytes
    retained: list[str] = []
    next_line: int | None = None
    next_column = 0
    for index in range(offset - 1, min(len(lines), offset - 1 + limit)):
        start = column if index == offset - 1 else 0
        text = lines[index][start:]
        rendered = f"{index + 1}: {text}"
        size, size_bytes = cost(rendered)
        if size <= char_room and size_bytes <= byte_room:
            retained.append(rendered)
            char_room -= size
            byte_room -= size_bytes
            continue
        if retained:
            next_line, next_column = index + 1, 0
            break
        prefix = f"{index + 1}: "
        fitting = _fitting_prefix_length(prefix, text, cost, char_room, byte_room)
        retained.append(prefix + text[:fitting])
        next_line, next_column = index + 1, start + fitting
        break
    else:
        last = min(len(lines), offset - 1 + limit)
        if last < len(lines):
            next_line, next_column = last + 1, 0
    metadata.update(
        offset=offset,
        column=column,
        limit=limit,
        total_lines=len(lines),
        returned_lines=len(retained),
        content_truncated=False,
        has_more=next_line is not None,
        next_offset=next_line,
        next_column=next_column if next_line is not None else None,
    )
    parts = [notice, *retained]
    # The cursor always names ``column`` so the next page reads this event too.
    if next_line is not None and next_column:
        parts.append(
            f"[Line {next_line} continues; read with offset={next_line}, column={next_column}.]"
        )
    elif next_line is not None:
        parts.append(f"[Continue with offset={next_line}, column=0.]")
    return ToolResult(output="\n".join(parts), metadata=metadata)


def _fitting_prefix_length(
    prefix: str,
    text: str,
    cost: Callable[[str], tuple[int, int]],
    max_chars: int,
    max_bytes: int,
) -> int:
    """Length of a longest prefix of ``text`` whose line costs fit (at least 1)."""

    low, high = 1, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        chars, size_bytes = cost(prefix + text[:middle])
        if chars <= max_chars and size_bytes <= max_bytes:
            low = middle
        else:
            high = middle - 1
    return low


async def _handle_historical_read(
    arguments: dict[str, Any],
    store: ToolOutputStore | None,
    *,
    session_factory: Any,
    intaris: Any,
    user_email: str | None,
) -> ToolResult:
    if session_factory is None or intaris is None or not user_email:
        return ToolResult(output="Historical reader is unavailable.", is_error=True)
    call_id = arguments.get("call_id")
    part = arguments.get("part", "result")
    reference = arguments["reference"]
    if (
        not isinstance(call_id, str)
        or not call_id
        or part not in ("arguments", "result")
        or not isinstance(reference, dict)
        or reference.get("kind") != ("tool_call" if part == "arguments" else "tool_result")
    ):
        return ToolResult(output="Reference kind must match the requested part.", is_error=True)
    # The router validated the arguments against the tool schema; JSON Schema
    # integers include integral floats such as 2.0.
    offset = int(arguments.get("offset", 1))
    limit = min(2000, int(arguments.get("limit", 200)))
    column = int(arguments.get("column", 0))
    try:
        data = await resolve_historical_tool_event(
            reference,
            call_id=call_id,
            user_email=user_email,
            session_factory=session_factory,
            registry=AgentRegistry(session_factory),
            intaris=intaris,
        )
    except (ValueError, TypeError):
        return ToolResult(output="Historical event not found or unavailable.", is_error=True)
    metadata: dict[str, Any] = {
        "reference": reference,
        "part": part,
        "content_trust": "untrusted",
    }
    if (
        part == "result"
        and data.get("has_full_output")
        and store is not None
        and "column" not in arguments
    ):
        storage_id = tool_event_storage_id(data, call_id)
        if storage_id is None:
            return ToolResult(output="Historical event not found or unavailable.", is_error=True)
        # The reference was authorized above; read in its conversation's lineage.
        stored = await store.read(
            storage_id,
            conversation_id=reference["conversation_id"],
            offset=offset,
            limit=limit,
        )
        if stored is not None:
            metadata.update(
                source="stored_output",
                source_call_id=storage_id,
            )
            return _historical_page(
                stored.content.splitlines(),
                offset=stored.offset,
                limit=stored.limit,
                total_lines=stored.total_lines,
                metadata=metadata,
                notice="",
            )
        metadata["store_status"] = "missing_or_expired"
    elif part == "result" and store is None:
        metadata["store_status"] = "unavailable"
    return _event_value_page(
        data,
        [data],
        call_id=call_id,
        part=part,
        offset=offset,
        limit=limit,
        metadata=metadata,
        column=column,
    )


def _historical_page(
    lines: list[str],
    *,
    offset: int,
    limit: int,
    total_lines: int,
    metadata: dict[str, Any],
    notice: str,
    char_budget: int = RECOVERY_PAGE_CHARS,
    byte_budget: int | None = None,
) -> ToolResult:
    """Apply the page budget before choosing the next unconsumed line.

    Event pages pass a budget every downstream cap delivers unclipped, so the
    continuation offset never skips text the model did not receive.
    """

    retained: list[str] = []
    used = len(notice)
    used_bytes = len(notice.encode("utf-8"))
    partial_line = False
    for line in lines:
        line_bytes = len(line.encode("utf-8")) if byte_budget is not None else 0
        if used + len(line) + 1 > char_budget or (
            byte_budget is not None and used_bytes + line_bytes + 1 > byte_budget
        ):
            if not retained:
                retained.append(line[: max(0, char_budget - used)])
                partial_line = True
            break
        retained.append(line)
        used += len(line) + 1
        used_bytes += line_bytes + 1
    consumed = len(retained)
    has_more = offset - 1 + consumed < total_lines
    metadata.update(
        offset=offset,
        limit=limit,
        total_lines=total_lines,
        returned_lines=consumed,
        has_more=has_more,
        next_offset=offset + consumed if has_more else None,
        content_truncated=partial_line,
        page_limited=len(retained) < len(lines),
    )
    parts = [notice] if notice else []
    parts.extend(retained)
    if partial_line:
        parts.append(
            "[This line exceeds the character limit and is truncated. "
            "Line pagination cannot recover the omitted part of this line.]"
        )
    if has_more:
        parts.append(f"[Continue with offset={offset + consumed}.]")
    return ToolResult(output="\n".join(parts), metadata=metadata)


async def _handle_read(
    arguments: dict[str, Any],
    store: ToolOutputStore,
    conversation_id: str,
) -> ToolResult:
    call_id = arguments.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return ToolResult(output="call_id is required.", is_error=True)

    offset = int(arguments.get("offset", 1))
    limit = int(arguments.get("limit", 200))

    result = await store.read(call_id, conversation_id=conversation_id, offset=offset, limit=limit)
    if result is None:
        return ToolResult(
            output=f"No stored output found for call_id '{call_id}'. "
            "The output may have expired or the call_id may be incorrect.",
            is_error=True,
        )

    lines: list[str] = [result.content]
    if result.has_more:
        next_offset = offset + limit
        lines.append(
            f"\n(Showing lines {offset}-{offset + limit - 1} of {result.total_lines}. "
            f"Use offset={next_offset} to continue.)"
        )
    else:
        lines.append(f"\n(Total: {result.total_lines} lines)")

    output = "\n".join(lines)
    return ToolResult(output=output, metadata=_recovery_metadata(call_id, output))


async def _handle_search(
    arguments: dict[str, Any],
    store: ToolOutputStore,
    conversation_id: str,
) -> ToolResult:
    call_id = arguments.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return ToolResult(output="call_id is required.", is_error=True)

    pattern = arguments.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return ToolResult(output="pattern is required.", is_error=True)

    context_lines = int(arguments.get("context_lines", 3))

    result = await store.search(
        call_id, pattern, conversation_id=conversation_id, context_lines=context_lines
    )
    if result is None:
        return ToolResult(
            output=f"No stored output found for call_id '{call_id}'.",
            is_error=True,
        )

    if not result.matches:
        output = f"No matches found for pattern '{pattern}'."
        return ToolResult(output=output, metadata=_recovery_metadata(call_id, output))

    parts: list[str] = []
    for match in result.matches:
        section: list[str] = []
        for ctx_line in match.context_before:
            section.append(f"  {ctx_line}")
        section.append(f"  {match.line_number}: {match.line}  <-- match")
        for ctx_line in match.context_after:
            section.append(f"  {ctx_line}")
        parts.append("\n".join(section))

    header = f"Found {result.total_matches} match(es) for '{pattern}'"
    if result.truncated:
        header += f" (showing first {len(result.matches)})"
    header += ":"

    output = header + "\n\n" + "\n---\n".join(parts)
    return ToolResult(output=output, metadata=_recovery_metadata(call_id, output))


async def _handle_list_anchors(
    arguments: dict[str, Any], store: ToolOutputStore, conversation_id: str
) -> ToolResult:
    call_id = arguments.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return ToolResult(output="call_id is required.", is_error=True)

    anchors = await store.list_anchors(call_id, conversation_id=conversation_id)
    if anchors is None:
        return ToolResult(
            output=f"No stored output found for call_id '{call_id}'.",
            is_error=True,
        )
    if not anchors:
        output = f"No anchors found for call_id '{call_id}'."
        return ToolResult(output=output, metadata=_recovery_metadata(call_id, output))

    lines = [f"Found {len(anchors)} anchor(s) for '{call_id}':", ""]
    for item in anchors:
        label_suffix = f" - {item.label}" if item.label else ""
        locator = item.locator or {}
        location = (
            f"lines {item.start_line}-{item.end_line}"
            if item.start_line is not None and item.end_line is not None
            else json.dumps(locator, ensure_ascii=False, sort_keys=True)
        )
        lines.append(f"- {item.anchor} ({item.format}/{item.kind}, {location}){label_suffix}")
    output = "\n".join(lines)
    return ToolResult(output=output, metadata=_recovery_metadata(call_id, output))


async def _handle_read_anchor(
    arguments: dict[str, Any],
    store: ToolOutputStore,
    conversation_id: str,
) -> ToolResult:
    call_id = arguments.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return ToolResult(output="call_id is required.", is_error=True)

    anchor = arguments.get("anchor")
    if not isinstance(anchor, str) or not anchor:
        return ToolResult(output="anchor is required.", is_error=True)

    before_lines = int(arguments.get("before_lines", 0))
    after_lines = int(arguments.get("after_lines", 0))
    result = await store.read_anchor(
        call_id,
        anchor,
        conversation_id=conversation_id,
        before_lines=before_lines,
        after_lines=after_lines,
    )
    if result is None:
        anchors = await store.list_anchors(call_id, conversation_id=conversation_id)
        if anchors is None:
            return ToolResult(
                output=f"No stored output found for call_id '{call_id}'.",
                is_error=True,
            )
        available = ", ".join(item.anchor for item in anchors[:10])
        message = f"No anchor named '{anchor}' found for call_id '{call_id}'."
        if available:
            message += f" Available anchors: {available}."
        return ToolResult(output=message, is_error=True)

    locator = result.anchor.locator or {}
    location = (
        f"lines {result.anchor.start_line}-{result.anchor.end_line}"
        if result.anchor.start_line is not None and result.anchor.end_line is not None
        else json.dumps(locator, ensure_ascii=False, sort_keys=True)
    )
    header = (
        f"Anchor '{result.anchor.anchor}' ({result.anchor.format}/{result.anchor.kind}, {location})"
    )
    if result.anchor.label:
        header += f" - {result.anchor.label}"
    output = header + "\n\n" + result.content
    return ToolResult(output=output, metadata=_recovery_metadata(call_id, output))
