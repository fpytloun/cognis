import { get, readable, writable, type Readable } from 'svelte/store';
import { api } from '$lib/api/client';
import { dashboardRealtimeLoads } from '$lib/dashboard/realtime';
import { RefreshCooldown, SidebarRefreshController } from '$lib/sidebar-refresh';
import { auth } from '$lib/stores/auth';
import type { BackgroundWorkProjection } from '$lib/types/api';
import { wsClient, wsState } from '$lib/ws/client';

export interface BackgroundWorkState extends BackgroundWorkProjection {
  owner: string | null;
  /** False until a read with complete executor activity listed the commands. */
  commands_checked: boolean;
}

const EMPTY: BackgroundWorkState = {
  owner: null, items: [], active_count: 0, truncated: false, generated_at: '', commands_checked: false,
};
/** Focus returns often; a read this recent is still current. */
const REUSE_MS = 4_000;

// The state, the read and its pacing outlive subscribers: surfaces that
// remount as routes change show the last known work at once and queue behind
// the last read instead of each starting a fresh one. The account is followed
// even with no surface open, so a new session never sees the previous one's work.
const state = writable<BackgroundWorkState>(EMPTY);
let owner: string | null = null;
let controller: SidebarRefreshController | null = null;
// Background commands are listed by executors and can be missing from a read
// whose durable work is complete, so each part keeps its own freshness.
let durableAt = Number.NEGATIVE_INFINITY;
let commandsAt = Number.NEGATIVE_INFINITY;

function generatedAtMs(value: string): number {
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : Number.NEGATIVE_INFINITY;
}

const isCommand = (item: BackgroundWorkProjection['items'][number]) => item.kind === 'background_command';

/**
 * Accept the signed-in owner's projection from any read that carries it: Work
 * reads, sidebar loads and the sidebar's device copy, in any order. A part
 * generated before the one already shown is older evidence and never replaces
 * it. A read whose executor activity was incomplete vouches only for durable
 * work; background commands keep their last known state.
 */
export function publishBackgroundWork(
  projection: BackgroundWorkProjection | null | undefined,
  options: { commandsComplete?: boolean } = {},
): void {
  if (!owner || !projection) return;
  const at = generatedAtMs(projection.generated_at);
  const takeDurable = at >= durableAt;
  const takeCommands = options.commandsComplete !== false && at >= commandsAt;
  if (!takeDurable && !takeCommands) return;
  const current = get(state);
  const durable = (takeDurable ? projection.items : current.items).filter((item) => !isCommand(item));
  const commands = (takeCommands ? projection.items : current.items).filter(isCommand);
  if (takeDurable) durableAt = at;
  if (takeCommands) commandsAt = at;
  const items = [...durable, ...commands];
  // A copy of this state (the sidebar's device copy) is as fresh as its older part.
  const stamps = [durableAt, commandsAt].filter(Number.isFinite);
  state.set({
    owner,
    items,
    active_count: takeDurable && takeCommands ? projection.active_count : activeCount(items),
    truncated: takeDurable ? projection.truncated : current.truncated,
    generated_at: stamps.length ? new Date(Math.min(...stamps)).toISOString() : projection.generated_at,
    commands_checked: takeCommands || current.commands_checked,
  });
}

/** Same rule as the server's projection count. */
function activeCount(items: BackgroundWorkProjection['items']): number {
  return items.filter((item) =>
    ['task', 'delegated_session', 'background_command'].includes(item.kind)
    || (item.kind === 'goal' && item.status === 'active')
    || ['queued', 'running', 'waiting', 'blocked'].includes(item.status)).length;
}

auth.subscribe((authState) => {
  const next = authState.status === 'authenticated' ? authState.user?.email ?? null : null;
  if (next === owner) return;
  controller?.dispose();
  controller = null;
  owner = next;
  durableAt = Number.NEGATIVE_INFINITY;
  commandsAt = Number.NEGATIVE_INFINITY;
  state.set(EMPTY);
  if (!next) return;
  controller = new SidebarRefreshController(async ({ signal }) => {
    const result = await api.conversations.backgroundWork({ signal });
    if (!signal.aborted && owner === next) {
      publishBackgroundWork(result.background_work, { commandsComplete: result.background_work_changed });
    }
  }, new RefreshCooldown());
  // Reads run only while a surface shows the work and the window is visible.
  controller.setLifecycle({ scope: next, eligible: false });
});

/** Read again now, for example after a control changed an item's state. */
export function refreshBackgroundWork(): void {
  if (owner) void controller?.request(owner, { urgent: true });
}

/**
 * The signed-in owner's running background work: one copy for every surface
 * that shows it (sidebar lanes, Ongoing work, session sidebar, dashboard).
 * Executor-local work has no push of its own, so Work invalidations and
 * conversation changes request a read; the controller keeps one request in
 * flight, spaces reads apart and pauses hidden windows.
 */
export const backgroundWork: Readable<BackgroundWorkState> = readable(EMPTY, (set) => {
  const stopState = state.subscribe(set);
  const visible = () => document.visibilityState === 'visible';
  const refresh = (options: { maxAgeMs?: number } = {}) => {
    if (owner) void controller?.request(owner, options);
  };
  // Runs after the module-level account subscription, so `owner` is current.
  const stopAuth = auth.subscribe(() => {
    if (owner) controller?.setLifecycle({ scope: owner, eligible: visible() });
    refresh();
  });
  const stopEvents = wsClient.subscribe((event) => {
    if (
      event.type === 'work_invalidated'
      || dashboardRealtimeLoads(event.type, 'reason' in event ? event.reason : undefined).includes('conversations')
    ) refresh();
  });
  let connected: boolean | null = null;
  const stopSocket = wsState.subscribe((socket) => {
    if (socket.status === 'connected' && connected === false) refresh();
    connected = socket.status === 'connected';
  });
  const onVisibility = () => {
    if (owner) controller?.setLifecycle({ scope: owner, eligible: visible() });
    if (visible()) refresh({ maxAgeMs: REUSE_MS });
  };
  window.addEventListener('focus', onVisibility);
  document.addEventListener('visibilitychange', onVisibility);
  return () => {
    // Keep the state and pacing for the next surface, but run nothing for nobody.
    if (owner) controller?.setLifecycle({ scope: owner, eligible: false });
    stopAuth();
    stopEvents();
    stopSocket();
    stopState();
    window.removeEventListener('focus', onVisibility);
    document.removeEventListener('visibilitychange', onVisibility);
  };
});
