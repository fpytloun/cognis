import type { AttachmentRef, ContextUsage, GenerationPerformanceSnapshot } from '$lib/types/api';

export type ChatV2SchemaVersion = 2;

export interface RetryProviderOption {
  provider_id: string;
  display_name: string;
  model: string;
}

export interface RetryProviderOptionsResponse {
  turn_id: string | null;
  provider_id: string | null;
  model: string | null;
  options: RetryProviderOption[];
}
export type ChatMode = 'default' | 'plan' | 'build';
export type TimelineItemStatus =
  | 'pending'
  | 'running'
  | 'waiting'
  | 'complete'
  | 'failed'
  | 'cancelled'
  | 'denied'
  | 'compacted'
  | 'skipped';
export type ChatResetReason =
  | 'cursor_invalid'
  | 'cursor_expired'
  | 'projection_version_changed'
  | 'lineage_changed'
  | 'history_compacted'
  | 'range_too_large'
  | 'server_restart_lost_runtime'
  | 'unsupported_cursor';

export type TimelineScopeKind = 'conversation' | 'session' | 'task_step';

export interface TimelineScope {
  key: string;
  kind: TimelineScopeKind;
  conversation_id?: string | null;
  session_id?: string | null;
  task_id?: string | null;
  step_run_id?: string | null;
  parent_session_id?: string | null;
  label?: string | null;
  status?: string | null;
  missing_stream?: boolean;
}

export function conversationTimelineScope(conversationId: string): TimelineScope {
  return { key: `conversation:${conversationId}`, kind: 'conversation', conversation_id: conversationId };
}

export function sessionTimelineScope(sessionId: string, conversationId?: string | null): TimelineScope {
  return { key: `session:${sessionId}`, kind: 'session', session_id: sessionId, conversation_id: conversationId ?? null };
}

export function taskStepTimelineScope(taskId: string, stepRunId: string, conversationId?: string | null): TimelineScope {
  return {
    key: `task_step:${stepRunId}`,
    kind: 'task_step',
    task_id: taskId,
    step_run_id: stepRunId,
    conversation_id: conversationId ?? null
  };
}

export interface SourceRef {
  store: string;
  session_id: string;
  seq: number;
  event_id?: string | null;
  event_type: string;
}

export interface FileDiffRef {
  feedback_source?: Extract<import('$lib/feedback/types').FeedbackSourceRef, { kind: 'work_diff' }> | null;
  path: string;
  diff: string;
  occurred_at?: string | null;
  path_id?: string | null;
  /** Additive: identifies a file's rename-lineage generation for lazy file-history fetches. */
  path_generation_id?: string | null;
  relative_path?: string | null;
  root_label?: string | null;
  root_name?: string | null;
  root_id?: string | null;
  additions?: number | null;
  deletions?: number | null;
  content_truncated?: boolean;
  preview_omitted?: boolean;
  preview_omission_reason?: 'not_persisted' | 'retention_expired' | 'projection_budget' | 'sensitive' | null;
  old_path?: string | null;
  status?: 'added' | 'modified' | 'deleted' | 'renamed' | string | null;
  binary?: boolean;
  generated?: boolean;
  truncated?: boolean;
  source_workstream?: WorkstreamRef | null;
  /** Exact Work item/tool-call that produced this historical diff. */
  source_item_id?: string | null;
}

export interface WorkstreamRef {
  key: string;
  kind: string;
  parent_key?: string | null;
  root_key: string;
  edge_kind: string;
  ordinal: number;
  conversation_id?: string | null;
  session_id: string;
  backing_session_ids?: string[];
  event_store_session_id: string;
  task_id?: string | null;
  step_run_id?: string | null;
  link_id?: string | null;
  title: string;
  agent_id: string;
  agent_profile_id?: string | null;
  status: string;
  attempt?: number | null;
  step_name?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  current: boolean;
  superseded: boolean;
  summary?: WorkProjectionResponse['summary'] | null;
  activity_state?: 'ongoing' | 'active' | 'closed' | null;
  activity_scope_id?: string | null;
  completion_reason?: string | null;
  completed_at?: string | null;
  model?: string | null;
  reasoning_effort?: string | null;
  active_turn_id?: string | null;
  execution_turn_id?: string | null;
  runtime_selection_revision?: number | null;
  runtime_recorded_at?: string | null;
  agent_display_name?: string | null;
  agent_avatar_url?: string | null;
  todo_progress?: {
    total: number;
    completed: number;
    in_progress: number;
  } | null;
  /**
   * Additive: server-owned execution lifecycle state, independent of the
   * coarser `status`/`activity_state` fields. Optional so older/backend
   * responses without it fall back to the existing status/activity/runtime
   * overlay logic.
   */
  execution_state?: 'idle' | 'queued' | 'running' | 'waiting' | 'recovering' | 'completed' | 'failed' | 'cancelled' | null;
}

export interface WorkDeliverable {
  deliverable_id: string;
  created_at?: string | null;
  updated_at?: string | null;
  lineage_id?: string | null;
  revision?: number | null;
  sort_key?: string;
  format: string;
  title?: string | null;
  content?: string | null;
  content_preview_truncated?: boolean;
  recoverable?: boolean;
  render_metadata?: Record<string, unknown> | null;
  export_metadata?: Record<string, unknown> | null;
  source_workstream?: WorkstreamRef | null;
}

export interface WorkMutationEvent {
  id: string;
  call_id: string;
  sort_key: string;
  created_at?: string | null;
  updated_at?: string | null;
  tool_name: string;
  display_name?: string | null;
  category: string;
  operation_kind: string;
  status: TimelineItemStatus;
  duration_ms?: number | null;
  error?: string | null;
  arguments: Record<string, unknown>;
  result_preview?: string | null;
  streamed_output?: string | null;
  evaluation?: Record<string, unknown> | null;
  output_size?: number | null;
  truncated?: boolean;
  has_full_output?: boolean;
  recovery_call_id?: string | null;
  tool_output_artifact_id?: string | null;
  paths: string[];
  file_stats?: Array<{
    path: string;
    path_id: string;
    /** Additive: identifies a file's rename-lineage generation for lazy file-history fetches. */
    path_generation_id?: string | null;
    relative_path?: string | null;
    root_label?: string | null;
    root_name?: string | null;
    root_id?: string | null;
    additions: number;
    deletions: number;
    preview_available: boolean;
  }>;
  file_diffs: FileDiffRef[];
  diffs_truncated: boolean;
  total_file_count?: number;
  omitted_file_count?: number;
  omitted_file_stat_count?: number;
  file_stats_recoverable?: boolean;
  additions?: number;
  deletions?: number;
  source_workstream?: WorkstreamRef | null;
  source_session_id?: string | null;
}

export interface WorkCommandEvent {
  id: string;
  call_id: string;
  sort_key: string;
  created_at?: string | null;
  updated_at?: string | null;
  tool_name?: string;
  display_name?: string | null;
  command?: string | null;
  description?: string | null;
  workdir?: string | null;
  status: TimelineItemStatus;
  duration_ms?: number | null;
  exit_code?: number | null;
  error?: string | null;
  arguments?: Record<string, unknown>;
  evaluation?: Record<string, unknown> | null;
  preview?: string | null;
  preview_truncated: boolean;
  has_full_output: boolean;
  recovery_call_id?: string | null;
  tool_output_artifact_id?: string | null;
  output_size?: number | null;
  source_workstream?: WorkstreamRef | null;
}

export interface WorkArtifact {
  artifact_id: string;
  lineage_id?: string | null;
  revision?: number | null;
  latest_revision?: number | null;
  created_at?: string | null;
  updated_at?: string | null;
  sort_key?: string;
  filename: string;
  mime_type?: string | null;
  size_bytes?: number | null;
  title?: string | null;
  source_workstream?: WorkstreamRef | null;
}

export interface WorkProjectionResponse {
  schema_version: ChatV2SchemaVersion;
  detail?: 'lightweight' | 'full';
  projection_version: string;
  scope: TimelineScope;
  final_deliverable?: WorkDeliverable | null;
  deliverables?: WorkDeliverable[];
  workstreams?: WorkstreamRef[];
  graph_fingerprint?: string | null;
  work_revision?: number | null;
  graph_revision?: number | null;
  graph_truncated?: boolean;
  mutations: WorkMutationEvent[];
  commands: WorkCommandEvent[];
  removed_call_ids?: string[];
  artifacts: WorkArtifact[];
  summary: {
    mutations: number;
    commands: number;
    changed_files: number;
    artifacts: number;
    deliverables?: number;
    additions?: number;
    deletions?: number;
    omitted_files?: number;
  };
  materialization?: {
    state: 'live' | 'catching_up' | 'partial' | 'failed';
    lag_count?: number | null;
    failure_count?: number | null;
  };
  has_more_before: boolean;
  before_cursor?: string | null;
  server_time: string;
  available_range?: {
    from?: string | null;
    to?: string | null;
  } | null;
}

export type WorkCategory = 'files' | 'commands' | 'mutations' | 'artifacts' | 'deliverables';

export interface ActivityRecentItem {
  id: string;
  category: WorkCategory;
  session_id: string;
  occurred_at: string;
  status?: TimelineItemStatus | null;
  title?: string | null;
}

export interface ActivityOverviewResponse {
  action_trigger?: { triggered_by: string; surface: string; deliverable_id: string; action: string } | null;
  schema_version: ChatV2SchemaVersion;
  detail?: 'lightweight' | 'full';
  projection_version: string;
  scope: TimelineScope;
  summary: WorkProjectionResponse['summary'];
  materialization: NonNullable<WorkProjectionResponse['materialization']>;
  workstreams: WorkstreamRef[];
  recent: Partial<Record<WorkCategory, ActivityRecentItem[]>>;
  recent_work?: ActivityRecentWork | null;
  graph_fingerprint: string;
  work_revision?: number | null;
  graph_revision?: number | null;
  overview_revision?: string | null;
  graph_truncated: boolean;
  server_time?: string | null;
}

export interface WorkFileHistoryRequest {
  scope: TimelineScope;
  path_generation_id: string;
  before?: string | null;
  limit?: number;
}

export interface WorkFileHistoryResponse {
  scope: TimelineScope;
  path_generation_id: string;
  items: FileDiffRef[];
  before_cursor?: string | null;
  has_more_before: boolean;
}

export interface WorkRefreshResponse {
  accepted: boolean;
  scope: TimelineScope;
  session_count: number;
}

export interface ActivityRecentWork {
  commands: WorkCommandEvent[];
  files: WorkMutationEvent[];
  mutations: WorkMutationEvent[];
  artifacts: WorkArtifact[];
  deliverables: WorkDeliverable[];
}

export interface WorkActivityRootRef {
  kind: 'conversation' | 'task';
  conversation_id?: string | null;
  task_id?: string | null;
  step_run_id?: string | null;
  title?: string | null;
}

export interface WorkActivityAgentRef {
  agent_id: string;
  display_name: string;
  avatar_url?: string | null;
}

export interface WorkActivityProjectRef {
  project_id: string;
  name: string;
}

export interface WorkActivityItem {
  activity_scope_id: string;
  scope: TimelineScope;
  root: WorkActivityRootRef;
  agent: WorkActivityAgentRef;
  project?: WorkActivityProjectRef | null;
  status: string;
  last_activity_at: string;
  summary?: WorkProjectionResponse['summary'] | null;
  materialization: 'ready' | 'absent';
}

export interface WorkActivityListResponse {
  items: WorkActivityItem[];
  next_cursor?: string | null;
  has_more: boolean;
}

export interface ThinkingBlock {
  id: string;
  title?: string | null;
  content: string;
  status?: 'running' | 'complete' | 'failed' | null;
  started_at?: string | null;
  completed_at?: string | null;
  duration_ms?: number | null;
}

export interface QuestionSpec {
  id: string;
  question: string;
  header?: string | null;
  options: Array<Record<string, unknown>>;
  multiple: boolean;
  allow_custom: boolean;
  required: boolean;
}

interface TimelineItemBase {
  id: string;
  kind: string;
  sort_key: string;
  source_refs: SourceRef[];
  created_at?: string | null;
  updated_at?: string | null;
  status?: TimelineItemStatus | null;
  stable: boolean;
}

export interface TaskOutcomeReference {
  task_id: string;
  title: string;
  status: string;
  attempt_number: number;
}

/** Goal state carried by a goal turn or goal outcome notice. */
export interface GoalNoticeDetails {
  condition: string;
  /** "set" or "active" when a goal turn starts, otherwise the goal's resulting status. */
  status: string;
  turn?: number | null;
  max_turns?: number | null;
  decision?: string | null;
  feedback?: string | null;
}

export interface MessageTimelineItem extends TimelineItemBase {
  kind: 'message';
  role: 'user' | 'assistant' | 'system';
  content: string;
  message_id: string;
  task_outcome?: TaskOutcomeReference | null;
  goal?: GoalNoticeDetails | null;
  client_message_id?: string | null;
  message_metadata?: import('$lib/types/api').MessageMetadata | null;
  client_txn_id?: string | null;
  turn_id?: string | null;
  assistant_phase_index?: number | null;
  turn_cycle_index?: number | null;
  notice_id?: string | null;
  notice_kind?: string | null;
  notice_scope?: string | null;
  notice_resolved?: boolean;
  retry_reason?: string | null;
  retry_source_turn_id?: string | null;
  reason_class?: string | null;
  provider_id?: string | null;
  model?: string | null;
  retry_after_seconds?: number | null;
  provider_retry_after_seconds?: number | null;
  retry_at?: string | null;
  attempt?: number | null;
  max_attempts?: number | null;
  attempts?: number | null;
  attempts_per_cycle?: number | null;
  continuation_attempts?: number | null;
  recoverable?: boolean | null;
  follow_up_conversation_id?: string | null;
  follow_up_session_id?: string | null;
  attachments: AttachmentRef[];
  partial: boolean;
  text_streaming?: boolean | null;
  chat_mode?: ChatMode | null;
  chat_mode_source?: string | null;
}

export interface ForkAssistantMessageV2Response {
  conversation_id: string;
  session_id: string;
  source_session_id: string;
  source_seq: number;
  copied: boolean;
  server_time: string;
}

export interface ThinkingTimelineItem extends TimelineItemBase {
  kind: 'thinking';
  message_id?: string | null;
  turn_id?: string | null;
  assistant_phase_index?: number | null;
  turn_cycle_index?: number | null;
  blocks: ThinkingBlock[];
  active_title?: string | null;
}

export interface ToolCallTimelineItem extends TimelineItemBase {
  kind: 'tool_call';
  call_id: string;
  tool_name: string;
  parent_call_id?: string | null;
  program_id?: string | null;
  kernel_generation?: string | number | null;
  /** Timeline-only children derived from parent_call_id; never sent by the API. */
  program_children?: ToolCallTimelineItem[];
  display_name?: string | null;
  turn_id?: string | null;
  assistant_phase_index?: number | null;
  turn_cycle_index?: number | null;
  arguments?: Record<string, unknown> | null;
  arguments_preview?: string | null;
  result_preview?: string | null;
  streamed_output?: string | null;
  is_error: boolean;
  duration_ms?: number | null;
  attachments: AttachmentRef[];
  file_diffs: FileDiffRef[];
  output_size?: number | null;
  truncated: boolean;
  has_full_output: boolean;
  recovery_call_id?: string | null;
  tool_output_artifact_id?: string | null;
  evaluation?: Record<string, unknown> | null;
  progress_phase?: string | null;
  progress_input_chars?: number | null;
  progress_input_lines?: number | null;
  progress_complete?: boolean | null;
  managed_conversation?: Record<string, unknown> | null;
  delegation?: Record<string, unknown> | null;
}

export interface DelegationTimelineItem extends TimelineItemBase {
  kind: 'delegation';
  child_session_id: string;
  turn_id?: string | null;
  assistant_phase_index?: number | null;
  turn_cycle_index?: number | null;
  agent_id?: string | null;
  used_agent_id?: string | null;
  title?: string | null;
  summary?: string | null;
  status: TimelineItemStatus;
  result_summary?: string | null;
  result_anchors?: Record<string, string> | null;
  todos?: Array<Record<string, unknown>> | null;
  tool_call_count?: number | null;
  max_tool_calls?: number | null;
  last_tool?: string | null;
}

export interface ManagedConversationTimelineItem extends TimelineItemBase {
  kind: 'managed_conversation';
  managed_conversation_id: string;
  agent_id: string;
  title?: string | null;
  status: TimelineItemStatus;
  result_summary?: string | null;
}

export interface TaskTimelineItem extends TimelineItemBase {
  kind: 'task';
  task_id: string;
  title: string;
  workflow_id?: string | null;
  workflow_step?: string | null;
  status: TimelineItemStatus;
  result_summary?: string | null;
  deliverable_ids: string[];
  attempt_number: number;
  failure_reason?: string | null;
  partial_result?: import('$lib/types/api').TaskOutputPresentation | null;
  attachments: AttachmentRef[];
}

export interface QuestionSetTimelineItem extends TimelineItemBase {
  kind: 'question_set';
  request_id: string;
  title?: string | null;
  questions: QuestionSpec[];
  status: 'waiting' | 'complete' | 'cancelled';
}

export interface AuthChallengeTimelineItem extends TimelineItemBase {
  kind: 'auth_challenge';
  challenge_id: string;
  challenge_kind: string;
  label: string;
  message: string;
  metadata: Record<string, unknown>;
  required_fields: string[];
  status: 'waiting' | 'complete' | 'cancelled' | 'failed';
}

export interface CredentialRequestTimelineItem extends TimelineItemBase {
  kind: 'credential_request';
  credential_request_id: string;
  credential_id: string;
  credential_kind: string;
  label: string;
  description?: string | null;
  required_fields: string[];
  status: 'waiting' | 'complete' | 'cancelled' | 'failed';
}

export interface UserInteractionAnswer {
  question?: string | null;
  answer: string;
}

export interface UserInteractionTimelineItem extends TimelineItemBase {
  kind: 'user_interaction';
  interaction_id: string;
  interaction_type: string;
  origin_call_id?: string | null;
  origin_tool_name?: string | null;
  title: string;
  summary?: string | null;
  answers: UserInteractionAnswer[];
  status: 'complete' | 'cancelled' | 'denied' | 'failed';
}

export interface TodoStateTimelineItem extends TimelineItemBase {
  kind: 'todo_state';
  todos: Array<{
    content: string;
    status: string;
    priority: string;
  }>;
}

export interface ArtifactTimelineItem extends TimelineItemBase {
  kind: 'artifact';
  artifact_id: string;
  filename: string;
  mime_type?: string | null;
  size_bytes?: number | null;
  title?: string | null;
}

export interface FileDiffTimelineItem extends TimelineItemBase {
  kind: 'file_diff';
  file_diffs: FileDiffRef[];
  title?: string | null;
}

export interface HandoffTimelineItem extends TimelineItemBase {
  kind: 'handoff';
  text: string;
  focus: string;
  source_session_id: string;
  source_seq: number;
  status?: 'running' | 'complete' | 'failed';
  error?: string | null;
  recipient_conversation_id?: string | null;
}

export interface RecapTimelineItem extends TimelineItemBase {
  kind: 'recap';
  text: string;
  source_session_id: string;
  source_seq: number;
  auto: boolean;
  stats_version: number;
  file_diffs_omitted: boolean;
  scope: 'legacy' | 'recent_window';
  deliverables: Array<{ id: string; title: string }>;
  artifacts: Array<{ id: string; title: string; mime_type: string; size_bytes: number }>;
  files: Array<{ path: string; additions?: number | null; deletions?: number | null }>;
}

export interface AssistantDeliverableTimelineItem extends TimelineItemBase {
  kind: 'assistant_deliverable';
  task_outcome?: TaskOutcomeReference | null;
  turn_id?: string | null;
  deliverable_id: string;
  lineage_id?: string | null;
  revision?: number | null;
  format: string;
  title?: string | null;
  content?: string | null;
  render_metadata?: Record<string, unknown> | null;
  export_metadata?: Record<string, unknown> | null;
  deliverable?: import('$lib/types/api').Deliverable | null;
}

export interface NoticeTimelineItem extends TimelineItemBase {
  kind: 'notice';
  level: 'info' | 'warning';
  title: string;
  hook?: {
    run_id: string;
    hook_id: string;
    status: string;
    child_conversation_id?: string | null;
    trigger?: string | null;
    child_session_id?: string | null;
    task_id?: string | null;
    outcome?: string | null;
    outcome_partial?: boolean;
    outcome_available?: boolean | null;
    result_anchors?: Record<string, unknown>[];
    result_truncated?: boolean;
    result_original_length?: number | null;
  } | null;
  message?: string | null;
}

export interface CompactionTimelineItem extends TimelineItemBase {
  kind: 'compaction';
  status: 'running' | 'compacted' | 'failed' | 'skipped';
  session_id?: string | null;
  previous_session_id?: string | null;
  summary_preview: string;
  summary?: string | null;
  method: string;
  turns_compacted: number;
  events_compacted?: number;
  trigger?: string | null;
  reason?: string | null;
  previous_usage_percentage?: number | null;
  effective_usage_percentage?: number | null;
  hard_pressure_exceeded?: boolean;
  used_timeout_fallback?: boolean;
}

export interface ErrorTimelineItem extends TimelineItemBase {
  kind: 'error';
  turn_id?: string | null;
  level: 'error';
  title: string;
  message?: string | null;
  error_detail?: string | null;
  error_code?: string | null;
  recoverable: boolean;
}

export type TimelineItem =
  | MessageTimelineItem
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
  | ErrorTimelineItem;

export interface TurnCycleState {
  turn_id: string;
  turn_cycle_index: number;
  lifecycle_status: 'open' | 'complete';
  has_tool_activity: boolean;
}

export interface TimelineWindow {
  items: TimelineItem[];
  history_window_reduced?: boolean;
  cycle_states?: TurnCycleState[];
  has_more_before: boolean;
  before_cursor?: string | null;
  /** Set by controllers whose has_more_before counts root-session events dropped by the window budget. */
  history_start_exact?: boolean;
}

export interface RuntimeActiveTurn {
  turn_id: string;
  primary_client_message_id?: string | null;
  session_id: string;
  status: 'starting' | 'running' | 'waiting' | 'cancelling';
  chat_mode?: ChatMode | null;
  chat_mode_source?: string | null;
  started_at?: string | null;
  updated_at?: string | null;
  retry_at?: string | null;
  retry_reason?: string | null;
  provider_id?: string | null;
  model?: string | null;
}

export interface BoundaryReceipt {
  session_id: string;
  seq: number;
  queue_id: string;
  client_message_id: string;
}

export interface RuntimeAuthority {
  protocol?: 'runtime_authority_v1';
  direct_request_id: string;
  turn_id: string;
  fencing_token: number;
  lifecycle: 'active' | 'inactive' | 'recoverable' | 'terminal' | 'relinquished' | 'legacy';
  source_epoch?: string | null;
  source_revision?: number | null;
}

export interface RuntimeOverlaySnapshot {
  runtime_epoch: string;
  runtime_revision: number;
  generated_at: string;
  has_active_turn: boolean;
  active_turn?: RuntimeActiveTurn | null;
  authority?: RuntimeAuthority | null;
  volatile_items: TimelineItem[];
  volatile_items_complete?: boolean;
  cycle_states?: TurnCycleState[];
  context_usage?: ContextUsage | null;
  last_generation?: GenerationPerformanceSnapshot | null;
  boundary_receipts?: BoundaryReceipt[];
}

export interface ConversationSummary {
  conversation_id: string;
  title?: string | null;
  agent_id: string;
  agent_profile_id?: string | null;
  project_id?: string | null;
  status: string;
  active_session_id?: string | null;
  last_message_at?: string | null;
  last_read_at?: string | null;
  has_message_history?: boolean;
}

export interface QueueMessage {
  queue_id: string;
  client_message_id?: string | null;
  client_txn_id?: string | null;
  content: string;
  kind?: 'automatic_continuation' | null;
  continuation_reason?: string | null;
  attachments: AttachmentRef[];
  position: number;
  created_at?: string | null;
  updated_at?: string | null;
  status?: 'queued' | 'recoverable' | 'committing';
  cancel_requested?: boolean;
  can_edit?: boolean;
}

export interface QueueState {
  messages: QueueMessage[];
  queued_count: number;
}

export interface ConversationStateView {
  state_version: number;
  snapshot_generated_at: string;
  capabilities: string[];
  active_turn: Record<string, unknown>;
  pending: Record<string, unknown>;
  active_session: Record<string, unknown>;
  task?: Record<string, unknown> | null;
}

export interface ChatSnapshot {
  schema_version: ChatV2SchemaVersion;
  projection_version: string;
  scope?: TimelineScope;
  conversation: ConversationSummary;
  timeline: TimelineWindow;
  state: ConversationStateView;
  queue: QueueState;
  runtime: RuntimeOverlaySnapshot;
  cursor: string;
  server_time: string;
  activity_overview?: ActivityOverviewResponse | null;
}

export type ChatViewOp =
  | { op: 'upsert_item'; item: TimelineItem }
  | { op: 'remove_item'; id: string; reason?: string | null }
  | { op: 'replace_conversation'; conversation: ConversationSummary }
  | { op: 'replace_state'; state: ConversationStateView }
  | { op: 'replace_queue'; queue: QueueState }
  | { op: 'reset'; reason: ChatResetReason };

export interface ChatSyncResponse {
  schema_version: ChatV2SchemaVersion;
  projection_version: string;
  scope?: TimelineScope;
  conversation_id: string;
  cursor_before: string;
  cursor_after: string;
  ops: ChatViewOp[];
  cycle_states?: TurnCycleState[];
  runtime?: RuntimeOverlaySnapshot | null;
  reset_required: boolean;
  reset_reason?: ChatResetReason | null;
  has_more: boolean;
  server_time: string;
}

export interface ChatRealtimeFrame {
  type: 'chat_v2_frame';
  schema_version: ChatV2SchemaVersion;
  projection_version: string;
  scope?: TimelineScope;
  conversation_id: string;
  cursor_before: string;
  cursor_after: string;
  ops: ChatViewOp[];
  cycle_states?: TurnCycleState[];
  runtime?: RuntimeOverlaySnapshot | null;
  server_time: string;
}

export interface SendMessageV2Request {
  client_message_id: string;
  content: string;
  attachments: AttachmentRef[];
  chat_mode?: ChatMode | null;
  feedback?: import('$lib/feedback/types').IncludedFeedback | null;
}

export type SideThreadKind = 'explain' | 'btw';
export type SideThreadStatus = 'running' | 'completed' | 'failed';

/** UTF-16 offsets on canonical transcript text, same locator model as feedback chat transcript targets. */
export interface SideThreadAnchor {
  source_item_id: string;
  source_event_id: string | null;
  field_path: string[];
  start: number;
  end: number;
  text_digest: string;
}

export interface SideThread {
  /** Equals the side thread's child session id. */
  thread_id: string;
  conversation_id: string;
  kind: SideThreadKind;
  status: SideThreadStatus;
  /** Explain only. */
  anchor: SideThreadAnchor | null;
  /** btw: Chat v2 timeline item the card follows. */
  after_item_id: string | null;
  /** explain: optional question or ''. */
  question: string;
  answer_preview: string | null;
  turn_count: number;
  follow_up_allowed: boolean;
  created_at: string;
  updated_at: string;
}

export interface SideThreadCreateRequest {
  kind: 'explain';
  anchor: SideThreadAnchor;
  quote: string;
  context_before?: string;
  context_after?: string;
  question?: string;
}

export interface SideThreadMessageRequest {
  content: string;
}

export interface SideThreadListResponse {
  threads: SideThread[];
}

/** Conversation WebSocket message, delivered only to the requester. */
export interface SideThreadUpdatedMessage {
  type: 'side_thread_updated';
  thread: SideThread;
}

/** Conversation WebSocket message, sent only to the requester (same delivery as side_thread_updated). */
export interface SideThreadDeltaMessage {
  type: 'side_thread_delta';
  thread_id: string;
  conversation_id: string;
  /** The side-thread turn producing the text. */
  turn_id: string;
  /** Model response index within the turn; a new cycle starts a new text. */
  cycle: number;
  /** Full accumulated assistant text of this cycle so far (replace, not append). */
  text: string;
  /** Monotonic per thread, for ordering and dropping stale messages. */
  seq: number;
}

export interface CommandV2Response {
  conversation_id: string;
  client_txn_id: string;
  status: 'completed' | 'duplicate';
  result_type: string;
  text: string;
  data: Record<string, unknown>;
  server_time: string;
}

export interface MessageAdmissionV2Response {
  conversation_id: string;
  client_txn_id: string;
  client_message_id: string;
  turn_id: string;
  status: 'queued' | 'claimed' | 'running' | 'absorbing' | 'recoverable'
    | 'completed' | 'failed' | 'cancelled' | 'absorbed' | 'ambiguous';
  started: boolean;
  input_persisted?: boolean;
  admission_order: number;
  before_client_message_id: string | null;
}

export interface SendMessageV2Response {
  status: 'accepted' | 'queued' | 'duplicate';
  client_txn_id: string;
  client_message_id: string;
  conversation_id: string;
  message_id?: string | null;
  queue_id?: string | null;
  cursor?: string | null;
  server_time: string;
}

export interface ControlMutationV2Request {
  client_txn_id: string;
}

export interface QueueUpdateV2Request {
  client_txn_id: string;
  content: string;
}

export interface QueueMutationResponse {
  conversation_id: string;
  client_txn_id: string;
  status: 'deleted' | 'updated' | 'duplicate';
  queue: QueueState;
  cursor?: string | null;
  runtime?: RuntimeOverlaySnapshot | null;
  server_time: string;
}

export interface CancelTurnV2Response {
  conversation_id: string;
  client_txn_id: string;
  status: 'cancelled' | 'idle' | 'duplicate';
  runtime?: RuntimeOverlaySnapshot | null;
  server_time: string;
}

export interface BackgroundToolCallV2Response {
  conversation_id: string;
  call_id: string;
  tool_name: string;
  status: 'requested' | 'already_requested';
  server_time: string;
}

export interface RetryTurnV2Response {
  conversation_id: string;
  client_txn_id: string;
  turn_id: string;
  status: 'accepted' | 'duplicate';
  runtime?: RuntimeOverlaySnapshot | null;
  server_time: string;
}

export interface TimelineBackfillResponse {
  history_window_reduced?: boolean;
  schema_version: ChatV2SchemaVersion;
  projection_version: string;
  scope?: TimelineScope;
  conversation_id: string;
  items: TimelineItem[];
  cycle_states?: TurnCycleState[];
  has_more_before: boolean;
  before_cursor?: string | null;
  /** Same contract as TimelineWindow.history_start_exact. */
  history_start_exact?: boolean;
  server_time: string;
}
