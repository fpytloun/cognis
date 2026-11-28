import { ChatV2Store } from '$lib/chat-v2/store.svelte';
import type { ChatSnapshot, ChatSyncResponse, MessageTimelineItem, TimelineBackfillResponse, TimelineItem } from '$lib/chat-v2/types';
import { request } from '$lib/feedback/transport';

export { default as ChatV2TimelineList } from '$lib/components/chat-v2/ChatV2TimelineList.svelte';
export { default as ChatV2Composer } from '$lib/components/chat-v2/ChatV2Composer.svelte';

/** The reader's history of their document chat, read through the document. */
export interface DocumentChatHistoryClient {
  snapshot(id: string): Promise<ChatSnapshot>;
  sync(id: string, cursor: string): Promise<ChatSyncResponse>;
  timeline(id: string, before: string): Promise<TimelineBackfillResponse>;
}

const base = (id: string) => `/api/v1/deliverables/${encodeURIComponent(id)}/chat`;

export const documentChatHistoryClient: DocumentChatHistoryClient = {
  snapshot: id => request(`${base(id)}/snapshot`),
  sync: (id, cursor) => request(`${base(id)}/sync?cursor=${encodeURIComponent(cursor)}`),
  timeline: (id, before) => request(`${base(id)}/timeline?before=${encodeURIComponent(before)}`),
};

/**
 * The panel's Chat v2 timeline: the same store and sync engine as the main chat,
 * fed by the document's chat history endpoints. The panel's state polling drives
 * `sync()`; scrolling to the top drives `backfill()`.
 */
export class DocumentChatTimeline {
  readonly store = new ChatV2Store();
  loadingOlder = $state(false);
  /** The last catch-up failed; the panel offers a retry. */
  failed = $state(false);
  private queue: Promise<void> = Promise.resolve();
  private disposed = false;

  constructor(private readonly client: DocumentChatHistoryClient, private id: () => string) {}

  get items(): TimelineItem[] { return this.store.visibleItems; }
  get hasMoreBefore(): boolean { return this.store.snapshot.hasMoreBefore; }

  /** Catch up with the server: a snapshot first, then incremental updates. */
  sync(): Promise<void> {
    this.queue = this.queue.then(() => this.catchUp()).then(
      () => { this.failed = false; },
      () => { if (!this.disposed) this.failed = true; },
    );
    return this.queue;
  }

  /** Show the reader's message until the canonical one replaces it. */
  addOutgoing(clientMessageId: string, content: string): void {
    if (this.store.snapshot.localItems.some(item => item.kind === 'message' && item.client_message_id === clientMessageId)) return;
    this.store.addOptimisticUser({ content, clientMessageId });
  }

  /** The panel restores the text to its composer; the message is not kept as failed. */
  failOutgoing(clientMessageId: string): void {
    this.store.markOptimisticUserFailed(clientMessageId);
    this.store.discardFailedUserMessage(clientMessageId);
  }

  async backfill(): Promise<void> {
    const before = this.store.snapshot.beforeCursor;
    if (this.loadingOlder || !before || !this.hasMoreBefore) return;
    this.loadingOlder = true;
    try {
      const page = await this.client.timeline(this.id(), before);
      if (!this.disposed) this.store.applyBackfill(page);
    } finally {
      if (!this.disposed) this.loadingOlder = false;
    }
  }

  dispose(): void { this.disposed = true; }

  private async catchUp(): Promise<void> {
    const cursor = this.store.snapshot.cursor;
    if (!cursor) {
      const snapshot = await this.client.snapshot(this.id());
      if (!this.disposed) this.store.replaceFromSnapshot(snapshot);
      return;
    }
    for (let page = 0; page < 10 && !this.disposed; page += 1) {
      const response = await this.client.sync(this.id(), this.store.snapshot.cursor ?? cursor);
      if (this.disposed) return;
      const result = this.store.applySync(response);
      if (result.outcome === 'reset_required' || result.outcome === 'cursor_mismatch') {
        this.store.replaceFromSnapshot(await this.client.snapshot(this.id()), true);
        return;
      }
      if (!response.has_more) return;
    }
  }
}

/** The declared greeting, shown as the agent's first message. */
export function greetingItem(content: string): MessageTimelineItem {
  return {
    id: 'document-chat-greeting', kind: 'message', role: 'assistant', content, message_id: 'document-chat-greeting',
    sort_key: '', source_refs: [], stable: true, attachments: [], partial: false,
  };
}
