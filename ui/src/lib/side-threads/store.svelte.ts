import { wsClient } from '$lib/ws/client';
import { sideThreadApi, type SideThreadApi } from './api';
import type { CreateExplainRequest, SideThread, SideThreadDeltaEvent, SideThreadUpdatedEvent } from './types';

interface Realtime {
  subscribe(listener: (event: { type: string }) => void): () => void;
  state: { subscribe(run: (value: { status: string }) => void): () => void };
}

interface CardState { open: boolean; explicit: boolean }

/** The streamed text of one model response (cycle) of a thread's running turn. */
export interface LiveText { turn_id: string; cycle: number; text: string; seq: number }

/**
 * Side threads of the open conversation, private to the requester.
 * Owns thread state, card expansion and which Explain panel is open; the
 * transcript of a thread lives in its child session, not here.
 */
export class SideThreadStore {
  threads = $state<Record<string, SideThread>>({});
  openPanelId = $state<string | null>(null);
  /** Selected text per Explain thread; the thread itself carries only offsets. */
  quotes = $state<Record<string, string>>({});
  /** Explain is offered only where the user may start side threads. */
  enabled = $state(false);
  /**
   * Counts the side_thread_updated events received per thread. The backend announces each saved
   * answer segment without changing updated_at, so the open transcript resyncs on this, not on the timestamp.
   */
  updateTicks = $state<Record<string, number>>({});
  /**
   * Streamed answer text per thread, latest cycle text last. It is shown until the saved message
   * reaches the transcript; see dropLive.
   */
  live = $state<Record<string, LiveText[]>>({});
  /** Bumped when a mark registers or drops its geometry, so the panel can re-anchor. */
  markRevision = $state(0);

  private cards = $state<Record<string, CardState>>({});
  private geometry = new Map<string, () => DOMRect[]>();
  // Highest delta seq seen per thread (stale ones are ignored), and the seq already covered by
  // saved messages when the thread's latest update arrived (what a finished resync may drop).
  private lastSeq = new Map<string, number>();
  private savedSeq = new Map<string, number>();
  private conversationId: string | null = null;
  private generation = 0;
  private unsubscribers: Array<() => void> = [];
  private wasConnected = true;

  constructor(private readonly api: SideThreadApi = sideThreadApi, private readonly realtime: Realtime = wsClient as unknown as Realtime) {}

  get currentConversationId(): string | null { return this.conversationId; }

  /** Follow a conversation. Switching conversations drops every thread of the previous one. */
  bind(conversationId: string | null, enabled: boolean): void {
    this.enabled = enabled && conversationId !== null;
    if (conversationId === this.conversationId) return;
    this.conversationId = conversationId;
    this.generation += 1;
    this.threads = {};
    this.quotes = {};
    this.updateTicks = {};
    this.live = {};
    this.lastSeq.clear();
    this.savedSeq.clear();
    this.cards = {};
    this.openPanelId = null;
    this.connect();
    if (conversationId) void this.load();
  }

  dispose(): void {
    this.generation += 1;
    for (const stop of this.unsubscribers) stop();
    this.unsubscribers = [];
  }

  private connect(): void {
    if (this.unsubscribers.length) return;
    this.unsubscribers.push(
      this.realtime.subscribe((event) => {
        if (event.type === 'side_thread_delta') { this.applyDelta(event as SideThreadDeltaEvent); return; }
        const { thread } = event as Partial<SideThreadUpdatedEvent>;
        if (event.type !== 'side_thread_updated' || !thread) return;
        this.upsert(thread);
        // upsert drops other conversations' threads; only count updates this store owns.
        if (thread.conversation_id === this.conversationId) this.noteUpdate(thread.thread_id);
      }),
      this.realtime.state.subscribe((value) => {
        const connected = value.status === 'connected';
        // Updates sent while the socket was down are not replayed; reread the list.
        if (connected && !this.wasConnected && this.conversationId) void this.load();
        this.wasConnected = connected;
      })
    );
  }

  private async load(): Promise<void> {
    const generation = this.generation;
    const conversationId = this.conversationId;
    if (!conversationId) return;
    let threads: SideThread[];
    try {
      threads = await this.api.listSideThreads(conversationId);
    } catch (error) {
      // Fire-and-forget callers: a failed list keeps the current threads; the
      // next reconnect rereads it.
      console.warn('Failed to load side threads', error);
      return;
    }
    if (generation !== this.generation) return;
    for (const thread of threads) {
      this.upsert(thread);
      // Updates sent while the socket was down are gone: resync open transcripts, and settle
      // the live text of a thread that has stopped running (its answer is saved).
      this.noteUpdate(thread.thread_id, thread.status !== 'running');
    }
  }

  /**
   * A side_thread_updated means every cycle streamed so far is saved (deltas, then the saved
   * segment, then the update). The open transcript resyncs and then drops that live text; with
   * nothing open to show the saved message, it is dropped right away. `covered` is false for a
   * reread of a thread that may still be streaming, where nothing is known to be saved yet.
   */
  private noteUpdate(threadId: string, covered = true): void {
    this.updateTicks = { ...this.updateTicks, [threadId]: (this.updateTicks[threadId] ?? 0) + 1 };
    const saved = covered ? this.lastSeq.get(threadId) ?? 0 : 0;
    this.savedSeq.set(threadId, saved);
    if (!this.isOpen(threadId)) this.dropLive(threadId, saved);
  }

  /** Keep the latest text per (turn, cycle); deltas at or below the last seen seq are stale. */
  applyDelta(message: SideThreadDeltaEvent): void {
    if (message.conversation_id !== this.conversationId) return;
    const id = message.thread_id;
    if (message.seq <= (this.lastSeq.get(id) ?? 0)) return;
    this.lastSeq.set(id, message.seq);
    const rest = (this.live[id] ?? []).filter((entry) => entry.turn_id !== message.turn_id || entry.cycle !== message.cycle);
    const entry: LiveText = { turn_id: message.turn_id, cycle: message.cycle, text: message.text, seq: message.seq };
    this.live = { ...this.live, [id]: [...rest, entry] };
  }

  /** The text being streamed now: the newest cycle that has not been handed over to a saved message. */
  liveText(threadId: string): LiveText | undefined {
    return this.live[threadId]?.at(-1);
  }

  /** Seq up to which the thread's streamed text is saved, as of its latest update. */
  savedLiveSeq(threadId: string): number {
    return this.savedSeq.get(threadId) ?? 0;
  }

  /** Hand over: drop live text up to a seq; a cycle that started streaming after it stays. */
  dropLive(threadId: string, upToSeq: number): void {
    const entries = this.live[threadId];
    if (!entries) return;
    const rest = entries.filter((entry) => entry.seq > upToSeq);
    if (rest.length === entries.length) return;
    const { [threadId]: _dropped, ...others } = this.live;
    this.live = rest.length ? { ...others, [threadId]: rest } : others;
  }

  private isOpen(threadId: string): boolean {
    return this.openPanelId === threadId || this.isCardOpen(threadId);
  }

  /** Apply a server snapshot; an older snapshot never overwrites a newer one. */
  upsert(thread: SideThread): void {
    if (thread.conversation_id !== this.conversationId) return;
    const previous = this.threads[thread.thread_id];
    if (previous && Date.parse(previous.updated_at) > Date.parse(thread.updated_at)) return;
    // A thread's question never goes blank: later updates may omit it.
    const next = !thread.question && previous?.question ? { ...thread, question: previous.question } : thread;
    this.threads = { ...this.threads, [thread.thread_id]: next };
  }

  /** A `/btw` card opens while its first answer streams. */
  startBtw(thread: SideThread): void {
    this.upsert(thread);
    this.cards = { ...this.cards, [thread.thread_id]: { open: true, explicit: false } };
  }

  async createExplain(request: Omit<CreateExplainRequest, 'kind'>): Promise<SideThread> {
    if (!this.conversationId) throw new Error('No conversation is open.');
    const thread = await this.api.createSideThread(this.conversationId, { kind: 'explain', ...request });
    this.upsert(thread);
    this.setQuote(thread.thread_id, request.quote);
    this.openPanelId = thread.thread_id;
    return thread;
  }

  async sendFollowUp(threadId: string, content: string): Promise<SideThread> {
    const thread = await this.api.sendSideThreadMessage(threadId, content);
    this.upsert(thread);
    return thread;
  }

  setQuote(threadId: string, quote: string): void {
    if (this.quotes[threadId] !== quote) this.quotes = { ...this.quotes, [threadId]: quote };
  }

  openPanel(threadId: string): void { this.openPanelId = threadId; }
  closePanel(): void { this.openPanelId = null; }

  isCardOpen(threadId: string): boolean { return this.cards[threadId]?.open ?? false; }

  toggleCard(threadId: string): void {
    this.cards = { ...this.cards, [threadId]: { open: !this.isCardOpen(threadId), explicit: true } };
  }

  /** Sending the next normal message folds cards the user never opened themselves. */
  noteNormalMessageSent(): void {
    const next = { ...this.cards };
    for (const [id, card] of Object.entries(next)) if (card.open && !card.explicit) next[id] = { ...card, open: false };
    this.cards = next;
  }

  explainFor(itemId: string): SideThread[] {
    return this.sorted().filter((thread) => thread.kind === 'explain' && thread.anchor?.source_item_id === itemId);
  }

  btwThreads(): SideThread[] {
    return this.sorted().filter((thread) => thread.kind === 'btw');
  }

  registerGeometry(threadId: string, rects: () => DOMRect[]): () => void {
    this.geometry.set(threadId, rects);
    this.markRevision += 1;
    return () => {
      if (this.geometry.get(threadId) === rects) this.geometry.delete(threadId);
      this.markRevision += 1;
    };
  }

  rectsOf(threadId: string): DOMRect[] {
    void this.markRevision;
    return this.geometry.get(threadId)?.() ?? [];
  }

  private sorted(): SideThread[] {
    return Object.values(this.threads).sort((a, b) => a.created_at.localeCompare(b.created_at));
  }
}
