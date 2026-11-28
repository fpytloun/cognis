import { get, type Readable, type Writable } from 'svelte/store';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { BackgroundWorkState } from './backgroundWork';

const mocks = vi.hoisted(() => ({ load: vi.fn(), listener: null as null | ((event: any) => void) }));
vi.mock('$lib/stores/auth', async () => {
  const { writable } = await import('svelte/store');
  return { auth: writable({ status: 'authenticated', user: { email: 'owner@cognis.test' } }) };
});
vi.mock('$lib/api/client', () => ({ api: { conversations: { backgroundWork: mocks.load } } }));
vi.mock('$lib/ws/client', async () => ({
  wsState: (await import('svelte/store')).writable({ status: 'connected' }),
  wsClient: { subscribe: (listener: (event: any) => void) => {
    mocks.listener = listener; return () => { mocks.listener = null; };
  } },
}));

const work = (status: string) => ({
  background_work_changed: true,
  background_work: { items: [{ controller_conversation_id: 'conv_a', status, kind: 'task' }], truncated: false },
});
let backgroundWork: Readable<BackgroundWorkState>;
let publishBackgroundWork: typeof import('./backgroundWork').publishBackgroundWork;
let actor: Writable<{ status: string; user: { email: string } | null }>;

beforeEach(async () => {
  vi.useFakeTimers();
  vi.resetModules();
  mocks.load.mockReset().mockResolvedValue(work('running'));
  ({ backgroundWork, publishBackgroundWork } = await import('./backgroundWork'));
  actor = (await import('$lib/stores/auth')).auth as never;
});
afterEach(() => { vi.useRealTimers(); });

it('serves every surface in the window from one read', async () => {
  const stops = [backgroundWork.subscribe(() => {}), backgroundWork.subscribe(() => {}), backgroundWork.subscribe(() => {})];
  await vi.advanceTimersByTimeAsync(0);
  expect(mocks.load).toHaveBeenCalledTimes(1);
  expect(get(backgroundWork).items.map(item => item.status)).toEqual(['running']);
  for (const stop of stops) stop();
});

it('reads at most once per four seconds however many invalidations arrive', async () => {
  const stop = backgroundWork.subscribe(() => {});
  await vi.advanceTimersByTimeAsync(0);
  mocks.load.mockResolvedValue(work('completed'));
  for (let second = 0; second < 20; second++) {
    for (let burst = 0; burst < 5; burst++) mocks.listener?.({ type: 'work_invalidated' });
    await vi.advanceTimersByTimeAsync(1_000);
  }
  // 100 events over 20 seconds: the initial read plus one per four seconds.
  expect(mocks.load.mock.calls.length).toBeGreaterThanOrEqual(5);
  expect(mocks.load.mock.calls.length).toBeLessThanOrEqual(6);
  expect(get(backgroundWork).items.map(item => item.status)).toEqual(['completed']);
  stop();
});

it('keeps that pace when the only surface showing work remounts', async () => {
  for (let second = 0; second < 20; second++) {
    backgroundWork.subscribe(() => {})();
    await vi.advanceTimersByTimeAsync(1_000);
  }
  expect(mocks.load.mock.calls.length).toBeLessThanOrEqual(6);
});

it('stops reading once the last surface showing work closes', async () => {
  const stop = backgroundWork.subscribe(() => {});
  await vi.advanceTimersByTimeAsync(0);
  mocks.load.mockRejectedValue(new TypeError('Failed to fetch'));
  mocks.listener?.({ type: 'work_invalidated' });
  stop();
  await vi.advanceTimersByTimeAsync(120_000);
  expect(mocks.load).toHaveBeenCalledTimes(1);
});

it('keeps the last known work for the next surface and never lets older evidence replace it', async () => {
  const projection = (status: string, generatedAt: string) => ({
    items: [{ controller_conversation_id: 'conv_a', status, kind: 'managed_conversation' }],
    active_count: 1, truncated: false, generated_at: generatedAt,
  }) as never;
  mocks.load.mockResolvedValue({
    background_work_changed: true, background_work: projection('running', '2026-11-26T10:00:05Z'),
  });
  const stopDashboard = backgroundWork.subscribe(() => {});
  await vi.advanceTimersByTimeAsync(0);
  stopDashboard();
  // A chat sidebar mounting later sees the work before any read of its own.
  const seen: string[][] = [];
  const stopChat = backgroundWork.subscribe(state => seen.push(state.items.map(item => item.status)));
  expect(seen[0]).toEqual(['running']);
  // A cached sidebar copy from before that read is older evidence.
  publishBackgroundWork(projection('completed', '2026-11-26T10:00:00Z'));
  expect(get(backgroundWork).items.map(item => item.status)).toEqual(['running']);
  publishBackgroundWork(projection('completed', '2026-11-26T10:00:09Z'));
  expect(get(backgroundWork).items.map(item => item.status)).toEqual(['completed']);
  stopChat();
});

it('takes durable work from a read lacking executor activity but keeps the known commands', async () => {
  const read = (items: Array<{ kind: string; work_id: string; status: string }>, changed: boolean) => ({
    background_work_changed: changed,
    background_work: { items, active_count: items.length, truncated: false, generated_at: '' },
  });
  mocks.load.mockResolvedValue(read([
    { kind: 'background_command', work_id: 'shell_1', status: 'running' },
    { kind: 'task', work_id: 'task_1', status: 'running' },
  ], true));
  const stop = backgroundWork.subscribe(() => {});
  await vi.advanceTimersByTimeAsync(0);
  mocks.load.mockResolvedValue(read([
    { kind: 'task', work_id: 'task_1', status: 'completed' },
    { kind: 'goal', work_id: 'goal_1', status: 'active' },
  ], false));
  mocks.listener?.({ type: 'work_invalidated' });
  await vi.advanceTimersByTimeAsync(4_000);
  expect(mocks.load).toHaveBeenCalledTimes(2);
  expect(get(backgroundWork).items.map(item => `${item.work_id}:${item.status}`))
    .toEqual(['task_1:completed', 'goal_1:active', 'shell_1:running']);
  stop();
});

it('keeps commands from an older complete read that lands after a newer incomplete one', async () => {
  mocks.load.mockReturnValue(new Promise(() => {}));
  const stop = backgroundWork.subscribe(() => {});
  const item = (kind: string, work_id: string) => ({ kind, work_id, status: 'running' }) as never;
  publishBackgroundWork(
    { items: [item('task', 'task_1')], active_count: 1, truncated: false, generated_at: '2026-11-26T10:00:09Z' },
    { commandsComplete: false },
  );
  publishBackgroundWork({
    items: [item('task', 'task_old'), item('background_command', 'shell_1')],
    active_count: 2, truncated: false, generated_at: '2026-11-26T10:00:05Z',
  });
  expect(get(backgroundWork).items.map(work => work.work_id)).toEqual(['task_1', 'shell_1']);
  expect(get(backgroundWork).active_count).toBe(2);
  stop();
});

it('marks state no complete read has listed commands for, so its copy cannot hide them', async () => {
  mocks.load.mockReturnValue(new Promise(() => {}));
  const stop = backgroundWork.subscribe(() => {});
  const projection = (items: unknown[], generated_at: string) => (
    { items, active_count: items.length, truncated: false, generated_at }
  ) as never;
  publishBackgroundWork(projection([], '2026-11-26T10:00:09Z'), { commandsComplete: false });
  expect(get(backgroundWork).commands_checked).toBe(false);
  publishBackgroundWork(projection(
    [{ kind: 'background_command', work_id: 'shell_1', status: 'running' }], '2026-11-26T10:00:05Z',
  ));
  expect(get(backgroundWork).commands_checked).toBe(true);
  expect(get(backgroundWork).items.map(work => work.work_id)).toEqual(['shell_1']);
  stop();
});

it('forgets the previous session even when no surface was open at sign-out', async () => {
  backgroundWork.subscribe(() => {})();
  await vi.advanceTimersByTimeAsync(0);
  actor.set({ status: 'unauthenticated', user: null });
  mocks.load.mockReturnValue(new Promise(() => {}));
  actor.set({ status: 'authenticated', user: { email: 'owner@cognis.test' } });
  const stop = backgroundWork.subscribe(() => {});
  expect(get(backgroundWork).items).toEqual([]);
  stop();
});

it('ignores live chat streaming and clears work on sign-out', async () => {
  const stop = backgroundWork.subscribe(() => {});
  await vi.advanceTimersByTimeAsync(0);
  expect(mocks.load).toHaveBeenCalledTimes(1);
  for (let index = 0; index < 10; index++) mocks.listener?.({ type: 'conversation_runtime_snapshot', conversation_id: 'conv_a' });
  await vi.advanceTimersByTimeAsync(10_000);
  expect(mocks.load).toHaveBeenCalledTimes(1);
  actor.set({ status: 'unauthenticated', user: null });
  expect(get(backgroundWork).items).toEqual([]);
  stop();
});
