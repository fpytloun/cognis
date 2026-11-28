"""Shared rendering for validated tool-output recovery handles."""

from __future__ import annotations

from collections.abc import Sequence

COMPACT_RESULT_RENDERING_POLICY_VERSION = 2
# Results without a saved copy, recovered from their recorded session event.
NO_COPY_RESULT_RENDERING_VERSION = 3
_MAX_INLINE_ANCHORS = 5
# Characters one page of a saved output returns.
RECOVERY_PAGE_CHARS = 49_000
# One page of a recorded event (a result without a saved copy) must reach the
# model unclipped whatever model serves the turn, or the pager would report a
# continuation past text the model never saw. The page is bounded below every
# downstream cap: the smallest ingestion cap (TOOL_RESULT_INGESTION_MIN_CHARS,
# 8,000 characters) and the router's token cap for read_tool_output (12,500
# tokens; a byte-level BPE token covers at least one UTF-8 byte). Both bound
# the page as delivered, inside the router's untrusted wrapper with embedded
# closing tags neutralized.
EVENT_PAGE_CHARS = 7_600
EVENT_PAGE_BYTES = 12_000
# A line longer than one page continues by character column, so every
# recorded text is recoverable up to line endings (lines are split on any
# line boundary and shown without their separators).


# Recovery kinds are persisted as decision parameters; never renumber them.
RECOVERY_KIND_DEFAULT = 1
RECOVERY_KIND_REQUERY = 2
RECOVERY_KIND_CHILD_SESSION = 3
RECOVERY_KIND_MANAGED_CONVERSATION = 4
RECOVERY_KINDS = frozenset(
    {
        RECOVERY_KIND_DEFAULT,
        RECOVERY_KIND_REQUERY,
        RECOVERY_KIND_CHILD_SESSION,
        RECOVERY_KIND_MANAGED_CONVERSATION,
    }
)

# Tools whose output describes current state that a repeated call returns.
_REQUERY_TOOLS = frozenset(
    {
        "agent_conversation_get",
        "agent_conversation_list",
        "artifact_get_metadata",
        "describe_tool",
        "get_current_datetime",
        "get_project",
        "get_subsession",
        "knowledgebase_list",
        "knowledgebase_list_owned",
        "list_credentials",
        "list_project_conversations",
        "list_project_grants",
        "list_project_knowledgebases",
        "list_project_tasks",
        "list_projects",
        "list_subsessions",
        "list_task_step_runs",
        "python_kernel_status",
        "search_tools",
        "skill_get",
        "skill_search",
        "todo_list",
        "video_job_get",
        "video_job_list",
        "video_models",
    }
)
_CHILD_SESSION_TOOLS = frozenset(
    {"delegate", "follow_up_subsession", "fork_subsession", "retry_subsession"}
)
_MANAGED_CONVERSATION_TOOLS = frozenset(
    {"agent_conversation_create", "agent_conversation_retry", "agent_conversation_send"}
)


def no_copy_recovery_kind(tool_name: object) -> int:
    """Classify how the current state behind a result without a saved copy is re-read."""

    if tool_name in _REQUERY_TOOLS:
        return RECOVERY_KIND_REQUERY
    if tool_name in _CHILD_SESSION_TOOLS:
        return RECOVERY_KIND_CHILD_SESSION
    if tool_name in _MANAGED_CONVERSATION_TOOLS:
        return RECOVERY_KIND_MANAGED_CONVERSATION
    return RECOVERY_KIND_DEFAULT


def format_no_copy_placeholder(tool_name: str, call_id: str, recovery_kind: int) -> str:
    """Render the frozen version-3 placeholder of a result without a saved copy."""

    original = f"read_tool_output(call_id={call_id!r})"
    if recovery_kind == RECOVERY_KIND_REQUERY:
        return (
            "[Tool output omitted from prompt. Current state: call "
            f"{tool_name} again with the same arguments. Original output: {original}.]"
        )
    if recovery_kind == RECOVERY_KIND_CHILD_SESSION:
        return (
            f"[Tool output omitted from prompt. Original output: {original}; "
            "the child's current state: get_subsession with its session_id.]"
        )
    if recovery_kind == RECOVERY_KIND_MANAGED_CONVERSATION:
        return (
            f"[Tool output omitted from prompt. Original output: {original}; current state: "
            "agent_conversation_get or read_conversation_messages for that conversation.]"
        )
    return f"[Tool output omitted from prompt. Original output: {original}.]"


def format_recovery_hint(
    call_id: str,
    *,
    anchor_names: Sequence[str] = (),
    anchors_available: bool = False,
    legacy: bool = False,
) -> str:
    """Render a saved handle with already normalized, controller-safe anchors."""

    quoted = repr(call_id)
    if legacy:
        # Persisted version-1 projection decisions must retain their exact bytes.
        calls = [
            f"read_tool_output(call_id={quoted})",
            f"search_tool_output(call_id={quoted}, pattern='error|timeout|keyword')",
        ]
        if anchor_names:
            calls.append(f"list_tool_output_anchors(call_id={quoted})")
            calls.append(f"read_tool_output_anchor(call_id={quoted}, anchor={anchor_names[0]!r})")
        elif anchors_available:
            calls.append(f"list_tool_output_anchors(call_id={quoted})")
        return f"Recover with call_id {quoted}: " + ", ".join(calls) + "."

    hint = f"Recover only if needed: read_tool_output(call_id={quoted})."
    if anchor_names:
        preview = ", ".join(anchor_names[:_MAX_INLINE_ANCHORS])
        remaining = len(anchor_names) - _MAX_INLINE_ANCHORS
        suffix = f", +{remaining} more" if remaining > 0 else ""
        hint += f" Anchors: {preview}{suffix}."
    elif anchors_available:
        hint += " Anchors available."
    return hint
