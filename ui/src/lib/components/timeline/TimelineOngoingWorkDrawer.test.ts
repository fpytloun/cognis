import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import TimelineOngoingWorkDrawer, { loadOngoingWorkDrawerBody } from './TimelineOngoingWorkDrawer.svelte';
import BackgroundCommandDetails, { COMMAND_DETAIL_POLL_MS } from './BackgroundCommandDetails.svelte';
import { tick } from 'svelte';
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
  backgroundCommand: vi.fn(),
  backgroundWorkAction: vi.fn(),
  refreshBackgroundWork: vi.fn(),
}));
vi.mock('$lib/api/client', () => ({
  api: { conversations: { backgroundCommand: mocks.backgroundCommand, backgroundWorkAction: mocks.backgroundWorkAction } },
}));
vi.mock('$lib/stores/backgroundWork', () => ({ refreshBackgroundWork: mocks.refreshBackgroundWork }));

function work(kind: BackgroundWorkItem['kind'], fields: Partial<BackgroundWorkItem> = {}): BackgroundWorkItem {
  return { kind, work_id: kind, actions: [], controller_conversation_id: 'conv-root', title: kind,
    agent_id: 'laforge', status: 'running', todos: [], ...fields };
}

function commandDetail(fields: Record<string, unknown> = {}) {
  return {
    shell_id: 'shell-preview', executor_id: 'sample-desktop', command: 'npm run dev',
    cwd: '/workspace/ui', pid: 123, status: 'running', done: false, runtime_seconds: 65,
    idle_seconds: 10, exit_code: null, output_tail: '<script>alert(1)</script>',
    output_chars: 30, trimmed_chars: 0, ...fields,
  };
}

describe('Ongoing work navigation and details', () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });
  beforeEach(() => {
    mocks.backgroundCommand.mockReset().mockResolvedValue(commandDetail());
    mocks.backgroundWorkAction.mockReset();
    mocks.refreshBackgroundWork.mockReset();
  });

  it('opens tasks, managed conversations, and subsessions from their titles', async () => {
    const onViewSession = vi.fn();
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], onViewSession, work: [
      work('task', { task_id: 'task-build', title: 'Build task' }),
      work('managed_conversation', { target_conversation_id: 'conv-child', title: 'Managed work' }),
      work('delegated_session', { session_id: 'sess-review', title: 'Review work' }),
    ] });
    expect(screen.getByRole('link', { name: 'Build task' })).toHaveAttribute('href', '/tasks/task-build');
    expect(screen.getByRole('link', { name: 'Managed work' })).toHaveAttribute('href', '/chat/conv-child');
    await fireEvent.click(screen.getByRole('button', { name: 'Review work' }));
    expect(onViewSession).toHaveBeenCalledWith('sess-review');
  });

  it('groups work by kind in a fixed order and omits empty groups', () => {
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('background_command', { work_id: 'shell-1', title: 'Dev server' }),
      work('task', { work_id: 'task-1', title: 'Nightly build' }),
      work('loop', { work_id: 'loop-1', title: 'Check CI', status: 'waiting', subtitle: 'Every 10 minutes' }),
    ] });
    const headings = screen.getAllByRole('heading', { level: 3 }).map((heading) => heading.textContent?.replace(/\s+/g, ' ').trim());
    expect(headings).toEqual(['Todos', 'Loops & goals (1)', 'Tasks (1)', 'Background commands (1)']);
    expect(screen.queryByRole('region', { name: 'Agent sessions' })).not.toBeInTheDocument();
    expect(within(screen.getByRole('region', { name: 'Loops & goals' })).getByText('Every 10 minutes')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Ongoing work/ })).toHaveTextContent(
      'Ongoing work · 3 running · 1 loop or goal · 1 task · 1 command',
    );
  });

  it('renders controls only for actions the server allows', () => {
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('task', { work_id: 'task-1', title: 'Stoppable', actions: ['stop'] }),
      work('delegated_session', { work_id: 'sess-1', title: 'Fixed', actions: [] }),
      work('loop', { work_id: 'loop-1', title: 'Poll', actions: ['stop', 'run_now'] }),
    ] });
    expect(screen.getByRole('button', { name: 'Stop Stoppable' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Stop Fixed' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Stop Poll' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run Poll now' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Run Stoppable now' })).not.toBeInTheDocument();
  });

  it('stops an item only after inline confirmation and removes it after success', async () => {
    let resolveStop!: (value: unknown) => void;
    mocks.backgroundWorkAction.mockImplementation(() => new Promise((resolve) => { resolveStop = resolve; }));
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('task', { work_id: 'task-1', title: 'Nightly build', actions: ['stop'] }),
    ] });

    await fireEvent.click(screen.getByRole('button', { name: 'Stop Nightly build' }));
    const confirm = screen.getByRole('button', { name: 'Stop' });
    expect(confirm).toHaveFocus();
    expect(screen.getByText('Stop this task?')).toBeInTheDocument();
    expect(mocks.backgroundWorkAction).not.toHaveBeenCalled();

    await fireEvent.click(confirm);
    expect(mocks.backgroundWorkAction).toHaveBeenCalledWith('conv-root', 'task', 'task-1', 'stop');
    expect(screen.getByRole('button', { name: /Stopping/ })).toBeDisabled();
    expect(screen.getByRole('article', { name: 'Nightly build' })).toBeInTheDocument();

    resolveStop({ kind: 'task', work_id: 'task-1', action: 'stop', status: 'cancelled' });
    await waitFor(() => expect(screen.queryByRole('article', { name: 'Nightly build' })).not.toBeInTheDocument());
    expect(mocks.refreshBackgroundWork).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByRole('button', { name: /Ongoing work/ })).toHaveFocus());
  });

  it('keeps the item and shows the error when stopping fails', async () => {
    mocks.backgroundWorkAction.mockRejectedValue(new Error('Task is already completed'));
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('task', { work_id: 'task-1', title: 'Nightly build', actions: ['stop'] }),
    ] });
    await fireEvent.click(screen.getByRole('button', { name: 'Stop Nightly build' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Task is already completed'));
    expect(screen.getByRole('article', { name: 'Nightly build' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Stop' })).toHaveFocus();
    expect(mocks.refreshBackgroundWork).not.toHaveBeenCalled();
  });

  it('cancelling the confirmation returns focus to the stop control', async () => {
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('task', { work_id: 'task-1', title: 'Nightly build', actions: ['stop'] }),
    ] });
    await fireEvent.click(screen.getByRole('button', { name: 'Stop Nightly build' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Keep running' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Stop Nightly build' })).toHaveFocus());
    expect(mocks.backgroundWorkAction).not.toHaveBeenCalled();
  });

  it('keeps a stopped managed conversation listed with its new state', async () => {
    mocks.backgroundWorkAction.mockResolvedValue({
      kind: 'managed_conversation', work_id: 'link-1', action: 'stop', status: 'interrupted',
    });
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('managed_conversation', { work_id: 'link-1', title: 'Review', actions: ['stop'] }),
    ] });
    await fireEvent.click(screen.getByRole('button', { name: 'Stop Review' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop Review' })).not.toBeInTheDocument());
    expect(screen.getByRole('article', { name: 'Review' })).toBeInTheDocument();
  });

  it('runs a loop now without confirmation', async () => {
    mocks.backgroundWorkAction.mockResolvedValue({ kind: 'loop', work_id: 'loop-1', action: 'run_now', status: 'running' });
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('loop', { work_id: 'loop-1', title: 'Poll', actions: ['run_now'] }),
    ] });
    await fireEvent.click(screen.getByRole('button', { name: 'Run Poll now' }));
    await waitFor(() => expect(mocks.refreshBackgroundWork).toHaveBeenCalledTimes(1));
    expect(mocks.backgroundWorkAction).toHaveBeenCalledWith('conv-root', 'loop', 'loop-1', 'run_now');
    expect(screen.getByRole('article', { name: 'Poll' })).toBeInTheDocument();
  });

  it('loads command details only on title click, refreshes output and opens its source', async () => {
    const onViewSession = vi.fn();
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], onViewSession, work: [
      work('background_command', { work_id: 'shell-preview', session_id: 'sess-root', title: 'Browser preview' }),
    ] });
    expect(mocks.backgroundCommand).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByRole('button', { name: 'Browser preview' }));
    await waitFor(() => expect(screen.getByLabelText('Command')).toHaveTextContent('npm run dev'));
    expect(mocks.backgroundCommand).toHaveBeenCalledWith('conv-root', 'shell-preview', { signal: expect.any(AbortSignal) });
    expect(screen.getByText('/workspace/ui')).toBeInTheDocument();
    expect(screen.getByText('sample-desktop')).toBeInTheDocument();
    expect(screen.getByText('Runtime').nextElementSibling).toHaveTextContent('1m 5s · idle 10s');
    expect(screen.getByLabelText('Latest command output')).toHaveTextContent('<script>alert(1)</script>');
    expect(screen.getByLabelText('Latest command output').querySelector('script')).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Open source session' }));
    expect(onViewSession).toHaveBeenCalledWith('sess-root');
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh details' }));
    await waitFor(() => expect(mocks.backgroundCommand).toHaveBeenCalledTimes(2));
  });

  it('polls a running command while expanded and stops when collapsed', async () => {
    vi.useFakeTimers();
    mocks.backgroundCommand
      .mockResolvedValueOnce(commandDetail({ output_tail: 'first' }))
      .mockResolvedValueOnce(commandDetail({ output_tail: 'second' }));
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('background_command', { work_id: 'shell-preview', title: 'Dev server' }),
    ] });
    const title = screen.getByRole('button', { name: 'Dev server' });
    await fireEvent.click(title);
    await vi.waitFor(() => expect(screen.getByLabelText('Latest command output')).toHaveTextContent('first'));
    await vi.advanceTimersByTimeAsync(COMMAND_DETAIL_POLL_MS);
    await vi.waitFor(() => expect(screen.getByLabelText('Latest command output')).toHaveTextContent('second'));
    expect(mocks.backgroundCommand).toHaveBeenCalledTimes(2);

    await fireEvent.click(title);
    await vi.advanceTimersByTimeAsync(COMMAND_DETAIL_POLL_MS * 3);
    expect(mocks.backgroundCommand).toHaveBeenCalledTimes(2);
  });

  it('stops polling once the command has finished', async () => {
    vi.useFakeTimers();
    mocks.backgroundCommand
      .mockResolvedValueOnce(commandDetail())
      .mockResolvedValueOnce(commandDetail({ status: 'failed', done: true, exit_code: 2 }));
    render(BackgroundCommandDetails, { item: work('background_command', { work_id: 'shell-preview' }) });
    await vi.waitFor(() => expect(mocks.backgroundCommand).toHaveBeenCalledTimes(1));
    await vi.advanceTimersByTimeAsync(COMMAND_DETAIL_POLL_MS);
    await vi.waitFor(() => expect(screen.getByText('Status').nextElementSibling).toHaveTextContent('Failed · exit 2'));
    await vi.advanceTimersByTimeAsync(COMMAND_DETAIL_POLL_MS * 3);
    expect(mocks.backgroundCommand).toHaveBeenCalledTimes(2);
  });

  it('shows unavailable command errors without removing source navigation', async () => {
    mocks.backgroundCommand.mockRejectedValue(new Error('Background command is no longer available'));
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], onViewSession: vi.fn(), work: [
      work('background_command', { session_id: 'sess-root' }),
    ] });
    await fireEvent.click(screen.getByRole('button', { name: 'background_command' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('no longer available'));
    expect(screen.getByRole('button', { name: 'Open source session' })).toBeEnabled();
  });

  it('ignores a late response after collapsing and reopening a command', async () => {
    let resolveOld!: (value: unknown) => void;
    mocks.backgroundCommand.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }));
    render(TimelineOngoingWorkDrawer, { open: true, todos: [], work: [
      work('background_command', { title: 'Delayed preview' }),
    ] });
    const title = screen.getByRole('button', { name: 'Delayed preview' });
    await fireEvent.click(title);
    const firstSignal: AbortSignal = mocks.backgroundCommand.mock.calls[0][2].signal;
    await fireEvent.click(title);
    // Collapsing abandons the open read.
    expect(firstSignal.aborted).toBe(true);
    await fireEvent.click(title);
    await waitFor(() => expect(screen.getByLabelText('Command')).toHaveTextContent('npm run dev'));
    resolveOld({ command: 'stale command', output_chars: 0, runtime_seconds: 0, idle_seconds: 0 });
    await tick();
    await waitFor(() => expect(mocks.backgroundCommand).toHaveBeenCalledTimes(2));
    expect(screen.getByLabelText('Command')).toHaveTextContent('npm run dev');
    expect(screen.queryByText('stale command')).not.toBeInTheDocument();
  });

  it('does not apply the previous item response after switching commands', async () => {
    let resolveOld!: (value: unknown) => void;
    mocks.backgroundCommand.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }));
    const view = render(BackgroundCommandDetails, {
      item: work('background_command', { work_id: 'shell-old' }),
    });
    await waitFor(() => expect(mocks.backgroundCommand).toHaveBeenCalledWith('conv-root', 'shell-old', { signal: expect.any(AbortSignal) }));
    const oldSignal: AbortSignal = mocks.backgroundCommand.mock.calls[0][2].signal;
    await view.rerender({ item: work('background_command', { work_id: 'shell-new' }) });
    expect(oldSignal.aborted).toBe(true);
    await waitFor(() => expect(screen.getByLabelText('Command')).toHaveTextContent('npm run dev'));
    resolveOld({ command: 'old result', output_chars: 0, runtime_seconds: 0, idle_seconds: 0 });
    await tick();
    expect(screen.getByLabelText('Command')).toHaveTextContent('npm run dev');
  });
});
