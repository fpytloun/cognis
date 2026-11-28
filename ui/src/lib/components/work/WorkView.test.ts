import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import { conversationTimelineScope, type WorkProjectionResponse } from '$lib/chat-v2/types';
import { ChatV2ApiError, chatV2Api } from '$lib/chat-v2/api';
import {
  clearWorkViewStates,
  getWorkResponseCache,
  invalidateWorkScope,
  saveWorkViewState,
} from '$lib/work/workViewState';
import WorkView from './WorkView.svelte';

beforeAll(async () => {
  await import('../ToolCallDetails.svelte');
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});
beforeEach(clearWorkViewStates);

let intersectionCallback: IntersectionObserverCallback | null = null;

class TestIntersectionObserver {
  constructor(callback: IntersectionObserverCallback) {
    intersectionCallback = callback;
  }
  observe() {}
  unobserve() {}
  disconnect() {}
  takeRecords(): IntersectionObserverEntry[] { return []; }
  root = null;
  rootMargin = '';
  thresholds = [];
}

function intersectSentinel(): void {
  setSentinelIntersection(true);
}

function setSentinelIntersection(isIntersecting: boolean): void {
  intersectionCallback?.(
    [{ isIntersecting } as IntersectionObserverEntry],
    {} as IntersectionObserver,
  );
}

function projection(): WorkProjectionResponse {
  return {
    schema_version: 2,
    projection_version: 'test',
    scope: conversationTimelineScope('conversation-1'),
    mutations: [
      {
        id: 'mutation-1',
        call_id: 'call-1',
        sort_key: '1',
        tool_name: 'write',
        category: 'filesystem',
        operation_kind: 'file_write',
        status: 'complete',
        arguments: { path: 'src/app.ts' },
        paths: ['src/app.ts'],
        file_diffs: [{ path: 'src/app.ts', diff: '@@ -1 +1 @@\n-old\n+new' }],
        diffs_truncated: false,
      },
      {
        id: 'mutation-2',
        call_id: 'call-2',
        sort_key: '2',
        tool_name: 'memory_add',
        display_name: 'Store memory',
        category: 'memory',
        operation_kind: 'create',
        status: 'complete',
        arguments: {},
        paths: [],
        file_diffs: [],
        diffs_truncated: false,
      },
    ],
    commands: [
      {
        id: 'command-1',
        call_id: 'call-3',
        sort_key: '3',
        command: 'npm test',
        workdir: 'repo',
        status: 'complete',
        preview: '12 tests passed',
        preview_truncated: false,
        has_full_output: true,
      },
    ],
    artifacts: [],
    summary: { mutations: 2, commands: 1, changed_files: 1, artifacts: 0 },
    has_more_before: false,
    server_time: '2026-01-01T00:00:00Z',
  };
}

describe('WorkView', () => {
  it('reports the already-loaded summary and hides command controls when no commands exist', async () => {
    const onSummaryChange = vi.fn();
    const emptyCommands = {
      ...projection(),
      commands: [],
      summary: { ...projection().summary, commands: 0 }
    };
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(emptyCommands),
      initialTab: 'commands',
      forceInitialTab: true,
      onSummaryChange,
      refreshIntervalMs: 0,
    });

    await waitFor(() => expect(onSummaryChange).toHaveBeenCalledWith(emptyCommands.summary));
    expect(screen.queryByTestId('work-command-label-mode')).toBeNull();
  });

  it('hides scroll status when the first page is already complete', async () => {
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(projection()),
      refreshIntervalMs: 0,
    });

    await waitFor(() => expect(screen.getByTestId('work-tab-files')).toBeTruthy());
    expect(screen.queryByTestId('work-scroll-sentinel')).toBeNull();
    expect(screen.queryByText('All Work history loaded.')).toBeNull();
    expect(screen.queryByText('More evidence loads as you scroll.')).toBeNull();
  });

  it('preserves a restored active tab through initial load and A to B to A', async () => {
    const scopeA = conversationTimelineScope('conversation-a');
    const scopeB = conversationTimelineScope('conversation-b');
    saveWorkViewState(scopeA, {
      activeTab: 'commands',
      workstreamFilter: 'all',
      agentFilter: 'all',
      statusFilter: 'all',
      workstreamSearch: '',
    });
    const loadWork = vi.fn().mockImplementation((scope) => Promise.resolve({
      ...projection(),
      scope,
    }));
    const { rerender } = render(WorkView, { scope: scopeA, loadWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(screen.getByTestId('work-tab-commands')).toHaveAttribute('aria-selected', 'true'));

    await rerender({ scope: scopeB, loadWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(screen.getByTestId('work-tab-files')).toHaveAttribute('aria-selected', 'true'));
    await fireEvent.click(screen.getByTestId('work-tab-results'));
    await rerender({ scope: scopeA, loadWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(screen.getByTestId('work-tab-commands')).toHaveAttribute('aria-selected', 'true'));
  });

  it('keeps rendered Work stable when the parent recreates the same logical scope', async () => {
    const loadWork = vi.fn().mockResolvedValue(projection());
    const { rerender } = render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork,
      refreshIntervalMs: 0,
    });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId('work-file-explorer')).toBeTruthy();

    await rerender({
      scope: conversationTimelineScope('conversation-1'),
      loadWork,
      refreshIntervalMs: 0,
    });

    await Promise.resolve();
    expect(loadWork).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('work-file-explorer')).toBeTruthy();
  });

  it('refreshes for matching typed Work invalidation and ignores foreign scope', async () => {
    const scope = conversationTimelineScope('conversation-a');
    const first = { ...projection(), scope, work_revision: 1, graph_revision: 1 };
    const second = { ...projection(), scope, work_revision: 2, graph_revision: 1 };
    const loadWork = vi.fn().mockResolvedValueOnce(first).mockResolvedValue(second);
    const refreshWork = vi.fn().mockResolvedValue({ status: 'accepted', scope });
    render(WorkView, { scope, loadWork, refreshWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(refreshWork).toHaveBeenCalledOnce());

    invalidateWorkScope('conversation:conversation-b', {
      workRevision: 2,
      graphRevision: 1,
    });
    await Promise.resolve();
    expect(loadWork).toHaveBeenCalledTimes(1);

    invalidateWorkScope(scope.key, {
      workRevision: 2,
      graphRevision: 1,
    });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
  });

  it('requests automatic recovery once per non-live scope and refetches on invalidation', async () => {
    const scope = conversationTimelineScope('conversation-recovery');
    const catchingUp = {
      ...projection(),
      scope,
      work_revision: 7,
      materialization: { state: 'catching_up' as const },
    };
    const live = {
      ...projection(),
      scope,
      work_revision: 8,
      materialization: { state: 'live' as const },
    };
    const loadWork = vi.fn().mockResolvedValueOnce(catchingUp).mockResolvedValue(live);
    const refreshWork = vi.fn().mockResolvedValue({ status: 'accepted', scope });
    render(WorkView, { scope, loadWork, refreshWork, refreshIntervalMs: 0 });

    await waitFor(() => expect(refreshWork).toHaveBeenCalledOnce());
    await Promise.resolve();
    expect(refreshWork).toHaveBeenCalledOnce();

    invalidateWorkScope(scope.key, { workRevision: 8 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    expect(screen.queryByText('Catching up activity…')).toBeNull();
  });

  it('retries automatic recovery after a transient recovery request failure', async () => {
    const scope = conversationTimelineScope('conversation-recovery-retry');
    const first = {
      ...projection(),
      scope,
      work_revision: 7,
      materialization: { state: 'catching_up' as const },
    };
    const second = { ...first, work_revision: 8 };
    const loadWork = vi.fn().mockResolvedValueOnce(first).mockResolvedValue(second);
    const refreshWork = vi.fn()
      .mockRejectedValueOnce(new Error('temporary recovery failure'))
      .mockResolvedValueOnce({ accepted: true, scope, session_count: 1 });
    render(WorkView, { scope, loadWork, refreshWork, refreshIntervalMs: 0 });

    await waitFor(() => expect(refreshWork).toHaveBeenCalledOnce());
    invalidateWorkScope(scope.key, { workRevision: 8 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(refreshWork).toHaveBeenCalledTimes(2));
  });

  it('runs explicit recovery before refetch and retains rendered evidence while recovery settles', async () => {
    const scope = conversationTimelineScope('conversation-explicit-recovery');
    const initial = { ...projection(), scope, work_revision: 1 };
    const refreshed = {
      ...projection(),
      scope,
      work_revision: 2,
      commands: [{
        ...projection().commands[0],
        id: 'latest-command',
        call_id: 'latest-call',
        command: 'npm run latest',
      }],
      summary: { ...projection().summary, commands: 1 },
    };
    const order: string[] = [];
    const loadWork = vi.fn()
      .mockImplementationOnce(async () => initial)
      .mockImplementationOnce(async () => {
        order.push('refetch');
        return refreshed;
      });
    const refreshWork = vi.fn().mockImplementation(async () => {
      order.push('recover');
      return { status: 'accepted', scope };
    });
    render(WorkView, { scope, loadWork, refreshWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(screen.getByTestId('work-file-explorer')).toBeTruthy());

    await fireEvent.click(screen.getByRole('button', { name: 'Refresh work' }));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    expect(order).toEqual(['recover', 'recover', 'refetch']);
    expect(screen.getByTestId('work-file-explorer')).toBeTruthy();
  });

  it('preserves an invalidation received while explicit recovery is pending', async () => {
    const scope = conversationTimelineScope('conversation-explicit-recovery-race');
    const oldCommand = projection().commands[0];
    const initial = { ...projection(), scope, work_revision: 1 };
    const stale = {
      ...initial,
      materialization: { state: 'catching_up' as const },
    };
    const fresh = {
      ...initial,
      work_revision: 2,
      materialization: { state: 'live' as const },
      commands: [
        { ...oldCommand, id: 'new-command', call_id: 'new-call', command: 'npm run newest' },
        oldCommand,
      ],
      summary: { ...initial.summary, commands: 2 },
    };
    const loadWork = vi.fn()
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(stale)
      .mockResolvedValue(fresh);
    let acceptRecovery!: () => void;
    const refreshWork = vi.fn().mockImplementation(
      () => new Promise<void>((resolve) => { acceptRecovery = resolve; }),
    );
    render(WorkView, { scope, loadWork, refreshWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(screen.getByTestId('work-file-explorer')).toBeTruthy());

    await fireEvent.click(screen.getByRole('button', { name: 'Refresh work' }));
    await waitFor(() => expect(refreshWork).toHaveBeenCalledOnce());
    invalidateWorkScope(scope.key, { workRevision: 2 });
    acceptRecovery();

    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(3));
    expect(screen.getByRole('tab', { name: /Commands 2/ })).toBeTruthy();
  });

  it('uses bounded short backoff when a recovered projection remains non-live', async () => {
    vi.useFakeTimers();
    const scope = conversationTimelineScope('conversation-reconcile-backoff');
    const catchingUp = {
      ...projection(),
      scope,
      work_revision: 9,
      materialization: { state: 'catching_up' as const },
    };
    const loadWork = vi.fn().mockResolvedValue(catchingUp);
    let acceptRecovery!: () => void;
    const refreshWork = vi.fn().mockImplementation(
      () => new Promise<void>((resolve) => { acceptRecovery = resolve; }),
    );
    render(WorkView, { scope, loadWork, refreshWork, refreshIntervalMs: 0 });
    await vi.advanceTimersByTimeAsync(0);
    expect(loadWork).toHaveBeenCalledOnce();
    expect(refreshWork).toHaveBeenCalledOnce();

    await vi.advanceTimersByTimeAsync(1_000);
    expect(loadWork).toHaveBeenCalledOnce();
    acceptRecovery();
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(200);
    expect(loadWork).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(50);
    expect(loadWork).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(500);
    expect(loadWork).toHaveBeenCalledTimes(3);
    expect(refreshWork).toHaveBeenCalledOnce();
  });

  it('queues invalidation until pending recovery is accepted, then refetches once', async () => {
    const scope = conversationTimelineScope('conversation-recovery-invalidation');
    const catchingUp = {
      ...projection(),
      scope,
      work_revision: 11,
      materialization: { state: 'catching_up' as const },
    };
    const live = {
      ...projection(),
      scope,
      work_revision: 12,
      materialization: { state: 'live' as const },
    };
    const loadWork = vi.fn().mockResolvedValueOnce(catchingUp).mockResolvedValue(live);
    let acceptRecovery!: () => void;
    const refreshWork = vi.fn().mockImplementation(
      () => new Promise<void>((resolve) => { acceptRecovery = resolve; }),
    );
    render(WorkView, { scope, loadWork, refreshWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(refreshWork).toHaveBeenCalledOnce());

    invalidateWorkScope(scope.key, { workRevision: 12 });
    await Promise.resolve();
    expect(loadWork).toHaveBeenCalledOnce();
    acceptRecovery();
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    await Promise.resolve();
    expect(loadWork).toHaveBeenCalledTimes(2);
  });

  it('uses push first and a two-minute visible fallback without overlapping refreshes', async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    const scope = conversationTimelineScope('conversation-push-first');
    let finishRefresh!: (value: WorkProjectionResponse) => void;
    const loadWork = vi.fn()
      .mockResolvedValueOnce({ ...projection(), scope, work_revision: 1 })
      .mockImplementationOnce(() => new Promise((resolve) => { finishRefresh = resolve; }));
    render(WorkView, { scope, loadWork });
    await vi.waitFor(() => expect(loadWork).toHaveBeenCalledOnce());

    await vi.advanceTimersByTimeAsync(119_000);
    expect(loadWork).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(loadWork).toHaveBeenCalledTimes(2);

    invalidateWorkScope(scope.key, { workRevision: 2 });
    invalidateWorkScope(scope.key, { workRevision: 3 });
    await vi.advanceTimersByTimeAsync(120_000);
    expect(loadWork).toHaveBeenCalledTimes(2);
    finishRefresh({ ...projection(), scope, work_revision: 3 });
    await vi.advanceTimersByTimeAsync(0);
  });

  it('pauses fallback refresh while hidden and catches up after becoming visible', async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    const scope = conversationTimelineScope('conversation-hidden-fallback');
    const loadWork = vi.fn().mockResolvedValue({ ...projection(), scope });
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    render(WorkView, { scope, loadWork });
    await vi.waitFor(() => expect(loadWork).toHaveBeenCalledOnce());

    visibility.mockReturnValue('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(120_000);
    expect(loadWork).toHaveBeenCalledOnce();

    visibility.mockReturnValue('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
  });

  it('hides lineage filters for one source and filters all tabs with provenance for multiple sources', async () => {
    const next = projection();
    const root = {
      key: 'session:root',
      kind: 'root',
      root_key: 'session:root',
      edge_kind: 'root',
      ordinal: 0,
      conversation_id: 'conversation-1',
      session_id: 'root',
      event_store_session_id: 'store-root',
      title: 'Root implementation',
      agent_id: 'architect',
      status: 'completed',
      current: false,
      superseded: false,
    };
    const child = {
      ...root,
      key: 'session:child',
      kind: 'delegate',
      parent_key: root.key,
      edge_kind: 'delegate',
      ordinal: 1,
      session_id: 'child',
      event_store_session_id: 'store-child',
      title: 'UI implementation',
      agent_id: 'worker',
      status: 'running',
      current: true,
    };
    next.workstreams = [root, child];
    next.mutations[0].source_workstream = child;
    next.mutations[1].source_workstream = root;
    next.commands[0].source_workstream = child;
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 0,
    });

    await waitFor(() => expect(screen.getByTestId('workstream-filters')).toBeTruthy());
    await fireEvent.click(screen.getByTestId('work-filter-toggle'));
    expect(screen.getByRole('option', { name: /↳ UI implementation/ })).toBeTruthy();
    await fireEvent.change(screen.getByLabelText('Workstream'), {
      target: { value: child.key },
    });
    // Tab counts follow the filter: the child produced the file change and the command, while
    // the generic mutation belongs to the root workstream.
    expect(screen.getByRole('tab', { name: /Files 1/ })).toBeTruthy();
    expect(screen.getByRole('tab', { name: /Commands 1/ })).toBeTruthy();
    expect(screen.getByRole('tab', { name: /Mutations 0/ })).toBeTruthy();
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    expect(screen.queryByText('worker · UI implementation · running')).toBeNull();
    await fireEvent.click(screen.getByText('npm test'));
    expect(await screen.findByText('worker · UI implementation · running')).toBeVisible();
    await fireEvent.change(screen.getByLabelText('Status'), {
      target: { value: 'completed' },
    });
    // The running child does not match "completed", so nothing remains.
    expect(screen.getByRole('tab', { name: /Commands 0/ })).toBeTruthy();
  });

  it('counts this conversation\'s own deliverables under the root filter', async () => {
    const next = projection();
    const root = {
      key: 'session:root', kind: 'root', root_key: 'session:root', edge_kind: 'root', ordinal: 0,
      conversation_id: 'conversation-1', session_id: 'root', event_store_session_id: 'store-root',
      title: 'Root', agent_id: 'architect', status: 'completed', current: true, superseded: false,
    };
    next.workstreams = [root, { ...root, key: 'session:child', kind: 'delegate', parent_key: root.key,
      edge_kind: 'delegate', ordinal: 1, session_id: 'child', event_store_session_id: 'store-child', title: 'Child' }];
    next.deliverables = [{ deliverable_id: 'dlv_root', format: 'markdown', title: 'Root report', content: '# Report',
      created_at: '2026-11-01T10:00:00Z' }];
    next.summary = { ...next.summary, deliverables: 1 };
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 0,
    });
    await waitFor(() => expect(screen.getByTestId('workstream-filters')).toBeTruthy());
    await fireEvent.click(screen.getByTestId('work-filter-toggle'));
    await fireEvent.change(screen.getByLabelText('Workstream'), { target: { value: 'root' } });
    expect(screen.getByRole('tab', { name: /Deliverables 1/ })).toBeTruthy();
    await fireEvent.change(screen.getByLabelText('Workstream'), { target: { value: 'session:child' } });
    expect(screen.getByRole('tab', { name: /Deliverables 0/ })).toBeTruthy();
  });

  it('keeps search available when the graph has one source', async () => {
    const next = projection();
    next.workstreams = [{
      key: 'session:root',
      kind: 'root',
      root_key: 'session:root',
      edge_kind: 'root',
      ordinal: 0,
      conversation_id: 'conversation-1',
      session_id: 'root',
      event_store_session_id: 'store-root',
      title: 'Root implementation',
      agent_id: 'architect',
      status: 'completed',
      current: true,
      superseded: false,
    }];
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 0,
    });
    await waitFor(() => expect(screen.getByTestId('work-view')).toBeTruthy());
    await fireEvent.click(screen.getByTestId('work-filter-toggle'));
    expect(screen.getByLabelText('Search')).toBeTruthy();
  });

  it('searches output names without provenance and preserves the output tab on time changes', async () => {
    const next = {
      ...projection(),
      artifacts: [
        { artifact_id: 'art_report', filename: 'report-04.csv', revision: 4, created_at: '2026-01-01T00:00:00Z' },
        { artifact_id: 'art_notes', filename: 'notes.md', revision: 1 },
      ],
      deliverables: [
        { deliverable_id: 'dlv_report', title: 'Report 04', content: 'Quarterly analysis', format: 'markdown', revision: 4, created_at: '2026-01-01T00:00:00Z' },
        { deliverable_id: 'dlv_notes', title: 'Notes', content: 'Other work', format: 'markdown' },
      ],
    };
    const loadWork = vi.fn().mockResolvedValue(next);
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      initialTab: 'artifacts',
      forceInitialTab: true,
      loadWork,
      refreshIntervalMs: 0,
    });
    await waitFor(() => expect(screen.getByText('report-04.csv')).toBeTruthy());
    expect(screen.getByText('v4')).toBeTruthy();
    expect(document.querySelector('time')?.getAttribute('datetime')).toBe('2026-01-01T00:00:00Z');
    await fireEvent.click(screen.getByTestId('work-filter-toggle'));
    await fireEvent.input(screen.getByLabelText('Search'), { target: { value: '04' } });
    expect(screen.queryByText('notes.md')).toBeNull();
    expect(screen.getByText('report-04.csv')).toBeTruthy();
    await fireEvent.click(within(screen.getByTestId('work-time-range-picker')).getByLabelText(/^Work time range: /));
    await fireEvent.click(await screen.findByRole('button', { name: 'Last 1h' }));
    await waitFor(() => expect(screen.getByTestId('work-tab-artifacts').getAttribute('aria-selected')).toBe('true'));
    expect(loadWork.mock.lastCall?.[3]).toMatchObject({ category: 'artifacts', from: expect.any(String) });
    await fireEvent.click(screen.getByTestId('work-tab-results'));
    await waitFor(() => expect(screen.getByTestId('work-deliverable-dlv_report')).toBeTruthy());
    expect(screen.queryByTestId('work-deliverable-dlv_notes')).toBeNull();
    await fireEvent.input(screen.getByLabelText('Search'), { target: { value: 'Quarterly' } });
    expect(screen.getByTestId('work-deliverable-dlv_report')).toBeTruthy();
  });

  it('searches older artifact pages without requiring viewport intersection', async () => {
    const first = { ...projection(), artifacts: [{ artifact_id: 'art_recent', filename: 'recent.csv' }], has_more_before: true, before_cursor: 'older-artifacts' };
    const older = { ...projection(), artifacts: [{ artifact_id: 'art_older', filename: 'archive-04.csv' }] };
    const loadWork = vi.fn().mockImplementation((_scope, _signal, before) => Promise.resolve(before ? older : first));
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      initialTab: 'artifacts',
      forceInitialTab: true,
      loadWork,
      refreshIntervalMs: 0,
    });
    await waitFor(() => expect(screen.getByText('recent.csv')).toBeTruthy());
    await fireEvent.click(screen.getByTestId('work-filter-toggle'));
    await fireEvent.input(screen.getByLabelText('Search'), { target: { value: '04' } });
    await waitFor(() => expect(loadWork.mock.calls.some((call) => call[2] === 'older-artifacts')).toBe(true));
    await waitFor(() => expect(screen.getByText('archive-04.csv')).toBeTruthy());
    expect(screen.queryByText('recent.csv')).toBeNull();
  });

  it('clears only invalid lineage filters when a selected child disappears', async () => {
    const first = projection();
    const root = {
      key: 'session:root',
      kind: 'root',
      root_key: 'session:root',
      edge_kind: 'root',
      ordinal: 0,
      session_id: 'root',
      event_store_session_id: 'store-root',
      title: 'Root stream',
      agent_id: 'architect',
      status: 'completed',
      current: true,
      superseded: false,
    };
    const child = {
      ...root,
      key: 'session:child',
      kind: 'delegate',
      parent_key: root.key,
      edge_kind: 'delegate',
      ordinal: 1,
      session_id: 'child',
      event_store_session_id: 'store-child',
      title: 'Child stream',
      agent_id: 'worker',
      status: 'running',
    };
    first.workstreams = [root, child];
    first.graph_fingerprint = 'graph-a';
    const second = { ...first, workstreams: [root], graph_fingerprint: 'graph-b' };
    const loadWork = vi.fn().mockResolvedValueOnce(first).mockResolvedValue(second);
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork,
      refreshWork: vi.fn().mockResolvedValue({ status: 'accepted' }),
      refreshIntervalMs: 0,
    });
    await waitFor(() => expect(screen.getByTestId('workstream-filters')).toBeTruthy());
    await fireEvent.change(screen.getByLabelText('Workstream'), {
      target: { value: child.key },
    });
    await fireEvent.change(screen.getByLabelText('Agent'), {
      target: { value: child.agent_id },
    });
    await fireEvent.change(screen.getByLabelText('Status'), {
      target: { value: child.status },
    });
    await fireEvent.input(screen.getByLabelText('Search'), {
      target: { value: 'useful query' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh work' }));
    await waitFor(() => expect(screen.getByLabelText('Workstream')).toHaveValue('all'));
    // The still-valid search is kept and tab counts follow it; clearing it restores the total.
    expect(screen.getByLabelText('Search')).toHaveValue('useful query');
    await fireEvent.input(screen.getByLabelText('Search'), { target: { value: '' } });
    await waitFor(() => expect(screen.getByRole('tab', { name: /Files 1/ })).toBeTruthy());
  });

  it('uses counted tabs and canonical compact tool rows without duplicate file trees', async () => {
    const loadWork = vi.fn().mockResolvedValue(projection());
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork,
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByTestId('work-panel-files')).toBeTruthy());
    expect(screen.getAllByText('src/app.ts').length).toBeGreaterThan(0);
    expect(screen.getAllByRole('tree')).toHaveLength(1);
    expect(screen.getByRole('tab', { name: /Files 1/ })).toBeTruthy();
    expect(screen.getByRole('tab', { name: /Commands 1/ })).toBeTruthy();
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    const command = screen.getByText('npm test');
    expect(command.className).toContain('font-mono');
    expect(screen.queryByRole('button', { name: 'Full output' })).toBeNull();
    await fireEvent.click(command);
    expect(screen.getByText('12 tests passed')).toBeTruthy();
    await fireEvent.click(screen.getByTestId('work-tab-mutations'));
    expect(screen.getByText('Store memory')).toBeTruthy();
  });

  it('selects files, supports keyboard navigation, filtering, and mobile back navigation', async () => {
    const next = projection();
    next.mutations[0].file_diffs = [
      { path: 'src/client/index.ts', diff: '@@ -1 +1 @@\n-old\n+client' },
      { path: 'src/server/index.ts', diff: '@@ -1 +1 @@\n-old\n+server' },
    ];
    next.summary.changed_files = 2;
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByTestId('work-file-src/client/index.ts')).toBeTruthy());
    expect(screen.getByTestId('work-files-tree-pane').getAttribute('style')).toBeNull();
    const client = screen.getByTestId('work-file-src/client/index.ts');
    const server = screen.getByTestId('work-file-src/server/index.ts');
    await fireEvent.click(server);
    expect(server.getAttribute('aria-selected')).toBe('true');

    await fireEvent.focus(client);
    await fireEvent.keyDown(client, { key: 'ArrowDown' });
    expect(document.activeElement).not.toBe(client);
    await fireEvent.keyDown(screen.getByTestId('work-files-tree'), { key: '/' });
    expect(document.activeElement).toBe(screen.getAllByRole('textbox', { name: 'Filter changed files' })[0]);

    await fireEvent.input(screen.getAllByRole('textbox', { name: 'Filter changed files' })[0], { target: { value: 'missing' } });
    expect(screen.getByTestId('work-files-empty-filter')).toBeTruthy();
    await fireEvent.input(screen.getAllByRole('textbox', { name: 'Filter changed files' })[0], { target: { value: '' } });

    await fireEvent.click(screen.getByTestId('work-file-src/server/index.ts'));
    await fireEvent.click(screen.getByRole('button', { name: 'Back to files' }));
    expect(screen.getByTestId('work-files-tree-pane').className).toContain('flex');
  });

  it('resizes and collapses the desktop tree', async () => {
    const OriginalResizeObserver = globalThis.ResizeObserver;
    globalThis.ResizeObserver = class {
      constructor(private callback: ResizeObserverCallback) {}
      observe(target: Element) {
        this.callback([{ target, contentRect: { width: 1000 } } as ResizeObserverEntry], this);
      }
      unobserve() {}
      disconnect() {}
    };
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(projection()),
      refreshIntervalMs: 60_000,
    });
    await waitFor(() => expect(screen.getByTestId('work-files-resizer')).toBeTruthy());

    await fireEvent.pointerDown(screen.getByTestId('work-files-resizer'), { clientX: 280 });
    await fireEvent.pointerMove(window, { clientX: 360 });
    await fireEvent.pointerUp(window);
    expect(screen.getByTestId('work-files-tree-pane').getAttribute('style')).toContain('360px');
    await fireEvent.keyDown(screen.getByTestId('work-files-resizer'), { key: 'ArrowRight' });
    expect(screen.getByTestId('work-files-tree-pane').getAttribute('style')).toContain('370px');
    expect(screen.getByTestId('work-files-resizer')).toHaveAttribute('aria-valuenow', '370');
    await fireEvent.click(screen.getByTestId('work-file-src/app.ts'));
    expect(screen.getByTestId('work-files-tree-pane').getAttribute('style')).toContain('370px');
    expect(window.localStorage.getItem('cognis.work.fileTreeWidth')).toBe('370');

    await fireEvent.click(screen.getByRole('button', { name: 'Hide files tree' }));
    expect(screen.getByRole('button', { name: 'Show files tree' })).toBeTruthy();
    globalThis.ResizeObserver = OriginalResizeObserver;
  });

  it('shows explicit binary and truncated states without overflowing the page shell', async () => {
    const next = projection();
    next.mutations[0].file_diffs = [
      { path: 'assets/logo.png', diff: 'Binary files differ', binary: true },
      { path: 'src/large.ts', diff: '@@ -1 +1 @@\n-old\n+partial', truncated: true },
    ];
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByTestId('work-diff-no-preview')).toBeTruthy());
    expect(screen.getAllByText('No text preview is available.').length).toBeGreaterThan(0);
    await fireEvent.click(screen.getByTestId('work-file-src/large.ts'));
    expect(screen.getByText(/The combined diff contains content-truncated previews/)).toBeTruthy();
    expect(screen.getByTestId('work-diff-pane').className).toContain('min-w-0');
  });

  it('collapses folders for a 40-plus file projection and reveals filtered matches', async () => {
    const next = projection();
    next.mutations[0].file_diffs = Array.from({ length: 41 }, (_, index) => ({
      path: `src/group/file-${index}.ts`,
      diff: '@@ -1 +1 @@\n-old\n+new',
    }));
    next.summary.changed_files = 41;
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByTestId('work-files-tree')).toBeTruthy());
    expect(screen.queryByTestId('work-file-src/group/file-40.ts')).toBeNull();
    await fireEvent.input(screen.getAllByRole('textbox', { name: 'Filter changed files' })[0], {
      target: { value: 'file-40' },
    });
    expect(screen.getByTestId('work-file-src/group/file-40.ts')).toBeTruthy();
    expect(screen.getByRole('treeitem', { name: /src/ })).toHaveAttribute('aria-expanded', 'true');
  });

  it('offers one responsive status filter and combines every repeated-path patch', async () => {
    const next = projection();
    const fileMutation = next.mutations[0];
    next.mutations = [
      {
        ...fileMutation,
        id: 'newer-edit',
        call_id: 'newer-call',
        sort_key: '2',
        file_diffs: [
          { path: 'src/app.ts', diff: '@@ -1 +1 @@\n-middle\n+new', status: 'modified' },
        ],
      },
      {
        ...fileMutation,
        id: 'older-edit',
        call_id: 'older-call',
        sort_key: '1',
        file_diffs: [
          { path: 'src/app.ts', diff: '@@ -1 +1 @@\n-old\n+middle', status: 'modified' },
          { path: 'src/new.ts', diff: '--- /dev/null\n+++ b/src/new.ts\n+new', status: 'added' },
        ],
      },
    ];
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByTestId('work-file-src/app.ts')).toBeTruthy());
    expect(screen.getAllByText('@@ -1 +1 @@')).toHaveLength(2);
    const combined = screen.getByTestId('work-combined-diff');
    // Separate recorded events retain distinct anchor authorities for one path.
    expect(combined.querySelectorAll('[data-feedback-file]')).toHaveLength(2);
    expect(combined.textContent?.indexOf('old')).toBeLessThan(combined.textContent?.indexOf('new') ?? 0);
    await fireEvent.change(screen.getByRole('combobox', { name: 'Filter by file status' }), {
      target: { value: 'added' },
    });
    expect(screen.queryByTestId('work-file-src/app.ts')).toBeNull();
    expect(screen.getByTestId('work-file-src/new.ts')).toBeTruthy();
  });

  it('shows a real authorized root, aggregate stats, artifacts, and every deliverable', async () => {
    const next = projection();
    next.mutations[0].file_diffs = [{
      path: 'cognis/src/app.ts',
      diff: '@@ -1 +1,2 @@\n-old\n+new\n+extra',
    }];
    next.summary = {
      mutations: 1,
      commands: 1,
      changed_files: 1,
      artifacts: 1,
      deliverables: 2,
      additions: 2,
      deletions: 1,
    };
    next.artifacts = [{
      artifact_id: 'artifact-1',
      filename: 'report.pdf',
      mime_type: 'application/pdf',
      size_bytes: 42,
    }];
    next.deliverables = [
      { deliverable_id: 'result-1', format: 'markdown', title: 'First result', content: 'First body' },
      { deliverable_id: 'result-2', format: 'markdown', title: 'Second result', content: 'Second body' },
    ];
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByRole('treeitem', { name: /cognis/ })).toBeTruthy());
    expect(screen.queryByText('…')).toBeNull();
    expect(screen.getByRole('tab', { name: /Files 1.*\+2.*-1/ })).toBeTruthy();
    expect(screen.getByRole('tab', { name: /Deliverables 2/ })).toBeTruthy();
    await fireEvent.click(screen.getByTestId('work-tab-artifacts'));
    expect(screen.getByText('report.pdf')).toBeTruthy();
    await fireEvent.click(screen.getByTestId('work-tab-results'));
    expect(screen.getByTestId('work-deliverable-result-1')).toBeTruthy();
    expect(screen.getByTestId('work-deliverable-result-2')).toBeTruthy();
    expect(screen.getByTestId('work-deliverable-result-1').querySelector('.assistant-deliverable-wrapper')).toHaveAttribute('data-collapsed-by-default', 'true');
  });

  it('renders deliverables newest-first without promoting an older primary', async () => {
    const next = projection();
    next.mutations = [];
    next.commands = [];
    next.deliverables = [
      { deliverable_id: 'newest', format: 'markdown', title: 'Newest', sort_key: '0010' },
      { deliverable_id: 'primary', format: 'markdown', title: 'Older primary', sort_key: '0008' },
      { deliverable_id: 'middle', format: 'markdown', title: 'Middle', sort_key: '0009' },
      { deliverable_id: 'middle', format: 'markdown', title: 'Duplicate middle', sort_key: '0009' },
    ];
    next.final_deliverable = next.deliverables[1];
    next.summary = { mutations: 0, commands: 0, changed_files: 0, artifacts: 0, deliverables: 3 };
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 0,
      initialTab: 'results',
      forceInitialTab: true,
    });
    await waitFor(() => expect(screen.getByTestId('work-deliverable-newest')).toBeTruthy());
    const ids = [...screen.getByRole('tabpanel').querySelectorAll('[data-testid^="work-deliverable-"]')]
      .map((element) => element.getAttribute('data-testid'));
    expect(ids).toEqual([
      'work-deliverable-newest',
      'work-deliverable-middle',
      'work-deliverable-primary',
    ]);
    expect(screen.getByTestId('work-deliverable-primary')).toHaveAttribute('data-primary', 'true');
    expect(screen.getByTestId('work-deliverable-newest')).not.toHaveAttribute('data-primary');
  });

  it('uses explicit exact stats when a preview is truncated and marks omitted file previews separately', async () => {
    const next = projection();
    next.mutations[0].file_diffs = [{
      path: 'repo/src/large.ts',
      path_id: 'root:src/large.ts',
      diff: '+partial',
      additions: 900,
      deletions: 400,
      content_truncated: true,
    }];
    next.mutations[0].file_stats = [
      { path: 'repo/src/large.ts', path_id: 'root:src/large.ts', additions: 900, deletions: 400, preview_available: true },
      { path: 'repo/src/omitted.ts', path_id: 'root:src/omitted.ts', additions: 7, deletions: 3, preview_available: false },
    ];
    next.mutations[0].omitted_file_count = 1;
    next.summary = { mutations: 0, commands: 1, changed_files: 2, artifacts: 0, additions: 907, deletions: 403, omitted_files: 1 };
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
    });

    await waitFor(() => expect(screen.getAllByText('+907').length).toBeGreaterThan(0));
    expect(screen.getAllByText('-403').length).toBeGreaterThan(0);
    await fireEvent.click(screen.getByTestId('work-file-root:src/omitted.ts'));
    expect(screen.getByTestId('work-diff-preview-omitted')).toBeTruthy();
    expect(screen.getByText(/1 changed files do not have diff previews/)).toBeTruthy();
  });

  it('loads Files once with its category, has no sentinel, and keeps it on a tab round-trip', async () => {
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options) => {
      const next = projection();
      next.commands = [];
      next.mutations = [];
      next.summary = { mutations: 8, commands: 12, changed_files: 1, artifacts: 3, deliverables: 4 };
      return Promise.resolve(next);
    });
    render(WorkView, { scope: conversationTimelineScope('conversation-1'), loadWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    expect(loadWork.mock.calls[0][3]).toMatchObject({ category: 'files', from: null, to: null });
    expect(screen.queryByTestId('work-scroll-sentinel')).toBeNull();
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    await fireEvent.click(screen.getByTestId('work-tab-files'));
    expect(loadWork).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('tab', { name: /Commands 12/ })).toBeTruthy();
    expect(screen.getByRole('tab', { name: /Mutations 8/ })).toBeTruthy();
  });

  it('passes the exact session filter and exposes a clear chip', async () => {
    const loadWork = vi.fn().mockResolvedValue(projection());
    const onClearSessionFilter = vi.fn();
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      sessionId: 'session-child',
      onClearSessionFilter,
      loadWork,
      refreshIntervalMs: 0,
    });
    await waitFor(() => expect(loadWork).toHaveBeenCalledOnce());
    expect(loadWork.mock.calls[0][3]).toMatchObject({ category: 'files', sessionId: 'session-child' });
    expect(screen.getByTestId('work-session-filter')).toHaveTextContent('session-child');
    await fireEvent.click(screen.getByRole('button', { name: 'Clear session filter' }));
    expect(onClearSessionFilter).toHaveBeenCalledOnce();
  });

  it('isolates cached A, B, and all responses and restores cached B without a request', async () => {
    const scope = conversationTimelineScope('conversation-session-cache');
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options) => {
      const next = projection();
      next.mutations[0].file_diffs = [{
        path: `${options?.sessionId ?? 'all'}.ts`,
        diff: `+${options?.sessionId ?? 'all'}`,
      }];
      return Promise.resolve(next);
    });

    const refreshWork = vi.fn().mockResolvedValue({ status: 'accepted' });
    const view = render(WorkView, { scope, sessionId: 'session-a', loadWork, refreshWork, refreshIntervalMs: 0 });
    await screen.findAllByText('session-a.ts');
    await view.rerender({ scope, sessionId: 'session-b', loadWork, refreshWork, refreshIntervalMs: 0 });
    await screen.findAllByText('session-b.ts');
    expect(screen.queryAllByText('session-a.ts')).toHaveLength(0);
    expect(loadWork.mock.calls[1][3]).toMatchObject({ sessionId: 'session-b' });
    await view.rerender({ scope, sessionId: undefined, loadWork, refreshIntervalMs: 0 });
    await screen.findAllByText('all.ts');
    expect(loadWork.mock.calls[2][3].sessionId).toBeUndefined();
    expect(loadWork).toHaveBeenCalledTimes(3);
    view.unmount();

    render(WorkView, { scope, sessionId: 'session-b', loadWork, refreshIntervalMs: 0 });
    expect(screen.getAllByText('session-b.ts').length).toBeGreaterThan(0);
    expect(loadWork).toHaveBeenCalledTimes(3);
  });

  it('does not let a late A refresh overwrite B after the exact-session filter changes', async () => {
    const scope = conversationTimelineScope('conversation-session-race');
    let resolveLateA!: (value: WorkProjectionResponse) => void;
    let aRequests = 0;
    const response = (sessionId: string) => {
      const next = projection();
      next.mutations[0].file_diffs = [{ path: `${sessionId}.ts`, diff: `+${sessionId}` }];
      return next;
    };
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options) => {
      if (options?.sessionId === 'session-a') {
        aRequests += 1;
        if (aRequests > 1) {
          return new Promise<WorkProjectionResponse>((resolve) => { resolveLateA = resolve; });
        }
      }
      return Promise.resolve(response(options?.sessionId ?? 'all'));
    });
    const refreshWork = vi.fn().mockResolvedValue({ status: 'accepted' });
    const view = render(WorkView, { scope, sessionId: 'session-a', loadWork, refreshWork, refreshIntervalMs: 0 });
    await screen.findAllByText('session-a.ts');
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh work' }));
    await waitFor(() => expect(aRequests).toBe(2));
    await view.rerender({ scope, sessionId: 'session-b', loadWork, refreshWork, refreshIntervalMs: 0 });
    await screen.findAllByText('session-b.ts');
    resolveLateA(response('stale-a'));
    await Promise.resolve();
    expect(screen.queryAllByText('stale-a.ts')).toHaveLength(0);
    expect(screen.getAllByText('session-b.ts').length).toBeGreaterThan(0);
  });

  it('keeps command and mutation cursors independent and advances only the active category', async () => {
    const OriginalIntersectionObserver = globalThis.IntersectionObserver;
    globalThis.IntersectionObserver = TestIntersectionObserver as unknown as typeof IntersectionObserver;
    const loadWork = vi.fn().mockImplementation((_scope, _signal, before?: string, options?: { category: string }) => {
      const next = projection();
      next.mutations = [];
      next.commands = [];
      next.artifacts = [];
      next.deliverables = [];
      next.summary = { mutations: 2, commands: 2, changed_files: 0, artifacts: 0 };
      next.has_more_before = !before;
      next.before_cursor = before ? null : `${options?.category}-older`;
      if (options?.category === 'commands') next.commands = [{ ...projection().commands[0], id: before ? 'command-old' : 'command-new', call_id: before ? 'old' : 'new' }];
      if (options?.category === 'mutations') next.mutations = [{ ...projection().mutations[1], id: before ? 'mutation-old' : 'mutation-new', call_id: before ? 'mutation-old' : 'mutation-new' }];
      return Promise.resolve(next);
    });
    render(WorkView, { scope: conversationTimelineScope('conversation-1'), loadWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    await screen.findByTestId('work-scroll-sentinel');
    intersectSentinel();
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(3));
    expect(loadWork.mock.calls.slice(1).map((call) => [call[2], call[3].category])).toEqual([
      [undefined, 'commands'], ['commands-older', 'commands'],
    ]);
    await fireEvent.click(screen.getByTestId('work-tab-mutations'));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(4));
    expect(loadWork.mock.calls[3][2]).toBeUndefined();
    expect(loadWork.mock.calls[3][3].category).toBe('mutations');
    globalThis.IntersectionObserver = OriginalIntersectionObserver;
  });

  it('resets every category and preserves the selected tab when the Work range changes', async () => {
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options?: { category: string }) => {
      const next = projection();
      next.commands = options?.category === 'commands' ? next.commands : [];
      next.mutations = options?.category === 'mutations' ? next.mutations : [];
      next.artifacts = options?.category === 'artifacts' ? next.artifacts : [];
      next.deliverables = options?.category === 'deliverables' ? next.deliverables : [];
      return Promise.resolve(next);
    });
    render(WorkView, { scope: conversationTimelineScope('conversation-1'), loadWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    await fireEvent.click(within(screen.getByTestId('work-time-range-picker')).getByLabelText(/^Work time range: /));
    await fireEvent.click(await screen.findByRole('button', { name: 'Last 1h' }));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(3));
    expect(loadWork.mock.calls[2][3]).toMatchObject({ category: 'commands' });
    expect(loadWork.mock.calls[2][3].from).toMatch(/Z$/);
  });

  it('drops a deferred refresh when the requested category is no longer active', async () => {
    let resolveRefresh!: (value: WorkProjectionResponse) => void;
    let commandRequests = 0;
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options?: { category: string }) => {
      const next = projection();
      next.commands = options?.category === 'commands' ? next.commands : [];
      next.mutations = options?.category === 'mutations' ? next.mutations : [];
      if (options?.category !== 'commands') return Promise.resolve(next);
      commandRequests += 1;
      if (commandRequests === 1) return Promise.resolve(next);
      return new Promise<WorkProjectionResponse>((resolve) => { resolveRefresh = resolve; });
    });
    const scope = conversationTimelineScope('conversation-1');
    render(WorkView, {
      scope,
      loadWork,
      refreshWork: vi.fn().mockResolvedValue({ status: 'accepted' }),
      refreshIntervalMs: 0,
    });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    await screen.findByText('npm test');
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh work' }));
    await waitFor(() => expect(commandRequests).toBe(2));
    await fireEvent.click(screen.getByTestId('work-tab-files'));
    resolveRefresh({
      ...projection(),
      commands: [{ ...projection().commands[0], command: 'stale command response' }],
    });
    await Promise.resolve();
    expect(screen.queryByText('stale command response')).toBeNull();
    expect(screen.getByTestId('work-panel-files')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Refresh work' })).not.toBeDisabled();
    invalidateWorkScope(scope.key, { workRevision: 2 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(4));
  });

  it('marks cached inactive categories stale after invalidation and refreshes on selection', async () => {
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options?: { category: string }) => {
      const next = projection();
      next.commands = options?.category === 'commands' ? next.commands : [];
      next.mutations = options?.category === 'mutations' ? next.mutations : [];
      return Promise.resolve(next);
    });
    const scope = conversationTimelineScope('conversation-1');
    render(WorkView, { scope, loadWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    await fireEvent.click(screen.getByTestId('work-tab-files'));
    invalidateWorkScope(scope.key, { workRevision: 2 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(3));
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(4));
    expect(loadWork.mock.calls[3][3].category).toBe('commands');
  });

  it('does not append an older Files page after applying a new range', async () => {
    const OriginalIntersectionObserver = globalThis.IntersectionObserver;
    globalThis.IntersectionObserver = TestIntersectionObserver as unknown as typeof IntersectionObserver;
    let resolveOlder!: (value: WorkProjectionResponse) => void;
    const first = projection();
    first.has_more_before = true;
    first.before_cursor = 'old-range';
    const loadWork = vi.fn().mockImplementation((_scope, _signal, before?: string) => {
      if (before === 'old-range') {
        return new Promise<WorkProjectionResponse>((resolve) => { resolveOlder = resolve; });
      }
      return Promise.resolve(first);
    });
    render(WorkView, { scope: conversationTimelineScope('conversation-1'), loadWork, refreshIntervalMs: 0 });
    await screen.findByTestId('work-scroll-sentinel');
    intersectSentinel();
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    await fireEvent.click(within(screen.getByTestId('work-time-range-picker')).getByLabelText(/^Work time range: /));
    await fireEvent.click(await screen.findByRole('button', { name: 'Last 1h' }));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(3));
    const older = projection();
    older.mutations[0].file_diffs = [{ path: 'old-range-only.ts', diff: '+old' }];
    resolveOlder(older);
    await Promise.resolve();
    expect(screen.queryByText('old-range-only.ts')).toBeNull();
    globalThis.IntersectionObserver = OriginalIntersectionObserver;
  });

  it('selects a populated legacy category when Files is empty', async () => {
    const legacy = projection();
    legacy.mutations = [];
    legacy.summary.changed_files = 0;
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(legacy),
      refreshIntervalMs: 0,
    });
    expect(await screen.findByText('npm test')).toBeTruthy();
    expect(screen.getByTestId('work-panel-commands')).toBeTruthy();
    expect(screen.queryByText('Loading Work…')).toBeNull();
  });

  it('keeps the Work shell visible while an uncached tab loads, then shows a panel error and retry', async () => {
    let rejectCommands!: (error: Error) => void;
    let commandAttempts = 0;
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options?: { category: string }) => {
      const next = projection();
      if (options?.category !== 'commands') {
        next.commands = [];
        return Promise.resolve(next);
      }
      commandAttempts += 1;
      if (commandAttempts === 1) {
        return new Promise<WorkProjectionResponse>((_resolve, reject) => { rejectCommands = reject; });
      }
      return Promise.resolve(next);
    });
    render(WorkView, { scope: conversationTimelineScope('conversation-1'), loadWork, refreshIntervalMs: 0 });
    await screen.findByTestId('work-panel-files');
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    expect(screen.getByTestId('work-tab-files')).toBeTruthy();
    expect(screen.getByTestId('work-panel-loading')).toBeTruthy();
    rejectCommands(new Error('Command request failed'));
    expect(await screen.findByTestId('work-panel-error')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry loading newest evidence' }));
    expect(await screen.findByText('npm test')).toBeTruthy();
  });

  it('keeps cached A visible during rapid A to B to A switching', async () => {
    let resolveCommands!: (value: WorkProjectionResponse) => void;
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options?: { category: string }) => {
      const next = projection();
      if (options?.category === 'files') {
        next.commands = [];
        return Promise.resolve(next);
      }
      if (options?.category === 'commands') {
        return new Promise<WorkProjectionResponse>((resolve) => { resolveCommands = resolve; });
      }
      return Promise.resolve(next);
    });
    render(WorkView, { scope: conversationTimelineScope('conversation-1'), loadWork, refreshIntervalMs: 0 });
    await screen.findByTestId('work-panel-files');
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    expect(screen.getByTestId('work-panel-loading')).toBeTruthy();
    await fireEvent.click(screen.getByTestId('work-tab-files'));
    expect(screen.getByTestId('work-file-explorer')).toBeTruthy();
    resolveCommands(projection());
    await Promise.resolve();
    expect(screen.getByTestId('work-file-explorer')).toBeTruthy();
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    expect(screen.getByTestId('work-panel-loading')).toBeTruthy();
  });

  it('preserves the shell and hides stale panel data while a new range loads', async () => {
    let resolveRange!: (value: WorkProjectionResponse) => void;
    let filesRequests = 0;
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options?: { category: string }) => {
      if (options?.category === 'files') {
        filesRequests += 1;
        if (filesRequests > 1) return new Promise<WorkProjectionResponse>((resolve) => { resolveRange = resolve; });
      }
      return Promise.resolve(projection());
    });
    render(WorkView, { scope: conversationTimelineScope('conversation-1'), loadWork, refreshIntervalMs: 0 });
    await screen.findByTestId('work-file-explorer');
    await fireEvent.click(within(screen.getByTestId('work-time-range-picker')).getByLabelText(/^Work time range: /));
    await fireEvent.click(await screen.findByRole('button', { name: 'Last 1h' }));
    expect(screen.getByTestId('work-tab-files')).toBeTruthy();
    expect(screen.getByTestId('work-panel-loading')).toBeTruthy();
    expect(screen.queryByTestId('work-file-explorer')).toBeNull();
    resolveRange(projection());
    expect(await screen.findByTestId('work-file-explorer')).toBeTruthy();
  });

  it('propagates metadata-only path generation identity to lazy file history', async () => {
    const next = projection();
    next.mutations[0].file_diffs = [];
    next.mutations[0].file_stats = [{
      path: 'src/omitted.ts',
      path_id: 'path-omitted',
      path_generation_id: 'wpg-omitted',
      additions: 2,
      deletions: 1,
      preview_available: false,
    }];
    next.summary.changed_files = 1;
    const fileHistory = vi.spyOn(chatV2Api, 'fileHistory').mockResolvedValue({
      scope: conversationTimelineScope('conversation-metadata-history'),
      path_generation_id: 'wpg-omitted',
      items: [{ path: 'src/omitted.ts', diff: '+loaded' }],
      has_more_before: false,
    });
    render(WorkView, {
      scope: conversationTimelineScope('conversation-metadata-history'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 0,
    });
    await vi.waitFor(() => expect(fileHistory).toHaveBeenCalledWith(
      expect.objectContaining({ path_generation_id: 'wpg-omitted' }),
      expect.anything(),
    ));
  });

  it('exposes one collapsed narrow filter control with active status and clear action', async () => {
    const next = projection();
    const root = {
      key: 'session:root', kind: 'root', root_key: 'session:root', edge_kind: 'root',
      ordinal: 0, session_id: 'root', event_store_session_id: 'store-root',
      title: 'Root', agent_id: 'architect', status: 'completed', current: true, superseded: false,
    };
    next.workstreams = [
      root,
      { ...root, key: 'session:child', kind: 'delegate', parent_key: root.key, ordinal: 1, title: 'Child', agent_id: 'worker' },
    ];
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 0,
    });
    const toggle = await screen.findByTestId('work-filter-toggle');
    expect(screen.getByTestId('work-toolbar')).toContainElement(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByTestId('workstream-filters')).toHaveAttribute('hidden');
    await fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('workstream-filters')).not.toHaveAttribute('hidden');
    expect(screen.getByTestId('workstream-filters')).toHaveClass('w-full');
    expect(screen.getByTestId('workstream-filters')).not.toHaveClass('absolute');
    await fireEvent.change(screen.getByLabelText('Agent'), { target: { value: 'worker' } });
    expect(toggle).toHaveTextContent('1 active');
    await fireEvent.click(toggle);
    expect(screen.getByLabelText('Agent')).toHaveValue('worker');
    await fireEvent.click(toggle);
    await fireEvent.click(screen.getByTestId('work-filter-clear'));
    expect(toggle).not.toHaveTextContent('active');
    expect(screen.getByLabelText('Agent')).toHaveValue('all');
  });

  it('selects exactly one path identity when same-label roots share a display path', async () => {
    const next = projection();
    next.mutations[0].file_diffs = [
      {
        path: 'repo/src/app.ts',
        path_id: 'path-one',
        root_name: 'repo',
        root_id: 'root-one',
        diff: '+one',
      },
      {
        path: 'repo/src/app.ts',
        path_id: 'path-two',
        root_name: 'repo',
        root_id: 'root-two',
        diff: '+two',
      },
    ];
    next.summary.changed_files = 2;
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 0,
    });

    await waitFor(() => expect(screen.getByTestId('work-file-path-one')).toBeTruthy());
    expect(screen.getAllByRole('treeitem', { selected: true })).toHaveLength(1);
    await fireEvent.click(screen.getByTestId('work-file-path-two'));
    expect(screen.getAllByRole('treeitem', { selected: true })).toHaveLength(1);
    expect(screen.getByTestId('work-file-path-two')).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('work-file-path-one')).toHaveAttribute('aria-selected', 'false');
    expect(screen.getByText('repo · ot-one')).toBeTruthy();
  });

  it('combines text patches and summarizes unavailable binary and generated history', async () => {
    const next = projection();
    next.mutations[0].file_diffs = [
      { path: 'src/binary-text.ts', diff: 'Binary files differ', binary: true },
      { path: 'src/binary-text.ts', diff: '@@ -1 +1 @@\n-before\n+after' },
      { path: 'src/generated-text.ts', diff: '', generated: true },
      { path: 'src/generated-text.ts', diff: '@@ -1 +1 @@\n-before\n+after' },
      { path: 'src/text-binary.ts', diff: '@@ -1 +1 @@\n-before\n+after' },
      { path: 'src/text-binary.ts', diff: 'Binary files differ', binary: true },
      { path: 'src/text-generated.ts', diff: '@@ -1 +1 @@\n-before\n+after' },
      { path: 'src/text-generated.ts', diff: '', generated: true },
    ];
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByTestId('work-file-src/binary-text.ts')).toBeTruthy());
    for (const path of ['src/binary-text.ts', 'src/generated-text.ts', 'src/text-binary.ts', 'src/text-generated.ts']) {
      await fireEvent.click(screen.getByTestId(`work-file-${path}`));
      expect(screen.getByText('@@ -1 +1 @@')).toBeTruthy();
      expect(screen.getByTestId('work-diff-partial-history')).toHaveTextContent(
        '1 change without a text preview is not included in the combined diff.'
      );
      expect(screen.getByTestId('work-combined-diff').querySelectorAll('[data-feedback-file]')).toHaveLength(2);
    }
  });

  it('shows an error with a retry action', async () => {
    const loadWork = vi.fn()
      .mockRejectedValueOnce(new Error('Projection unavailable'))
      .mockResolvedValueOnce({ ...projection(), mutations: [], commands: [], summary: { mutations: 0, commands: 0, changed_files: 0, artifacts: 0 } });
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork,
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByText('Projection unavailable')).toBeTruthy());
    await fireEvent.click(screen.getByRole('button', { name: 'Retry loading newest evidence' }));
    await waitFor(() => expect(screen.getByText('No activity yet.')).toBeTruthy());
    expect(loadWork).toHaveBeenCalledTimes(2);
  });

  it('shows hydration progress and retries a temporary event-store failure', async () => {
    const loadWork = vi.fn()
      .mockRejectedValueOnce(new ChatV2ApiError('Session event store is temporarily unavailable', {
        code: 'event_store_unavailable',
        status: 503,
      }))
      .mockResolvedValueOnce(projection());
    render(WorkView, {
      scope: conversationTimelineScope('conversation-1'),
      loadWork,
      refreshIntervalMs: 60_000,
    });

    await waitFor(() => expect(screen.getByText('Loading Work history from cache…')).toBeTruthy());
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2), { timeout: 2_000 });
    await waitFor(() => expect(screen.getAllByText('src/app.ts').length).toBeGreaterThan(0));
  });

  it('cancels a retryable hydration when returning to cached Files and permits a later refresh', async () => {
    vi.useFakeTimers();
    const scope = conversationTimelineScope('conversation-1');
    const retryable = new ChatV2ApiError('Session event store is temporarily unavailable', {
      code: 'event_store_unavailable',
      status: 503,
    });
    const loadWork = vi.fn().mockImplementation((_scope, _signal, _before, options?: { category: string }) => {
      const next = projection();
      next.commands = options?.category === 'commands' ? next.commands : [];
      if (options?.category === 'files') return Promise.resolve(next);
      if (options?.category === 'commands') return Promise.reject(retryable);
      return Promise.resolve(next);
    });
    render(WorkView, { scope, loadWork, refreshIntervalMs: 0 });
    await vi.waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    await vi.advanceTimersByTimeAsync(0);
    expect(screen.getByTestId('work-tab-commands')).toBeTruthy();
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    await vi.waitFor(() => expect(screen.getByTestId('work-panel-loading')).toBeTruthy());
    await vi.advanceTimersByTimeAsync(0);
    await vi.waitFor(() => expect(screen.getByRole('button', { name: 'Refresh work' })).toBeDisabled());
    await fireEvent.click(screen.getByTestId('work-tab-files'));
    expect(screen.getByTestId('work-file-explorer')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Refresh work' })).not.toBeDisabled();
    await vi.advanceTimersByTimeAsync(3_500);
    expect(loadWork).toHaveBeenCalledTimes(2);
    invalidateWorkScope(scope.key, { workRevision: 2 });
    await vi.waitFor(() => expect(loadWork).toHaveBeenCalledTimes(3));
  });

  it('restores a fresh same-scope response without another request', async () => {
    const scope = conversationTimelineScope('conversation-cache-remount');
    const loadWork = vi.fn().mockResolvedValue(projection());
    const first = render(WorkView, { scope, loadWork, refreshIntervalMs: 0 });
    await screen.findByTestId('work-panel-files');
    expect(loadWork).toHaveBeenCalledOnce();
    first.unmount();
    render(WorkView, { scope, loadWork, refreshIntervalMs: 0 });
    expect(screen.getByTestId('work-panel-files')).toBeTruthy();
    expect(loadWork).toHaveBeenCalledOnce();
  });

  it('persists the command label mode globally', async () => {
    window.localStorage.removeItem('cognis:work-command-label-mode');
    const scope = conversationTimelineScope('conversation-command-mode');
    const loadWork = vi.fn().mockResolvedValue(projection());
    const first = render(WorkView, { scope, loadWork, refreshIntervalMs: 0 });
    await screen.findByTestId('work-panel-files');
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    await screen.findByTestId('work-command-label-mode');
    await fireEvent.click(screen.getByRole('button', { name: 'Description' }));
    expect(window.localStorage.getItem('cognis:work-command-label-mode')).toBe('description');
    first.unmount();
    render(WorkView, {
      scope: conversationTimelineScope('conversation-command-mode-2'),
      loadWork,
      refreshIntervalMs: 0,
    });
    await screen.findByTestId('work-panel-files');
    await fireEvent.click(screen.getByTestId('work-tab-commands'));
    expect(await screen.findByRole('button', { name: 'Description' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('expands and minimizes the selected non-collapsible diff without losing selection', async () => {
    render(WorkView, {
      scope: conversationTimelineScope('conversation-diff-overlay'),
      loadWork: vi.fn().mockResolvedValue(projection()),
      refreshIntervalMs: 0,
    });
    const selected = await screen.findByTestId('work-file-src/app.ts');
    expect(selected).toHaveAttribute('aria-selected', 'true');
    await fireEvent.click(screen.getByText('Expand diff'));
    expect(screen.getByTestId('work-diff-overlay')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Minimize diff' }));
    expect(screen.queryByTestId('work-diff-overlay')).toBeNull();
    expect(screen.getByTestId('work-file-src/app.ts')).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('Expand diff')).toBeTruthy();
  });

  it.each([
    ['catching_up', 'Catching up activity…'],
    ['partial', 'Activity is partially available.'],
    ['failed', 'Activity refresh failed.'],
  ] as const)('retains Work content with shared %s lifecycle presentation', async (state, message) => {
    const next = projection();
    next.materialization = { state };
    render(WorkView, {
      scope: conversationTimelineScope('conversation-live-lifecycle'),
      loadWork: vi.fn().mockResolvedValue(next),
      refreshIntervalMs: 0,
    });
    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.getByTestId('work-file-explorer')).toBeTruthy();
  });

  it.each(['partial', 'failed'] as const)(
    'retains prior files and selection when a %s refresh omits them',
    async (state) => {
      const live = projection();
      live.materialization = { state: 'live' };
      live.work_revision = 1;
      const incomplete = projection();
      incomplete.materialization = { state };
      incomplete.work_revision = 2;
      incomplete.mutations = [];
      incomplete.commands = [];
      incomplete.artifacts = [];
      incomplete.deliverables = [];
      incomplete.summary = { mutations: 0, commands: 0, changed_files: 0, artifacts: 0 };
      const loadWork = vi.fn().mockResolvedValueOnce(live).mockResolvedValueOnce(incomplete);
      render(WorkView, {
        scope: conversationTimelineScope(`conversation-retained-${state}`),
        loadWork,
        refreshWork: vi.fn().mockResolvedValue({ status: 'accepted' }),
        refreshIntervalMs: 0,
      });
      const selected = await screen.findByTestId('work-file-src/app.ts');
      expect(selected).toHaveAttribute('aria-selected', 'true');
      await fireEvent.click(screen.getByRole('button', { name: 'Refresh work' }));
      await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
      expect(screen.getByTestId('work-file-src/app.ts')).toHaveAttribute('aria-selected', 'true');
      expect(screen.getByTestId(`activity-lifecycle-${state}`)).toBeTruthy();
    },
  );

  it('renders an empty live projection as No activity yet and replaces it after invalidation', async () => {
    const empty = projection();
    empty.materialization = { state: 'live' };
    empty.mutations = [];
    empty.commands = [];
    empty.summary = { mutations: 0, commands: 0, changed_files: 0, artifacts: 0 };
    empty.work_revision = 1;
    const populated = projection();
    populated.materialization = { state: 'live' };
    populated.work_revision = 2;
    const loadWork = vi.fn().mockResolvedValueOnce(empty).mockResolvedValueOnce(populated);
    const scope = conversationTimelineScope('conversation-first-append');
    render(WorkView, {
      scope,
      loadWork,
      refreshWork: vi.fn().mockResolvedValue({ status: 'accepted' }),
      refreshIntervalMs: 0,
    });
    expect(await screen.findByTestId('work-empty')).toHaveTextContent('No activity yet.');
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh work' }));
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    expect(await screen.findByTestId('work-file-explorer')).toBeTruthy();
    expect(loadWork).toHaveBeenCalledTimes(2);
  });

  it('coalesces an in-flight invalidation and never renders or caches the older response', async () => {
    const scope = conversationTimelineScope('conversation-inflight-revision');
    let resolveRevision1!: (value: WorkProjectionResponse) => void;
    const revision1 = projection();
    revision1.work_revision = 1;
    revision1.mutations[0].file_diffs[0].path = 'src/revision-1.ts';
    revision1.mutations[0].file_diffs[0].path_id = 'revision-1';
    const revision2 = projection();
    revision2.work_revision = 2;
    revision2.mutations[0].file_diffs[0].path = 'src/revision-2.ts';
    revision2.mutations[0].file_diffs[0].path_id = 'revision-2';
    const loadWork = vi.fn()
      .mockImplementationOnce(() => new Promise<WorkProjectionResponse>((resolve) => {
        resolveRevision1 = resolve;
      }))
      .mockResolvedValueOnce(revision2);

    render(WorkView, { scope, loadWork, refreshIntervalMs: 0 });
    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(1));
    window.dispatchEvent(new CustomEvent('cognis:work-invalidated', {
      detail: { scopeKey: scope.key, workRevision: 2 },
    }));
    expect(loadWork).toHaveBeenCalledTimes(1);
    resolveRevision1(revision1);

    await waitFor(() => expect(loadWork).toHaveBeenCalledTimes(2));
    // The file appears in both the file list and the diff header.
    expect((await screen.findAllByText('revision-2.ts')).length).toBeGreaterThan(0);
    expect(screen.queryByText('revision-1.ts')).toBeNull();
    const cached = getWorkResponseCache<{
      state: { projection: WorkProjectionResponse };
    }>(scope, 'files', null, {
      from: null,
      to: null,
      admittedRevision: 2,
    });
    expect(cached?.state.projection.work_revision).toBe(2);
    expect(JSON.stringify(cached)).not.toContain('revision-1.ts');
  });
});
