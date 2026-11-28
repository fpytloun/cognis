import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, waitFor } from '@testing-library/svelte';
import SideThreadCard from './SideThreadCard.svelte';
import SideThreadChat from './SideThreadChat.svelte';
import { SideThreadStore } from '$lib/side-threads/store.svelte';
import { ChatV2ApiError } from '$lib/chat-v2/api';
import type { SideThread, SideThreadDeltaEvent } from '$lib/side-threads/types';

vi.mock('$lib/components/chat-v2/ScopedChatV2Timeline.svelte', async () => ({
  default: (await import('./ScopedTimelineStub.test-fixture.svelte')).default,
}));

function thread(overrides: Partial<SideThread> = {}): SideThread {
  return {
    thread_id: 'sess_btw', conversation_id: 'c1', kind: 'btw', status: 'completed', anchor: null, after_item_id: 'm1',
    question: 'Why Postgres?', answer_preview: 'Because of **JSONB** support.', turn_count: 1, follow_up_allowed: true,
    created_at: '2026-11-22T10:00:00Z', updated_at: '2026-11-22T10:00:01Z', ...overrides,
  };
}
function setup(value: SideThread, send = vi.fn(async () => value)) {
  let emit: (event: { type: string }) => void = () => {};
  const store = new SideThreadStore(
    { listSideThreads: async () => [], createSideThread: vi.fn(), sendSideThreadMessage: send },
    { subscribe: (fn) => { emit = fn; return () => {}; }, state: { subscribe: (fn) => { fn({ status: 'connected' }); return () => {}; } } },
  );
  store.bind('c1', true);
  store.upsert(value);
  return {
    store, send,
    emit: (next: SideThread) => emit({ type: 'side_thread_updated', thread: next } as { type: string }),
    delta: (seq: number, text: string, over: Partial<SideThreadDeltaEvent> = {}) => emit({
      type: 'side_thread_delta', thread_id: 'sess_btw', conversation_id: 'c1', turn_id: 'turn-1', cycle: 0, text, seq, ...over,
    }),
  };
}
const running = () => thread({ status: 'running', answer_preview: null, follow_up_allowed: false });

describe('SideThreadCard', () => {
  it('is one line when collapsed: the question and a plain-text answer preview', () => {
    const { store } = setup(thread());
    const view = render(SideThreadCard, { thread: thread(), store });
    expect(view.getByText('Why Postgres?')).toBeTruthy();
    expect(view.getByText('Because of JSONB support.')).toBeTruthy();
    expect(view.queryByTestId('timeline-stub')).toBeNull();
    expect(view.getByRole('button', { name: 'Expand' }).getAttribute('aria-expanded')).toBe('false');
  });

  it('expands to the thread transcript and a follow-up input, and collapses again', async () => {
    const { store } = setup(thread());
    const view = render(SideThreadCard, { thread: thread(), store });
    await fireEvent.click(view.getByRole('button', { name: 'Expand' }));
    await waitFor(() => expect(view.getByTestId('timeline-stub').textContent).toBe('session:sess_btw'));
    expect(view.getByLabelText('Follow-up')).toBeTruthy();
    await fireEvent.click(view.getByRole('button', { name: 'Collapse' }));
    expect(view.queryByTestId('timeline-stub')).toBeNull();
  });

  it('does not repeat the question or the preview once expanded', () => {
    const { store } = setup(thread());
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: thread(), store });
    expect(view.getAllByText('Why Postgres?')).toHaveLength(1);
    expect(view.queryByTestId('side-thread-headline')).toBeNull();
    expect(view.queryByText('Because of JSONB support.')).toBeNull();
  });

  it('stays one line while running when collapsed', () => {
    const running = thread({ status: 'running', answer_preview: null, follow_up_allowed: false });
    const { store } = setup(running);
    const view = render(SideThreadCard, { thread: running, store });
    expect(view.getByText('Thinking…')).toBeTruthy();
    expect(view.getByText('Answering')).toBeTruthy();
    expect(view.queryByTestId('timeline-stub')).toBeNull();
  });

  it('opens while the first answer streams', () => {
    const running = thread({ status: 'running', answer_preview: null, follow_up_allowed: false });
    const { store } = setup(running);
    store.startBtw(running);
    const view = render(SideThreadCard, { thread: running, store });
    expect(view.getByText('Answering')).toBeTruthy();
    expect(view.getByTestId('timeline-stub')).toBeTruthy();
    expect((view.getByLabelText('Follow-up') as HTMLTextAreaElement).disabled).toBe(true);
  });

  it('resyncs the open transcript on every update event of its thread, even with an unchanged updated_at', async () => {
    const first = thread({ status: 'running', answer_preview: null, follow_up_allowed: false });
    const { store, emit } = setup(first);
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: first, store });
    const stub = () => view.getByTestId('timeline-stub').getAttribute('data-refreshes');
    expect(stub()).toBe('0');
    emit({ ...first });
    await waitFor(() => expect(stub()).toBe('1'));
    await new Promise((resolve) => setTimeout(resolve, 60));
    emit({ ...first });
    await waitFor(() => expect(stub()).toBe('2'));
  });

  it('collapses a burst of updates during a running sync into one more sync', async () => {
    const first = thread({ status: 'running', answer_preview: null, follow_up_allowed: false });
    const { store, emit } = setup(first);
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: first, store });
    const stub = () => view.getByTestId('timeline-stub').getAttribute('data-refreshes');
    emit({ ...first });
    await waitFor(() => expect(stub()).toBe('1'));
    for (let i = 0; i < 4; i += 1) emit({ ...first });
    await new Promise((resolve) => setTimeout(resolve, 150));
    expect(stub()).toBe('2');
  });

  it('ignores updates of other threads and of other conversations', async () => {
    const first = thread();
    const { store, emit } = setup(first);
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: first, store });
    emit(thread({ thread_id: 'other' }));
    emit(thread({ conversation_id: 'elsewhere' }));
    await new Promise((resolve) => setTimeout(resolve, 60));
    expect(view.getByTestId('timeline-stub').getAttribute('data-refreshes')).toBe('0');
  });

  it('counts follow-up length in code points and blocks sending past the server limit', async () => {
    const { store, send } = setup(thread());
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: thread(), store });
    const input = view.getByLabelText('Follow-up') as HTMLTextAreaElement;
    // 4,000 emoji are 8,000 UTF-16 units but only 4,000 code points: well within the limit.
    await fireEvent.input(input, { target: { value: '\u{1F600}'.repeat(4000) } });
    expect((view.getByRole('button', { name: 'Send' }) as HTMLButtonElement).disabled).toBe(false);
    await fireEvent.input(input, { target: { value: `  ${'a'.repeat(8001)}  ` } });
    expect((view.getByRole('button', { name: 'Send' }) as HTMLButtonElement).disabled).toBe(true);
    expect(view.getByRole('alert').textContent).toContain('8001 / 8000');
    await fireEvent.keyDown(input, { key: 'Enter' });
    expect(send).not.toHaveBeenCalled();
    await fireEvent.input(input, { target: { value: `  ${'a'.repeat(8000)}  ` } });
    expect((view.getByRole('button', { name: 'Send' }) as HTMLButtonElement).disabled).toBe(false);
    expect(view.getByTestId('follow-up-count').textContent).toContain('8000 / 8000');
  });

  it.each([
    ['side_thread_busy', 409, 'still answering'],
    ['side_thread_stale', 409, 'can no longer be continued'],
    ['side_thread_limit', 429, 'Too many side threads'],
  ])('explains a rejected follow-up with code %s', async (code, status, text) => {
    const send = vi.fn(async () => { throw new ChatV2ApiError('x', { code, status }); });
    const { store } = setup(thread(), send);
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: thread(), store });
    await fireEvent.input(view.getByLabelText('Follow-up'), { target: { value: 'More?' } });
    await fireEvent.click(view.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(view.getByRole('alert').textContent).toContain(text));
  });

  describe('live answer', () => {
    it('shows the newest words of the streaming answer as plain text on the collapsed line', async () => {
      const { store, delta } = setup(running());
      const view = render(SideThreadCard, { thread: running(), store });
      expect(view.getByText('Thinking…')).toBeTruthy();
      delta(1, 'Postgres has **stronger** JSONB support, richer indexing and ' + 'x'.repeat(300) + ' the very end');
      const tail = await view.findByTestId('side-thread-preview-tail');
      expect(tail.textContent?.endsWith('the very end')).toBe(true);
      expect(tail.textContent).not.toContain('**');
      expect(tail.textContent?.length).toBeLessThanOrEqual(240);
      expect(view.queryByText('Thinking…')).toBeNull();
    });

    it('renders the streaming text as markdown below the transcript, replacing Thinking…', async () => {
      const { store, delta } = setup(running());
      store.toggleCard('sess_btw');
      const view = render(SideThreadCard, { thread: running(), store });
      expect(view.getByTestId('side-thread-thinking').textContent).toBe('Thinking…');
      delta(1, 'It uses **JSONB**');
      const live = await view.findByTestId('side-thread-live');
      expect(live.querySelector('strong')?.textContent).toBe('JSONB');
      expect(view.queryByTestId('side-thread-thinking')).toBeNull();
      delta(2, 'It uses **JSONB** and more');
      await waitFor(() => expect(view.getByTestId('side-thread-live').textContent).toContain('and more'));
      expect(view.getByTestId('side-thread-live').textContent?.match(/JSONB/g)).toHaveLength(1);
    });

    it('hands over to the saved message once the resync is done, with Thinking… back until the next cycle', async () => {
      const { store, emit, delta } = setup(running());
      store.toggleCard('sess_btw');
      const view = render(SideThreadCard, { thread: running(), store });
      const refreshes = () => view.getByTestId('timeline-stub').getAttribute('data-refreshes');
      delta(1, 'Let me check.');
      await view.findByTestId('side-thread-live');
      emit({ ...running(), updated_at: '2026-11-22T10:00:05Z' });
      // The update starts the resync; the live copy stays until it has finished.
      await waitFor(() => expect(refreshes()).toBe('1'));
      expect(view.getByTestId('side-thread-live').textContent).toContain('Let me check.');
      await waitFor(() => expect(view.queryByTestId('side-thread-live')).toBeNull());
      expect(view.getByTestId('side-thread-thinking').textContent).toBe('Thinking…');
      delta(2, 'The answer.', { cycle: 1 });
      expect((await view.findByTestId('side-thread-live')).textContent).toContain('The answer.');
    });

    it('keeps a cycle that started streaming while the resync was running', async () => {
      const { store, emit, delta } = setup(running());
      store.toggleCard('sess_btw');
      const view = render(SideThreadCard, { thread: running(), store });
      delta(1, 'cycle zero');
      await view.findByTestId('side-thread-live');
      emit({ ...running(), updated_at: '2026-11-22T10:00:05Z' });
      await waitFor(() => expect(view.getByTestId('timeline-stub').getAttribute('data-refreshes')).toBe('1'));
      delta(2, 'cycle one', { cycle: 1 });
      await new Promise((resolve) => setTimeout(resolve, 80));
      expect(view.getByTestId('side-thread-live').textContent?.trim()).toBe('cycle one');
    });

    it('shows only the header and Thinking… for an empty running transcript', () => {
      const first = thread({ kind: 'explain', status: 'running', answer_preview: null, follow_up_allowed: false });
      const { store } = setup(first);
      store.setQuote('sess_btw', 'staging-only rollout');
      const view = render(SideThreadChat, { thread: first, store });
      expect(view.getByTestId('side-thread-headline').textContent).toBe('staging-only rollout');
      expect(view.getByTestId('side-thread-thinking').textContent).toBe('Thinking…');
      expect(view.queryByTestId('side-thread-live')).toBeNull();
    });
  });

  it('reports a failed answer', () => {
    const failed = thread({ status: 'failed', answer_preview: null });
    const { store } = setup(failed);
    const view = render(SideThreadCard, { thread: failed, store });
    expect(view.getByText('The answer failed.')).toBeTruthy();
    expect(view.getByText('Failed')).toBeTruthy();
  });

  it('sends a follow-up and clears the input', async () => {
    const { store, send } = setup(thread());
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: thread(), store });
    const input = view.getByLabelText('Follow-up') as HTMLTextAreaElement;
    await fireEvent.input(input, { target: { value: 'And MySQL?' } });
    await fireEvent.click(view.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(send).toHaveBeenCalledWith('sess_btw', 'And MySQL?'));
    await waitFor(() => expect(input.value).toBe(''));
  });

  it('keeps the draft and explains a rejected follow-up', async () => {
    const send = vi.fn(async () => { throw new ChatV2ApiError('conflict', { status: 409 }); });
    const { store } = setup(thread(), send);
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: thread(), store });
    const input = view.getByLabelText('Follow-up') as HTMLTextAreaElement;
    await fireEvent.input(input, { target: { value: 'More?' } });
    await fireEvent.click(view.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(view.getByRole('alert').textContent).toContain('not available'));
    expect(input.value).toBe('More?');
  });

  it('disables follow-ups once the conversation was compacted', () => {
    const closed = thread({ follow_up_allowed: false });
    const { store } = setup(closed);
    store.toggleCard('sess_btw');
    const view = render(SideThreadCard, { thread: closed, store });
    expect((view.getByLabelText('Follow-up') as HTMLTextAreaElement).disabled).toBe(true);
    expect(view.getByText(/unavailable after the conversation was compacted/)).toBeTruthy();
  });
});
