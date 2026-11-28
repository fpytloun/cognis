import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import ExplainHarness from './ExplainHarness.test-fixture.svelte';
import { renderMarkdown } from '$lib/markdown';
import { FeedbackController } from '$lib/feedback/state';
import { chatTranscriptSource } from '$lib/feedback/chat-transcript-source';
import { textDigest } from '$lib/feedback/annotations/digest';
import { SideThreadStore } from './store.svelte';
import { SideThreadHub } from './hub.svelte';
import type { MessageTimelineItem, TimelineScope } from '$lib/chat-v2/types';
import type { ResolvedFeedbackSource } from '$lib/feedback/types';
import type { SideThread } from './types';

vi.mock('$lib/document-coordination', () => ({
  documentCoordination: () => ({
    capture: () => ({ assertCurrent: () => {}, validate: async () => {}, signal: new AbortController().signal }),
    onInvalidated: () => () => {},
  }),
}));

const sourceText = '# Review\n\nPrepare a **staging-only** rollout plan. Protect production data.';
let controller: FeedbackController | undefined;
const originalRects = Object.getOwnPropertyDescriptor(Range.prototype, 'getClientRects');
afterEach(() => {
  if (originalRects) Object.defineProperty(Range.prototype, 'getClientRects', originalRects);
  else Reflect.deleteProperty(Range.prototype, 'getClientRects');
  cleanup(); controller?.dispose(); controller = undefined;
  document.getSelection()?.removeAllRanges(); document.body.replaceChildren();
});

async function setup(enabled: boolean) {
  const scope: TimelineScope = { key: 'conversation:c1', kind: 'conversation', conversation_id: 'c1' };
  const item: MessageTimelineItem = { id: 'msg-7', message_id: 'msg-7', kind: 'message', role: 'assistant', status: null,
    text_streaming: null, stable: true, partial: false, content: sourceText, attachments: [], created_at: null, sort_key: '1',
    source_refs: [{ store: 'intaris', session_id: 'sess', seq: 9, event_type: 'assistant_message', event_id: 'ev-9' }] };
  const source = chatTranscriptSource(item, scope)!;
  const digest = await textDigest(sourceText);
  const resolved: ResolvedFeedbackSource = { source, source_token: 't', content_digest: digest, subject_id: 's',
    context: { kind: 'chat', conversation_id: 'c1' }, availability: 'available',
    capabilities: { read: true, comment: true, act: false, moderate: false, dispatch: false, disclose: false },
    permitted_locator_kinds: ['text'],
    canonical_text: { representation: 'feedback-text-v1', text_digest: digest, length: sourceText.length, available_ranges: [[0, sourceText.length]] },
    lineage_id: null, revision: null, latest_content_ref: null, title: null, format: 'markdown' };
  // jsdom has no layout; the toolbar is placed beside the last selection rect.
  Object.defineProperty(Range.prototype, 'getClientRects', { configurable: true,
    value: () => [{ left: 20, top: 60, width: 160, height: 20 }] });
  controller = new FeedbackController(source, resolved.context, true);
  controller.patch({ source: resolved });
  const created: SideThread = { thread_id: 'sess_x', conversation_id: 'c1', kind: 'explain', status: 'running', anchor: null,
    after_item_id: null, question: '', answer_preview: null, turn_count: 1, follow_up_allowed: false,
    created_at: '2026-11-22T10:00:00Z', updated_at: '2026-11-22T10:00:00Z' };
  const createSideThread = vi.fn(async () => created);
  const store = new SideThreadStore(
    { listSideThreads: async () => [], createSideThread, sendSideThreadMessage: vi.fn() },
    { subscribe: () => () => {}, state: { subscribe: (fn) => { fn({ status: 'connected' }); return () => {}; } } },
  );
  const hub = new SideThreadHub(async () => store);
  hub.bind('c1', enabled);
  await hub.ensureStore();
  const view = render(ExplainHarness, { hub, controller, item, scope });
  const root = view.container.querySelector<HTMLElement>('.chat-markdown')!;
  // The lazy adapter must be mounted and listening before a selection can map.
  await vi.dynamicImportSettled();
  await new Promise(resolve => setTimeout(resolve, 300));
  const strong = root.querySelector('strong')!;
  const range = document.createRange();
  range.setStart(strong.firstChild!, 0); range.setEnd(strong.nextSibling!, 8);
  document.getSelection()!.removeAllRanges(); document.getSelection()!.addRange(range);
  document.dispatchEvent(new Event('selectionchange'));
  root.dispatchEvent(new Event('pointerup', { bubbles: true }));
  expect(range.toString()).toBe('staging-only rollout');
  return { store, createSideThread };
}

describe('Explain selection button', () => {
  it('starts an Explain thread for the selected source range without opening a comment', async () => {
    const { store, createSideThread } = await setup(true);
    const explain = await screen.findByRole('button', { name: 'Explain' }, { timeout: 5000 });
    expect(screen.getByRole('button', { name: 'Add comment' })).toBeTruthy();
    await fireEvent.click(explain);
    const start = sourceText.indexOf('staging-only'), end = sourceText.indexOf(' plan.');
    await waitFor(() => expect(createSideThread).toHaveBeenCalledOnce());
    expect(createSideThread).toHaveBeenCalledWith('c1', expect.objectContaining({
      kind: 'explain', quote: sourceText.slice(start, end),
      anchor: expect.objectContaining({ source_item_id: 'msg-7', source_event_id: 'ev-9', field_path: ['content'], start, end }),
    }));
    expect(store.openPanelId).toBe('sess_x');
    expect(screen.queryByRole('textbox', { name: 'Comment' })).toBeNull();
  }, 20_000);

  it('is not offered where side threads are disabled', async () => {
    await setup(false);
    await screen.findByRole('button', { name: 'Add comment' }, { timeout: 5000 });
    expect(screen.queryByRole('button', { name: 'Explain' })).toBeNull();
  }, 20_000);
});
