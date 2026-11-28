import { describe, expect, it, vi } from 'vitest';
import { SideThreadHub } from './hub.svelte';
import { SideThreadStore } from './store.svelte';
import type { SideThread } from './types';

const thread = (overrides: Partial<SideThread> = {}): SideThread => ({
  thread_id: 't1', conversation_id: 'c1', kind: 'btw', status: 'running', anchor: null, after_item_id: 'm1',
  question: 'why?', answer_preview: null, turn_count: 1, follow_up_allowed: false,
  created_at: '2026-11-22T10:00:00Z', updated_at: '2026-11-22T10:00:01Z', ...overrides,
});

function setup() {
  const listSideThreads = vi.fn(async () => [] as SideThread[]);
  const createSideThread = vi.fn(async () => thread({ thread_id: 'e1', kind: 'explain', after_item_id: null }));
  const store = new SideThreadStore(
    { listSideThreads, createSideThread, sendSideThreadMessage: vi.fn() },
    { subscribe: () => () => {}, state: { subscribe: (fn) => { fn({ status: 'connected' }); return () => {}; } } },
  );
  const create = vi.fn(async () => store);
  return { hub: new SideThreadHub(create), store, create, listSideThreads, createSideThread };
}

describe('SideThreadHub', () => {
  it('loads the store only once a conversation is bound, and binds it to that conversation', async () => {
    const { hub, store, create, listSideThreads } = setup();
    expect(create).not.toHaveBeenCalled();
    expect(hub.store).toBeUndefined();
    hub.bind('c1', true);
    await hub.ensureStore();
    expect(create).toHaveBeenCalledOnce();
    expect(hub.store).toBe(store);
    expect(hub.enabled).toBe(true);
    expect(hub.currentConversationId).toBe('c1');
    await vi.waitFor(() => expect(listSideThreads).toHaveBeenCalledWith('c1'));
  });

  it('keeps one store across conversations and ignores a bind that was superseded before the store loaded', async () => {
    const { hub, store, create } = setup();
    hub.bind('c1', true);
    hub.bind('c2', false);
    await hub.ensureStore();
    expect(create).toHaveBeenCalledOnce();
    expect(store.currentConversationId).toBe('c2');
    expect(hub.enabled).toBe(false);
  });

  it('is not enabled without a conversation', () => {
    const { hub } = setup();
    hub.bind(null, true);
    expect(hub.enabled).toBe(false);
  });

  it('starts an Explain thread through the store', async () => {
    const { hub, store, createSideThread } = setup();
    hub.bind('c1', true);
    await hub.createExplain({
      anchor: { source_item_id: 'm1', source_event_id: null, field_path: ['content'], start: 0, end: 4, text_digest: 'd' },
      quote: 'quote',
    });
    expect(createSideThread).toHaveBeenCalledWith('c1', expect.objectContaining({ kind: 'explain', quote: 'quote' }));
    expect(store.openPanelId).toBe('e1');
  });

  it('opens a /btw card through the store, and does nothing for a normal message before the store has loaded', async () => {
    const { hub, store } = setup();
    hub.noteNormalMessageSent();
    hub.bind('c1', true);
    await hub.startBtw(thread());
    expect(store.isCardOpen('t1')).toBe(true);
    hub.noteNormalMessageSent();
    expect(store.isCardOpen('t1')).toBe(false);
  });
});
