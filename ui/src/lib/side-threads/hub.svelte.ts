import type { SideThreadStore } from './store.svelte';
import type { CreateExplainRequest, SideThread } from './types';

const loadStore = async (): Promise<SideThreadStore> => new (await import('./store.svelte')).SideThreadStore();

/**
 * The eager part of side threads: whether they are offered here, and a handle on the store.
 * The store, its API client and the realtime handling load on a dynamic import once a
 * conversation is open, so none of it sits on the chat critical path.
 */
export class SideThreadHub {
  /** Explain is offered only where the user may start side threads. */
  enabled = $state(false);
  /** Undefined until the store module has loaded. */
  store = $state<SideThreadStore>();

  private conversationId: string | null = null;
  private generation = 0;
  private pending: Promise<SideThreadStore> | undefined;

  constructor(private readonly create: () => Promise<SideThreadStore> = loadStore) {}

  get currentConversationId(): string | null { return this.conversationId; }

  /** Follow a conversation; the store drops the threads of the previous one itself. */
  bind(conversationId: string | null, enabled: boolean): void {
    this.enabled = enabled && conversationId !== null;
    this.conversationId = conversationId;
    const generation = ++this.generation;
    void this.ensureStore().then((store) => {
      if (generation === this.generation) store.bind(conversationId, enabled);
    });
  }

  ensureStore(): Promise<SideThreadStore> {
    this.pending ??= this.create().then((store) => (this.store = store));
    return this.pending;
  }

  async createExplain(request: Omit<CreateExplainRequest, 'kind'>): Promise<SideThread> {
    return (await this.ensureStore()).createExplain(request);
  }

  async startBtw(thread: SideThread): Promise<void> {
    (await this.ensureStore()).startBtw(thread);
  }

  noteNormalMessageSent(): void { this.store?.noteNormalMessageSent(); }

  dispose(): void {
    this.generation += 1;
    this.store?.dispose();
  }
}
