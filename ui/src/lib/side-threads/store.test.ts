import { describe, expect, it, vi } from 'vitest';
import { SideThreadStore } from './store.svelte';
import type { SideThread, SideThreadDeltaEvent } from './types';

function thread(overrides: Partial<SideThread> = {}): SideThread {
  return {
    thread_id: 't1', conversation_id: 'c1', kind: 'btw', status: 'running', anchor: null, after_item_id: 'm1',
    question: 'why?', answer_preview: null, turn_count: 1, follow_up_allowed: false,
    created_at: '2026-11-22T10:00:00Z', updated_at: '2026-11-22T10:00:01Z', ...overrides,
  };
}
const explain = (id: string, item: string) => thread({
  thread_id: id, kind: 'explain', after_item_id: null,
  anchor: { source_item_id: item, source_event_id: null, field_path: ['content'], start: 0, end: 4, text_digest: 'd' },
});

function harness(listed: SideThread[] = []) {
  let listener: (event: { type: string }) => void = () => {};
  let status: (value: { status: string }) => void = () => {};
  const api = {
    listSideThreads: vi.fn(async () => listed),
    createSideThread: vi.fn(async (_c: string, request: { kind: string }) => explain('new', 'm1')),
    sendSideThreadMessage: vi.fn(async () => thread({ turn_count: 2 })),
  };
  const realtime = {
    subscribe: (fn: typeof listener) => { listener = fn; return () => {}; },
    state: { subscribe: (fn: typeof status) => { status = fn; fn({ status: 'connected' }); return () => {}; } },
  };
  const store = new SideThreadStore(api, realtime);
  return { store, api, emit: (event: { type: string; thread?: SideThread } | SideThreadDeltaEvent) => listener(event), connection: (s: string) => status({ status: s }) };
}

const delta = (seq: number, text: string, over: Partial<SideThreadDeltaEvent> = {}): SideThreadDeltaEvent => ({
  type: 'side_thread_delta', thread_id: 't1', conversation_id: 'c1', turn_id: 'turn-1', cycle: 0, text, seq, ...over,
});

describe('SideThreadStore', () => {
  it('loads the caller threads and groups them by anchor item and kind', async () => {
    const { store } = harness([explain('e1', 'm1'), explain('e2', 'm2'), thread()]);
    store.bind('c1', true);
    await vi.waitFor(() => expect(Object.keys(store.threads)).toHaveLength(3));
    expect(store.explainFor('m1').map((t) => t.thread_id)).toEqual(['e1']);
    expect(store.btwThreads().map((t) => t.thread_id)).toEqual(['t1']);
  });

  it('applies side_thread_updated and ignores an older snapshot', () => {
    const { store, emit } = harness();
    store.bind('c1', true);
    emit({ type: 'side_thread_updated', thread: thread({ status: 'completed', answer_preview: 'done', updated_at: '2026-11-22T10:00:05Z' }) });
    emit({ type: 'side_thread_updated', thread: thread({ status: 'running', updated_at: '2026-11-22T10:00:02Z' }) });
    expect(store.threads.t1.status).toBe('completed');
    expect(store.threads.t1.answer_preview).toBe('done');
  });

  it('keeps the question when an update omits it', () => {
    const { store, emit } = harness();
    store.bind('c1', true);
    emit({ type: 'side_thread_updated', thread: thread({ question: 'Why Postgres?' }) });
    emit({ type: 'side_thread_updated', thread: thread({ question: '', status: 'completed', updated_at: '2026-11-22T10:00:05Z' }) });
    expect(store.threads.t1.question).toBe('Why Postgres?');
    expect(store.threads.t1.status).toBe('completed');
    emit({ type: 'side_thread_updated', thread: thread({ question: 'Edited?', updated_at: '2026-11-22T10:00:06Z' }) });
    expect(store.threads.t1.question).toBe('Edited?');
  });

  it('counts every update event of a thread, including ones with an unchanged updated_at', () => {
    const { store, emit } = harness();
    store.bind('c1', true);
    emit({ type: 'side_thread_updated', thread: thread() });
    emit({ type: 'side_thread_updated', thread: thread() });
    emit({ type: 'side_thread_updated', thread: thread({ conversation_id: 'other' }) });
    expect(store.updateTicks.t1).toBe(2);
  });

  it('drops updates for another conversation and clears state when the conversation changes', async () => {
    const { store, emit } = harness();
    store.bind('c1', true);
    emit({ type: 'side_thread_updated', thread: thread({ conversation_id: 'other' }) });
    expect(store.threads).toEqual({});
    emit({ type: 'side_thread_updated', thread: thread() });
    store.bind('c2', true);
    expect(store.threads).toEqual({});
  });

  it('rereads the list after the socket reconnects', async () => {
    const { store, api, connection } = harness();
    store.bind('c1', true);
    await vi.waitFor(() => expect(api.listSideThreads).toHaveBeenCalledTimes(1));
    connection('reconnecting');
    connection('connected');
    await vi.waitFor(() => expect(api.listSideThreads).toHaveBeenCalledTimes(2));
  });

  it('creates an Explain thread and opens its panel', async () => {
    const { store, api } = harness();
    store.bind('c1', true);
    await store.createExplain({ anchor: explain('x', 'm1').anchor!, quote: 'quote' });
    expect(api.createSideThread).toHaveBeenCalledWith('c1', expect.objectContaining({ kind: 'explain', quote: 'quote' }));
    expect(store.openPanelId).toBe('new');
    expect(store.quotes.new).toBe('quote');
    expect(store.explainFor('m1')).toHaveLength(1);
  });

  it('is disabled where side threads may not be started', () => {
    const { store } = harness();
    store.bind('c1', false);
    expect(store.enabled).toBe(false);
  });

  describe('streamed answer text', () => {
    it('replaces the text of a cycle and ignores deltas at or below the last seen seq', () => {
      const { store, emit } = harness();
      store.bind('c1', true);
      emit(delta(1, 'Post'));
      emit(delta(2, 'Postgres has'));
      emit(delta(2, 'duplicate seq'));
      emit(delta(1, 'late and stale'));
      expect(store.liveText('t1')?.text).toBe('Postgres has');
      expect(store.live.t1).toHaveLength(1);
      emit(delta(5, 'Postgres has JSONB'));
      expect(store.liveText('t1')?.text).toBe('Postgres has JSONB');
    });

    it('keeps each thread apart and drops deltas of other conversations', () => {
      const { store, emit } = harness();
      store.bind('c1', true);
      emit(delta(1, 'first thread'));
      emit(delta(1, 'second thread', { thread_id: 't2' }));
      emit(delta(9, 'elsewhere', { conversation_id: 'other' }));
      expect(store.liveText('t1')?.text).toBe('first thread');
      expect(store.liveText('t2')?.text).toBe('second thread');
      store.bind('c2', true);
      expect(store.liveText('t1')).toBeUndefined();
      emit(delta(1, 'old conversation'));
      expect(store.liveText('t1')).toBeUndefined();
    });

    it('starts a fresh text for a new cycle and for a new turn', () => {
      const { store, emit } = harness();
      store.bind('c1', true);
      emit(delta(1, 'cycle zero'));
      emit(delta(2, 'cycle one', { cycle: 1 }));
      expect(store.liveText('t1')).toMatchObject({ cycle: 1, text: 'cycle one' });
      emit(delta(3, 'next turn', { turn_id: 'turn-2' }));
      expect(store.liveText('t1')).toMatchObject({ turn_id: 'turn-2', cycle: 0, text: 'next turn' });
      expect(store.live.t1.map((entry) => entry.text)).toEqual(['cycle zero', 'cycle one', 'next turn']);
    });

    it('hands over after the resync: saved cycles go, a cycle streaming since stays', () => {
      const { store, emit } = harness();
      store.bind('c1', true);
      store.startBtw(thread());
      emit(delta(1, 'cycle zero'));
      emit(delta(2, 'cycle zero, saved'));
      // The segment is saved, then the update arrives; the next cycle starts before the resync ends.
      emit({ type: 'side_thread_updated', thread: thread({ updated_at: '2026-11-22T10:00:05Z' }) });
      const saved = store.savedLiveSeq('t1');
      emit(delta(3, 'cycle one', { cycle: 1 }));
      store.dropLive('t1', saved);
      expect(store.live.t1).toEqual([{ turn_id: 'turn-1', cycle: 1, text: 'cycle one', seq: 3 }]);
      store.dropLive('t1', saved);
      expect(store.liveText('t1')?.text).toBe('cycle one');
    });

    it('drops saved live text at once when no panel or card is open to show the saved message', () => {
      const { store, emit } = harness();
      store.bind('c1', true);
      store.upsert(thread());
      emit(delta(1, 'streamed while collapsed'));
      expect(store.liveText('t1')?.text).toBe('streamed while collapsed');
      emit({ type: 'side_thread_updated', thread: thread({ status: 'completed', updated_at: '2026-11-22T10:00:05Z' }) });
      expect(store.liveText('t1')).toBeUndefined();
    });

    it('keeps live text through the update while the card is open, until the transcript hands it over', () => {
      const { store, emit } = harness();
      store.bind('c1', true);
      store.startBtw(thread());
      emit(delta(1, 'streamed while open'));
      emit({ type: 'side_thread_updated', thread: thread({ updated_at: '2026-11-22T10:00:05Z' }) });
      expect(store.liveText('t1')?.text).toBe('streamed while open');
    });
  });

  describe('btw cards', () => {
    it('starts expanded, keeps the user choice, and folds only untouched cards on the next message', () => {
      const { store } = harness();
      store.bind('c1', true);
      store.startBtw(thread({ thread_id: 'a' }));
      store.startBtw(thread({ thread_id: 'b' }));
      expect(store.isCardOpen('a')).toBe(true);
      store.toggleCard('b'); // user closes
      store.toggleCard('b'); // and reopens: explicit now
      store.noteNormalMessageSent();
      expect(store.isCardOpen('a')).toBe(false);
      expect(store.isCardOpen('b')).toBe(true);
    });

    it('loaded cards start collapsed', async () => {
      const { store } = harness([thread()]);
      store.bind('c1', true);
      await vi.waitFor(() => expect(store.threads.t1).toBeDefined());
      expect(store.isCardOpen('t1')).toBe(false);
    });
  });
});
