"""Strict public schemas for the Chat v2 sync contract."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from cognis.api.models import DeliverableResponse
from cognis.models.artifact import AttachmentRef
from cognis.models.config import GenerationPerformanceSnapshot
from cognis.models.deliverable import TaskOutputPresentation
from cognis.models.feedback import IncludedFeedback, SubmissionReceipt, WorkDiffSourceRef

SchemaVersion = Literal[2]
ChatMode = Literal["default", "plan", "build"]
TimelineScopeKind = Literal["conversation", "session", "task_step"]
WorkCategory = Literal["files", "commands", "mutations", "artifacts", "deliverables"]
FilePreviewOmissionReason = Literal[
    "not_persisted",
    "retention_expired",
    "projection_budget",
    "sensitive",
]
ActivityOverviewDetail = Literal["lightweight", "full"]
TimelineItemStatus = Literal[
    "pending",
    "running",
    "waiting",
    "complete",
    "failed",
    "cancelled",
    "denied",
    "compacted",
    "skipped",
]
ChatResetReason = Literal[
    "cursor_invalid",
    "cursor_expired",
    "projection_version_changed",
    "lineage_changed",
    "history_compacted",
    "range_too_large",
    "server_restart_lost_runtime",
    "unsupported_cursor",
]


class StrictModel(BaseModel):
    """Base model for v2 public contracts."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, strict=True)


class ClientPerformanceRequest(StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        strict=True,
        allow_inf_nan=False,
    )

    metric: Literal[
        "cached_restore_ms",
        "timeline_fresh_ms",
        "activity_overview_cache_fresh_ms",
        "activity_overview_cache_stale_ms",
        "activity_overview_cache_miss_ms",
        "activity_overview_request_success_ms",
        "activity_overview_request_error_ms",
        "activity_overview_request_aborted_ms",
        "activity_overview_request_deduplicated_ms",
    ]
    duration_ms: float = Field(ge=0, le=300_000)


def _ensure_canonical_timeline_items(items: list[TimelineItem]) -> None:
    """Ensure canonical snapshot/sync containers cannot carry volatile items."""

    for item in items:
        if not item.stable:
            raise ValueError("canonical timeline items must have stable=true")


class SourceRef(StrictModel):
    """Reference to a canonical source event used to project a timeline item."""

    store: str
    session_id: str
    seq: int = Field(ge=0)
    event_id: str | None = None
    event_type: str


class TimelineScope(StrictModel):
    """Verified identity of one independently synchronized timeline view."""

    key: str
    kind: TimelineScopeKind
    conversation_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    step_run_id: str | None = None
    parent_session_id: str | None = None
    label: str | None = None
    status: str | None = None
    missing_stream: bool = False
    _server_authoritative: bool = PrivateAttr(default=False)

    @model_validator(mode="after")
    def _validate_identity(self) -> TimelineScope:
        expected_key: str
        if self.kind == "conversation":
            if not self.conversation_id:
                raise ValueError("conversation scope requires conversation_id")
            expected_key = f"conversation:{self.conversation_id}"
        elif self.kind == "session":
            if not self.session_id:
                raise ValueError("session scope requires session_id")
            expected_key = f"session:{self.session_id}"
        else:
            if not self.task_id or not self.step_run_id:
                raise ValueError("task_step scope requires task_id and step_run_id")
            expected_key = f"task_step:{self.step_run_id}"
        if self.key != expected_key:
            raise ValueError("timeline scope key does not match scope identity")
        return self


class FileDiffRef(StrictModel):
    """Minimal file-diff reference rendered by tool and file-diff cards."""

    path: str
    diff: str
    status: str | None = None
    old_path: str | None = None
    binary: bool = False
    generated: bool = False
    truncated: bool = False
    preview_omitted: bool = False
    preview_omission_reason: FilePreviewOmissionReason | None = None
    path_id: str | None = None
    path_generation_id: str | None = None
    occurred_at: str | None = None
    source_item_id: str | None = None
    relative_path: str | None = None
    root_label: str | None = None
    root_name: str | None = None
    root_id: str | None = None
    additions: int | None = Field(default=None, ge=0)
    deletions: int | None = Field(default=None, ge=0)
    content_truncated: bool = False
    source_workstream: WorkstreamRef | None = None
    feedback_source: WorkDiffSourceRef | None = None


class ThinkingBlock(StrictModel):
    """One rendered thinking block."""

    id: str
    title: str | None = None
    content: str
    status: Literal["running", "complete", "failed"] | None = None
    started_at: str | None = None
    completed_at: str | None = None
    duration_ms: int | None = Field(default=None, ge=0)


class QuestionSpec(StrictModel):
    """Structured question rendered in a question-set card."""

    id: str
    question: str
    header: str | None = None
    options: list[dict[str, Any]] = Field(default_factory=list)
    multiple: bool = False
    allow_custom: bool = False
    required: bool = True


class TimelineItemBase(StrictModel):
    """Common fields for all timeline items."""

    id: str
    kind: str
    sort_key: str
    source_refs: list[SourceRef] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None
    status: TimelineItemStatus | None = None
    stable: bool = True


class TaskOutcomeReference(StrictModel):
    """The task run that produced a result or initiated handling."""

    task_id: str
    title: str
    status: str
    attempt_number: int = Field(ge=1)


class GoalNoticeDetails(StrictModel):
    """Goal state carried by a goal turn or goal outcome notice."""

    condition: str
    # "set" or "active" (a goal turn starts), or the goal's resulting status.
    status: str
    turn: int | None = Field(default=None, ge=0)
    max_turns: int | None = Field(default=None, ge=1)
    decision: str | None = None
    feedback: str | None = None


class MessageTimelineItem(TimelineItemBase):
    kind: Literal["message"] = "message"
    role: Literal["user", "assistant", "system"]
    content: str
    message_id: str
    task_outcome: TaskOutcomeReference | None = None
    goal: GoalNoticeDetails | None = None
    client_message_id: str | None = None
    message_metadata: dict[str, Any] | None = None
    client_txn_id: str | None = None
    turn_id: str | None = None
    assistant_phase_index: int | None = Field(default=None, ge=0)
    turn_cycle_index: int | None = Field(default=None, ge=0)
    notice_id: str | None = None
    notice_kind: str | None = None
    notice_scope: str | None = None
    notice_resolved: bool = False
    retry_reason: str | None = None
    retry_source_turn_id: str | None = None
    reason_class: str | None = None
    provider_id: str | None = None
    model: str | None = None
    retry_after_seconds: float | None = Field(default=None, ge=0)
    provider_retry_after_seconds: float | None = Field(default=None, ge=0)
    retry_at: str | None = None
    attempt: int | None = Field(default=None, ge=0)
    max_attempts: int | None = Field(default=None, ge=0)
    attempts: int | None = Field(default=None, ge=0)
    attempts_per_cycle: int | None = Field(default=None, ge=0)
    continuation_attempts: int | None = Field(default=None, ge=0)
    recoverable: bool | None = None
    follow_up_conversation_id: str | None = None
    follow_up_session_id: str | None = None
    attachments: list[AttachmentRef] = Field(default_factory=list)
    partial: bool = False
    text_streaming: bool | None = None
    chat_mode: ChatMode | None = None
    chat_mode_source: str | None = None


class ThinkingTimelineItem(TimelineItemBase):
    kind: Literal["thinking"] = "thinking"
    message_id: str | None = None
    turn_id: str | None = None
    assistant_phase_index: int | None = Field(default=None, ge=0)
    turn_cycle_index: int | None = Field(default=None, ge=0)
    blocks: list[ThinkingBlock] = Field(default_factory=list)
    active_title: str | None = None


class ToolCallTimelineItem(TimelineItemBase):
    kind: Literal["tool_call"] = "tool_call"
    call_id: str
    tool_name: str
    # Frozen linkage from a nested program call to its outer execution. These
    # fields are presentation metadata only; call IDs and sort keys stay canonical.
    parent_call_id: str | None = None
    program_id: str | None = None
    kernel_generation: str | int | None = None
    display_name: str | None = None
    turn_id: str | None = None
    assistant_phase_index: int | None = Field(default=None, ge=0)
    turn_cycle_index: int | None = Field(default=None, ge=0)
    # Structured, named tool arguments (path/command/pattern/query/title/...).
    # The client renders concise per-tool subtitles and rich bodies from these;
    # ``arguments_preview`` remains the raw-payload fallback string.
    arguments: dict[str, Any] | None = None
    arguments_preview: str | None = None
    result_preview: str | None = None
    streamed_output: str | None = None
    is_error: bool = False
    duration_ms: int | None = Field(default=None, ge=0)
    attachments: list[AttachmentRef] = Field(default_factory=list)
    file_diffs: list[FileDiffRef] = Field(default_factory=list)
    output_size: int | None = Field(default=None, ge=0)
    truncated: bool = False
    has_full_output: bool = False
    recovery_call_id: str | None = None
    tool_output_artifact_id: str | None = None
    evaluation: dict[str, Any] | None = None
    # Live tool progress (apply_patch streaming, etc). Runtime-overlay only.
    progress_phase: str | None = None
    progress_input_chars: int | None = Field(default=None, ge=0)
    progress_input_lines: int | None = Field(default=None, ge=0)
    progress_complete: bool | None = None
    managed_conversation: dict[str, Any] | None = None
    # Delegation details folded onto the delegate tool call so it renders as a
    # single rich, auto-expanding tool call (title/progress/todos) rather than a
    # separate delegation card. Populated only for delegate/fork tool calls.
    delegation: dict[str, Any] | None = None


class DelegationTimelineItem(TimelineItemBase):
    kind: Literal["delegation"] = "delegation"
    child_session_id: str
    turn_id: str | None = None
    assistant_phase_index: int | None = Field(default=None, ge=0)
    turn_cycle_index: int | None = Field(default=None, ge=0)
    agent_id: str | None = None
    used_agent_id: str | None = None
    title: str | None = None
    summary: str | None = None
    status: TimelineItemStatus
    result_summary: str | None = None
    result_anchors: dict[str, str] | None = None
    todos: list[dict[str, Any]] | None = None
    tool_call_count: int | None = Field(default=None, ge=0)
    max_tool_calls: int | None = Field(default=None, ge=0)
    last_tool: str | None = None


class ManagedConversationTimelineItem(TimelineItemBase):
    kind: Literal["managed_conversation"] = "managed_conversation"
    managed_conversation_id: str
    agent_id: str
    title: str | None = None
    status: TimelineItemStatus
    result_summary: str | None = None


class TaskTimelineItem(TimelineItemBase):
    kind: Literal["task"] = "task"
    task_id: str
    title: str
    workflow_id: str | None = None
    workflow_step: str | None = None
    status: TimelineItemStatus
    result_summary: str | None = None
    deliverable_ids: list[str] = Field(default_factory=list)
    attempt_number: int = Field(default=1, ge=1)
    failure_reason: str | None = None
    partial_result: TaskOutputPresentation | None = None
    attachments: list[AttachmentRef] = Field(default_factory=list)


class QuestionSetTimelineItem(TimelineItemBase):
    kind: Literal["question_set"] = "question_set"
    request_id: str
    title: str | None = None
    questions: list[QuestionSpec] = Field(default_factory=list)
    status: Literal["waiting", "complete", "cancelled"]


class AuthChallengeTimelineItem(TimelineItemBase):
    kind: Literal["auth_challenge"] = "auth_challenge"
    challenge_id: str
    challenge_kind: str
    label: str
    message: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    required_fields: list[str] = Field(default_factory=list)
    status: Literal["waiting", "complete", "cancelled", "failed"]


class CredentialRequestTimelineItem(TimelineItemBase):
    kind: Literal["credential_request"] = "credential_request"
    credential_request_id: str
    credential_id: str
    credential_kind: str
    label: str
    description: str | None = None
    required_fields: list[str] = Field(default_factory=list)
    status: Literal["waiting", "complete", "cancelled", "failed"]


class UserInteractionAnswer(StrictModel):
    """One safe, user-visible answer from a resolved interaction."""

    question: str | None = None
    answer: str


class UserInteractionTimelineItem(TimelineItemBase):
    """A user action that resolved a non-message interaction."""

    kind: Literal["user_interaction"] = "user_interaction"
    interaction_id: str
    interaction_type: str
    origin_call_id: str | None = None
    origin_tool_name: str | None = None
    title: str
    summary: str | None = None
    answers: list[UserInteractionAnswer] = Field(default_factory=list)
    status: Literal["complete", "cancelled", "denied", "failed"]


class TodoStateTimelineItem(TimelineItemBase):
    kind: Literal["todo_state"] = "todo_state"
    todos: list[dict[str, Any]] = Field(default_factory=list)


class ArtifactTimelineItem(TimelineItemBase):
    kind: Literal["artifact"] = "artifact"
    artifact_id: str
    filename: str
    mime_type: str | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    title: str | None = None


class AssistantDeliverableTimelineItem(TimelineItemBase):
    kind: Literal["assistant_deliverable"] = "assistant_deliverable"
    task_outcome: TaskOutcomeReference | None = None
    turn_id: str | None = None
    deliverable_id: str
    lineage_id: str | None = None
    revision: int | None = None
    format: str
    title: str | None = None
    content: str | None = None
    render_metadata: dict[str, Any] | None = None
    export_metadata: dict[str, Any] | None = None
    deliverable: DeliverableResponse | None = None


class FileDiffTimelineItem(TimelineItemBase):
    kind: Literal["file_diff"] = "file_diff"
    file_diffs: list[FileDiffRef] = Field(default_factory=list)
    title: str | None = None


class HandoffTimelineItem(TimelineItemBase):
    kind: Literal["handoff"] = "handoff"
    text: str
    focus: str = ""
    source_session_id: str
    source_seq: int = Field(ge=0)
    status: Literal["running", "complete", "failed"] = "complete"
    error: str | None = None
    recipient_conversation_id: str | None = None


class RecapArtifact(StrictModel):
    """Artifact metadata carried by a persisted conversation recap."""

    id: str
    title: str
    mime_type: str
    size_bytes: int = Field(ge=0)


class RecapTimelineItem(TimelineItemBase):
    kind: Literal["recap"] = "recap"
    text: str
    source_session_id: str
    source_seq: int = Field(ge=1)
    auto: bool = False
    stats_version: int = 1
    file_diffs_omitted: bool = False
    scope: Literal["legacy", "recent_window"] = "legacy"
    deliverables: list[dict[str, str]] = Field(default_factory=list)
    artifacts: list[RecapArtifact] = Field(default_factory=list)
    files: list[dict[str, Any]] = Field(default_factory=list)


class HookLifecycle(StrictModel):
    """Presentation metadata only; never a parent model-context message."""

    trigger: str | None = None
    run_id: str
    hook_id: str
    status: str
    child_conversation_id: str | None = None
    child_session_id: str | None = None
    task_id: str | None = None
    outcome: str | None = None
    outcome_partial: bool = False
    outcome_available: bool | None = None
    result_anchors: list[dict[str, Any]] = Field(default_factory=list)
    result_truncated: bool = False
    result_original_length: int | None = None


class NoticeTimelineItem(TimelineItemBase):
    kind: Literal["notice"] = "notice"
    level: Literal["info", "warning"]
    title: str
    message: str | None = None
    hook: HookLifecycle | None = None


class CompactionTimelineItem(TimelineItemBase):
    kind: Literal["compaction"] = "compaction"
    status: Literal["running", "compacted", "failed", "skipped"] = "compacted"
    session_id: str | None = None
    previous_session_id: str | None = None
    summary_preview: str
    summary: str | None = None
    method: str
    turns_compacted: int = Field(default=0, ge=0)
    events_compacted: int = Field(default=0, ge=0)
    trigger: str | None = None
    reason: str | None = None
    previous_usage_percentage: float | None = None
    effective_usage_percentage: float | None = None
    hard_pressure_exceeded: bool = False
    used_timeout_fallback: bool = False


class ErrorTimelineItem(TimelineItemBase):
    kind: Literal["error"] = "error"
    turn_id: str | None = None
    level: Literal["error"] = "error"
    title: str
    message: str | None = None
    error_detail: str | None = None
    error_code: str | None = None
    recoverable: bool = False


TimelineItem = Annotated[
    MessageTimelineItem
    | ThinkingTimelineItem
    | ToolCallTimelineItem
    | DelegationTimelineItem
    | ManagedConversationTimelineItem
    | TaskTimelineItem
    | QuestionSetTimelineItem
    | AuthChallengeTimelineItem
    | CredentialRequestTimelineItem
    | UserInteractionTimelineItem
    | TodoStateTimelineItem
    | ArtifactTimelineItem
    | AssistantDeliverableTimelineItem
    | FileDiffTimelineItem
    | RecapTimelineItem
    | HandoffTimelineItem
    | NoticeTimelineItem
    | CompactionTimelineItem
    | ErrorTimelineItem,
    Field(discriminator="kind"),
]


class TurnCycleState(StrictModel):
    turn_id: str
    turn_cycle_index: int
    lifecycle_status: Literal["open", "complete"] = "complete"
    has_tool_activity: bool = False


class TimelineWindow(StrictModel):
    items: list[TimelineItem] = Field(default_factory=list)
    cycle_states: list[TurnCycleState] = Field(default_factory=list)
    history_window_reduced: bool = False
    has_more_before: bool = False
    before_cursor: str | None = None
    # Snapshots set this once has_more_before also counts root-session events
    # dropped by the window budget. Older controllers omit it, so clients do not
    # trust their "no older history" for device records written before the fix.
    # Remove together with the client's historyStartVerified device marker.
    history_start_exact: bool = False

    @model_validator(mode="after")
    def _validate_canonical_items(self) -> TimelineWindow:
        _ensure_canonical_timeline_items(self.items)
        if self.has_more_before and self.before_cursor is None:
            raise ValueError("timeline with older history must include a before cursor")
        if not self.has_more_before and self.before_cursor is not None:
            raise ValueError("timeline without older history must not include a before cursor")
        return self


class RuntimeActiveTurn(StrictModel):
    turn_id: str
    primary_client_message_id: str | None = None
    session_id: str
    status: Literal["starting", "running", "waiting", "cancelling"]
    chat_mode: ChatMode | None = None
    chat_mode_source: str | None = None
    started_at: str | None = None
    updated_at: str | None = None
    retry_at: str | None = None
    retry_reason: str | None = None
    provider_id: str | None = None
    model: str | None = None


RuntimeLifecycle = Literal[
    "active",
    "inactive",
    "recoverable",
    "terminal",
    "relinquished",
    "legacy",
]


class RuntimeAuthority(StrictModel):
    """Durable lifecycle identity used to order runtime overlays."""

    protocol: Literal["runtime_authority_v1"] = "runtime_authority_v1"
    direct_request_id: str
    turn_id: str
    fencing_token: int = Field(ge=0)
    lifecycle: RuntimeLifecycle
    source_epoch: str | None = None
    source_revision: int | None = Field(default=None, ge=0)


class BoundaryReceipt(StrictModel):
    session_id: str
    seq: int = Field(ge=1)
    queue_id: str
    client_message_id: str


class RuntimeOverlaySnapshot(StrictModel):
    runtime_epoch: str
    runtime_revision: int = Field(ge=0)
    generated_at: str
    has_active_turn: bool
    active_turn: RuntimeActiveTurn | None = None
    authority: RuntimeAuthority | None = None
    volatile_items: list[TimelineItem] = Field(default_factory=list)
    volatile_items_complete: bool = False
    cycle_states: list[TurnCycleState] = Field(default_factory=list)
    context_usage: dict[str, Any] | None = None
    last_generation: GenerationPerformanceSnapshot | None = None
    boundary_receipts: list[BoundaryReceipt] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_active_turn_consistency(self) -> RuntimeOverlaySnapshot:
        if not self.has_active_turn and self.active_turn is not None:
            raise ValueError("active_turn must be null when has_active_turn is false")
        if (
            self.authority is not None
            and self.authority.lifecycle == "active"
            and not self.has_active_turn
        ):
            raise ValueError("active runtime authority requires an active turn")
        for item in self.volatile_items:
            if item.stable:
                raise ValueError("runtime volatile_items must have stable=false")
        return self


class ConversationSummary(StrictModel):
    conversation_id: str
    title: str | None = None
    agent_id: str
    agent_profile_id: str | None = None
    project_id: str | None = None
    status: str = "active"
    active_session_id: str | None = None
    last_message_at: str | None = None
    last_read_at: str | None = None
    has_message_history: bool = False


class QueueMessage(StrictModel):
    queue_id: str
    client_message_id: str | None = None
    client_txn_id: str | None = None
    content: str
    kind: Literal["automatic_continuation"] | None = None
    continuation_reason: str | None = None
    attachments: list[AttachmentRef] = Field(default_factory=list)
    position: int = Field(ge=0)
    created_at: str | None = None
    updated_at: str | None = None
    status: Literal["queued", "recoverable", "committing"] = "queued"
    cancel_requested: bool = False
    can_edit: bool = False


class QueueState(StrictModel):
    messages: list[QueueMessage] = Field(default_factory=list)
    queued_count: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_count(self) -> QueueState:
        if self.queued_count != len(self.messages):
            raise ValueError("queued_count must match messages length")
        return self


class ConversationStateView(StrictModel):
    state_version: int = Field(ge=0)
    snapshot_generated_at: str
    capabilities: list[str] = Field(default_factory=list)
    active_turn: dict[str, Any] = Field(default_factory=dict)
    pending: dict[str, Any] = Field(default_factory=dict)
    active_session: dict[str, Any] = Field(default_factory=dict)
    task: dict[str, Any] | None = None


class ChatSnapshot(StrictModel):
    schema_version: SchemaVersion = 2
    projection_version: str
    scope: TimelineScope
    conversation: ConversationSummary | None = None
    timeline: TimelineWindow
    state: ConversationStateView
    queue: QueueState
    runtime: RuntimeOverlaySnapshot
    activity_overview: ActivityOverviewResponse | None = None
    cursor: str
    server_time: str


class TodoProgress(StrictModel):
    total: int = Field(ge=0)
    completed: int = Field(ge=0)
    in_progress: int = Field(ge=0)


class WorkstreamRef(StrictModel):
    key: str
    kind: str
    parent_key: str | None = None
    root_key: str
    edge_kind: str
    ordinal: int = Field(ge=0)
    conversation_id: str | None = None
    session_id: str
    event_store_session_id: str
    task_id: str | None = None
    step_run_id: str | None = None
    link_id: str | None = None
    title: str
    agent_id: str
    agent_profile_id: str | None = None
    status: str
    attempt: int | None = None
    step_name: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    current: bool = False
    superseded: bool = False
    summary: WorkSummary | None = None
    activity_state: Literal["ongoing", "active", "closed"] | None = None
    activity_scope_id: str | None = None
    completion_reason: str | None = None
    completed_at: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    active_turn_id: str | None = None
    execution_turn_id: str | None = None
    runtime_selection_revision: int | None = None
    runtime_recorded_at: str | None = None
    agent_display_name: str | None = None
    agent_avatar_url: str | None = None
    backing_session_count: int = Field(default=1, ge=1)
    backing_session_ids: list[str] = Field(default_factory=list)
    todo_progress: TodoProgress | None = None
    execution_state: (
        Literal[
            "idle",
            "queued",
            "running",
            "waiting",
            "recovering",
            "completed",
            "failed",
            "cancelled",
        ]
        | None
    ) = None


class WorkDeliverable(StrictModel):
    deliverable_id: str
    created_at: str | None = None
    updated_at: str | None = None
    lineage_id: str | None = None
    revision: int | None = None
    sort_key: str = ""
    format: str
    title: str | None = None
    content: str | None = None
    content_preview_truncated: bool = False
    recoverable: bool = True
    display_only: bool = False
    render_metadata: dict[str, Any] | None = None
    export_metadata: dict[str, Any] | None = None
    source_workstream: WorkstreamRef | None = None


class WorkFileStat(StrictModel):
    path: str
    path_id: str
    path_generation_id: str | None = None
    relative_path: str | None = None
    root_label: str | None = None
    root_name: str | None = None
    root_id: str | None = None
    additions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    preview_available: bool = False
    source_workstream: WorkstreamRef | None = None


class WorkMutationEvent(StrictModel):
    id: str
    call_id: str
    sort_key: str
    created_at: str | None = None
    updated_at: str | None = None
    tool_name: str
    display_name: str | None = None
    category: str
    operation_kind: str
    status: TimelineItemStatus
    duration_ms: int | None = Field(default=None, ge=0)
    error: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    result_preview: str | None = None
    streamed_output: str | None = None
    evaluation: dict[str, Any] | None = None
    output_size: int | None = Field(default=None, ge=0)
    truncated: bool = False
    has_full_output: bool = False
    recovery_call_id: str | None = None
    tool_output_artifact_id: str | None = None
    paths: list[str] = Field(default_factory=list)
    file_stats: list[WorkFileStat] = Field(default_factory=list)
    file_diffs: list[FileDiffRef] = Field(default_factory=list)
    diffs_truncated: bool = False
    total_file_count: int = Field(default=0, ge=0)
    omitted_file_count: int = Field(default=0, ge=0)
    omitted_file_stat_count: int = Field(default=0, ge=0)
    file_stats_recoverable: bool = False
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    source_workstream: WorkstreamRef | None = None


class WorkCommandEvent(StrictModel):
    id: str
    call_id: str
    sort_key: str
    created_at: str | None = None
    updated_at: str | None = None
    tool_name: str = "bash"
    display_name: str | None = None
    command: str | None = None
    description: str | None = None
    workdir: str | None = None
    status: TimelineItemStatus
    duration_ms: int | None = Field(default=None, ge=0)
    exit_code: int | None = None
    error: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    evaluation: dict[str, Any] | None = None
    preview: str | None = None
    preview_truncated: bool = False
    has_full_output: bool = False
    recovery_call_id: str | None = None
    tool_output_artifact_id: str | None = None
    output_size: int | None = Field(default=None, ge=0)
    source_workstream: WorkstreamRef | None = None


class WorkArtifact(StrictModel):
    artifact_id: str
    lineage_id: str | None = None
    revision: int | None = None
    latest_revision: int | None = None
    created_at: str | None = None
    updated_at: str | None = None
    sort_key: str = ""
    filename: str
    mime_type: str | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    title: str | None = None
    source_workstream: WorkstreamRef | None = None


class WorkSummary(StrictModel):
    mutations: int = Field(ge=0)
    commands: int = Field(ge=0)
    changed_files: int = Field(ge=0)
    artifacts: int = Field(ge=0)
    deliverables: int = Field(default=0, ge=0)
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    omitted_files: int = Field(default=0, ge=0)


class WorkActivityRootRef(StrictModel):
    kind: Literal["conversation", "task"]
    conversation_id: str | None = None
    task_id: str | None = None
    step_run_id: str | None = None
    title: str | None = None


class WorkActivityAgentRef(StrictModel):
    agent_id: str
    display_name: str
    avatar_url: str | None = None


class WorkActivityProjectRef(StrictModel):
    project_id: str
    name: str


class WorkActivityItem(StrictModel):
    activity_scope_id: str
    scope: TimelineScope
    root: WorkActivityRootRef
    agent: WorkActivityAgentRef
    project: WorkActivityProjectRef | None = None
    status: str
    last_activity_at: str
    summary: WorkSummary | None = None
    materialization: Literal["live", "catching_up", "partial", "failed"]


class WorkActivityListResponse(StrictModel):
    items: list[WorkActivityItem] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False


class WorkFileHistoryRequest(StrictModel):
    scope: TimelineScope
    path_generation_id: str = Field(min_length=1, max_length=128)
    before: str | None = Field(default=None, max_length=4096)
    limit: int = Field(default=50, ge=1, le=100)


class WorkRefreshRequest(StrictModel):
    scope: TimelineScope


class WorkRefreshResponse(StrictModel):
    accepted: Literal[True] = True
    scope: TimelineScope
    session_count: int = Field(ge=0)


class WorkFileHistoryResponse(StrictModel):
    scope: TimelineScope
    path_generation_id: str
    items: list[FileDiffRef] = Field(default_factory=list)
    before_cursor: str | None = None
    has_more_before: bool = False


class WorkMaterialization(StrictModel):
    state: Literal["live", "catching_up", "partial", "failed"] = "live"
    completed_streams: int = Field(default=0, ge=0)
    total_streams: int = Field(default=0, ge=0)
    covered_events: int = Field(default=0, ge=0)
    target_events: int = Field(default=0, ge=0)
    failed_streams: int = Field(default=0, ge=0)
    retry_after_ms: int | None = Field(default=None, ge=0)


class ActivityRecentItem(StrictModel):
    id: str
    category: WorkCategory
    session_id: str
    occurred_at: str
    status: TimelineItemStatus | None = None
    title: str | None = None


class ActivityRecentWork(StrictModel):
    commands: list[WorkCommandEvent] = Field(default_factory=list, max_length=10)
    mutations: list[WorkMutationEvent] = Field(default_factory=list, max_length=10)
    files: list[WorkMutationEvent] = Field(default_factory=list, max_length=10)
    artifacts: list[WorkArtifact] = Field(default_factory=list, max_length=10)
    deliverables: list[WorkDeliverable] = Field(default_factory=list, max_length=10)


class ActivityOverviewResponse(StrictModel):
    action_trigger: dict[str, str] | None = None
    schema_version: SchemaVersion = 2
    detail: ActivityOverviewDetail = "lightweight"
    projection_version: str
    scope: TimelineScope
    summary: WorkSummary
    materialization: WorkMaterialization
    workstreams: list[WorkstreamRef] = Field(default_factory=list)
    recent: dict[WorkCategory, list[ActivityRecentItem]] = Field(default_factory=dict)
    recent_work: ActivityRecentWork = Field(default_factory=ActivityRecentWork)
    graph_fingerprint: str
    work_revision: int = Field(default=0, ge=0)
    graph_revision: int = Field(default=0, ge=0)
    overview_revision: str
    graph_truncated: bool = False
    server_time: str


class WorkProjectionResponse(StrictModel):
    schema_version: SchemaVersion = 2
    detail: ActivityOverviewDetail = "full"
    projection_version: str
    scope: TimelineScope
    final_deliverable: WorkDeliverable | None = None
    deliverables: list[WorkDeliverable] = Field(default_factory=list)
    workstreams: list[WorkstreamRef] = Field(default_factory=list)
    graph_fingerprint: str | None = None
    graph_truncated: bool = False
    work_revision: int = Field(default=0, ge=0)
    graph_revision: int = Field(default=0, ge=0)
    mutations: list[WorkMutationEvent] = Field(default_factory=list)
    commands: list[WorkCommandEvent] = Field(default_factory=list)
    removed_call_ids: list[str] = Field(default_factory=list)
    artifacts: list[WorkArtifact] = Field(default_factory=list)
    summary: WorkSummary
    materialization: WorkMaterialization = Field(default_factory=WorkMaterialization)
    has_more_before: bool = False
    before_cursor: str | None = None
    server_time: str


class UpsertTimelineItemOp(StrictModel):
    op: Literal["upsert_item"] = "upsert_item"
    item: TimelineItem

    @model_validator(mode="after")
    def _validate_canonical_item(self) -> UpsertTimelineItemOp:
        _ensure_canonical_timeline_items([self.item])
        return self


class RemoveTimelineItemOp(StrictModel):
    op: Literal["remove_item"] = "remove_item"
    id: str
    reason: str | None = None


class ReplaceConversationOp(StrictModel):
    op: Literal["replace_conversation"] = "replace_conversation"
    conversation: ConversationSummary


class ReplaceStateOp(StrictModel):
    op: Literal["replace_state"] = "replace_state"
    state: ConversationStateView


class ReplaceQueueOp(StrictModel):
    op: Literal["replace_queue"] = "replace_queue"
    queue: QueueState


class ResetOp(StrictModel):
    op: Literal["reset"] = "reset"
    reason: ChatResetReason


ChatViewOp = Annotated[
    UpsertTimelineItemOp
    | RemoveTimelineItemOp
    | ReplaceConversationOp
    | ReplaceStateOp
    | ReplaceQueueOp
    | ResetOp,
    Field(discriminator="op"),
]


class ChatSyncResponse(StrictModel):
    schema_version: SchemaVersion = 2
    projection_version: str
    scope: TimelineScope
    conversation_id: str | None = None
    cursor_before: str
    cursor_after: str
    ops: list[ChatViewOp] = Field(default_factory=list)
    cycle_states: list[TurnCycleState] = Field(default_factory=list)
    runtime: RuntimeOverlaySnapshot | None = None
    reset_required: bool = False
    reset_reason: ChatResetReason | None = None
    has_more: bool = False
    server_time: str

    @model_validator(mode="after")
    def _validate_reset(self) -> ChatSyncResponse:
        if self.reset_required and self.reset_reason is None:
            raise ValueError("reset_reason is required when reset_required is true")
        return self


class ChatRealtimeFrame(StrictModel):
    type: Literal["chat_v2_frame"] = "chat_v2_frame"
    schema_version: SchemaVersion = 2
    projection_version: str
    scope: TimelineScope
    conversation_id: str | None = None
    cursor_before: str
    cursor_after: str
    ops: list[ChatViewOp] = Field(default_factory=list)
    cycle_states: list[TurnCycleState] = Field(default_factory=list)
    runtime: RuntimeOverlaySnapshot | None = None
    server_time: str


MAX_MESSAGE_ATTACHMENTS = 20


class SendMessageV2Request(StrictModel):
    client_message_id: str = Field(min_length=1, max_length=128)
    content: str = Field(default="", max_length=100_000)
    attachments: list[AttachmentRef] = Field(
        default_factory=list, max_length=MAX_MESSAGE_ATTACHMENTS
    )
    chat_mode: ChatMode | None = None
    feedback: IncludedFeedback | None = None

    @model_validator(mode="after")
    def _validate_content_or_attachment(self) -> SendMessageV2Request:
        if not self.content.strip() and not self.attachments and self.feedback is None:
            raise ValueError("content, attachments, or feedback are required")
        return self


class CommandV2Request(StrictModel):
    content: str = Field(min_length=1, max_length=100_000)


class RetryProviderOption(StrictModel):
    """One visible same-model provider without a known active rate limit."""

    provider_id: str
    display_name: str
    model: str


class RetryProviderOptionsResponse(StrictModel):
    """Alternatives scoped to the current rate-limited turn."""

    turn_id: str | None = None
    provider_id: str | None = None
    model: str | None = None
    options: list[RetryProviderOption] = Field(default_factory=list)


class ForkAssistantMessageV2Request(StrictModel):
    """Identify one completed assistant message as a conversation fork point."""

    source_session_id: str = Field(min_length=1, max_length=128)
    source_seq: int = Field(ge=0)


class ForkAssistantMessageV2Response(StrictModel):
    """Result of forking a conversation at a completed assistant message."""

    conversation_id: str
    session_id: str
    source_session_id: str
    source_seq: int = Field(ge=0)
    copied: bool
    server_time: str


class SideThreadAnchor(StrictModel):
    """UTF-16 locator of an Explain selection on canonical transcript text."""

    source_item_id: str = Field(min_length=1, max_length=512)
    source_event_id: str | None = Field(default=None, max_length=512)
    field_path: list[Annotated[str, Field(max_length=128)]] = Field(max_length=16)
    start: int = Field(ge=0)
    end: int = Field(ge=1)
    text_digest: str = Field(min_length=1, max_length=128)


class SideThread(StrictModel):
    """A private side thread; visible only to its requester."""

    thread_id: str
    conversation_id: str
    kind: Literal["explain", "btw"]
    status: Literal["running", "completed", "failed"]
    anchor: SideThreadAnchor | None
    after_item_id: str | None
    question: str
    answer_preview: str | None
    turn_count: int = Field(ge=0)
    follow_up_allowed: bool
    created_at: str
    updated_at: str


class SideThreadCreateRequest(StrictModel):
    kind: Literal["explain"]
    anchor: SideThreadAnchor
    quote: str = Field(min_length=1, max_length=4000)
    context_before: str | None = Field(default=None, max_length=2000)
    context_after: str | None = Field(default=None, max_length=2000)
    question: str | None = Field(default=None, max_length=4000)


class SideThreadMessageRequest(StrictModel):
    content: str = Field(min_length=1, max_length=8000)


class SideThreadListResponse(StrictModel):
    threads: list[SideThread]


class SideThreadUpdatedMessage(StrictModel):
    """WebSocket message delivered only to the thread's requester."""

    type: Literal["side_thread_updated"]
    thread: SideThread


class SideThreadDeltaMessage(StrictModel):
    """Live answer text of a running side-thread turn, sent only to the requester.

    ``text`` is the full text of model response ``cycle`` so far (replace, not
    append); ``seq`` increases per thread so stale messages can be dropped.
    """

    type: Literal["side_thread_delta"]
    thread_id: str
    conversation_id: str
    turn_id: str
    cycle: int = Field(ge=0)
    text: str
    seq: int = Field(ge=0)


class CommandV2Response(StrictModel):
    conversation_id: str
    client_txn_id: str
    status: Literal["completed", "duplicate"]
    result_type: str
    text: str
    data: dict[str, Any] = Field(default_factory=dict)
    server_time: str


class MessageAdmissionV2Response(StrictModel):
    """Durable processing metadata for an accepted message, without its content."""

    conversation_id: str
    client_txn_id: str
    client_message_id: str
    turn_id: str
    status: Literal[
        "queued",
        "claimed",
        "running",
        "absorbing",
        "recoverable",
        "completed",
        "failed",
        "cancelled",
        "absorbed",
        "ambiguous",
    ]
    started: bool
    admission_order: int = Field(ge=0)
    before_client_message_id: str | None = None
    input_persisted: bool = Field(
        default=False,
        description="Exact canonical user input confirmed; false means unconfirmed, not absent.",
    )


class SendMessageV2Response(StrictModel):
    status: Literal["accepted", "queued", "duplicate"]
    client_txn_id: str
    client_message_id: str
    conversation_id: str
    message_id: str | None = None
    queue_id: str | None = None
    cursor: str | None = None
    server_time: str
    feedback_receipt: SubmissionReceipt | None = None


class ControlMutationV2Request(StrictModel):
    client_txn_id: str = Field(min_length=1, max_length=128)


class QueueUpdateV2Request(StrictModel):
    client_txn_id: str = Field(min_length=1, max_length=128)
    content: str = Field(min_length=1, max_length=100_000)


class QueueMutationResponse(StrictModel):
    conversation_id: str
    client_txn_id: str
    status: Literal["deleted", "updated", "duplicate"]
    queue: QueueState
    cursor: str | None = None
    runtime: RuntimeOverlaySnapshot | None = None
    server_time: str


class CancelTurnV2Response(StrictModel):
    conversation_id: str
    client_txn_id: str
    status: Literal["cancelled", "idle", "duplicate"]
    runtime: RuntimeOverlaySnapshot | None = None
    server_time: str


class BackgroundToolCallV2Response(StrictModel):
    """Accepted request to move a running foreground tool call to the background.

    The tool call's own terminal result reports the handoff; ``status`` only
    says whether the executor accepted the request now or had already done so.
    """

    conversation_id: str
    call_id: str
    tool_name: str
    status: Literal["requested", "already_requested"]
    server_time: str


class RetryTurnV2Response(StrictModel):
    conversation_id: str
    client_txn_id: str
    turn_id: str
    status: Literal["accepted", "duplicate"]
    runtime: RuntimeOverlaySnapshot | None = None
    server_time: str


class TimelineBackfillResponse(StrictModel):
    schema_version: SchemaVersion = 2
    projection_version: str
    scope: TimelineScope
    conversation_id: str | None = None
    items: list[TimelineItem] = Field(default_factory=list)
    cycle_states: list[TurnCycleState] = Field(default_factory=list)
    history_window_reduced: bool = False
    has_more_before: bool = False
    before_cursor: str | None = None
    # Same contract as TimelineWindow.history_start_exact.
    history_start_exact: bool = False
    server_time: str

    @model_validator(mode="after")
    def _validate_canonical_items(self) -> TimelineBackfillResponse:
        _ensure_canonical_timeline_items(self.items)
        if self.has_more_before and self.before_cursor is None:
            raise ValueError("timeline with older history must include a before cursor")
        if not self.has_more_before and self.before_cursor is not None:
            raise ValueError("timeline without older history must not include a before cursor")
        return self


class ChatClientTransaction(StrictModel):
    conversation_id: str
    principal_id: str
    client_txn_id: str
    client_message_id: str
    request_hash: str
    status: Literal["accepted", "queued", "duplicate", "failed"]
    queue_id: str | None = None
    message_id: str | None = None
    source_ref: SourceRef | None = None
    created_at: str
    updated_at: str
