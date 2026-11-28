import type {
  TimelineItem,
  ToolCallTimelineItem,
  TurnCycleState,
  WorkstreamRef,
} from '$lib/chat-v2/types';
import type {
  BackgroundWorkItem,
  BackgroundWorkKind,
  BackgroundWorkTodo,
  Session,
} from '$lib/types/api';

const inactiveBackgroundStatuses = new Set([
  'complete',
  'completed',
  'error',
  'failed',
  'cancelled',
  'killed',
  'interrupted',
  'idle',
]);

export function backgroundWorkItemIsRunning(item: BackgroundWorkItem): boolean {
  if (item.kind === 'task') {
    return ['queued', 'ready', 'running'].includes(item.status);
  }
  if (item.kind === 'managed_conversation') {
    return item.status === 'running' || item.status === 'queued';
  }
  if (item.kind === 'goal' && item.status === 'paused') {
    // A paused goal waits for /goal resume; an active goal keeps working.
    return false;
  }
  if (item.kind === 'loop') {
    // A loop is ongoing while it waits between iterations too. A failed loop no
    // longer fires: the drawer shows it, but the conversation is not working.
    return ['waiting', 'running', 'blocked'].includes(item.status);
  }
  return !inactiveBackgroundStatuses.has(item.status);
}

export type BackgroundWorkGroupId = 'scheduled' | 'tasks' | 'sessions' | 'commands';

export interface BackgroundWorkGroup {
  id: BackgroundWorkGroupId;
  label: string;
  items: BackgroundWorkItem[];
}

const groupOrder: ReadonlyArray<{ id: BackgroundWorkGroupId; label: string; kinds: readonly BackgroundWorkKind[] }> = [
  { id: 'scheduled', label: 'Loops & goals', kinds: ['loop', 'goal'] },
  { id: 'tasks', label: 'Tasks', kinds: ['task'] },
  { id: 'sessions', label: 'Agent sessions', kinds: ['managed_conversation', 'delegated_session'] },
  { id: 'commands', label: 'Background commands', kinds: ['background_command'] },
];

/** Drawer sections in display order, each sorted by activity; empty sections are omitted. */
export function groupBackgroundWork(items: readonly BackgroundWorkItem[]): BackgroundWorkGroup[] {
  return groupOrder.flatMap(({ id, label, kinds }) => {
    const grouped = sortBackgroundWorkByActivity(items.filter((item) => kinds.includes(item.kind)));
    return grouped.length > 0 ? [{ id, label, items: grouped }] : [];
  });
}

export function directChildBackgroundWork(
  items: readonly BackgroundWorkItem[],
  controllerSessionIds: ReadonlySet<string>,
): BackgroundWorkItem[] {
  if (controllerSessionIds.size === 0) return [];
  return items.filter((item) => {
    const controllerSessionId = item.kind === 'delegated_session'
      ? item.parent_session_id
      : item.controller_session_id;
    return Boolean(
      controllerSessionId
      && controllerSessionIds.has(controllerSessionId),
    );
  });
}

export function activeRootSessionLineageIds(
  sessions: readonly Session[],
  activeSessionId: string | null | undefined,
): ReadonlySet<string> {
  if (!activeSessionId) return new Set<string>();
  const byId = new Map(sessions.map((session) => [session.session_id, session]));
  const active = byId.get(activeSessionId);
  if (!active || active.parent_session_id) return new Set<string>();
  const lineage = new Set<string>();
  const visited = new Set<string>();
  let current: Session | undefined = active;
  while (
    current
    && !current.parent_session_id
    && current.activity_scope_id === active.activity_scope_id
    && !visited.has(current.session_id)
  ) {
    visited.add(current.session_id);
    lineage.add(current.session_id);
    current = current.previous_session_id
      ? byId.get(current.previous_session_id)
      : undefined;
  }
  return lineage;
}

export function workstreamSessionIds(
  workstream: WorkstreamRef | null | undefined,
): ReadonlySet<string> {
  if (!workstream) return new Set<string>();
  return new Set([
    workstream.session_id,
    ...(workstream.backing_session_ids ?? []),
  ].filter(Boolean));
}

function backgroundWorkActivityMs(item: BackgroundWorkItem): number | null {
  for (const value of [item.updated_at, item.started_at]) {
    if (!value) continue;
    const timestamp = Date.parse(value);
    if (Number.isFinite(timestamp)) return timestamp;
  }
  return null;
}

export function sortBackgroundWorkByActivity(
  items: readonly BackgroundWorkItem[],
): BackgroundWorkItem[] {
  return items
    .map((item, index) => ({
      item,
      index,
      activityMs: backgroundWorkActivityMs(item),
    }))
    .sort((left, right) => {
      if (left.activityMs === null && right.activityMs === null) {
        return left.index - right.index;
      }
      if (left.activityMs === null) return 1;
      if (right.activityMs === null) return -1;
      return right.activityMs - left.activityMs || left.index - right.index;
    })
    .map(({ item }) => item);
}

function managedConversationId(item: ToolCallTimelineItem): string {
  const liveConversation = item.managed_conversation?.conversation;
  if (liveConversation && typeof liveConversation === 'object') {
    const value = (liveConversation as Record<string, unknown>).conversation_id;
    if (typeof value === 'string') return value;
  }
  const argumentId = item.arguments?.conversation_id;
  if (typeof argumentId === 'string') return argumentId;
  try {
    const parsed = JSON.parse(item.result_preview ?? '') as Record<string, unknown>;
    const conversation = parsed.conversation;
    if (conversation && typeof conversation === 'object') {
      const value = (conversation as Record<string, unknown>).conversation_id;
      if (typeof value === 'string') return value;
    }
  } catch {
    // A bounded result preview may not contain complete JSON.
  }
  return '';
}

export function overlayManagedConversationStatus(
  items: readonly TimelineItem[],
  work: readonly BackgroundWorkItem[],
): TimelineItem[] {
  const byTarget = new Map(
    work
      .filter((item) => item.kind === 'managed_conversation' && item.target_conversation_id)
      .map((item) => [item.target_conversation_id as string, item]),
    );
  if (byTarget.size === 0) return [...items];
  return items.map((item) => {
    if (item.kind !== 'tool_call' || !item.tool_name.startsWith('agent_conversation_')) {
      return item;
    }
    const background = byTarget.get(managedConversationId(item));
    if (!background) return item;
    const current = item.managed_conversation ?? {};
    const rawConversation = current.conversation;
    const conversation = rawConversation && typeof rawConversation === 'object'
      ? rawConversation as Record<string, unknown>
      : {};
    return {
      ...item,
      managed_conversation: {
        ...current,
        status: background.status,
        conversation: {
          ...conversation,
          conversation_id: background.target_conversation_id,
          turn_state: background.status,
          active_turn_id: backgroundWorkItemIsRunning(background)
            ? conversation.active_turn_id
            : null,
        },
      },
    };
  });
}

function normalizeTodos(todos: Array<Record<string, unknown>> | null | undefined): BackgroundWorkTodo[] {
  return (todos ?? []).flatMap((todo) => {
    const content = typeof todo.content === 'string' ? todo.content.trim() : '';
    if (!content) return [];
    return [{
      content,
      status: typeof todo.status === 'string' ? todo.status : 'pending',
      priority: typeof todo.priority === 'string' ? todo.priority : 'normal',
    }];
  });
}

function stringValue(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function foldedDelegation(
  item: ToolCallTimelineItem,
  controllerConversationId: string,
): BackgroundWorkItem | null {
  const payload = item.delegation;
  if (!payload) return null;
  const sessionId = stringValue(payload.child_session_id) || stringValue(payload.childSessionId);
  if (!sessionId) return null;
  return {
    kind: 'delegated_session',
    work_id: sessionId,
    // Timeline entries are discovery fallbacks; controls come from the projection.
    actions: [],
    controller_conversation_id: controllerConversationId,
    session_id: sessionId,
    title: stringValue(payload.title) || stringValue(payload.task_title) || 'Delegated work',
    agent_id: (
      stringValue(payload.used_agent_id)
      || stringValue(payload.agent_id)
      || 'delegate'
    ),
    agent_profile_id: (
      stringValue(payload.used_agent_profile_id)
      || stringValue(payload.agent_profile_id)
      || null
    ),
    status: stringValue(payload.status) || stringValue(item.status) || 'running',
    started_at: stringValue(payload.started_at) || item.created_at,
    updated_at: stringValue(payload.completed_at) || item.updated_at,
    todos: normalizeTodos(
      Array.isArray(payload.todos)
        ? payload.todos.filter((todo): todo is Record<string, unknown> => (
            todo !== null && typeof todo === 'object' && !Array.isArray(todo)
          ))
        : [],
    ),
  };
}

export function currentCycleDelegations(
  items: readonly TimelineItem[],
  cycleStates: readonly TurnCycleState[],
  activeTurnId: string | null | undefined,
  controllerConversationId: string,
): BackgroundWorkItem[] {
  if (!activeTurnId) return [];
  const currentCycle = cycleStates
    .filter((state) => state.turn_id === activeTurnId)
    .reduce<number | null>(
      (latest, state) => latest === null || state.turn_cycle_index > latest
        ? state.turn_cycle_index
        : latest,
      null,
    );
  if (currentCycle === null) return [];
  const currentItems = items.filter((item) => (
    (item.kind === 'delegation' || item.kind === 'tool_call')
    && item.turn_id === activeTurnId
    && item.turn_cycle_index === currentCycle
  ));
  const bySessionId = new Map<string, BackgroundWorkItem>();
  for (const item of currentItems) {
    if (item.kind !== 'delegation') continue;
    bySessionId.set(item.child_session_id, {
      kind: 'delegated_session',
      work_id: item.child_session_id,
      actions: [],
      controller_conversation_id: controllerConversationId,
      session_id: item.child_session_id,
      title: item.title || 'Delegated work',
      agent_id: item.used_agent_id || item.agent_id || 'delegate',
      status: item.status,
      started_at: item.created_at,
      updated_at: item.updated_at,
      todos: normalizeTodos(item.todos),
    });
  }
  for (const item of currentItems) {
    if (item.kind !== 'tool_call') continue;
    const folded = foldedDelegation(item, controllerConversationId);
    if (folded) bySessionId.set(folded.work_id, folded);
  }
  return [...bySessionId.values()];
}

export function mergeCurrentCycleDelegations(
  projected: readonly BackgroundWorkItem[],
  cycleDelegations: readonly BackgroundWorkItem[],
): BackgroundWorkItem[] {
  // Timeline entries are discovery fallbacks, not live child TODO/status owners.
  // An unopened child can keep its original delegation snapshot in the timeline.
  const merged = new Map(cycleDelegations.map((item) => [item.work_id, item]));
  for (const item of projected) {
    merged.set(item.work_id, item);
  }
  return [...merged.values()];
}
