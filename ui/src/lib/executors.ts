import type {
  ExecutorConfig,
  ExecutorMCPServerRuntimeStatus,
  ExecutorRuntimeIssue,
  ExecutorStatus,
  RuntimeCapabilityReport,
  RuntimeCapabilityState,
  RuntimeCapabilityStatus
} from '$lib/types/api';

export interface ExecutorDegradedIssue {
  source: string;
  title: string;
  detail: string | null;
}

export type ExecutorHealthState = 'healthy' | 'pressure' | 'critical' | 'offline' | 'stale' | 'unavailable' | 'unknown';

export interface ExecutorHealth {
  state: ExecutorHealthState;
  label: string;
  detail: string;
}

export interface CapabilityFreshness {
  state: 'fresh' | 'stale' | 'unknown';
  ageSeconds: number | null;
  label: string;
}

export interface ToolSelectionGuard {
  blocked: boolean;
  configured: boolean;
  portable: boolean;
  state: RuntimeCapabilityState | null;
  reason: string | null;
}

const CAPABILITY_STALE_AFTER_SECONDS = 24 * 60 * 60;
const TOOL_COMPONENTS: Record<string, string> = {
  browser: 'browser',
  channel: 'channels',
  channels: 'channels',
  document: 'documents',
  documents: 'documents',
  inference: 'inference',
  lsp: 'lsp',
  mcp: 'mcp',
  officecli: 'officecli',
  web: 'web'
};

const LOCAL_EXECUTOR_TYPES = ['in_process', 'subprocess'] as const;
const KNOWN_EXECUTOR_TYPES = ['websocket', 'subprocess', 'in_process'] as const;

export function isLocalExecutorType(executorType: string): boolean {
  return (LOCAL_EXECUTOR_TYPES as readonly string[]).includes(executorType);
}

/**
 * Return the creatable executor types without guessing package availability.
 * An absent status field means an older controller, so retain the previous UI.
 */
export function executorTypeChoices(
  status: Pick<ExecutorStatus, 'available_executor_types'> | null | undefined,
  isAdmin: boolean
): string[] {
  const available = status?.available_executor_types;
  const types = available === undefined
    ? [...KNOWN_EXECUTOR_TYPES]
    : available.filter((type): type is (typeof KNOWN_EXECUTOR_TYPES)[number] =>
      (KNOWN_EXECUTOR_TYPES as readonly string[]).includes(type)
    );
  return isAdmin ? types : types.filter((type) => type === 'websocket');
}

export function localExecutorTypesUnavailable(
  status: Pick<ExecutorStatus, 'available_executor_types'> | null | undefined
): boolean {
  return status?.available_executor_types !== undefined
    && !status.available_executor_types.some(isLocalExecutorType);
}

export function executorUnavailable(
  executor: Pick<ExecutorConfig, 'executor_type' | 'available'>
): boolean {
  return isLocalExecutorType(executor.executor_type) && executor.available === false;
}

export function capabilityStatusLabel(state: RuntimeCapabilityState): string {
  return state === 'ready'
    ? 'Ready'
    : state === 'installable'
      ? 'Installable'
      : state === 'unavailable'
        ? 'Unavailable'
        : 'Unknown';
}

export function capabilityStatusTone(state: RuntimeCapabilityState): string {
  return state === 'ready'
    ? 'border-success-border bg-success-subtle text-success'
    : state === 'installable'
      ? 'border-warning-border bg-warning-subtle text-warning'
      : state === 'unavailable'
        ? 'border-danger-border bg-danger-subtle text-danger'
        : 'border-control-border bg-surface/70 text-secondary';
}

export function executorCapabilityFreshness(
  report: RuntimeCapabilityReport | null | undefined,
  now = Date.now(),
  staleAfterSeconds = CAPABILITY_STALE_AFTER_SECONDS
): CapabilityFreshness {
  if (!report) return { state: 'unknown', ageSeconds: null, label: 'Not observed' };
  const observedAt = Date.parse(report.observed_at);
  if (!Number.isFinite(observedAt) || observedAt > now) {
    return { state: 'unknown', ageSeconds: null, label: 'Observation time unknown' };
  }
  const ageSeconds = Math.floor((now - observedAt) / 1000);
  if (ageSeconds > staleAfterSeconds) {
    return { state: 'stale', ageSeconds, label: `Observed ${formatDuration(ageSeconds)} ago` };
  }
  return { state: 'fresh', ageSeconds, label: `Observed ${formatDuration(ageSeconds)} ago` };
}

function capabilityStatusForTool(
  report: RuntimeCapabilityReport,
  toolName: string,
  category?: string
): RuntimeCapabilityStatus | null {
  const direct = report.components[toolName];
  if (direct) return direct;
  const componentName = category ? TOOL_COMPONENTS[category.toLowerCase()] : undefined;
  return componentName ? report.components[componentName] ?? null : null;
}

export function executorToolSelectionGuard(
  executor: Pick<
    ExecutorConfig,
    'enabled_tools' | 'enabled_tool_groups' | 'observed_capabilities' | 'runtime_state' | 'runtime_metadata'
  >,
  toolName: string,
  category?: string
): ToolSelectionGuard {
  const portable = toolName === '*' || Boolean(category && executor.enabled_tool_groups.includes(category));
  const configured = portable || executor.enabled_tools.includes(toolName);
  const report = executor.observed_capabilities;
  if (
    configured
    || portable
    || !report
    || executor.runtime_state === 'offline'
    || executor.runtime_metadata?.legacy_metadata
  ) {
    return { blocked: false, configured, portable, state: null, reason: null };
  }

  const status = capabilityStatusForTool(report, toolName, category);
  const blocked = status?.state === 'unavailable' || status?.state === 'installable';
  if (!blocked && report.supported_tools.includes(toolName)) {
    return { blocked: false, configured, portable, state: null, reason: null };
  }
  return {
    blocked,
    configured,
    portable,
    state: blocked ? status.state : null,
    reason: blocked ? status.message : null
  };
}

export function providerInferenceExecutors(
  executors: ExecutorConfig[],
  selectedExecutorId = ''
): ExecutorConfig[] {
  return executors.filter(
    (executor) =>
      executor.executor_type === 'websocket'
      && (executor.local_inference_enabled || executor.executor_id === selectedExecutorId)
  );
}

export function providerSelectorCapabilityWarning(
  executors: ExecutorConfig[],
  executorId: string,
  labels: Record<string, string> | null
): string | null {
  if (executorId) {
    const executor = executors.find((item) => item.executor_id === executorId);
    if (!executor || executor.local_inference_enabled) return null;
    return 'This saved executor reference has local inference disabled. It remains editable, but new requests will not route there.';
  }
  if (!labels) return null;
  const matches = executors.filter(
    (executor) =>
      executor.executor_type === 'websocket'
      && Object.entries(labels).every(([key, value]) => executor.labels?.[key] === value)
  );
  if (matches.length > 0 && matches.every((executor) => !executor.local_inference_enabled)) {
    return 'This saved label selector matches only executors with local inference disabled. It remains editable, but new requests will not route there.';
  }
  return null;
}

interface PressureSignal {
  label: string;
  percent: number;
  criticalAt: number;
  pressureAt: number;
}

export function executorHealth(executor: ExecutorConfig): ExecutorHealth {
  if (executorUnavailable(executor)) {
    return {
      state: 'unavailable',
      label: 'Unavailable',
      detail: executor.unavailable_reason || 'This local executor is unavailable on the current controller.'
    };
  }
  if (executor.status !== 'active') {
    return { state: 'unknown', label: 'Disabled', detail: 'This executor is not enabled.' };
  }
  if (executor.runtime_state === 'offline') {
    return { state: 'offline', label: 'Offline', detail: 'The executor is not connected.' };
  }
  if (executor.runtime_state === 'blocked') {
    return { state: 'critical', label: 'Blocked', detail: 'The executor could not apply its configuration.' };
  }
  if (executor.runtime_state === 'stale' || executor.runtime_state === 'reconfiguring') {
    return {
      state: 'stale',
      label: executor.runtime_state === 'reconfiguring' ? 'Updating' : 'Stale configuration',
      detail: 'The executor is waiting for its current configuration.'
    };
  }
  const snapshot = executor.resource_snapshot;
  if (!snapshot) {
    if (executor.runtime_state === 'degraded') {
      return {
        state: 'pressure',
        label: 'Needs attention',
        detail: 'One or more executor services are degraded.'
      };
    }
    return {
      state: 'unknown',
      label: 'Resource data unavailable',
      detail: 'Connected; current resource details are not available.'
    };
  }
  if (snapshot.freshness?.stale) {
    return {
      state: 'stale',
      label: 'Stale data',
      detail: `The latest resource update is ${formatDuration(snapshot.freshness.age_seconds)} old.`
    };
  }

  const signals = executorPressureSignals(executor);
  const critical = signals.find((signal) => signal.percent >= signal.criticalAt);
  if (critical) {
    return {
      state: 'critical',
      label: 'Critical pressure',
      detail: `${critical.label} is at ${Math.round(critical.percent)}%.`
    };
  }
  const pressure = signals.find((signal) => signal.percent >= signal.pressureAt);
  if (pressure || executor.runtime_state === 'degraded') {
    return {
      state: 'pressure',
      label: 'Needs attention',
      detail: pressure
        ? `${pressure.label} is at ${Math.round(pressure.percent)}%.`
        : 'One or more executor services are degraded.'
    };
  }
  return { state: 'healthy', label: 'Healthy', detail: 'Connected and reporting current resources.' };
}

export function executorPressureSignals(executor: ExecutorConfig): PressureSignal[] {
  const snapshot = executor.resource_snapshot;
  if (!snapshot) return [];
  const signals: PressureSignal[] = [];
  addSignal(signals, 'CPU', snapshot.cpu?.utilization_percent, 95, 80);
  addSignal(
    signals,
    snapshot.memory?.unified ? 'Unified memory' : 'Memory',
    percentUsed(snapshot.memory?.used_bytes, snapshot.memory?.total_bytes),
    95,
    85
  );
  for (const accelerator of snapshot.accelerators ?? []) {
    addSignal(signals, accelerator.name ?? 'GPU', accelerator.utilization_percent, 95, 90);
    addSignal(
      signals,
      `${accelerator.name ?? 'GPU'} memory`,
      percentUsed(accelerator.used_memory_bytes, accelerator.total_memory_bytes),
      95,
      90
    );
  }
  addSignal(
    signals,
    'Model storage',
    percentUsed(
      snapshot.ollama_model_store?.total_bytes != null && snapshot.ollama_model_store.free_bytes != null
        ? snapshot.ollama_model_store.total_bytes - snapshot.ollama_model_store.free_bytes
        : null,
      snapshot.ollama_model_store?.total_bytes
    ),
    95,
    90
  );
  return signals.sort((left, right) => right.percent - left.percent);
}

export function executorRuntimeBadgeStatus(executor: ExecutorConfig): 'healthy' | 'degraded' | 'unhealthy' {
  const state = executorHealth(executor).state;
  if (state === 'healthy') return 'healthy';
  if (state === 'critical' || state === 'offline' || state === 'unavailable') return 'unhealthy';
  return 'degraded';
}

export function executorRuntimeLabel(executor: ExecutorConfig): string {
  if (executorUnavailable(executor)) return 'unavailable';
  if (executor.status !== 'active') return 'disabled';
  if (executor.runtime_state === 'active') return 'connected';
  if (executor.runtime_state === 'degraded') return 'degraded';
  if (executor.runtime_state === 'reconfiguring') return 'reconfiguring';
  if (executor.runtime_state === 'stale') return 'pending reconfigure';
  if (executor.runtime_state === 'blocked') return 'blocked';
  return 'offline';
}

export function executorObservedNote(executor: ExecutorConfig): string | null {
  const observedAt = executor.last_observed_at ?? executor.resource_snapshot?.observed_at;
  if (!observedAt) return null;
  return `Last updated ${new Date(observedAt).toLocaleString()}`;
}

export function executorRuntimeSummary(executor: ExecutorConfig): string | null {
  if (executor.runtime_metadata.legacy_metadata) {
    return 'Legacy executor metadata: detailed MCP runtime status is unavailable.';
  }
  const issues = executorDegradedIssues(executor);
  if (issues.length > 0) {
    return `${issues.length} degraded issue(s): ${issues.map((issue) => issue.title).join(', ')}`;
  }
  const failed = (executor.runtime_metadata.mcp_servers ?? []).filter((server) => server.status !== 'ready');
  if (failed.length > 0) {
    return `${failed.length} MCP server(s) degraded: ${failed.map((server) => server.name).join(', ')}`;
  }
  const warnings = executor.runtime_metadata.warnings ?? [];
  return warnings[0] ?? null;
}

function formatMcpFailure(server: ExecutorMCPServerRuntimeStatus): string {
  const details = [server.phase, server.error_class, server.timed_out ? 'timed out' : null].filter(Boolean).join(' · ');
  const summary = [...new Set([server.message, server.stderr_summary].filter(Boolean))].join(' · ');
  return summary ? `${server.name}: ${details}${details ? ' · ' : ''}${summary}` : `${server.name}: ${details || 'failed'}`;
}

function runtimeIssueTitle(issue: ExecutorRuntimeIssue, fallback: string): string {
  return stringValue(issue.title) ?? stringValue(issue.kind) ?? stringValue(issue.source) ?? fallback;
}

function stringValue(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function runtimeIssueDetail(issue: ExecutorRuntimeIssue): string | null {
  return stringValue(issue.details) ?? stringValue(issue.message);
}

export function executorDegradedIssues(executor: ExecutorConfig): ExecutorDegradedIssue[] {
  if (executor.runtime_metadata.legacy_metadata) {
    return [];
  }
  const issues = (executor.runtime_metadata.degraded_issues ?? []).map((issue, index) => ({
    source: issue.source || 'executor',
    title: runtimeIssueTitle(issue, `runtime issue ${index + 1}`),
    detail: runtimeIssueDetail(issue)
  }));
  return issues;
}

export function executorMcpFailureDetails(executor: ExecutorConfig): string[] {
  if (executor.runtime_metadata.legacy_metadata) {
    return [];
  }
  return (executor.runtime_metadata.mcp_servers ?? [])
    .filter((server) => server.status !== 'ready')
    .map(formatMcpFailure);
}

export function executorDegradedDetails(executor: ExecutorConfig): string[] {
  return [
    ...executorDegradedIssues(executor).map((issue) =>
      issue.detail ? `${issue.source}: ${issue.title} · ${issue.detail}` : `${issue.source}: ${issue.title}`
    ),
    ...executorMcpFailureDetails(executor),
    ...(executor.runtime_metadata.warnings ?? []).map((warning) => `warning: ${warning}`)
  ];
}

export function degradedExecutors(executors: ExecutorConfig[]): ExecutorConfig[] {
  return executors.filter(
    (executor) =>
      executor.status === 'active' &&
      (executor.runtime_state === 'degraded'
        || executor.runtime_state === 'blocked'
        || executor.runtime_state === 'stale'
        || executor.runtime_state === 'reconfiguring')
  );
}

export function validateStdioCommand(command: string): string | null {
  const trimmed = command.trim();
  if (!trimmed) {
    return 'Command is required for stdio MCP servers.';
  }
  if (/\s/.test(trimmed)) {
    return 'Command must be only the executable name or path. Put flags and package names into Arguments.';
  }
  return null;
}

export function formatBytes(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value) || value < 0) return 'Not reported';
  if (value === 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const index = Math.min(Math.floor(Math.log(value) / Math.log(1024)), units.length - 1);
  const amount = value / 1024 ** index;
  return `${amount >= 10 || index === 0 ? amount.toFixed(0) : amount.toFixed(1)} ${units[index]}`;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return 'unknown';
  if (seconds < 60) return `${Math.floor(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

export function percentUsed(used: number | null | undefined, total: number | null | undefined): number | null {
  if (used == null || total == null || total <= 0 || used < 0) return null;
  return Math.max(0, Math.min(100, (used / total) * 100));
}

/** Configuration fields that executor settings edit locally until Save. */
export type ExecutorDraftPatch = Partial<
  Pick<ExecutorConfig, 'enabled_tools' | 'enabled_tool_groups' | 'config'>
>;

/** Unsaved executor edits plus the configuration version they were based on. */
export interface ExecutorDraft {
  baseVersion: number;
  baseUpdatedAt: string | null;
  patch: ExecutorDraftPatch;
}

/** Merge one edit into an executor's draft, keeping the version of the first edit. */
export function stageExecutorDraft(
  draft: ExecutorDraft | undefined,
  executor: ExecutorConfig,
  patch: ExecutorDraftPatch
): ExecutorDraft {
  return {
    baseVersion: draft?.baseVersion ?? executor.desired_config_version,
    baseUpdatedAt: draft ? draft.baseUpdatedAt : (executor.updated_at ?? null),
    patch: { ...(draft?.patch ?? {}), ...patch }
  };
}

/** The executor as the settings page should display it, drafts applied. */
export function applyExecutorDraft(
  executor: ExecutorConfig,
  draft: ExecutorDraft | undefined
): ExecutorConfig {
  return draft ? { ...executor, ...draft.patch } : executor;
}

/** Draft fields that differ from the saved executor; empty when nothing changed. */
export function executorDraftChanges(
  executor: ExecutorConfig,
  draft: ExecutorDraft | undefined
): ExecutorDraftPatch {
  const changes: ExecutorDraftPatch = {};
  for (const [key, value] of Object.entries(draft?.patch ?? {}) as [
    keyof ExecutorDraftPatch,
    unknown
  ][]) {
    if (JSON.stringify(value) !== JSON.stringify(executor[key])) {
      (changes as Record<string, unknown>)[key] = value;
    }
  }
  return changes;
}

/** Minimal tool entry the executor tool selector needs. */
export interface ExecutorToolEntry {
  name: string;
  category: string;
  description?: string;
  read_only?: boolean;
  non_bypassable?: boolean;
}

/**
 * Native tools one executor can run. The controller catalog only knows the core
 * tools; browser, document and Office tools come from optional executor
 * components and are known only from what the executor reports. Leaving them
 * out would make "all tools minus one" silently drop every component tool.
 */
export function executorNativeToolCatalog<T extends ExecutorToolEntry>(
  executor: Pick<ExecutorConfig, 'observed_tools' | 'observed_capabilities'>,
  catalog: T[]
): (T | ExecutorToolEntry)[] {
  const tools: (T | ExecutorToolEntry)[] = [...catalog];
  const known = new Set(catalog.map((tool) => tool.name));
  for (const raw of executor.observed_tools ?? []) {
    const source = raw.source as { type?: unknown } | null | undefined;
    if (source?.type !== 'executor' || typeof raw.name !== 'string' || known.has(raw.name)) continue;
    known.add(raw.name);
    tools.push({
      name: raw.name,
      category: typeof raw.category === 'string' ? raw.category : 'other',
      description: typeof raw.description === 'string' ? raw.description : '',
      read_only: raw.read_only === true,
      non_bypassable: raw.non_bypassable === true
    });
  }
  for (const name of executor.observed_capabilities?.supported_tools ?? []) {
    if (known.has(name)) continue;
    known.add(name);
    tools.push({ name, category: 'other', description: '' });
  }
  return tools;
}

/**
 * Toggle one tool. Under "all tools" (`*`), switching one tool off keeps every
 * other known tool on instead of clearing the selection.
 */
export function toggleExecutorTool(
  enabledTools: string[],
  allToolNames: string[],
  name: string
): string[] {
  if (enabledTools.includes('*')) return allToolNames.filter((tool) => tool !== name);
  return enabledTools.includes(name)
    ? enabledTools.filter((tool) => tool !== name)
    : [...enabledTools, name];
}

/** Toggle one tool group; under `*`, switching a group off keeps all other tools on. */
export function toggleExecutorToolGroup(
  executor: Pick<ExecutorConfig, 'enabled_tools' | 'enabled_tool_groups'>,
  tools: { name: string; category: string }[],
  group: string
): Pick<ExecutorConfig, 'enabled_tools' | 'enabled_tool_groups'> {
  const enabledTools = executor.enabled_tools ?? [];
  const groups = executor.enabled_tool_groups ?? [];
  if (enabledTools.includes('*')) {
    return {
      enabled_tools: tools.filter((tool) => tool.category !== group).map((tool) => tool.name),
      enabled_tool_groups: groups.filter((item) => item !== group)
    };
  }
  return {
    enabled_tools: enabledTools,
    enabled_tool_groups: groups.includes(group)
      ? groups.filter((item) => item !== group)
      : [...groups, group]
  };
}

/** IDs of the executors that have an MCP server assigned. */
export function mcpServerExecutorIds(
  executors: Pick<ExecutorConfig, 'executor_id' | 'config'>[],
  serverId: string
): string[] {
  return executors
    .filter((executor) => (executor.config?.mcp_server_ids ?? []).includes(serverId))
    .map((executor) => executor.executor_id);
}

/**
 * Executor updates that make exactly `selected` carry the MCP server.
 * Executors whose assignment already matches are left out.
 */
export function mcpServerAssignmentUpdates<T extends Pick<ExecutorConfig, 'executor_id' | 'config'>>(
  executors: T[],
  serverId: string,
  selected: Iterable<string>
): { executor: T; mcpServerIds: string[] }[] {
  const wanted = new Set(selected);
  const updates: { executor: T; mcpServerIds: string[] }[] = [];
  for (const executor of executors) {
    const current = executor.config?.mcp_server_ids ?? [];
    const has = current.includes(serverId);
    if (has === wanted.has(executor.executor_id)) continue;
    updates.push({
      executor,
      mcpServerIds: has ? current.filter((id) => id !== serverId) : [...current, serverId]
    });
  }
  return updates;
}

/** Whether host Python program tools are on; missing configuration means on. */
export function programRuntimeHostEnabled(executor: ExecutorConfig): boolean {
  const runtime = (executor.config ?? {}).program_runtime;
  if (runtime == null) return true;
  if (typeof runtime !== 'object' || Array.isArray(runtime)) return false;
  const values = runtime as Record<string, unknown>;
  return values.enabled !== false && values.host_enabled !== false;
}

function addSignal(
  signals: PressureSignal[],
  label: string,
  percent: number | null | undefined,
  criticalAt: number,
  pressureAt: number
): void {
  if (percent == null || !Number.isFinite(percent)) return;
  signals.push({ label, percent, criticalAt, pressureAt });
}
