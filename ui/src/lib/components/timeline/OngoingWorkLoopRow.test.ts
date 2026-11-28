import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import TimelineOngoingWorkDrawer, { loadOngoingWorkDrawerBody } from './TimelineOngoingWorkDrawer.svelte';
import { backgroundWorkItemIsRunning } from '$lib/ongoing-work';
import type { BackgroundWorkItem } from '$lib/types/api';

beforeAll(async () => {
  // The drawer body loads lazily on first open.
  await loadOngoingWorkDrawerBody();
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
});

const mocks = vi.hoisted(() => ({
  backgroundWorkAction: vi.fn(),
  refreshBackgroundWork: vi.fn(),
}));
vi.mock('$lib/api/client', () => ({
  api: { conversations: { backgroundWorkAction: mocks.backgroundWorkAction } },
}));
vi.mock('$lib/stores/backgroundWork', () => ({ refreshBackgroundWork: mocks.refreshBackgroundWork }));

const NOW = Date.parse('2026-11-26T10:00:00Z');

function loop(fields: Partial<BackgroundWorkItem> = {}): BackgroundWorkItem {
  return {
    kind: 'loop',
    work_id: 'loop_0123456789',
    actions: ['stop', 'run_now'],
    controller_conversation_id: 'conv-root',
    controller_session_id: 'sess-root',
    title: 'check PR 412',
    agent_id: 'laforge',
    status: 'waiting',
    subtitle: 'every 30m · #4',
    next_run_at: new Date(NOW + 5 * 60_000).toISOString(),
    expires_at: '2026-12-03T10:00:00Z',
    todos: [],
    ...fields,
  };
}

describe('loop rows in Ongoing work', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW, toFake: ['Date'] });
    mocks.backgroundWorkAction.mockReset();
    mocks.refreshBackgroundWork.mockReset();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('shows cadence and the next run, and the expiry only when expanded', async () => {
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [loop()] });
    const section = screen.getByRole('region', { name: 'Loops & goals' });
    const row = within(section).getByRole('article', { name: 'check PR 412' });

    expect(row).toHaveTextContent('every 30m · #4 · next in 5 minutes');
    expect(within(row).queryByText('Expires')).not.toBeInTheDocument();

    await fireEvent.click(within(row).getByRole('button', { name: 'check PR 412' }));
    expect(within(row).getByText('Expires').nextElementSibling).toHaveTextContent('2026');
  });

  it('shows a due loop as waiting for the chat, not as a past time', () => {
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      loop({ next_run_at: new Date(NOW - 60_000).toISOString() }),
    ] });
    expect(screen.getByRole('article', { name: 'check PR 412' })).toHaveTextContent('next due now');
  });

  it('stops a loop after confirmation and removes the row', async () => {
    mocks.backgroundWorkAction.mockResolvedValue({
      kind: 'loop', work_id: 'loop_0123456789', action: 'stop', status: 'stopped',
    });
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [loop()] });

    await fireEvent.click(screen.getByRole('button', { name: 'Stop check PR 412' }));
    expect(screen.getByText('Stop this loop?')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Stop' }));

    expect(mocks.backgroundWorkAction).toHaveBeenCalledWith('conv-root', 'loop', 'loop_0123456789', 'stop');
    await waitFor(() => expect(screen.queryByRole('article', { name: 'check PR 412' })).not.toBeInTheDocument());
  });

  it('offers only stop while an iteration runs', () => {
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      loop({ status: 'running', actions: ['stop'], next_run_at: null }),
    ] });
    expect(screen.getByRole('button', { name: 'Stop check PR 412' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Run check PR 412 now' })).not.toBeInTheDocument();
  });

  it('marks a failed loop prominently and does not count it as running', () => {
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      loop({ status: 'failed', next_run_at: null }),
    ] });
    expect(screen.getByRole('button', { name: /Ongoing work/ })).toHaveTextContent(
      'Ongoing work · 1 failed · 1 loop or goal',
    );
    expect(screen.queryByLabelText('Background work active')).not.toBeInTheDocument();
    expect(within(screen.getByRole('article', { name: 'check PR 412' })).getByText('Failed')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run check PR 412 now' })).toBeInTheDocument();
  });

  it('keeps the conversation spinner on for the whole life of a loop', () => {
    expect(['waiting', 'running', 'blocked'].map((status) => backgroundWorkItemIsRunning(loop({ status }))))
      .toEqual([true, true, true]);
    expect(['failed', 'stopped', 'completed', 'expired'].map((status) => backgroundWorkItemIsRunning(loop({ status }))))
      .toEqual([false, false, false, false]);
  });
});
