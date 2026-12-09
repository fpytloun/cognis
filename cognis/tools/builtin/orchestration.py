"""Built-in orchestration and task tool definitions.

These tools are intercepted by the agent loop as controller directives.
They manage sub-sessions (delegate) and tasks (create/list/update/cancel).
The executor never sees them.

Tool taxonomy:
  Sub-session tools: delegate, retry/follow-up/fork, list/get/cancel
  Agent work tools: agent_conversation_*
  Task tools: create_task, list_tasks, get_task, update_task, cancel_task
"""

from __future__ import annotations

import copy
import logging
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from cognis.tools.builtin.workflow import FEEDBACK_CHILD_PROPERTIES

if TYPE_CHECKING:
    from cognis.core.session import SessionCreationParticipant

from cognis import json_codec as json
from cognis.channels.constants import MANAGED_CHANNEL_OBJECTIVE_MAX_CHARS
from cognis.core.agent_profiles import (
    normalize_agent_profile_id,
    resolve_agent_profile,
)
from cognis.core.orchestration_targets import (
    OrchestrationTargetError,
    OrchestrationTargetMode,
    OrchestrationTargetService,
    OrchestrationTargetSnapshot,
)
from cognis.models.session import SessionModel
from cognis.models.tool import (
    NativeToolDefinition as ToolDefinition,
)
from cognis.models.tool import (
    ToolCall,
    ToolCapability,
    ToolDynamicOption,
    ToolResult,
    ToolSource,
    tool_input_schema,
    tool_with_input_schema,
)
from cognis.models.workflow import CompletionModeFamily

logger = logging.getLogger(__name__)


def _native_tool_with_input_schema(
    tool: ToolDefinition,
    schema: dict[str, Any],
    *,
    name: str | None = None,
    description: str | None = None,
) -> ToolDefinition:
    """Apply a schema overlay while preserving the native tool subtype."""

    enriched = tool_with_input_schema(
        tool,
        schema,
        name=name,
        description=description,
    )
    return ToolDefinition.model_validate(enriched.model_dump(mode="python"))


class OrchestrationMode(StrEnum):
    """Controls which orchestration tools are available in a given context.

    FULL: Main interactive session — all tools available.
    TASK_PRIMARY: Primary task step — sync delegate, restricted managed conversations,
        and owner-scoped task and workflow management.
    DELEGATE_SYNC_ONLY: Restricted task step — only sync delegate allowed.
    NONE: Sub-session — no orchestration tools.
    """

    FULL = "full"
    TASK_PRIMARY = "task_primary"
    DELEGATE_SYNC_ONLY = "delegate_sync_only"
    NONE = "none"


# All orchestration tool names (for interception in agent loop)
SUBSESSION_TOOL_NAMES = {
    "delegate",
    "retry_subsession",
    "follow_up_subsession",
    "fork_subsession",
    "list_subsessions",
    "get_subsession",
    "cancel_subsession",
}
TASK_TOOL_NAMES = {
    "create_task",
    "list_tasks",
    "get_task",
    "get_task_output",
    "get_task_step_output",
    "get_task_step_logs",
    "respond_task_input",
    "update_task",
    "cancel_task",
    "retry_task",
    "resolve_task_pause",
    "add_task_note",
    "add_task_context",
    "pause_task",
    "resume_task",
    "request_task_revision",
}
# Owner-scoped status reads that every orchestration mode admits, so task steps,
# workflow programs and schedule prechecks can check task health unattended.
TASK_STATUS_READ_TOOL_NAMES = frozenset({"list_tasks", "get_task"})
WORKFLOW_TOOL_NAMES = {
    "list_workflows",
    "get_workflow",
    "create_workflow",
    "update_workflow",
    "delete_workflow",
    "duplicate_workflow",
}
COMPOSITION_TOOL_NAMES = {"compose_and_run_workflow"}
MANAGED_CONVERSATION_TOOL_NAMES = {
    "agent_conversation_create",
    "agent_conversation_create_channel",
    "agent_conversation_send",
    "agent_conversation_set_profile",
    "agent_conversation_wait",
    "agent_conversation_interrupt",
    "agent_conversation_retry",
    "agent_conversation_fork",
    "agent_conversation_close",
    "agent_conversation_list",
    "agent_conversation_get",
    "agent_conversation_take_ownership",
    "agent_conversation_recover_channel",
    "agent_conversation_send_controller",
    "agent_conversation_complete",
}
ORCHESTRATION_TOOL_NAMES = (
    SUBSESSION_TOOL_NAMES
    | MANAGED_CONVERSATION_TOOL_NAMES
    | TASK_TOOL_NAMES
    | WORKFLOW_TOOL_NAMES
    | COMPOSITION_TOOL_NAMES
)

# ---------------------------------------------------------------------------
# Sub-session tool definitions
# ---------------------------------------------------------------------------

DELEGATE_TOOL = ToolDefinition(
    name="delegate",
    description=(
        "Delegate work to a focused sub-session and receive the result.\n\n"
        "The child receives task, context, and expected_output, not the parent "
        "conversation. Use these fields together as one brief without repeating "
        "the same information in each.\n\n"
        "agent_id is required and must identify an eligible secondary specialist "
        "from the current caller-scoped target catalog. Use managed conversations "
        "for primary user agents.\n\n"
        "Before creating a fresh child, inspect existing sub-sessions. Continue only "
        "for the same bounded problem with compatible specialist role, responsibilities, "
        "tool/authority scope, and expected output. Continue only when retained "
        "context is materially useful; send the context delta only. Create a fresh "
        "isolated child for a materially different role, responsibility, tool or "
        "authority scope, or an independent workstream. Follow-up and fork preserve the "
        "source child's identity and capabilities; they do not change specialist. Fork "
        "only an independent branch requiring inherited context, not an ordinary "
        "handoff, correction, or review; use a fresh specialist when compatibility "
        "changes. Use follow_up_subsession for compatible continuation and "
        "fork_subsession only for that independent branch. "
        "This applies to implementation, research, debugging, review, and other delegated "
        "work—not only code review.\n\n"
        "## Wait behavior\n\n"
        "Use wait=true when you need the result before continuing (e.g. joining "
        "parallel explorations). Multiple wait=true calls in one turn execute in "
        "parallel. Some conversation surfaces expose async background delegation; "
        "follow the current context instructions and visible schema. When "
        "delegate(wait=false) is available, use it only for bounded, non-interactive "
        "worker-style lookup or analysis with clear output and one final report; do "
        "not use it for open-ended CI/build/deploy/debug/browser/external-system/"
        "polling loops. wait=false means fire-and-follow-up, not fire-and-duplicate: "
        "do not continue the same scoped work in parallel, and end the parent turn "
        "after a short acknowledgement if there is no independent work that can "
        "safely proceed without the child result. The parent conversation is resumed "
        "or notified when the background delegation finishes. Completed results may include "
        "result_anchors for individual assistant messages; use tool-output anchor "
        "tools with the delegate call ID to inspect sections when available."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "task": {
                "type": "string",
                "description": (
                    "The outcome or question and relevant work boundaries. "
                    "For implementation, state the behavior and write scope."
                ),
            },
            "agent_id": {
                "type": "string",
                "description": (
                    "Required eligible secondary specialist ID from the dynamic target catalog."
                ),
            },
            "agent_profile_id": {
                "type": ["string", "null"],
                "description": (
                    "Optional runtime profile ID for the target agent. Profiles are "
                    "agent-local variants for provider/model/reasoning and prompt tuning; "
                    "they do not change identity, memory, permissions, or tools."
                ),
            },
            "context": {
                "type": "string",
                "description": (
                    "Relevant facts, exact references, and decisions the child needs "
                    "but does not already have. Mark assumptions as such."
                ),
            },
            "expected_output": {
                "type": "string",
                "description": (
                    "The useful answer or result and supporting evidence to return; "
                    "scale detail to the task."
                ),
            },
            "wait": {
                "type": "boolean",
                "description": (
                    "When true, blocks until the sub-session completes and returns "
                    "its output directly as the tool result. Multiple wait=true calls "
                    "in one turn run in parallel. When false, the sub-session "
                    "runs in the background and you receive a follow-up/resume "
                    "notification. Use false only for bounded, non-interactive "
                    "worker-style lookup or analysis with one final report when the "
                    "current conversation context exposes async background delegation; "
                    "do not duplicate the same scoped work in the parent turn."
                ),
                "default": False,
            },
        },
        "required": ["task", "agent_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
    dynamic_options=[
        ToolDynamicOption(
            path="$.agent_id",
            source="orchestration.delegate_targets",
        )
    ],
)

LIST_SUBSESSIONS_TOOL = ToolDefinition(
    name="list_subsessions",
    description=(
        "List child sub-sessions of the current session. Shows status, agent, "
        "task description, and result summary for each, keeping full result "
        "content out of the compact list. Use to check on "
        "background delegations."
    ),
    parameters={
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["active", "completed", "failed", "all"],
                "description": "Filter by status. Default: all.",
                "default": "all",
            },
        },
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

GET_SUBSESSION_TOOL = ToolDefinition(
    name="get_subsession",
    description=(
        "Get detailed status and output of a child sub-session. Returns the "
        "sub-session's current status, task description, result summary, durable "
        "result_content for completed children, and result_anchors for assistant "
        "message sections when available."
    ),
    parameters={
        "type": "object",
        "properties": {
            "session_id": {
                "type": "string",
                "description": "ID of the child sub-session to inspect.",
            },
        },
        "required": ["session_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

CANCEL_SUBSESSION_TOOL = ToolDefinition(
    name="cancel_subsession",
    description=(
        "Cancel a running child sub-session. The sub-session will be interrupted "
        "and marked as failed."
    ),
    parameters={
        "type": "object",
        "properties": {
            "session_id": {
                "type": "string",
                "description": "ID of the child sub-session to cancel.",
            },
        },
        "required": ["session_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

RETRY_SUBSESSION_TOOL = ToolDefinition(
    name="retry_subsession",
    description=(
        "Retry a failed, interrupted, or cancelled delegate task on a new derived "
        "child session. The original remains inspectable. This reruns the original "
        "task; use follow_up_subsession for a new instruction."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "session_id": {"type": "string", "description": "Terminal child session to retry."},
        },
        "required": ["session_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

FOLLOW_UP_SUBSESSION_TOOL = ToolDefinition(
    name="follow_up_subsession",
    description=(
        "Send a new instruction using a terminal delegate child's retained prior context. "
        "Creates a derived child because delegate history and results are immutable. "
        "Prefer this over a fresh delegate, but use only for the same bounded problem when "
        "the specialist role, responsibilities, "
        "tool/authority scope, and output contract remain compatible and the retained "
        "context is materially useful. Send the delta only, not repeated stable history. "
        "It preserves the source child's identity and capabilities; use a fresh isolated "
        "delegate for changed compatibility or an independent workstream."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "session_id": {"type": "string", "description": "Terminal child context to continue."},
            "instruction": {"type": "string", "description": "New specialist instruction."},
        },
        "required": ["session_id", "instruction"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

FORK_SUBSESSION_TOOL = ToolDefinition(
    name="fork_subsession",
    description=(
        "Branch from a terminal delegate child's retained prior context with a new "
        "instruction. Creates an independent derived child while preserving lineage. "
        "Use this only for an independent branch requiring inherited context to "
        "explore an alternative, when "
        "the prior child's role, responsibilities, tool/authority scope, and output "
        "contract remain compatible. It is not for an ordinary handoff, correction, or "
        "review. It preserves the source child's identity and capabilities; use a fresh "
        "delegate when compatibility changes."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "session_id": {"type": "string", "description": "Terminal child context to branch."},
            "instruction": {"type": "string", "description": "Instruction for the branch."},
        },
        "required": ["session_id", "instruction"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

# ---------------------------------------------------------------------------
# Task tool definitions
# ---------------------------------------------------------------------------

TASK_OUTCOME_PROPERTIES: dict[str, Any] = {
    "delivery_mode": {
        "type": "string",
        "enum": [
            "same_conversation",
            "preferred_channel",
            "latest_active_for_agent",
            "specific_conversation",
            "in_app_notifications",
            "silent",
        ],
        "description": (
            "Destination for terminal outcomes. Omit it on create: the default is this "
            "conversation (preferred_channel from a task step), so failures reach an agent; "
            "omitting it on update keeps the current value. App main chat is a channel. "
            "in_app_notifications (requires direct) sends every outcome only to the "
            "inbox, where no agent sees or repairs failures; use it only when the user "
            "explicitly asks for inbox-only results."
        ),
    },
    "delivery_target": {
        "type": ["string", "null"],
        "description": "Conversation ID for specific_conversation. Null clears on update.",
    },
    "completion_mode_family": {
        "type": "string",
        "enum": [family.value for family in CompletionModeFamily],
        "description": (
            "auto (Default) delivers successful results directly and uses an agent for other outcomes; "
            "default (Agent, legacy wire value) always uses agent handling; "
            "direct delivers every outcome without an agent turn, so no agent handles failures; "
            "use direct only when the user explicitly asks for notification-only results. "
            "Omit on create for auto; omitting it on update keeps the current value."
        ),
    },
    "allow_silent_completion": {"type": "boolean"},
    "on_finish_instructions": {
        "type": ["string", "null"],
        "maxLength": 8000,
        "description": "Optional Agent handling instructions. With auto (Default), they run only for non-success outcomes. No extra permissions. Null clears on update.",
    },
}


CREATE_TASK_TOOL = ToolDefinition(
    name="create_task",
    description=(
        "Create an autonomous task. Tasks are independent work units that run "
        "in the background through the workflow engine with multiple steps, "
        "evaluation, and review. Use for substantial work: implementing features, "
        "deep research, multi-step analysis. Use tasks when the work needs durable "
        "workflow-shaped lifecycle tracking, deliverables, evaluation/review, gates, "
        "or longer background persistence. The task runs independently — you "
        "define it and the result is delivered to the conversation when complete. "
        "Tasks can spawn their own sub-sessions internally. The task owner agent is "
        "the durable main agent for visibility, gates, logs, and delivery; workflow "
        "steps may still run on system specialist agents. Do not pass system:* "
        "specialist IDs such as system:implement here — use those with delegate() "
        "or as workflow step overrides. Do not assign a project unless an exact "
        "project name, source path prefix, or remote URL match exists."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "title": {
                "type": "string",
                "description": "Short task title (shown in task board).",
            },
            "description": {
                "type": "string",
                "description": "Detailed description of what the task should accomplish.",
            },
            "agent_id": {
                "type": "string",
                "description": (
                    "Optional durable workflow owner agent ID. Omit for normal workflow "
                    "tasks to use the current/main agent. Do not pass system:* specialist "
                    "agents such as system:implement; those execute delegated work or "
                    "workflow steps, but should not own persistent tasks."
                ),
            },
            "agent_profile_id": {
                "type": "string",
                "description": (
                    "Optional runtime profile ID for the task owner agent. Workflow steps "
                    "may override this with their own agent_profile_id."
                ),
            },
            "workflow_id": {
                "type": "string",
                "description": (
                    "Optional workflow template ID. If omitted, uses system:general-task."
                ),
            },
            "project_id": {
                "type": "string",
                "description": "Optional project ID. Only use when there is an exact project match.",
            },
            "status": {
                "type": "string",
                "enum": ["draft", "queued"],
                "description": "Use draft to create without starting; queued (default) starts normally.",
                "default": "queued",
            },
            "draft": {
                "type": "boolean",
                "description": "When true, create the task without enqueueing it.",
            },
            "priority": {
                "type": "integer",
                "description": "Priority (higher = more urgent). Default: 0.",
                "default": 0,
            },
            "expected_output": {
                "type": "string",
                "description": "What the final result should look like.",
            },
            "interaction_mode_override": {
                "type": "string",
                "enum": ["none", "explicit_gates", "step_requests"],
                "description": (
                    "Optional task-level interaction policy. Use 'none' only when the user "
                    "requested fully autonomous execution; otherwise omit to use the workflow default."
                ),
            },
            "escalation_timeout_seconds": {
                "type": "integer",
                "minimum": 1,
                "maximum": 86400,
                "description": "Optional task escalation wait in seconds. Overrides the agent and global timeout.",
            },
            "session_policy": {
                "type": "object",
                "description": (
                    "Optional Intaris session policy with allow_policies and deny_policies. "
                    "Prefer plain English strings for policy entries."
                ),
            },
            **TASK_OUTCOME_PROPERTIES,
        },
        "required": ["title", "description"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

LIST_TASKS_TOOL = ToolDefinition(
    name="list_tasks",
    description=(
        "List your tasks for the current agent. Shows task ID, title, status, "
        "priority, and workflow progress. Action tasks are hidden unless filtering "
        "by deliverable_id or action; use get_task to debug a run. With schedule_id, "
        "lists the runs that schedule created, newest first, for health checks such as "
        "repeated failures. Read-only, so it is also available in task steps and "
        "workflow programs."
    ),
    parameters={
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": [
                    "draft",
                    "queued",
                    "ready",
                    "running",
                    "paused",
                    "completed",
                    "failed",
                    "cancelled",
                    "all",
                ],
                "description": "Filter by status. Default: all.",
                "default": "all",
            },
            "project_id": {
                "type": "string",
                "description": "Optional project ID filter.",
            },
            "deliverable_id": {
                "type": "string",
                "description": "List action tasks for this deliverable's lineage.",
            },
            "action": {
                "type": "string",
                "description": "List action tasks with this declared action name.",
            },
            "schedule_id": {
                "type": "string",
                "description": "List the tasks one of your schedules created.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "description": "Maximum tasks to return. Default: 50.",
            },
        },
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

GET_TASK_TOOL = ToolDefinition(
    name="get_task",
    description=(
        "Get detailed status of a task including current workflow step, progress, and result."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the task to inspect.",
            },
        },
        "required": ["task_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

RESPOND_TASK_INPUT_TOOL = ToolDefinition(
    name="respond_task_input",
    description=(
        "Answer a paused task step question set. Use get_task first to inspect "
        "the pending questions and available context, then provide structured answers so the task can resume."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the paused task.",
            },
            "mode": {
                "type": "string",
                "enum": ["structured", "plain_text"],
                "description": "Reply mode. Rich clients should use structured.",
                "default": "structured",
            },
            "answers": {
                "type": "array",
                "description": "Answers to the pending question set.",
                "items": {
                    "type": "object",
                    "properties": {
                        "question_id": {"type": "string"},
                        "selected_option_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "default": [],
                        },
                        "custom_answer": {"type": "string"},
                    },
                    "required": ["question_id"],
                },
            },
        },
        "required": ["task_id", "answers"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

UPDATE_TASK_TOOL = ToolDefinition(
    name="update_task",
    description=(
        "Update a task that has not yet started executing (draft or queued). "
        "Can modify title, description, priority, workflow, delivery destination, or finish instructions. "
        "Omitted fields preserve existing values; nullable fields can be cleared with null."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the task to update.",
            },
            "title": {
                "type": "string",
                "description": "New title.",
            },
            "description": {
                "type": "string",
                "description": "New description.",
            },
            "priority": {
                "type": "integer",
                "description": "New priority.",
            },
            "workflow_id": {
                "type": "string",
                "description": "New workflow template ID.",
            },
            "project_id": {
                "type": ["string", "null"],
                "minLength": 1,
                "description": "Known project ID. Omitted preserves assignment; null removes it. "
                "Only use when there is an exact project match.",
            },
            "session_policy": {
                "type": "object",
                "description": (
                    "Optional replacement Intaris session policy with allow_policies "
                    "and deny_policies."
                ),
            },
            "escalation_timeout_seconds": {
                "type": ["integer", "null"],
                "minimum": 1,
                "maximum": 86400,
                "description": "Optional timeout override in seconds. Null clears it to inherit the agent/global timeout.",
            },
            **TASK_OUTCOME_PROPERTIES,
        },
        "required": ["task_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

CANCEL_TASK_TOOL = ToolDefinition(
    name="cancel_task",
    description="Cancel a task. Running tasks will be stopped; queued tasks will be removed.",
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the task to cancel.",
            },
        },
        "required": ["task_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)


def _task_control_mutation_tool(
    name: str,
    description: str,
    *,
    extra_properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
) -> ToolDefinition:
    properties: dict[str, Any] = {
        "task_id": {"type": "string", "description": "Owning task ID."},
        "expected_attempt": {
            "type": "integer",
            "minimum": 1,
            "description": "Current task attempt from get_task or refreshed task-control context.",
        },
    }
    properties.update(extra_properties or {})
    return ToolDefinition(
        name=name,
        description=description,
        parameters={
            "type": "object",
            "properties": properties,
            "required": ["task_id", "expected_attempt", *(required or [])],
        },
        source=ToolSource(type="builtin"),
        category="orchestration",
        read_only=False,
    )


ADD_TASK_NOTE_TOOL = _task_control_mutation_tool(
    "add_task_note",
    "Add a durable record-only note to the task without changing execution.",
    extra_properties={"body": {"type": "string", "minLength": 1}},
    required=["body"],
)

ADD_TASK_CONTEXT_TOOL = _task_control_mutation_tool(
    "add_task_context",
    "Add agreed context for the running task to consume at its next safe boundary.",
    extra_properties={
        "body": {"type": "string", "minLength": 1},
        "target_step": {"type": "string"},
    },
    required=["body"],
)

PAUSE_TASK_TOOL = _task_control_mutation_tool(
    "pause_task",
    "Cooperatively pause the owning running task.",
)
RESUME_TASK_TOOL = _task_control_mutation_tool(
    "resume_task",
    "Resume the owning paused task when it is not waiting for a gate or question.",
)
REQUEST_TASK_REVISION_TOOL = _task_control_mutation_tool(
    "request_task_revision",
    "Request an in-place task revision from an optional workflow step. Available in the owner's "
    "primary chat or the task-control chat. Use get_task first for expected_attempt.",
    extra_properties={
        "instruction": {"type": "string", "minLength": 1},
        "target_step": {"type": "string"},
    },
    required=["instruction"],
)


GET_TASK_OUTPUT_TOOL = ToolDefinition(
    name="get_task_output",
    description=(
        "Get the final output of a completed task. Returns a compact anchored summary "
        "of the latest approved delivering step, including content, claims, and structured "
        "outputs. Use list_tool_output_anchors or read_tool_output_anchor on this tool call "
        "for deeper sections when needed."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the task.",
            },
        },
        "required": ["task_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

GET_TASK_STEP_OUTPUT_TOOL = ToolDefinition(
    name="get_task_step_output",
    description=(
        "Get the output of a specific workflow step run. Select it by step_run_id, or by "
        "step_name and optional attempt for backward compatibility. Returns a compact anchored "
        "summary with the step output, evaluation, and todos. Use get_task first to inspect "
        "available steps and attempts, then use list_tool_output_anchors or read_tool_output_anchor "
        "on this tool call for deeper sections."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the task.",
            },
            "step_name": {
                "type": "string",
                "description": "Name of the step (e.g., 'plan', 'research', 'synthesize').",
            },
            "step_run_id": {
                "type": "string",
                "description": "Immutable step run ID. Prefer this for historical task attempts.",
            },
            "attempt": {
                "type": "integer",
                "description": "Optional attempt number. Omit to inspect the latest attempt.",
            },
        },
        "required": ["task_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

GET_TASK_STEP_LOGS_TOOL = ToolDefinition(
    name="get_task_step_logs",
    description=(
        "Inspect the recorded execution log for a specific workflow step run. Select it by "
        "step_run_id, or by step_name and optional attempt for backward compatibility. Returns a compact "
        "anchored event timeline including assistant messages, reasoning, tool calls, and tool results. "
        "Use read_tool_output_anchor on this tool call to drill into specific events, and use any call_id "
        "you find there with read_tool_output or search_tool_output to inspect full tool output."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the task.",
            },
            "step_name": {
                "type": "string",
                "description": "Name of the step to inspect.",
            },
            "step_run_id": {
                "type": "string",
                "description": "Immutable step run ID. Prefer this for historical task attempts.",
            },
            "attempt": {
                "type": "integer",
                "description": "Optional attempt number. Omit to inspect the latest attempt.",
            },
            "after_seq": {
                "type": "integer",
                "description": "Optional session event cursor. Use 0 for the start of the step session.",
                "default": 0,
            },
            "limit": {
                "type": "integer",
                "description": "Maximum session events to inspect. Default: 50.",
                "default": 50,
            },
        },
        "required": ["task_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

RETRY_TASK_TOOL = ToolDefinition(
    name="retry_task",
    description=(
        "Retry a failed task or a task paused at a workflow gate that offers Retry. "
        "For a failed task whose cause is known, add an instruction, optionally with "
        "from_step naming the failed step or an earlier step, to continue the same task "
        "with that instruction; earlier step outputs and history are kept. "
        "For a pause without a pending gate, question, or escalation, use resume_task "
        "with task_id and expected_attempt from the owner's primary chat or the task's "
        "control chat. Resolve pending user input or approvals through their own controls."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the task to retry.",
            },
            "instruction": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Failed tasks only: one-shot operator instruction for the resumed step."
                ),
            },
            "from_step": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Failed tasks only: workflow step to resume from, either the failed "
                    "step or an earlier one. Requires instruction. Defaults to the failed step."
                ),
            },
        },
        "required": ["task_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

RESOLVE_TASK_PAUSE_TOOL = ToolDefinition(
    name="resolve_task_pause",
    description=(
        "Resolve a paused workflow task gate. Use this when a task is paused and a human "
        "wants to retry the blocked step, continue anyway, or cancel the task. An optional "
        "note is passed into the next step as a one-shot operator instruction for retry or "
        "continue actions."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "ID of the paused task.",
            },
            "action": {
                "type": "string",
                "description": (
                    "How to resolve the paused workflow gate. Use one of the currently offered "
                    "pause actions, or use 'retry' as a convenience alias for the gate's "
                    "revise(...) action when available."
                ),
            },
            "note": {
                "type": "string",
                "description": (
                    "Optional human instruction to carry into the next step when retrying or "
                    "continuing."
                ),
            },
        },
        "required": ["task_id", "action"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)


# ---------------------------------------------------------------------------
# Tool collections by orchestration mode
# ---------------------------------------------------------------------------

_ALL_SUBSESSION_TOOLS = [
    DELEGATE_TOOL,
    RETRY_SUBSESSION_TOOL,
    FOLLOW_UP_SUBSESSION_TOOL,
    FORK_SUBSESSION_TOOL,
    LIST_SUBSESSIONS_TOOL,
    GET_SUBSESSION_TOOL,
    CANCEL_SUBSESSION_TOOL,
]

_TASK_STATUS_READ_TOOLS = [LIST_TASKS_TOOL, GET_TASK_TOOL]

_ALL_TASK_TOOLS = [
    CREATE_TASK_TOOL,
    LIST_TASKS_TOOL,
    GET_TASK_TOOL,
    GET_TASK_OUTPUT_TOOL,
    GET_TASK_STEP_OUTPUT_TOOL,
    GET_TASK_STEP_LOGS_TOOL,
    RESPOND_TASK_INPUT_TOOL,
    UPDATE_TASK_TOOL,
    CANCEL_TASK_TOOL,
    RETRY_TASK_TOOL,
    RESOLVE_TASK_PAUSE_TOOL,
    ADD_TASK_NOTE_TOOL,
    ADD_TASK_CONTEXT_TOOL,
    PAUSE_TASK_TOOL,
    RESUME_TASK_TOOL,
    REQUEST_TASK_REVISION_TOOL,
]

_CHAT_MODE_PROPERTY = {
    "type": "string",
    "enum": ["default", "plan", "build"],
    "description": (
        "Optional one-shot chat mode for this turn. Use plan for planning-only "
        "analysis, build for implementation-oriented execution after plan/review "
        "or when explicitly safe, or default for normal behavior."
    ),
    "default": "default",
}

_MANAGED_CONVERSATION_ID_PROPERTY = {
    "type": "string",
    "description": (
        "Agent work conversation: its conversation_id (conv_...) or link_id (mconv_...)."
    ),
}

AGENT_CONVERSATION_CREATE_TOOL = ToolDefinition(
    name="agent_conversation_create",
    description=(
        "Create a managed agent conversation: a normal main Cognis/Intaris conversation "
        "for another agent, controlled by this interactive chat. Use this when work "
        "needs a visible, inspectable, iterative agent session rather than a terminal "
        "delegate result or a structured workflow task. Target agent IDs must be "
        "primary/user agents; use delegate() for system specialist agents (`system:*`) "
        "available in this agent session. Not available in tasks. "
        "The new conversation does not inherit parent history; initial_message and "
        "attached artifacts supply its brief. "
        "With wait=false, this is "
        "fire-and-follow-up: after starting the managed turn, do "
        "not continue the same scoped work in parallel; finish the parent turn unless "
        "there is independent work that can safely proceed. The parent conversation "
        "will be resumed or notified when the managed turn finishes. Before creating, "
        "prefer reusing an existing relevant managed conversation via "
        "agent_conversation_send; create only when no suitable same-problem "
        "conversation exists or intentional separation is needed. Use "
        "agent_conversation_create(wait=false) for new visible iterative work loops "
        "outside the live channel, especially CI/build/deploy/debug/browser/"
        "external-system/polling workflows where the user may need to inspect or "
        "interact. For new implementation/debugging style managed conversations, "
        'prefer creating the first turn with chat_mode="plan"; after user or '
        "main-agent review, continue the same managed conversation with "
        'agent_conversation_send and chat_mode="build" instead of creating a '
        "duplicate. Clearly small read-only diagnostics may use default mode. Build "
        "mode is acceptable when explicitly requested or obviously safe."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "agent_id": {"type": "string", "description": "Target agent ID."},
            "agent_profile_id": {
                "type": "string",
                "description": (
                    "Optional explicit runtime profile ID for the target agent; overrides "
                    "agent_profile_mode. If omitted, startup selection follows the target "
                    "agent's Auto/Default setting, never the controller's profile. Eligible profile IDs "
                    "and descriptions are included in the dynamic target catalog."
                ),
            },
            "agent_profile_mode": {
                "type": "string",
                "enum": ["auto", "default"],
                "description": (
                    "Startup selection policy. Omission follows the target agent: Auto when "
                    "enabled, otherwise its configured default. Auto uses only agent-selectable "
                    "profiles and keeps the default unless sufficiently confident. Default "
                    "skips classification. An explicit agent_profile_id wins."
                ),
            },
            "title": {"type": "string", "description": "Conversation title."},
            "initial_message": {
                "type": "string",
                "description": "Self-contained first brief for this new managed conversation.",
            },
            "project_id": {
                "type": "string",
                "description": (
                    "Optional project the work belongs to, from list_projects. Omit to use this "
                    "conversation's project, or the target agent's default project when this "
                    "conversation has none. Set it when the work clearly belongs to another "
                    "project than those."
                ),
            },
            "artifact_ids": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 10,
            },
            "wait": {
                "type": "boolean",
                "description": (
                    "When true, wait for the started turn to finish before returning. "
                    "When false, start the turn asynchronously and rely on the follow-up/"
                    "resume notification instead of duplicating the same work in the parent."
                ),
                "default": False,
            },
            "chat_mode": _CHAT_MODE_PROPERTY,
        },
        "required": ["agent_id", "title", "initial_message"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
    dynamic_options=[
        ToolDynamicOption(
            path="$.agent_id",
            source="orchestration.managed_targets",
        )
    ],
)

AGENT_CONVERSATION_CREATE_CHANNEL_TOOL = ToolDefinition(
    name="agent_conversation_create_channel",
    description=(
        "Create a sender-owned managed channel conversation for one opaque observed target, "
        "including Cognis app users. Native recipients see the exchange in normal app chat, "
        "without access to the sender's execution session. Prefer this when feedback is useful. "
        "The objective, target identity, expiry, and tool allowlist are immutable. "
        "expires_at must be in the future and no more than 30 days away. "
        "Grant tools with allowed_tools, step_profile_id, or both (their union); only tools "
        "this turn may call and the target agent may use can be granted, and channels never "
        "get memory writes. Every granted tool is exposed directly to the channel agent. "
        "agent_conversation_send_controller and agent_conversation_complete are added "
        "automatically and can also be named explicitly in allowed_tools."
    ),
    parameters={
        "type": "object",
        "properties": {
            "target_ref": {"type": "string"},
            "agent_id": {"type": "string"},
            "agent_profile_id": {"type": "string"},
            "title": {"type": "string"},
            "objective": {
                "type": "string",
                "maxLength": MANAGED_CHANNEL_OBJECTIVE_MAX_CHARS,
            },
            "agent_profile_mode": dict(
                AGENT_CONVERSATION_CREATE_TOOL.parameters["properties"]["agent_profile_mode"]
            ),
            "initial_message": {"type": "string"},
            "artifact_ids": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 10,
            },
            "allowed_tools": {
                "type": "array",
                "items": {"type": "string"},
                "uniqueItems": True,
                "description": (
                    "Explicit tool names or stable IDs, including write_deliverable and "
                    "attach_artifact. The two fixed child control tools are always added. "
                    "Naming them explicitly does not grant any other tool."
                ),
            },
            "step_profile_id": {
                "type": "string",
                "description": (
                    "Step profile whose tool rules select granted tools, resolved once at "
                    "creation into the immutable allowlist; later profile edits do not change "
                    "the channel. Combined with allowed_tools as a union."
                ),
            },
            "expires_at": {
                "type": "string",
                "format": "date-time",
                "description": "Timezone-aware expiry, no more than 30 days in the future.",
            },
        },
        "required": [
            "target_ref",
            "agent_id",
            "objective",
            "initial_message",
            "expires_at",
        ],
        "additionalProperties": False,
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_SEND_TOOL = ToolDefinition(
    name="agent_conversation_send",
    description=(
        "Send a new turn into an existing managed agent conversation. Prefer this for "
        "same-problem continuation instead of creating a duplicate managed conversation, "
        "but only "
        "for the same bounded problem when the role, responsibilities, tools, authority, "
        "and output contract remain compatible and retained context is materially useful; "
        "otherwise create a fresh isolated child. This includes plan/debug to "
        'implementation handoffs with chat_mode="build". Reuse context the target '
        "already owns: send the new instruction and context delta, decisions, or changed "
        "acceptance criteria rather than repeating stable history or the parent transcript. "
        "Managed conversations never queue controller messages: "
        "when work is active, wait for it to finish or interrupt it before sending another "
        "message. With wait=false, this is fire-and-follow-up: do not "
        "continue the same scoped work in parallel after sending; finish the parent "
        "turn unless independent work can safely proceed. The parent conversation "
        "will be resumed or notified when the managed turn finishes."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "message": {
                "type": "string",
                "description": (
                    "New instruction plus the context delta needed for this continuation."
                ),
            },
            "artifact_ids": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 10,
            },
            "wait": {
                "type": "boolean",
                "description": (
                    "When true, wait for the submitted turn to finish. When false, "
                    "send asynchronously and rely on the follow-up/resume notification "
                    "instead of duplicating the same work in the parent."
                ),
                "default": False,
            },
            "chat_mode": _CHAT_MODE_PROPERTY,
        },
        "required": ["conversation_id", "message"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_WAIT_TOOL = ToolDefinition(
    name="agent_conversation_wait",
    description=(
        "Wait for the currently running turn in a managed agent conversation. Returns "
        "immediately when no turn is in progress. The parent join is bounded to 3600 seconds "
        "by default; timing out never cancels the managed child."
    ),
    parameters={
        "type": "object",
        "properties": {
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "timeout_seconds": {
                "type": "integer",
                "description": "Optional wait timeout in seconds (default 3600).",
                "default": 3600,
            },
        },
        "required": ["conversation_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

AGENT_CONVERSATION_SET_PROFILE_TOOL = ToolDefinition(
    name="agent_conversation_set_profile",
    description=(
        "Change the runtime profile for an idle managed agent conversation. The target "
        "profile must be enabled and agent-switchable for the managed agent. Active or "
        "queued turns must finish before the profile can be changed."
    ),
    parameters={
        "type": "object",
        "properties": {
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "agent_profile_id": {
                "type": "string",
                "description": "Agent-switchable runtime profile ID for the target agent.",
            },
            "reason": {
                "type": "string",
                "description": "Concise operational reason for changing the target profile.",
            },
        },
        "required": ["conversation_id", "agent_profile_id", "reason"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_INTERRUPT_TOOL = ToolDefinition(
    name="agent_conversation_interrupt",
    description="Interrupt the active turn in a managed agent conversation.",
    parameters={
        "type": "object",
        "properties": {
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "reason": {"type": "string", "description": "Optional interrupt reason."},
        },
        "required": ["conversation_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_RETRY_TOOL = ToolDefinition(
    name="agent_conversation_retry",
    description=(
        "Retry the last failed or interrupted Agent work turn in the same normal conversation. "
        "Use agent_conversation_send, not retry, when providing new instructions or clarification."
    ),
    parameters={
        "type": "object",
        "properties": {
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "wait": {
                "type": "boolean",
                "description": (
                    "When true, wait for the retried turn to finish. When false, rely on "
                    "the follow-up/resume notification and do not duplicate the same work "
                    "in the parent turn."
                ),
                "default": False,
            },
        },
        "required": ["conversation_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_FORK_TOOL = ToolDefinition(
    name="agent_conversation_fork",
    description=(
        "Fork a managed agent conversation and optionally start the fork with a message. "
        "Use this only for an independent branch requiring inherited context. Start "
        "initial independent review fresh; use agent_conversation_send for compatible "
        "re-review when retained investigative context remains materially useful. Start "
        "re-review fresh when that context is not useful. "
        "Use agent_conversation_send for same-problem continuation, handoff, or correction. "
        "Create a fresh isolated child when role, responsibility, tool/authority scope, "
        "or output contract changes."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "message": {"type": "string", "description": "Optional first message in the fork."},
            "wait": {"type": "boolean", "default": False},
            "chat_mode": _CHAT_MODE_PROPERTY,
        },
        "required": ["conversation_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_CLOSE_TOOL = ToolDefinition(
    name="agent_conversation_close",
    description="Close a managed agent conversation control link.",
    parameters={
        "type": "object",
        "properties": {
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "reason": {"type": "string", "description": "Optional close reason."},
        },
        "required": ["conversation_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_LIST_TOOL = ToolDefinition(
    name="agent_conversation_list",
    description="List managed agent conversations controlled by this user/chat.",
    parameters={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "Optional state filter, or all."},
            "kind": {
                "type": "string",
                "enum": ["agent", "channel"],
                "default": "agent",
            },
            "limit": {"type": "integer", "default": 25},
        },
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

AGENT_CONVERSATION_GET_TOOL = ToolDefinition(
    name="agent_conversation_get",
    description="Get current state for one managed agent conversation.",
    parameters={
        "type": "object",
        "properties": {
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
        },
        "required": ["conversation_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

AGENT_CONVERSATION_TAKE_OWNERSHIP_TOOL = ToolDefinition(
    name="agent_conversation_take_ownership",
    description=(
        "Take control of an idle or waiting managed channel conversation. "
        "The expected owner epoch provides compare-and-swap protection."
    ),
    parameters={
        "type": "object",
        "properties": {
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "expected_owner_epoch": {"type": "integer", "minimum": 1},
        },
        "required": ["conversation_id", "expected_owner_epoch"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_RECOVER_CHANNEL_TOOL = ToolDefinition(
    name="agent_conversation_recover_channel",
    description=(
        "Release either an expired managed channel route or an uncertain one-shot delivery "
        "route. Supply conversation_id with expected_owner_epoch for a managed route, or "
        "delivery_id for a one-shot route. The authority-checked action never retries delivery "
        "or replays held participant messages. Reconcile an uncertain outcome externally before "
        "any resend because the original one-shot idempotency key remains reserved. "
        "For early managed uncertain-route release, its controller must supply "
        "reconciliation_evidence. This never clears Signal cooldown or transport fences."
    ),
    parameters={
        "type": "object",
        "properties": {
            "conversation_id": _MANAGED_CONVERSATION_ID_PROPERTY,
            "delivery_id": {"type": "string"},
            "reconciliation_evidence": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "description": "External reconciliation evidence for early managed release. No secrets.",
            },
            "expected_owner_epoch": {"type": "integer", "minimum": 1},
            "reason": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "description": "Auditable reason for releasing the expired route.",
            },
        },
        "required": ["reason"],
        "oneOf": [
            {
                "required": ["conversation_id", "expected_owner_epoch"],
                "not": {"required": ["delivery_id"]},
            },
            {
                "required": ["delivery_id"],
                "not": {
                    "anyOf": [
                        {"required": ["conversation_id"]},
                        {"required": ["expected_owner_epoch"]},
                        {"required": ["reconciliation_evidence"]},
                    ]
                },
            },
        ],
        "additionalProperties": False,
    },
    examples=[
        {
            "conversation_id": "conv_target",
            "expected_owner_epoch": 1,
            "reason": "The external outcome was reconciled.",
        },
        {
            "delivery_id": "cdel_target",
            "reason": "The external outcome was reconciled.",
        },
    ],
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)


AGENT_CONVERSATION_SEND_CONTROLLER_TOOL = ToolDefinition(
    name="agent_conversation_send_controller",
    description=(
        "Send an explicit signal from a managed channel child to its controller. "
        "With wait=true, stop after the signal and wait for a private controller instruction."
    ),
    parameters={
        "type": "object",
        "properties": {
            "message": {"type": "string"},
            "wait": {"type": "boolean", "default": False},
        },
        "required": ["message", "wait"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

AGENT_CONVERSATION_COMPLETE_TOOL = ToolDefinition(
    name="agent_conversation_complete",
    description="Explicitly complete a managed channel conversation.",
    parameters={
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["completed", "cancelled", "failed"],
            },
            "summary": {"type": "string"},
        },
        "required": ["status"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

MANAGED_CHANNEL_CHILD_CONTROL_TOOLS = (
    AGENT_CONVERSATION_SEND_CONTROLLER_TOOL,
    AGENT_CONVERSATION_COMPLETE_TOOL,
)

_ALL_MANAGED_CONVERSATION_TOOLS = [
    AGENT_CONVERSATION_CREATE_TOOL,
    AGENT_CONVERSATION_CREATE_CHANNEL_TOOL,
    AGENT_CONVERSATION_SEND_TOOL,
    AGENT_CONVERSATION_SET_PROFILE_TOOL,
    AGENT_CONVERSATION_WAIT_TOOL,
    AGENT_CONVERSATION_INTERRUPT_TOOL,
    AGENT_CONVERSATION_RETRY_TOOL,
    AGENT_CONVERSATION_FORK_TOOL,
    AGENT_CONVERSATION_CLOSE_TOOL,
    AGENT_CONVERSATION_LIST_TOOL,
    AGENT_CONVERSATION_GET_TOOL,
    AGENT_CONVERSATION_TAKE_OWNERSHIP_TOOL,
    AGENT_CONVERSATION_RECOVER_CHANNEL_TOOL,
]


_SYNC_MANAGED_CONVERSATION_DESCRIPTIONS = {
    "agent_conversation_create": (
        "Create a managed agent conversation: a normal main Cognis/Intaris conversation "
        "for another agent, controlled by this interactive chat. Use this when work "
        "needs a visible, inspectable, iterative agent session rather than a terminal "
        "delegate result or a structured workflow task. Target agent IDs must be "
        "primary/user agents; use delegate() for system specialist agents (`system:*`) "
        "available in this agent session. On restricted task surfaces, the child is linked "
        "to the active step. The new conversation does not inherit parent history; "
        "initial_message and attached artifacts supply its brief. The started "
        "managed turn is joined before returning."
    ),
    "agent_conversation_send": (
        "Send a new turn into an existing managed agent conversation only for the same "
        "bounded problem with compatible role, responsibilities, tools, authority, and "
        "output contract and materially useful retained context. Send the context delta "
        "only. Start an initial independent review in a fresh conversation; use this "
        "existing conversation for re-review only when reviewer role, criteria, findings, "
        "dispositions, and retained investigative context remain compatible and useful. "
        "Create a fresh isolated child when compatibility or useful context is absent. "
        "On this conversation surface, the submitted managed turn is joined before returning."
    ),
    "agent_conversation_retry": (
        "Retry the last failed or interrupted Agent work turn in the same normal "
        "conversation. Use agent_conversation_send, not retry, when providing new "
        "instructions or clarification. On this conversation surface, the retried "
        "managed turn is joined before returning."
    ),
    "agent_conversation_fork": (
        "Fork a managed agent conversation and optionally start the fork with a "
        "message. Use only for an independent branch requiring inherited context, not "
        "an initial independent review, ordinary handoff, correction, or review. Start "
        "initial independent review fresh; use agent_conversation_send for compatible "
        "re-review when retained investigative context remains materially useful. Start "
        "re-review fresh when that context is not useful. "
        "On this conversation surface, a started managed turn in the fork is joined before "
        "returning."
    ),
}


def _managed_conversation_sync_tool(tool: ToolDefinition) -> ToolDefinition:
    """Return a managed-conversation tool schema without async wait controls."""

    parameters = copy.deepcopy(tool_input_schema(tool))
    properties = parameters.get("properties")
    if isinstance(properties, dict):
        properties.pop("wait", None)
    return _native_tool_with_input_schema(
        tool,
        parameters,
        description=_SYNC_MANAGED_CONVERSATION_DESCRIPTIONS.get(
            tool.name,
            (
                f"{tool.description} On this conversation surface, started turns "
                "are joined before returning."
            ),
        ),
    )


def _managed_conversation_default_wait_tool(
    tool: ToolDefinition, *, wait_default: bool
) -> ToolDefinition:
    """Return a managed-conversation tool schema with a surface-specific wait default."""

    if wait_default is False:
        return tool
    parameters = copy.deepcopy(tool_input_schema(tool))
    properties = parameters.get("properties")
    if not isinstance(properties, dict) or "wait" not in properties:
        return tool
    properties["wait"]["default"] = True
    return _native_tool_with_input_schema(
        tool,
        parameters,
        description=(
            f"{tool.description} On this conversation surface, wait defaults to true; "
            "set wait=false only when independent parent work can safely proceed."
        ),
    )


_SYNC_MANAGED_CONVERSATION_TOOLS = [
    _managed_conversation_sync_tool(AGENT_CONVERSATION_CREATE_TOOL),
    _managed_conversation_sync_tool(AGENT_CONVERSATION_SEND_TOOL),
    AGENT_CONVERSATION_SET_PROFILE_TOOL,
    AGENT_CONVERSATION_WAIT_TOOL,
    AGENT_CONVERSATION_INTERRUPT_TOOL,
    _managed_conversation_sync_tool(AGENT_CONVERSATION_RETRY_TOOL),
    _managed_conversation_sync_tool(AGENT_CONVERSATION_FORK_TOOL),
    AGENT_CONVERSATION_CLOSE_TOOL,
    AGENT_CONVERSATION_LIST_TOOL,
    AGENT_CONVERSATION_GET_TOOL,
    AGENT_CONVERSATION_RECOVER_CHANNEL_TOOL,
]

_TASK_PRIMARY_MANAGED_CONVERSATION_TOOLS = [
    tool
    for tool in _SYNC_MANAGED_CONVERSATION_TOOLS
    if tool.name
    not in {
        "agent_conversation_set_profile",
        "agent_conversation_recover_channel",
    }
]


LIST_WORKFLOWS_TOOL = ToolDefinition(
    name="list_workflows",
    description=(
        "List workflows visible to the current user. Returns summary metadata for both system "
        "and user-owned workflows."
    ),
    parameters={"type": "object", "properties": {}},
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

GET_WORKFLOW_TOOL = ToolDefinition(
    name="get_workflow",
    description="Get the full definition and metadata for one workflow.",
    parameters={
        "type": "object",
        "properties": {"workflow_id": {"type": "string", "description": "Workflow ID to inspect."}},
        "required": ["workflow_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=True,
)

_WORKFLOW_STEPS_DESCRIPTION = (
    "Workflow step definitions. Existing run/gate definitions remain supported. Deterministic "
    "steps use type tool_call, program, condition, or complete and exactly one same-named config. "
    "Program source is literal and never rendered; pass workflow data through typed inputs. "
    "A program runs only in a task or schedule the owner, or the owner's own primary agent in "
    "the owner's chat, configured; its tools are read-only unless allow_side_effects is true. "
    "Deterministic "
    "steps may use when, on_skip, on_error, and next, but cannot use agent, input, completion, review, "
    "question, or outcome-route fields. Expressions are constrained Jinja and must produce strict "
    "booleans. Named targets must exist and deterministic jump cycles are rejected. Run steps "
    "can compose a concise contract with objective, responsibilities, and defer_to. Example: "
    '{"name":"implement","type":"run","objective":"Implement the approved change.",'
    '"responsibilities":["Edit code","Run focused tests"],"defer_to":["review","commit"]}. '
    'Condition example: {"name":"has_items","type":"condition","condition":{"if":"{{ '
    'steps.fetch.outputs.items | length > 0 }}","then":"respond","else":"done"}}.'
)
_WORKFLOW_STEP_AUTHORING_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "type": {
            "type": "string",
            "enum": ["run", "gate", "tool_call", "program", "condition", "complete"],
        },
        "description": {"type": "string"},
        "prompt": {"type": "string"},
        "objective": {"type": "string", "minLength": 1},
        "responsibilities": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "defer_to": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "input": {
            "oneOf": [
                {"type": "object"},
                {"type": "string"},
                {"type": "array", "items": {"type": "string"}},
            ]
        },
        "completion": {"type": "object"},
        "agent_override": {"type": "string"},
        "agent_profile_id": {"type": "string"},
        "reasoning_effort": {"type": "string"},
        "allow_questions": {"type": "boolean"},
        "step_profile_id": {"type": "string"},
        "step_profile_mode": {"type": "string", "enum": ["soft", "hard"]},
        "step_profile": {"type": "object"},
        "gate": {"type": "object"},
        "on_reject": {"type": "object"},
        "outcome_routes": {"type": "array", "items": {"type": "object"}},
        "require_deliverable": {"type": "boolean"},
        "revision": {"type": "object"},
        "metadata_contract": {"type": "object"},
        "when": {"type": "string", "minLength": 1},
        "on_skip": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "content": {"type": "string"},
                "outputs": {"type": "object"},
                "metadata": {"type": "object"},
            },
            "required": ["summary"],
            "additionalProperties": False,
        },
        "on_error": {"type": "string", "enum": ["fail", "continue", "skip", "gate"]},
        "next": {"type": "string", "minLength": 1},
        "tool_call": {
            "type": "object",
            "properties": {
                "tool": {"type": "string", "minLength": 1},
                "args": {"type": "object"},
                "summary": {"type": "string"},
                "outputs": {"type": "object"},
                "fail_on_error": {"type": "boolean"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 3600},
                "allow_side_effects": {"type": "boolean"},
                "redact_args": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["tool"],
            "additionalProperties": False,
        },
        "program": {
            "type": "object",
            "properties": {
                "language": {"type": "string", "const": "python"},
                "description": {"type": "string", "minLength": 1},
                "code": {"type": "string", "minLength": 1},
                "inputs": {"type": "object"},
                "input_schema": {
                    "type": "object",
                    "required": ["type"],
                    "properties": {"type": {"const": "object"}},
                    "description": "JSON Schema for the separately rendered inputs object.",
                },
                "output_schema": {
                    "type": "object",
                    "required": ["type"],
                    "properties": {"type": {"const": "object"}},
                    "description": "JSON Schema for the single emitted object.",
                },
                "tools": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "pattern": "^(builtin|controller|mcp|skill):.+$",
                    },
                    "uniqueItems": True,
                    "description": "Explicit allowlist of canonical tool IDs.",
                },
                "limits": {
                    "type": "object",
                    "properties": {
                        "wall_seconds": {"type": "integer", "minimum": 1},
                        "max_calls": {"type": "integer", "minimum": 1},
                        "concurrency": {"type": "integer", "minimum": 1},
                        "output_bytes": {"type": "integer", "minimum": 1},
                    },
                    "additionalProperties": False,
                },
                "allow_side_effects": {
                    "type": "boolean",
                    "description": (
                        "Allow write-capable tools from the allowlist. Default false keeps "
                        "the program read-only. An interrupted program is never replayed."
                    ),
                },
            },
            "required": [
                "description",
                "code",
                "input_schema",
                "output_schema",
                "tools",
            ],
            "additionalProperties": False,
        },
        "condition": {
            "type": "object",
            "properties": {
                "if": {"type": "string", "minLength": 1},
                "then": {"type": "string", "minLength": 1},
                "else": {"type": "string", "minLength": 1},
                "output": {"type": "object"},
                "revision_source": {"type": "string", "minLength": 1},
                "max_loop_iterations": {"type": "integer", "minimum": 1, "maximum": 100},
                "on_exhausted": {
                    "type": "string",
                    "enum": ["continue", "fail", "gate"],
                },
            },
            "required": ["if"],
            "additionalProperties": False,
        },
        "complete": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["completed", "failed"]},
                "summary": {"type": "string", "minLength": 1},
                "content": {"type": "string"},
                "outputs": {"type": "object"},
                "notification": {"type": "object"},
                "delivery_mode_override": {
                    "type": "string",
                    "enum": [
                        "same_conversation",
                        "preferred_channel",
                        "latest_active_for_agent",
                        "specific_conversation",
                        "silent",
                    ],
                },
            },
            "required": ["summary"],
            "additionalProperties": False,
        },
    },
    "required": ["name", "type"],
}

_WORKFLOW_PRESENTATION_AUTHORING_SCHEMA = {
    "type": "object",
    "description": (
        "Optional user-facing phase grouping. Phases must cover every step exactly once, "
        "in canonical contiguous step order."
    ),
    "properties": {
        "phases": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "description": {"type": "string"},
                    "step_names": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "minLength": 1},
                    },
                },
                "required": ["id", "title", "step_names"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["phases"],
    "additionalProperties": False,
}


CREATE_WORKFLOW_TOOL = ToolDefinition(
    name="create_workflow",
    description="Create a new user-owned workflow definition.",
    parameters={
        "type": "object",
        "properties": {
            "workflow_id": {"type": "string", "description": "Optional workflow ID override."},
            "name": {"type": "string", "description": "Workflow name."},
            "description": {"type": "string", "description": "Workflow description."},
            "version": {"type": "integer", "description": "Workflow version number."},
            "criteria": {"type": "string", "description": "Workflow selection criteria."},
            "tags": {"type": "array", "items": {"type": "string"}},
            "interaction": {"type": "object", "description": "Workflow interaction config."},
            "defaults": {"type": "object", "description": "Default workflow completion config."},
            "presentation": _WORKFLOW_PRESENTATION_AUTHORING_SCHEMA,
            "steps": {
                "type": "array",
                "items": _WORKFLOW_STEP_AUTHORING_SCHEMA,
                "description": _WORKFLOW_STEPS_DESCRIPTION,
            },
        },
        "required": ["name", "steps"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

UPDATE_WORKFLOW_TOOL = ToolDefinition(
    name="update_workflow",
    description=(
        "Update a user-owned workflow definition. Active workflow references are protected. "
        "Omitted fields keep their current values. get_workflow output can be sent back "
        "unchanged: null means unset. To change one or a few steps, send step_patches "
        "instead of steps."
    ),
    parameters={
        "type": "object",
        "properties": {
            "workflow_id": {"type": "string", "description": "Workflow ID to update."},
            "name": {"type": "string"},
            "description": {"type": "string"},
            "version": {"type": "integer"},
            "criteria": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "interaction": {"type": "object"},
            "defaults": {"type": "object"},
            "presentation": _WORKFLOW_PRESENTATION_AUTHORING_SCHEMA,
            "steps": {
                "type": "array",
                "items": _WORKFLOW_STEP_AUTHORING_SCHEMA,
                "description": _WORKFLOW_STEPS_DESCRIPTION + " Replaces all steps.",
            },
            "step_patches": {
                "type": "array",
                "minItems": 1,
                "description": (
                    "Change named steps in place without resending the workflow. Each "
                    "patch sets top-level step fields; a null value removes the field. "
                    "A config such as tool_call is replaced as a whole. Cannot be "
                    "combined with steps. Example: "
                    '[{"name":"act","set":{"prompt":"New instructions."}}].'
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "set": {"type": "object", "minProperties": 1},
                    },
                    "required": ["name", "set"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["workflow_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

DELETE_WORKFLOW_TOOL = ToolDefinition(
    name="delete_workflow",
    capabilities=[ToolCapability.WRITE, ToolCapability.DESTRUCTIVE],
    description="Delete a user-owned workflow. Active workflow references are protected.",
    parameters={
        "type": "object",
        "properties": {"workflow_id": {"type": "string", "description": "Workflow ID to delete."}},
        "required": ["workflow_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

DUPLICATE_WORKFLOW_TOOL = ToolDefinition(
    name="duplicate_workflow",
    description="Duplicate a visible workflow into a new user-owned workflow.",
    parameters={
        "type": "object",
        "properties": {
            "workflow_id": {"type": "string", "description": "Workflow ID to duplicate."}
        },
        "required": ["workflow_id"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

_ALL_WORKFLOW_TOOLS = [
    LIST_WORKFLOWS_TOOL,
    GET_WORKFLOW_TOOL,
    CREATE_WORKFLOW_TOOL,
    UPDATE_WORKFLOW_TOOL,
    DELETE_WORKFLOW_TOOL,
    DUPLICATE_WORKFLOW_TOOL,
]

COMPOSE_AND_RUN_WORKFLOW_TOOL = ToolDefinition(
    name="compose_and_run_workflow",
    description=(
        "Advanced, rare operation: compose or adapt a custom multi-step workflow, then "
        "create a task or schedule from that custom workflow. Use only when no existing "
        "workflow can express the required step structure, evaluation, deliverables, or "
        "gates. Do not use for ordinary one-off work, ordinary recurring or timed work, "
        "or to create and immediately trigger a schedule. Use create_task for one-off "
        "work and manage_schedules for normal schedules, including schedules that use "
        "system:general-task. When creating a task here, omit agent_id for normal "
        "workflow ownership by the current/main agent; system:* specialists execute "
        "steps or delegated sub-sessions and must not own the persistent task."
    ),
    parameters={
        "type": "object",
        "properties": {
            **FEEDBACK_CHILD_PROPERTIES,
            "intent": {"type": "string", "description": "Distilled statement of the user's goal."},
            "context": {
                "type": "string",
                "description": "Relevant conversation and memory context.",
            },
            "title": {"type": "string", "description": "Optional task or schedule title override."},
            "expected_output": {"type": "string", "description": "Expected final result shape."},
            "skill_hints": {"type": "array", "items": {"type": "string"}},
            "template_hints": {"type": "array", "items": {"type": "string"}},
            "base_workflow_id": {
                "type": "string",
                "description": (
                    "Base workflow to adapt when custom structural changes are required. "
                    "To use an existing workflow unchanged, call create_task or "
                    "manage_schedules instead."
                ),
            },
            "decompose_skills": {
                "type": "string",
                "enum": ["auto", "always", "never"],
                "default": "auto",
            },
            "schedule": {
                "type": "object",
                "description": (
                    "Optional schedule for the newly composed custom workflow. Do not use "
                    "this field for ordinary schedule creation; use manage_schedules."
                ),
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "schedule_type": {"type": "string", "enum": ["cron", "interval", "one_shot"]},
                    "cron_expr": {"type": "string"},
                    "interval_seconds": {"type": "integer"},
                    "one_shot_at": {"type": "string"},
                    "timezone": {"type": "string"},
                    "enabled": {"type": "boolean"},
                    "max_concurrent_runs": {"type": "integer"},
                    "delete_after_run": {"type": "boolean"},
                    "interaction_mode_override": {
                        "type": "string",
                        "enum": ["none", "explicit_gates", "step_requests"],
                        "description": "Optional interaction policy for tasks created by this schedule. Defaults to none for scheduled tasks.",
                    },
                    "session_policy": {
                        "type": "object",
                        "description": "Optional Intaris session policy for tasks created by this schedule.",
                    },
                },
                "required": ["schedule_type"],
            },
            "delivery": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": [
                            "same_conversation",
                            "preferred_channel",
                            "latest_active_for_agent",
                            "specific_conversation",
                            "silent",
                            "in_app_notifications",
                        ],
                        "description": (
                            "Use same_conversation for work tied to this chat, "
                            "or preferred_channel for out-of-band task results. Omitted: "
                            "same_conversation for an immediate run, latest_active_for_agent "
                            "for a scheduled one, both with auto. in_app_notifications "
                            "(inbox only, requires direct) is for an "
                            "explicit user request; no agent handles its failures."
                        ),
                    },
                    "target": {"type": "string"},
                    "completion_mode_family": copy.deepcopy(
                        TASK_OUTCOME_PROPERTIES["completion_mode_family"]
                    ),
                    "allow_silent_completion": {"type": "boolean"},
                    "on_finish_instructions": {
                        "type": "string",
                        "maxLength": 8000,
                        "description": "Optional Agent handling instructions. With auto (Default), they run only for non-success outcomes. Not available with direct delivery; does not grant permissions.",
                    },
                },
            },
            "interaction_mode_override": {
                "type": "string",
                "enum": ["none", "explicit_gates", "step_requests"],
                "description": "Optional interaction policy for the created task. Omit to use the workflow default; use none only for fully autonomous work.",
            },
            "session_policy": {
                "type": "object",
                "description": "Optional Intaris session policy with allow_policies and deny_policies.",
            },
            "persist": {"type": "boolean", "default": False},
            "agent_id": {
                "type": "string",
                "description": (
                    "Optional durable task owner override. Omit for normal workflow "
                    "tasks to use the current/main agent. Do not pass system:* "
                    "specialist agents such as system:implement; those execute "
                    "delegated work or workflow steps, but should not own persistent tasks."
                ),
            },
            "agent_profile_id": {
                "type": "string",
                "description": (
                    "Optional runtime profile for the selected task/schedule agent. "
                    "Omit or pass null to use that agent's default profile. Workflow "
                    "steps may override this with their own agent_profile_id."
                ),
            },
            "priority": {"type": "integer", "default": 0},
        },
        "required": ["intent"],
    },
    source=ToolSource(type="builtin"),
    category="orchestration",
    read_only=False,
)

# Sync-only delegate for task steps (no wait parameter exposed — always sync)
_DELEGATE_SYNC_TOOL = _native_tool_with_input_schema(
    DELEGATE_TOOL,
    {
        "type": "object",
        "properties": {
            name: copy.deepcopy(DELEGATE_TOOL.parameters["properties"][name])
            for name in ("task", "agent_id", "context", "expected_output")
        },
        "required": ["task", "agent_id"],
    },
    name="delegate",
    description=(
        "Delegate work to a sub-session that runs synchronously. The sub-session "
        "executes the task and returns its output directly as the tool result. "
        "Use for focused sub-tasks within a workflow step. Multiple delegates "
        "can run in parallel via parallel tool calls. Target an eligible secondary "
        "specialist from the dynamic catalog. The child receives task, context, "
        "and expected_output, not the parent conversation; use these fields as "
        "one brief without repeating information."
    ),
)


def enrich_orchestration_target_catalog(
    tool: ToolDefinition,
    snapshot: OrchestrationTargetSnapshot | None,
) -> ToolDefinition:
    """Overlay one turn's target IDs and canonical metadata onto target tools."""

    if snapshot is None:
        return tool
    if tool.name == DELEGATE_TOOL.name:
        source = "orchestration.delegate_targets"
        targets = snapshot.delegate
    elif tool.name == AGENT_CONVERSATION_CREATE_TOOL.name:
        source = "orchestration.managed_targets"
        targets = snapshot.managed
    else:
        return tool

    schema = copy.deepcopy(tool_input_schema(tool))
    agent_field = schema.setdefault("properties", {}).setdefault("agent_id", {"type": "string"})
    if targets:
        agent_field["enum"] = [target.agent_id for target in targets]
    else:
        agent_field.pop("enum", None)
        schema["not"] = {}
    catalog_lines = []
    for target in targets:
        profiles = ", ".join(
            f"{profile['profile_id']}: {profile['description']}" for profile in target.profiles
        )
        summary = f"{target.agent_id} — {target.name}"
        if target.description:
            summary += f": {target.description}"
        if profiles:
            summary += f" [profiles: {profiles}]"
        catalog_lines.append(summary)
    base_description = str(agent_field.get("description") or "").rstrip()
    catalog = "\n".join(f"- {line}" for line in catalog_lines) or "- none"
    agent_field["description"] = f"{base_description}\n\nEligible targets for this turn:\n{catalog}"
    enriched = _native_tool_with_input_schema(tool, schema)
    operations = []
    for operation in enriched.native_operations or []:
        options = [
            option.model_copy(update={"values": [target.as_dynamic_option() for target in targets]})
            if option.source == source
            else option
            for option in operation.dynamic_options
        ]
        operations.append(operation.model_copy(update={"dynamic_options": options}))
    if not operations:
        return enriched
    payload = enriched.model_dump(mode="python")
    payload["descriptor"] = None
    payload["native_operations"] = operations
    return ToolDefinition.model_validate(payload)


def orchestration_target_tool_available(
    tool: ToolDefinition,
    snapshot: OrchestrationTargetSnapshot | None,
) -> bool:
    """Return whether a target-creating tool has at least one discoverable target."""

    if snapshot is None:
        return True
    if tool.name == DELEGATE_TOOL.name:
        return bool(snapshot.delegate)
    if tool.name in {
        AGENT_CONVERSATION_CREATE_TOOL.name,
        AGENT_CONVERSATION_FORK_TOOL.name,
    }:
        return bool(snapshot.managed)
    return True


def orchestration_tools(
    mode: OrchestrationMode = OrchestrationMode.FULL,
    *,
    expose_delegate_wait_option: bool = True,
    expose_managed_conversation_tools: bool = True,
    expose_managed_conversation_wait_option: bool = True,
    managed_conversation_wait_default: bool = False,
    expose_task_tools: bool = True,
    expose_workflow_tools: bool = True,
    expose_compose_workflow_tool: bool = True,
) -> list[ToolDefinition]:
    """Return orchestration tool definitions for the given mode.

    FULL: Sub-session tools plus optional managed-conversation, task, and
    workflow tools according to the conversation-surface policy.
    TASK_PRIMARY: Sync delegate, task-owned managed-conversation controls, and
    task and workflow management.
    DELEGATE_SYNC_ONLY: Only sync delegate.
    NONE: No orchestration tools (sub-sessions).
    """
    if mode == OrchestrationMode.NONE:
        return []
    if mode == OrchestrationMode.TASK_PRIMARY:
        return [
            _DELEGATE_SYNC_TOOL,
            *_TASK_PRIMARY_MANAGED_CONVERSATION_TOOLS,
            *_ALL_TASK_TOOLS,
            *_ALL_WORKFLOW_TOOLS,
        ]
    if mode == OrchestrationMode.DELEGATE_SYNC_ONLY:
        return [_DELEGATE_SYNC_TOOL, *_TASK_STATUS_READ_TOOLS]
    # FULL mode. The delegate schema and managed-conversation tools can be
    # narrowed by conversation-surface policy while preserving the same
    # OrchestrationMode for runtime authorization.
    subsession_tools = list(_ALL_SUBSESSION_TOOLS)
    if not expose_delegate_wait_option:
        subsession_tools[0] = _DELEGATE_SYNC_TOOL
    tools = subsession_tools
    if expose_managed_conversation_tools:
        tools += (
            [
                _managed_conversation_default_wait_tool(
                    tool,
                    wait_default=managed_conversation_wait_default,
                )
                for tool in _ALL_MANAGED_CONVERSATION_TOOLS
            ]
            if expose_managed_conversation_wait_option
            else _SYNC_MANAGED_CONVERSATION_TOOLS
        )
    if expose_task_tools:
        tools += _ALL_TASK_TOOLS
    if expose_workflow_tools:
        tools += _ALL_WORKFLOW_TOOLS
    if expose_compose_workflow_tool:
        tools.append(COMPOSE_AND_RUN_WORKFLOW_TOOL)
    return tools


def is_orchestration_tool(tool_name: str) -> bool:
    """Return True when the tool is handled as a controller directive."""
    return tool_name in ORCHESTRATION_TOOL_NAMES


def is_subsession_tool(tool_name: str) -> bool:
    """Return True for sub-session management tools."""
    return tool_name in SUBSESSION_TOOL_NAMES


def is_task_tool(tool_name: str) -> bool:
    """Return True for task management tools."""
    return tool_name in TASK_TOOL_NAMES


def is_managed_conversation_tool(tool_name: str) -> bool:
    """Return True for agent work control tools."""

    return tool_name in MANAGED_CONVERSATION_TOOL_NAMES


def is_workflow_tool(tool_name: str) -> bool:
    """Return True for workflow management tools."""
    return tool_name in WORKFLOW_TOOL_NAMES


def is_composition_tool(tool_name: str) -> bool:
    """Return True for workflow composition tools."""

    return tool_name in COMPOSITION_TOOL_NAMES


# ---------------------------------------------------------------------------
# Delegate handler (creates child session)
# ---------------------------------------------------------------------------


async def handle_delegate_tool_call(
    tool_call: ToolCall,
    *,
    session_manager: Any | None = None,
    session: Any | None = None,
    agent: Any | None = None,
    agent_registry: Any | None = None,
    wait: bool | None = None,
    workspace_root: str | None = None,
    working_directory: str | None = None,
    creation_participant: SessionCreationParticipant | None = None,
) -> tuple[ToolResult, SessionModel | None]:
    """Handle the delegate tool call — creates a child session.

    Returns a ``(ToolResult, child_session)`` tuple.  *child_session* is
    ``None`` when the session layer is unavailable or creation failed.
    """
    args = tool_call.arguments

    if session_manager is not None and session is not None and agent is not None:
        target_agent_id = str(args.get("agent_id") or "").strip()
        if agent_registry is None:
            target_error = OrchestrationTargetError(
                code="delegate_target_validation_unavailable",
                message="Delegate target validation is unavailable.",
            )
        else:
            try:
                target_agent = await OrchestrationTargetService(agent_registry).require(
                    OrchestrationTargetMode.DELEGATE,
                    target_agent_id=target_agent_id,
                    controller_agent=agent,
                    user_email=getattr(session, "user_email", ""),
                )
                target_error = None
            except OrchestrationTargetError as exc:
                target_error = exc
        if target_error is not None:
            return (
                ToolResult(
                    output=json.dumps(
                        {
                            "status": "error",
                            "code": target_error.code,
                            "mode": "delegate",
                            "call_id": tool_call.call_id,
                            "message": str(target_error),
                        },
                        sort_keys=True,
                    ),
                    is_error=True,
                    metadata={"orchestration": True, "mode": "delegate"},
                ),
                None,
            )
        explicit_profile_id = normalize_agent_profile_id(args.get("agent_profile_id"))
        child_agent_profile_id = explicit_profile_id
        if child_agent_profile_id is not None:
            try:
                resolve_agent_profile(
                    target_agent,
                    child_agent_profile_id,
                    source="delegate_explicit",
                )
            except ValueError as exc:
                return (
                    ToolResult(
                        output=json.dumps(
                            {
                                "status": "error",
                                "mode": "delegate",
                                "call_id": tool_call.call_id,
                                "message": str(exc),
                            },
                            sort_keys=True,
                        ),
                        is_error=True,
                        metadata={"orchestration": True, "mode": "delegate"},
                    ),
                    None,
                )

        try:
            effective_wait = bool(args.get("wait", False) if wait is None else wait)
            child_session = await session_manager.create_child_session(
                parent_session=session,
                mode="delegate_sync" if effective_wait else "delegate_async",
                task_description=args.get("task", ""),
                agent_id=target_agent_id,
                effective_agent_id=target_agent_id,
                parent_agent=agent,
                agent_profile_id=child_agent_profile_id,
                expected_output=args.get("expected_output"),
                delegation_metadata=tool_call.runtime_metadata.get("delegate_lineage"),
                **(
                    {"session_id": tool_call.runtime_metadata["reserved_child_session_id"]}
                    if tool_call.runtime_metadata.get("reserved_child_session_id")
                    else {}
                ),
                workspace_root=workspace_root,
                working_directory=working_directory,
                **(
                    {"creation_participant": creation_participant}
                    if creation_participant is not None
                    else {}
                ),
            )
            if tool_call.runtime_metadata.get("reserved_child_session_id"):
                child_session = await session_manager.resolve_reserved_child_continuation(
                    child_session
                )
            return (
                ToolResult(
                    output=json.dumps(
                        {
                            "status": "accepted",
                            "mode": "delegate",
                            "wait": effective_wait,
                            "call_id": tool_call.call_id,
                            "session_id": child_session.session_id,
                            "agent_profile_id": child_session.agent_profile_id,
                            "message": (
                                "Delegation created. Waiting for completion."
                                if effective_wait
                                else "Delegation created. Working in background."
                            ),
                        },
                        sort_keys=True,
                    ),
                    metadata={
                        "orchestration": True,
                        "mode": "delegate",
                        "wait": effective_wait,
                    },
                ),
                child_session,
            )
        except Exception as exc:
            from cognis.core.task_execution import StaleTaskExecutionOwner
            from cognis.core.task_recovery_errors import TaskRecoveryBlocked
            from cognis.providers.guardrails.errors import IntarisDependencyError

            if isinstance(
                exc, (StaleTaskExecutionOwner, TaskRecoveryBlocked, IntarisDependencyError)
            ):
                raise
            if tool_call.runtime_metadata.get("reserved_child_session_id"):
                raise TaskRecoveryBlocked(
                    "Delegation provisioning could not be reconciled; its reservation is retained."
                ) from exc
            requested_agent_id = args.get("agent_id") or getattr(agent, "agent_id", "")
            if isinstance(exc, ValueError) and str(exc).startswith("Unknown agent:"):
                error_code = "delegate_agent_not_found"
                message = f"Agent '{requested_agent_id}' not found."
            elif isinstance(exc, ValueError):
                error_code = "delegate_child_session_invalid"
                message = "Delegated child session request is invalid."
            else:
                error_code = "delegate_child_session_creation_failed"
                message = "Unable to create delegated child session."
            logger.exception(
                "Delegate child session creation failed: call_id=%s parent_session_id=%s "
                "requested_agent_id=%s",
                tool_call.call_id,
                getattr(session, "session_id", None),
                requested_agent_id,
            )
            return (
                ToolResult(
                    output=json.dumps(
                        {
                            "status": "error",
                            "code": error_code,
                            "mode": "delegate",
                            "call_id": tool_call.call_id,
                            "message": message,
                        },
                        sort_keys=True,
                    ),
                    is_error=True,
                    metadata={"orchestration": True, "mode": "delegate"},
                ),
                None,
            )

    # Stub response when session layer is not available
    return (
        ToolResult(
            output=json.dumps(
                {
                    "status": "accepted",
                    "mode": "delegate",
                    "call_id": tool_call.call_id,
                    "message": "Delegation request accepted.",
                },
                sort_keys=True,
            ),
            metadata={"orchestration": True, "mode": "delegate"},
        ),
        None,
    )
