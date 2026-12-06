import { describe, expect, it, vi } from 'vitest';
import { render, waitFor } from '@testing-library/svelte';
import TimelineHarness from './TimelineHarness.test-fixture.svelte';
import { SideThreadStore } from './store.svelte';
import { SideThreadHub } from './hub.svelte';
import type { MessageTimelineItem, TimelineScope } from '$lib/chat-v2/types';
import type { SideThread } from './types';

const message = (id: string, role: 'user' | 'assistant', order: string): MessageTimelineItem => ({
  id, message_id: id, kind: 'message', role, status: 'complete', text_streaming: null, stable: true, partial: false,
  content: `text of ${id}`, attachments: [], created_at: null, sort_key: order, source_refs: [] });
const items = [message('m1', 'user', '1'), message('m2', 'assistant', '2'), message('m3', 'user', '3')];
const thread = (id: string, after: string | null, conversation = 'c1'): SideThread => ({
  thread_id: id, conversation_id: conversation, kind: 'btw', status: 'completed', anchor: null, after_item_id: after,
  question: `question ${id}`, answer_preview: 'a', turn_count: 1, follow_up_allowed: true,
  created_at: `2026-11-22T10:00:0${id.length}Z`, updated_at: '2026-11-22T10:00:09Z' });

async function mount(scope: TimelineScope) {
  const store = new SideThreadStore(
    { listSideThreads: async () => [], createSideThread: vi.fn(), sendSideThreadMessage: vi.fn() },
    { subscribe: () => () => {}, state: { subscribe: (fn) => { fn({ status: 'connected' }); return () => {}; } } },
  );
  const hub = new SideThreadHub(async () => store);
  hub.bind('c1', true);
  await hub.ensureStore();
  store.upsert(thread('a', 'm2'));
  store.upsert(thread('b', 'gone'));
  store.upsert(thread('c', null));
  return render(TimelineHarness, { hub, items, scope });
}
const order = (container: HTMLElement) => Array.from(container.querySelectorAll('[data-timeline-row-key], [data-side-thread-card]'))
  .map((node) => node.getAttribute('data-side-thread-card') ?? node.getAttribute('data-timeline-row-key'));

describe('btw cards in the main conversation timeline', () => {
  it('sit after the row of their item; cards whose item is not in the timeline go last', async () => {
    const view = await mount({ key: 'conversation:c1', kind: 'conversation', conversation_id: 'c1' });
    await waitFor(() => expect(view.container.querySelectorAll('[data-side-thread-card]')).toHaveLength(3));
    expect(order(view.container)).toEqual(['message:user:m1', 'message:assistant:m2', 'a', 'message:user:m3', 'b', 'c']);
  });

  it('wait for the mounted window to reach a loaded item instead of trailing the newest rows', async () => {
    const loaded = [...items, message('m4', 'assistant', '4')];
    const store = new SideThreadStore(
      { listSideThreads: async () => [], createSideThread: vi.fn(), sendSideThreadMessage: vi.fn() },
      { subscribe: () => () => {}, state: { subscribe: (fn) => { fn({ status: 'connected' }); return () => {}; } } },
    );
    const hub = new SideThreadHub(async () => store);
    hub.bind('c1', true);
    await hub.ensureStore();
    store.upsert(thread('a', 'm1'));
    store.upsert(thread('b', 'm3'));
    const scope: TimelineScope = { key: 'conversation:c1', kind: 'conversation', conversation_id: 'c1' };
    const view = render(TimelineHarness, { hub, items: loaded.slice(2), loadedItems: loaded, scope });
    await waitFor(() => expect(view.container.querySelectorAll('[data-side-thread-card]')).toHaveLength(1));
    expect(order(view.container)).toEqual(['message:user:m3', 'b', 'message:assistant:m4']);

    await view.rerender({ hub, items: loaded, loadedItems: loaded, scope });
    await waitFor(() => expect(view.container.querySelectorAll('[data-side-thread-card]')).toHaveLength(2));
    expect(order(view.container)).toEqual([
      'message:user:m1', 'a', 'message:assistant:m2', 'message:user:m3', 'b', 'message:assistant:m4',
    ]);
  });

  it('never appear in a child transcript or another conversation', async () => {
    const child = await mount({ key: 'session:s1', kind: 'session', session_id: 's1', conversation_id: null });
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(child.container.querySelectorAll('[data-side-thread-card]')).toHaveLength(0);
    child.unmount();
    const other = await mount({ key: 'conversation:c2', kind: 'conversation', conversation_id: 'c2' });
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(other.container.querySelectorAll('[data-side-thread-card]')).toHaveLength(0);
  });
});
