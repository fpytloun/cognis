import { request } from '$lib/feedback/transport';
import type { DocumentChatClient, DocumentChatItem, DocumentChatState } from './document-chat';
import { DOCUMENT_CHAT_MESSAGE_MAX } from './document-chat';

export const privateDocumentChatClient: DocumentChatClient = {
  state: id => request(`/api/v1/deliverables/${encodeURIComponent(id)}/chat`),
  send: (id, message) => request(`/api/v1/deliverables/${encodeURIComponent(id)}/chat/messages`, {
    method: 'POST', body: JSON.stringify(message),
  }),
};

const POLL_MS = 1500;

/**
 * One reader's chat with a document: panel visibility, the server state and sending.
 * The transcript is the server's; a sent message shows locally until the server has it.
 */
export class DocumentChatView {
  state = $state<DocumentChatState | null>(null);
  open = $state(false);
  /** A sidebar renders the panel as a tab; otherwise it floats beside or over the document. */
  docks = $state(0);
  draft = $state('');
  sending = $state(false);
  error = $state('');
  private outgoing = $state<DocumentChatItem | null>(null);
  /** A Chat v2 timeline showing this chat tracks the reader's unconfirmed message. */
  outgoingListener: { add(clientMessageId: string, content: string): void; fail(clientMessageId: string): void } | null = null;
  /** The chat wrote one of the document's data sources: the host reloads its data. */
  onSourceWritten: (() => void) | null = null;
  private sourceWrites: Set<string> | null = null;
  private attempt: { content: string; id: string } | null = null;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private disposed = false;
  private sequence = 0;

  constructor(private readonly client: DocumentChatClient, public id: string) {}

  get items(): DocumentChatItem[] {
    const items = this.state?.items ?? [];
    const outgoing = this.outgoing;
    return outgoing && !items.some(item => item.role === 'user' && item.content === outgoing.content)
      ? [...items, outgoing] : items;
  }

  get waiting(): boolean { return this.sending || Boolean(this.state?.pending); }

  /** A link reader with action permission joins a guest session on the first message. */
  get canSend(): boolean { return Boolean(this.state?.can_chat || this.state?.reason === 'join_required'); }

  /** The document moved to a new revision (the agent revised it, or someone else did): show its event. */
  follow(id: string): void {
    if (id === this.id) return;
    this.id = id;
    if (this.open) void this.refresh();
  }

  dock(): () => void {
    this.docks += 1;
    return () => { this.docks -= 1; };
  }

  show(next = !this.open): void {
    this.open = next;
    if (next) void this.refresh();
  }

  async refresh(): Promise<void> {
    clearTimeout(this.timer);
    const sequence = ++this.sequence;
    try {
      const next = await this.client.state(this.id);
      if (this.disposed || sequence !== this.sequence) return;
      this.state = next;
      this.noticeSourceWrites(next.items);
      if (!next.pending && next.items.some(item => item.role === 'user' && item.content === this.outgoing?.content)) {
        this.outgoing = null;
      }
    } catch (cause) {
      if (!this.disposed && sequence === this.sequence) this.error = message(cause, 'Could not load the chat.');
    }
    if (!this.disposed && this.open && this.state?.pending) this.timer = setTimeout(() => void this.refresh(), POLL_MS);
  }

  async send(text: string, params: Record<string, unknown>): Promise<void> {
    const content = text.trim();
    if (this.sending || !content || content.length > DOCUMENT_CHAT_MESSAGE_MAX || !this.canSend) return;
    // A retry of the same text reuses its id, so an unconfirmed send is never duplicated.
    if (this.attempt?.content !== content) this.attempt = { content, id: crypto.randomUUID() };
    this.sending = true;
    this.error = '';
    this.outgoing = { id: `local:${this.attempt.id}`, kind: 'message', role: 'user', content };
    const clientMessageId = this.attempt.id;
    this.outgoingListener?.add(clientMessageId, content);
    this.sequence += 1;
    try {
      const next = await this.client.send(this.id, { content, client_message_id: this.attempt.id, params });
      if (this.disposed) return;
      this.attempt = null;
      this.draft = '';
      this.state = { ...next, pending: true };
    } catch (cause) {
      if (!this.disposed) {
        this.outgoingListener?.fail(clientMessageId);
        this.outgoing = null;
        this.draft = content;
        this.error = message(cause, 'Message was not sent. Try again.');
      }
    } finally {
      if (!this.disposed) this.sending = false;
    }
    if (!this.disposed && !this.error) this.timer = setTimeout(() => void this.refresh(), POLL_MS);
  }

  dispose(): void {
    this.disposed = true;
    clearTimeout(this.timer);
  }

  /** Writes already in the transcript when the panel opened are in the data shown. */
  private noticeSourceWrites(items: DocumentChatItem[]): void {
    const written = items.filter(item => item.event === 'source' && item.status === 'completed').map(item => item.id);
    const known = this.sourceWrites;
    this.sourceWrites = new Set(written);
    if (known && written.some(id => !known.has(id))) this.onSourceWritten?.();
  }
}

function message(cause: unknown, fallback: string): string {
  const status = (cause as { status?: number } | null)?.status;
  if (status === 429) return 'Too many messages. Wait a moment and try again.';
  return cause instanceof Error && cause.message ? cause.message : fallback;
}
