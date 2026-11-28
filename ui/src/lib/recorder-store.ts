/**
 * Durable local audio for Library recordings that are not uploaded yet.
 *
 * Every chunk the browser recorder delivers is written here as it arrives, so a
 * reload, a crash or a suspended page keeps everything up to the last chunk.
 * Records are keyed by account, so another account on the same browser never
 * sees them.
 */

import type { RecordedUploadPlan } from '$lib/recording-upload';

const DB_NAME = 'cognis-recordings';
const DRAFTS = 'drafts';
const CHUNKS = 'chunks';

/** Why a capture session started: the first one, or after a pause or an interruption. */
export type SessionStart = 'start' | 'paused' | 'interrupted';

/** One capture session; each becomes one uploaded segment. */
export type DraftSession = {
  sequence: number;
  /** Start on the recording's wall-clock timeline. */
  offsetMs: number;
  /** Measured once the session is closed; null when the browser cannot tell. */
  durationMs: number | null;
  /** Wall-clock capture time so far. */
  recordedMs: number;
  after: SessionStart;
  closed: boolean;
};

export type RecordingDraft = {
  account: string;
  /** Also the client recording id, so an upload retry reconciles with the server. */
  draftId: string;
  startedAt: string;
  mimeType: string;
  title: string;
  sessions: DraftSession[];
  updatedAt: string;
  /** Project the recording goes to, fixed when recording started; null is the user's own Library. */
  projectId?: string | null;
  /** Set at the first upload attempt; the draft can no longer change after that. */
  upload?: RecordedUploadPlan;
};

type ChunkRecord = { account: string; draftId: string; sequence: number; index: number; data: ArrayBuffer };

function done(transaction: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error ?? new Error('IndexedDB transaction failed'));
    transaction.onabort = () => reject(transaction.error ?? new Error('IndexedDB transaction aborted'));
  });
}

function result<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error('IndexedDB request failed'));
  });
}

let shared: RecorderStore | null = null;

/** The page-wide store; one connection serves the recorder and draft recovery. */
export function recorderStore(): RecorderStore {
  shared ??= new RecorderStore();
  return shared;
}

export class RecorderStore {
  private opening: Promise<IDBDatabase> | null = null;

  constructor(private readonly factory: IDBFactory = indexedDB) {}

  private db(): Promise<IDBDatabase> {
    this.opening ??= new Promise((resolve, reject) => {
      const request = this.factory.open(DB_NAME, 1);
      request.onupgradeneeded = () => {
        request.result.createObjectStore(DRAFTS, { keyPath: ['account', 'draftId'] });
        request.result.createObjectStore(CHUNKS, { keyPath: ['account', 'draftId', 'sequence', 'index'] });
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => { this.opening = null; reject(request.error ?? new Error('Opening local recordings failed')); };
    });
    return this.opening;
  }

  /** Unfinished drafts of one account, oldest first. */
  async drafts(account: string): Promise<RecordingDraft[]> {
    const db = await this.db();
    const range = IDBKeyRange.bound([account, ''], [account, '\uffff']);
    const found = await result(db.transaction(DRAFTS).objectStore(DRAFTS).getAll(range) as IDBRequest<RecordingDraft[]>);
    return found.sort((a, b) => a.startedAt.localeCompare(b.startedAt));
  }

  async draft(account: string, draftId: string): Promise<RecordingDraft | null> {
    const db = await this.db();
    const found = await result(db.transaction(DRAFTS).objectStore(DRAFTS).get([account, draftId]) as IDBRequest<RecordingDraft | undefined>);
    return found ?? null;
  }

  async put(draft: RecordingDraft): Promise<void> {
    const db = await this.db();
    const transaction = db.transaction(DRAFTS, 'readwrite');
    transaction.objectStore(DRAFTS).put({ ...draft, sessions: draft.sessions.map((s) => ({ ...s })) });
    await done(transaction);
  }

  async addChunk(draft: RecordingDraft, sequence: number, index: number, chunk: Blob): Promise<void> {
    const data = await chunk.arrayBuffer();
    const db = await this.db();
    const transaction = db.transaction(CHUNKS, 'readwrite');
    const record: ChunkRecord = { account: draft.account, draftId: draft.draftId, sequence, index, data };
    transaction.objectStore(CHUNKS).put(record);
    await done(transaction);
  }

  /** The stored audio of one session, in recording order. */
  async sessionBlob(draft: RecordingDraft, sequence: number): Promise<Blob> {
    const db = await this.db();
    const range = IDBKeyRange.bound([draft.account, draft.draftId, sequence, 0], [draft.account, draft.draftId, sequence, Infinity]);
    const chunks = await result(db.transaction(CHUNKS).objectStore(CHUNKS).getAll(range) as IDBRequest<ChunkRecord[]>);
    return new Blob(chunks.map((c) => c.data), { type: draft.mimeType });
  }

  /** Delete a draft and all its audio in one transaction. */
  async remove(account: string, draftId: string): Promise<void> {
    const db = await this.db();
    const transaction = db.transaction([DRAFTS, CHUNKS], 'readwrite');
    transaction.objectStore(DRAFTS).delete([account, draftId]);
    transaction.objectStore(CHUNKS).delete(IDBKeyRange.bound([account, draftId, -Infinity, -Infinity], [account, draftId, Infinity, Infinity]));
    await done(transaction);
  }
}
