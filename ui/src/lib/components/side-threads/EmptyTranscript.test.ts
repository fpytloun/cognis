import { render, screen } from '@testing-library/svelte';
import { expect, it, vi } from 'vitest';
import ScopedChatV2Timeline from '$lib/components/chat-v2/ScopedChatV2Timeline.svelte';
import type { ChatSnapshot, TimelineScope } from '$lib/chat-v2/types';
import { offlineCache } from '$lib/offline/cache';
import { clearTimelineMemory } from '$lib/chat-v2/timeline-controller.svelte';

it('renders a side thread whose child session has no messages yet without an error', async () => {
  vi.spyOn(offlineCache, 'currentOwner', 'get').mockReturnValue('side@cognis.test');
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} });
  const scope: TimelineScope = { kind: 'session', key: 'session:side-empty', session_id: 'side-empty', conversation_id: null };
  const snapshot = {
    schema_version: 2, projection_version: 'test', scope,
    // The backend reports no message history for a side thread that has produced nothing yet.
    conversation: { conversation_id: 'c1', agent_id: 'a', status: 'active', has_message_history: false }, cursor: 'cur', server_time: '',
    timeline: { has_more_before: false, before_cursor: null, items: [] },
    state: { state_version: 1, active_turn: {}, pending: {}, active_session: {}, capabilities: [] },
    queue: { messages: [], queued_count: 0 }, runtime: null,
  } as unknown as ChatSnapshot;
  const api = { snapshot: vi.fn().mockResolvedValue(snapshot), sync: vi.fn(), timeline: vi.fn() };
  const realtime = { subscribe: vi.fn(() => () => {}), acquireChatV2: vi.fn(), releaseChatV2: vi.fn(), updateChatV2Cursor: vi.fn() };
  const view = render(ScopedChatV2Timeline, { scope, api, realtime, autoBackfill: false, compact: true, emptyLabel: '' });
  try {
    await vi.waitFor(() => expect(api.snapshot).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByText(/temporarily unavailable/i)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(view.container.textContent?.trim()).toBe('');
  } finally {
    view.unmount(); clearTimelineMemory(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});
