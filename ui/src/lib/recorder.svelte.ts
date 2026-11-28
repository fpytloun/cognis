/**
 * Library audio recorder: one capture session per stretch of recording.
 *
 * A pause, an interruption (the page is hidden, frozen or left, the microphone
 * track ends or is muted by the system) or Finish closes the current session,
 * which becomes one segment. Sessions are not byte-concatenable, so they are
 * never merged. Every chunk is persisted as it arrives, so an interruption loses
 * at most the audio the browser had not delivered yet.
 *
 * A draft is owned by one recorder at a time across tabs (a Web Lock named after
 * the account and draft), so two tabs never write or upload the same draft.
 */
import { ApiError } from '$lib/api/client';
import { newClientRecordingId, planRecordedUpload, sendRecordedUpload, type RecordedSegment, type UploadProgress } from '$lib/recording-upload';
import type { RecordingView } from '$lib/types/api';
import type { DraftSession, RecorderStore, RecordingDraft, SessionStart } from '$lib/recorder-store';

export const TIMESLICE_MS = 5_000;
// A recorder of a page that was frozen may never report that it stopped. After
// this wait the session is sealed: later chunks are dropped, so what is
// reviewed and uploaded is exactly what was stored.
const STOP_WAIT_MS = 3_000;

export type RecorderState =
  | 'idle' | 'requesting_permission' | 'recording' | 'paused' | 'interrupted'
  | 'finalizing' | 'review' | 'uploading' | 'complete' | 'error';

export type WakeLock = { acquire: () => Promise<void>; release: () => Promise<void> };

/** Take exclusive ownership of a name; null when another tab holds it. */
export type Claim = (name: string) => Promise<(() => void) | null>;

export type RecorderEnv = {
  store: RecorderStore;
  account: string;
  /** Where a new recording goes; a recovered draft keeps its own. */
  projectId?: string;
  mimeType: string;
  getUserMedia: () => Promise<MediaStream>;
  createRecorder: (stream: MediaStream, mimeType: string) => MediaRecorder;
  wakeLock: WakeLock;
  /** Decoded length of a session's audio, or null when the browser cannot tell. */
  measure: (blob: Blob) => Promise<number | null>;
  claim?: Claim;
  now?: () => number;
  document?: Document;
  window?: Window;
};

/** Cross-tab ownership through the Web Locks API, held until released. */
export const claimWithWebLocks: Claim = (name) => {
  const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined;
  if (!locks) return Promise.resolve(() => undefined);
  return new Promise((resolve, reject) => {
    locks.request(name, { ifAvailable: true }, (lock) => {
      if (!lock) { resolve(null); return; }
      return new Promise<void>((release) => resolve(() => release()));
    }).catch(reject);
  });
};

type Capture = {
  draft: RecordingDraft;
  session: DraftSession;
  stream: MediaStream;
  recorder: MediaRecorder;
  startedAt: number;
  writes: Promise<void>;
  stopped: Promise<void>;
  listeners: AbortController;
  sealed: boolean;
};

function permissionMessage(error: unknown): string {
  const name = error instanceof DOMException ? error.name : '';
  if (name === 'NotAllowedError' || name === 'SecurityError') return 'Microphone access was denied. Allow it in the browser settings and try again.';
  if (name === 'NotFoundError') return 'No microphone was found.';
  return 'The microphone could not be started.';
}

export class LibraryRecorder {
  state = $state<RecorderState>('idle');
  /** Snapshot of the draft for display; replaced on every change. */
  draft = $state.raw<RecordingDraft | null>(null);
  error = $state('');
  /** Set when audio may be missing before an interruption. */
  interruptedAt = $state<number | null>(null);

  private working: RecordingDraft | null = null;
  private capture: Capture | null = null;
  private ending: Promise<boolean> | null = null;
  private recovering: Promise<void> | null = null;
  private recoveryActive = $state(false);
  private release: (() => void) | null = null;
  private disposed = false;
  private readonly now: () => number;
  private readonly claim: Claim;

  constructor(private readonly env: RecorderEnv) {
    this.now = env.now ?? Date.now;
    this.claim = env.claim ?? claimWithWebLocks;
  }

  /** The upload was started once; the draft is fixed from then on. */
  get locked(): boolean {
    return !!this.draft?.upload;
  }

  /** Recorded time: closed sessions plus the running one. */
  elapsedMs(at = this.now()): number {
    const sessions = this.working?.sessions ?? [];
    const closed = sessions.filter((s) => s.closed).reduce((sum, s) => sum + (s.durationMs ?? s.recordedMs), 0);
    return closed + (this.capture ? Math.max(0, at - this.capture.startedAt) : 0);
  }

  /** A recovery owns the draft until it is in review; nothing else may start meanwhile. */
  get recoveringDraft(): boolean {
    return this.recoveryActive;
  }

  async start(): Promise<void> {
    if ((this.state !== 'idle' && this.state !== 'error') || this.recovering) return;
    const startedAt = this.now();
    const draftId = newClientRecordingId();
    if (!(await this.own(draftId))) return;
    await this.begin('start', () => ({
      account: this.env.account,
      draftId,
      projectId: this.env.projectId ?? null,
      startedAt: new Date(startedAt).toISOString(),
      mimeType: this.env.mimeType,
      title: '',
      sessions: [],
      updatedAt: new Date(startedAt).toISOString(),
    }));
  }

  async resume(): Promise<void> {
    await this.ending;
    const working = this.working;
    if (!working || working.upload || !['paused', 'interrupted', 'review'].includes(this.state)) return;
    const after: SessionStart = this.state === 'interrupted' || this.interruptedAt !== null ? 'interrupted' : 'paused';
    await this.begin(after, () => working);
  }

  async pause(): Promise<void> {
    if (this.state !== 'recording') return;
    this.state = 'finalizing';
    this.settle(await this.end(), 'paused');
  }

  /** The browser stopped or is about to stop capturing; treat it as a pause. */
  async interrupt(): Promise<void> {
    if (this.state !== 'recording') return;
    this.interruptedAt = this.now();
    this.state = 'interrupted';
    await this.end();
  }

  async finish(): Promise<void> {
    await this.ending;
    if (this.state === 'recording') {
      this.state = 'finalizing';
      // A recorder that never handed over its last chunk is an interruption the user should see.
      if (!this.settle(await this.end(), 'review')) return;
    }
    if (this.state === 'paused' || this.state === 'interrupted') this.state = 'review';
  }

  /** After closing a session: the requested state, or interrupted when its tail may be missing. */
  private settle(complete: boolean, next: RecorderState): boolean {
    if (complete) { this.state = next; return true; }
    this.interruptedAt = this.now();
    this.state = 'interrupted';
    return false;
  }

  /** Continue with a draft found on this device. */
  async recover(found: RecordingDraft): Promise<void> {
    if (this.recovering) return;
    this.recoveryActive = true;
    this.recovering = this.recoverOwned(found);
    try { await this.recovering; } finally { this.recovering = null; this.recoveryActive = false; }
  }

  private async recoverOwned(found: RecordingDraft): Promise<void> {
    if (!(await this.own(found.draftId))) return;
    try {
      // Another tab may have changed or uploaded it since the banner was shown.
      const draft = await this.env.store.draft(found.account, found.draftId);
      if (!draft) {
        this.disown();
        this.error = 'This recording is no longer on this device.';
        this.state = 'error';
        return;
      }
      for (const session of draft.sessions.filter((s) => !s.closed)) {
        session.closed = true;
        session.durationMs = await this.measureSession(draft, session);
      }
      // Closed meanwhile: the draft belongs to whoever opens it next.
      if (this.disposed) return;
      this.working = draft;
      await this.save();
      this.state = 'review';
    } catch {
      this.disown();
      this.working = null;
      this.error = 'This recording could not be read from this device.';
      this.state = 'error';
    }
  }

  async setTitle(title: string): Promise<void> {
    if (!this.working || this.working.upload) return;
    this.working.title = title;
    await this.save();
  }

  /** Stored sessions with audio, in order. */
  async segments(): Promise<RecordedSegment[]> {
    await this.ending;
    const draft = this.working;
    if (!draft) return [];
    const found: RecordedSegment[] = [];
    for (const session of draft.sessions) {
      const blob = await this.env.store.sessionBlob(draft, session.sequence);
      if (blob.size) found.push({ blob, offsetMs: session.offsetMs, durationMs: session.durationMs, recordedMs: session.recordedMs, after: session.after });
    }
    return found;
  }

  /**
   * Upload the sessions as one recording. The first attempt fixes the upload
   * plan on the draft, so a retry sends exactly the same thing. The local audio
   * is deleted only after the server confirmed it; a failed upload keeps it.
   */
  async upload({ title, onProgress, signal }: {
    title?: string; onProgress?: (p: UploadProgress) => void; signal?: AbortSignal;
  } = {}): Promise<RecordingView | null> {
    const draft = this.working;
    if (!draft || this.state !== 'review') return null;
    this.state = 'uploading';
    this.error = '';
    try {
      const segments = await this.segments();
      if (!segments.length) throw new Error('Nothing was recorded.');
      if (!draft.upload) {
        if (title !== undefined) draft.title = title;
        const plan = await planRecordedUpload(segments, {
          clientRecordingId: draft.draftId, startedAt: new Date(draft.startedAt), mimeType: draft.mimeType,
          title: draft.title, projectId: draft.projectId ?? undefined, onProgress, signal,
        });
        // Nothing is sent until the plan is stored: a retry after a reload must send the same.
        draft.upload = plan;
        try { await this.save(); } catch (error) { delete draft.upload; this.draft = structuredClone(draft); throw error; }
      }
      const view = await sendRecordedUpload(draft.upload, segments.map((s) => s.blob), { onProgress, signal });
      await this.forget('complete');
      return view;
    } catch (error) {
      if (this.disposed) return null;
      this.state = 'review';
      // The server reports this only after finding no recording for this client
      // id, so the plan may change: the recording goes to the user's own Library.
      if (error instanceof ApiError && error.code === 'project_not_writable' && draft.upload && draft.projectId) {
        delete draft.upload;
        draft.projectId = null;
        await this.save().catch(() => undefined);
        this.error = 'You can no longer add recordings to that project. Upload saves it to your Library instead.';
        return null;
      }
      this.error = signal?.aborted ? 'Upload stopped. Retry continues where it stopped.'
        : error instanceof Error ? error.message : 'Upload failed.';
      return null;
    }
  }

  /** Delete the local audio; only after the server confirmed the upload, or on discard. */
  async forget(next: RecorderState): Promise<void> {
    try {
      // Shutdown of the last session still writes to the draft.
      await this.end();
      const draft = this.working;
      if (draft) await this.env.store.remove(draft.account, draft.draftId);
      this.working = null;
      this.draft = null;
      this.state = next;
    } finally {
      this.disown();
    }
  }

  /** The UI is gone: end capture, keep the audio, give the draft back. */
  async dispose(): Promise<void> {
    this.disposed = true;
    // A recovery in progress may still write the draft; it keeps ownership until done.
    try { await this.recovering; await this.end(); } finally { this.disown(); }
  }

  private async own(draftId: string): Promise<boolean> {
    this.disown();
    const release = await this.claim(`cognis-recording:${this.env.account}:${draftId}`);
    if (this.disposed) { release?.(); return false; }
    if (!release) {
      this.error = 'This recording is open in another tab or window.';
      this.state = 'error';
      return false;
    }
    this.release = release;
    return true;
  }

  private disown(): void {
    this.release?.();
    this.release = null;
  }

  private async begin(after: SessionStart, draftFor: () => RecordingDraft): Promise<void> {
    const previous = this.state;
    this.state = 'requesting_permission';
    this.error = '';
    let stream: MediaStream;
    try {
      stream = await this.env.getUserMedia();
    } catch (error) {
      if (this.disposed) return;
      this.error = permissionMessage(error);
      this.state = previous === 'idle' ? 'error' : previous;
      return;
    }
    // Permission arrived after the recorder was closed.
    if (this.disposed) { this.stopTracks(stream); return; }
    const draft = draftFor();
    const startedAt = this.now();
    const session: DraftSession = {
      sequence: draft.sessions.length,
      offsetMs: Math.max(0, startedAt - Date.parse(draft.startedAt)),
      durationMs: null,
      recordedMs: 0,
      after,
      closed: false,
    };
    draft.sessions.push(session);
    this.working = draft;
    this.interruptedAt = null;
    try {
      await this.save();
    } catch {
      this.stopTracks(stream);
      draft.sessions.pop();
      this.error = 'This device could not store the recording.';
      this.state = previous === 'idle' ? 'error' : previous;
      return;
    }
    const doc = this.env.document ?? document;
    const win = this.env.window ?? window;
    // Closed, or the page was hidden while the draft was being saved.
    if (this.disposed || doc.visibilityState === 'hidden') {
      this.stopTracks(stream);
      draft.sessions.pop();
      if (this.disposed) return;
      if (draft.sessions.length) await this.save();
      else { await this.env.store.remove(draft.account, draft.draftId); this.working = null; this.draft = null; }
      this.state = previous === 'idle' ? 'idle' : 'interrupted';
      return;
    }
    const recorder = this.env.createRecorder(stream, draft.mimeType);
    let stopped!: () => void;
    const capture: Capture = {
      draft, session, stream, recorder, startedAt, writes: Promise.resolve(), sealed: false,
      stopped: new Promise((resolve) => { stopped = resolve; }),
      listeners: new AbortController(),
    };
    let index = 0;
    recorder.addEventListener('dataavailable', (event) => {
      if (!event.data.size || capture.sealed) return;
      const chunk = index++;
      capture.writes = capture.writes
        .then(() => this.env.store.addChunk(draft, session.sequence, chunk, event.data))
        .then(() => { session.recordedMs = this.now() - startedAt; return this.save(); })
        .catch(() => {
          this.error = 'Saving audio on this device failed, so recording stopped. The audio saved so far is kept.';
          void this.interrupt();
        });
    });
    recorder.addEventListener('stop', () => stopped());
    recorder.addEventListener('error', () => void this.interrupt());
    const signal = capture.listeners.signal;
    for (const track of stream.getAudioTracks()) {
      track.addEventListener('ended', () => void this.interrupt(), { signal });
      track.addEventListener('mute', () => void this.interrupt(), { signal });
    }
    // Leaving the page pauses; the browser may freeze or stop capturing next.
    doc.addEventListener('visibilitychange', () => { if (doc.visibilityState === 'hidden') void this.interrupt(); }, { signal });
    win.addEventListener('pagehide', () => void this.interrupt(), { signal });
    this.capture = capture;
    recorder.start(TIMESLICE_MS);
    this.state = 'recording';
    await this.env.wakeLock.acquire();
  }

  /** Close the running session; false when the recorder never confirmed its last chunk. */
  private end(): Promise<boolean> {
    this.ending ??= this.close().finally(() => { this.ending = null; });
    return this.ending;
  }

  private async close(): Promise<boolean> {
    const capture = this.capture;
    if (!capture) return true;
    this.capture = null;
    capture.listeners.abort();
    const endedAt = this.now();
    await this.env.wakeLock.release();
    // stop() delivers the last chunk before the stop event. A recorder that
    // stopped on its own (its track ended) has reported both already.
    if (capture.recorder.state !== 'inactive') capture.recorder.stop();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const complete = await Promise.race([
      capture.stopped.then(() => true),
      new Promise<boolean>((resolve) => { timer = setTimeout(() => resolve(false), STOP_WAIT_MS); }),
    ]);
    clearTimeout(timer);
    capture.sealed = true;
    this.stopTracks(capture.stream);
    await capture.writes;
    const draft = capture.draft;
    capture.session.recordedMs = Math.max(capture.session.recordedMs, endedAt - capture.startedAt);
    capture.session.closed = true;
    capture.session.durationMs = await this.measureSession(draft, capture.session);
    await this.save();
    return complete;
  }

  private async measureSession(draft: RecordingDraft, session: DraftSession): Promise<number | null> {
    const blob = await this.env.store.sessionBlob(draft, session.sequence);
    return blob.size ? this.env.measure(blob) : 0;
  }

  private stopTracks(stream: MediaStream): void {
    for (const track of stream.getTracks()) track.stop();
  }

  private async save(): Promise<void> {
    const draft = this.working;
    if (!draft) return;
    draft.updatedAt = new Date(this.now()).toISOString();
    this.draft = structuredClone(draft);
    await this.env.store.put(draft);
  }
}
