import 'fake-indexeddb/auto';
import { IDBFactory } from 'fake-indexeddb';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
  ApiError: (await importOriginal<typeof import('$lib/api/client')>()).ApiError,
  request: mocks.request,
}));

import { LibraryRecorder, TIMESLICE_MS, type RecorderEnv } from './recorder.svelte';
import { RecorderStore } from './recorder-store';
import { ApiError } from '$lib/api/client';

const ACCOUNT = 'ann@example.com';

class FakeTrack extends EventTarget {
  readyState: 'live' | 'ended' = 'live';
  muted = false;
  stop() { this.readyState = 'ended'; }
  end() { this.readyState = 'ended'; this.dispatchEvent(new Event('ended')); }
  mute() { this.muted = true; }
}

class FakeStream {
  track = new FakeTrack();
  getAudioTracks() { return [this.track]; }
  getTracks() { return [this.track]; }
}

/** Delivers one chunk per call to `deliver`, like a timeslice firing. */
class FakeRecorder extends EventTarget {
  state: 'inactive' | 'recording' = 'inactive';
  timeslice = 0;
  pending = '';
  constructor(readonly stream: FakeStream, readonly mimeType: string) { super(); }
  start(timeslice: number) { this.state = 'recording'; this.timeslice = timeslice; }
  capture(audio: string) { this.pending += audio; }
  requestData() { this.flush(); }
  deliver(audio: string) { this.capture(audio); this.flush(); }
  stop() { this.flush(); this.state = 'inactive'; this.dispatchEvent(new Event('stop')); }
  private flush() {
    const data = new Blob([this.pending]);
    this.pending = '';
    this.dispatchEvent(Object.assign(new Event('dataavailable'), { data }));
  }
}

let clock = 0;
let visibility: DocumentVisibilityState = 'visible';
let recorders: FakeRecorder[] = [];
let store: RecorderStore;
let wakeLock: { acquire: ReturnType<typeof vi.fn>; release: ReturnType<typeof vi.fn> };

function env(overrides: Partial<RecorderEnv> = {}): RecorderEnv {
  return {
    store, account: ACCOUNT, mimeType: 'audio/mp4',
    getUserMedia: async () => new FakeStream() as unknown as MediaStream,
    createRecorder: (stream, mime) => {
      const recorder = new FakeRecorder(stream as unknown as FakeStream, mime);
      recorders.push(recorder);
      return recorder as unknown as MediaRecorder;
    },
    wakeLock: wakeLock as unknown as RecorderEnv['wakeLock'],
    // One "second" of audio per character.
    measure: async (blob) => blob.size * 1000,
    now: () => clock,
    ...overrides,
  };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const current = () => recorders.at(-1)!;
const texts = async (recorder: LibraryRecorder) => Promise.all((await recorder.segments()).map((s) => s.blob.text()));

beforeEach(() => {
  clock = Date.parse('2026-11-26T10:00:00Z');
  visibility = 'visible';
  recorders = [];
  store = new RecorderStore(new IDBFactory());
  wakeLock = { acquire: vi.fn(async () => {}), release: vi.fn(async () => {}) };
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
  mocks.request.mockReset();
});
afterEach(() => { vi.useRealTimers(); });

describe('LibraryRecorder', () => {
  it('stores every chunk as it arrives and makes one segment per capture session', async () => {
    const recorder = new LibraryRecorder(env());
    await recorder.start();
    expect(recorder.state).toBe('recording');
    expect(current().timeslice).toBe(TIMESLICE_MS);
    expect(wakeLock.acquire).toHaveBeenCalledTimes(1);
    current().deliver('ab');
    await settle();
    // Already on the device before the session ends.
    const [stored] = await store.drafts(ACCOUNT);
    expect(await (await store.sessionBlob(stored, 0)).text()).toBe('ab');

    current().capture('c');
    clock += 3_000;
    await recorder.pause();
    expect(recorder.state).toBe('paused');
    expect(wakeLock.release).toHaveBeenCalledTimes(1);
    expect(current().stream.track.readyState).toBe('ended');

    clock += 60_000;
    await recorder.resume();
    expect(recorder.state).toBe('recording');
    expect(wakeLock.acquire).toHaveBeenCalledTimes(2);
    current().deliver('de');
    clock += 2_000;
    await recorder.finish();
    expect(recorder.state).toBe('review');

    const segments = await recorder.segments();
    expect(await texts(recorder)).toEqual(['abc', 'de']);
    expect(segments.map((s) => [s.offsetMs, s.durationMs, s.after])).toEqual([[0, 3000, 'start'], [63_000, 2000, 'paused']]);
  });

  it('turns an ended microphone track into an interruption and keeps the audio saved so far', async () => {
    const recorder = new LibraryRecorder(env());
    await recorder.start();
    current().deliver('abc');
    current().capture('d');
    await settle();

    current().stream.track.end();
    await settle(); await settle();
    expect(recorder.state).toBe('interrupted');
    expect(recorder.interruptedAt).not.toBeNull();
    expect(wakeLock.release).toHaveBeenCalled();

    await recorder.resume();
    current().deliver('ef');
    await recorder.finish();
    expect(await texts(recorder)).toEqual(['abcd', 'ef']);
    expect((await recorder.segments()).map((s) => s.after)).toEqual(['start', 'interrupted']);
  });

  it('pauses as interrupted when the page is hidden and records again only on Resume', async () => {
    const recorder = new LibraryRecorder(env());
    await recorder.start();
    current().capture('ab');
    visibility = 'hidden';
    document.dispatchEvent(new Event('visibilitychange'));
    await settle(); await settle();
    expect(recorder.state).toBe('interrupted');
    expect(current().state).toBe('inactive');
    expect(wakeLock.release).toHaveBeenCalledTimes(1);
    visibility = 'visible';
    document.dispatchEvent(new Event('visibilitychange'));
    await settle();
    expect(recorder.state).toBe('interrupted');
    expect(recorders).toHaveLength(1);
    expect(await texts(recorder)).toEqual(['ab']);
  });

  it('treats a microphone muted by the system as an interruption', async () => {
    const recorder = new LibraryRecorder(env());
    await recorder.start();
    current().stream.track.mute();
    current().stream.track.dispatchEvent(new Event('mute'));
    await settle(); await settle();
    expect(recorder.state).toBe('interrupted');
  });

  it('stops a microphone that is granted after the recorder was closed', async () => {
    let grant!: (stream: MediaStream) => void;
    const stream = new FakeStream();
    const recorder = new LibraryRecorder(env({ getUserMedia: () => new Promise((resolve) => { grant = resolve; }) }));
    const starting = recorder.start();
    await settle();
    expect(recorder.state).toBe('requesting_permission');
    await recorder.dispose();
    grant(stream as unknown as MediaStream);
    await starting;
    expect(stream.track.readyState).toBe('ended');
    expect(recorders).toEqual([]);
    expect(wakeLock.acquire).not.toHaveBeenCalled();
  });

  it('lets only one tab own a draft', async () => {
    const held = new Set<string>();
    const claim = async (name: string) => {
      if (held.has(name)) return null;
      held.add(name);
      return () => { held.delete(name); };
    };
    const first = new LibraryRecorder(env({ claim }));
    await first.start();
    current().deliver('abc');
    await first.finish();
    const [draft] = await store.drafts(ACCOUNT);

    const second = new LibraryRecorder(env({ claim }));
    await second.recover(draft);
    expect(second.state).toBe('error');
    expect(second.error).toContain('open in another tab');

    await first.dispose();
    const third = new LibraryRecorder(env({ claim }));
    await third.recover(draft);
    expect(third.state).toBe('review');
  });

  it('recovers the stored draft, not the stale copy a banner showed', async () => {
    const recorder = new LibraryRecorder(env({ claim: async () => () => undefined }));
    await recorder.start();
    current().deliver('abc');
    await recorder.pause();
    const stale = structuredClone((await store.drafts(ACCOUNT))[0]);
    await recorder.resume();
    current().deliver('de');
    await recorder.finish();
    await recorder.dispose();

    const reopened = new LibraryRecorder(env());
    await reopened.recover(stale);
    expect(await texts(reopened)).toEqual(['abc', 'de']);
    await reopened.forget('idle');

    const gone = new LibraryRecorder(env());
    await gone.recover(stale);
    expect(gone.state).toBe('error');
    expect(gone.error).toContain('no longer on this device');
  });

  it('does not start capturing when the page was hidden while the draft was saved', async () => {
    const recorder = new LibraryRecorder(env({
      getUserMedia: async () => { visibility = 'hidden'; return new FakeStream() as unknown as MediaStream; },
    }));
    await recorder.start();
    expect(recorders).toEqual([]);
    expect(recorder.state).toBe('idle');
    expect(await store.drafts(ACCOUNT)).toEqual([]);
    expect(wakeLock.acquire).not.toHaveBeenCalled();
  });

  it('uploads a draft to the project it was recorded for, and to the own Library once the project refused it', async () => {
    const recorder = new LibraryRecorder(env({ projectId: 'proj-a' }));
    await recorder.start();
    current().deliver('abc');
    await recorder.finish();
    await recorder.dispose();

    // Reopened from somewhere else: the destination does not follow the page.
    const [draft] = await store.drafts(ACCOUNT);
    expect(draft.projectId).toBe('proj-a');
    const creates: Array<Record<string, unknown>> = [];
    mocks.request.mockImplementation(async (path: string, options: RequestInit = {}) => {
      if (path === '/api/v1/recordings') {
        const body = JSON.parse(options.body as string);
        creates.push(body);
        if (body.project_id) throw new ApiError('Project not writable', { status: 403, code: 'project_not_writable' });
        return { recording_id: 'rec1', status: 'awaiting_audio' };
      }
      if (path.endsWith('/segments')) return { segment_id: 'seg1', sequence: 0, state: 'uploading', part_size: 8, part_count: 1, received_parts: [] };
      if (path.endsWith('/finalize')) return { recording_id: 'rec1', status: 'queued' };
      return { segment_id: 'seg1', sequence: 0, state: 'uploading', part_size: 8, part_count: 1, received_parts: [1] };
    });
    const reopened = new LibraryRecorder(env({ projectId: 'proj-b' }));
    await reopened.recover(draft);
    expect(await reopened.upload()).toBeNull();
    expect(reopened.error).toContain('no longer add recordings to that project');
    expect(reopened.locked).toBe(false);
    expect(await store.drafts(ACCOUNT)).toHaveLength(1);

    expect((await reopened.upload())?.recording_id).toBe('rec1');
    expect(creates.map((c) => c.project_id)).toEqual(['proj-a', undefined]);
    expect(await store.drafts(ACCOUNT)).toEqual([]);
  });

  it('keeps the destination of a recording the server may already hold', async () => {
    const recorder = new LibraryRecorder(env({ projectId: 'proj-a' }));
    await recorder.start();
    current().deliver('abc');
    await recorder.finish();
    // A refusal that does not say the recording is absent (a read-only account).
    mocks.request.mockRejectedValue(new ApiError('Viewer accounts are read-only', { status: 403, code: 'forbidden' }));
    expect(await recorder.upload()).toBeNull();
    expect(recorder.locked).toBe(true);
    expect((await store.drafts(ACCOUNT))[0]).toMatchObject({ projectId: 'proj-a', upload: { create: { project_id: 'proj-a' } } });
  });

  it('does not write a recovered draft back once the recorder was closed', async () => {
    const recorder = new LibraryRecorder(env({ claim: async () => () => undefined }));
    await recorder.start();
    current().deliver('abc');
    await settle();
    const [draft] = await store.drafts(ACCOUNT);

    // Measuring the unclosed session is slow; the dialog is closed meanwhile.
    let measured!: (ms: number) => void;
    const slow = new LibraryRecorder(env({ measure: () => new Promise((resolve) => { measured = resolve; }) }));
    const recovering = slow.recover(draft);
    await vi.waitFor(() => expect(measured).toBeDefined());
    const closing = slow.dispose();
    // Ownership is kept until recovery can no longer write.
    const other = new LibraryRecorder(env());
    await other.recover(draft);
    expect(other.error).toContain('open in another tab');
    // Starting a new recording does not give the draft up while it is recovered.
    await slow.start();
    expect(recorders).toHaveLength(1);
    measured(3000);
    await recovering; await closing;

    const after = new LibraryRecorder(env());
    await after.recover(draft);
    await after.forget('idle');
    expect(await store.drafts(ACCOUNT)).toEqual([]);
  });

  it('sends nothing until the upload plan is stored on the device', async () => {
    const recorder = new LibraryRecorder(env());
    await recorder.start();
    current().deliver('abc');
    await recorder.finish();
    const put = store.put.bind(store);
    store.put = async () => { throw new Error('Quota exceeded.'); };
    expect(await recorder.upload({ title: 'Standup' })).toBeNull();
    expect(recorder.error).toBe('Quota exceeded.');
    expect(mocks.request).not.toHaveBeenCalled();
    expect(recorder.locked).toBe(false);
    store.put = put;
  });

  it('marks a session whose recorder never confirmed its last chunk as interrupted', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const recorder = new LibraryRecorder(env());
    const started = recorder.start();
    await vi.runAllTimersAsync();
    await started;
    const frozen = current();
    frozen.deliver('abc');
    // A frozen page: stop() never reports back.
    frozen.stop = () => undefined;
    const pausing = recorder.pause();
    await vi.advanceTimersByTimeAsync(3_000);
    await pausing;
    frozen.deliver('late');
    await vi.runAllTimersAsync();
    // Not reported as a clean pause: the tail may be missing, and the user is told so.
    expect(recorder.state).toBe('interrupted');
    expect(recorder.interruptedAt).not.toBeNull();
    // What is reviewed and uploaded is exactly what was stored.
    expect(await texts(recorder)).toEqual(['abc']);
  });

  it('treats leaving the page as an interruption', async () => {
    const recorder = new LibraryRecorder(env());
    await recorder.start();
    current().capture('ab');
    window.dispatchEvent(new Event('pagehide'));
    await settle(); await settle();
    expect(recorder.state).toBe('interrupted');
    expect(await texts(recorder)).toEqual(['ab']);
  });

  it('recovers an unfinished draft on this device for the same account only', async () => {
    // A page that is gone holds no tab lock any more.
    const lost = new LibraryRecorder(env({ claim: async () => () => undefined }));
    await lost.start();
    current().deliver('abc');
    await settle();
    // The page is gone without closing the session.

    const others = await store.drafts('bob@example.com');
    expect(others).toEqual([]);
    const [draft] = await store.drafts(ACCOUNT);
    expect(draft.sessions[0].closed).toBe(false);
    const recovered = new LibraryRecorder(env());
    await recovered.recover(draft);
    expect(recovered.state).toBe('review');
    const [segment] = await recovered.segments();
    expect([await segment.blob.text(), segment.durationMs]).toEqual(['abc', 3000]);
    expect((await store.drafts(ACCOUNT))[0].sessions[0].closed).toBe(true);
  });

  it('deletes the local audio only after the server confirmed the upload', async () => {
    const recorder = new LibraryRecorder(env());
    await recorder.start();
    current().deliver('abc');
    await recorder.finish();

    await recorder.setTitle('Standup');
    // The server stores the recording and the segment, then the part upload fails.
    const sent: Array<{ path: string; body: unknown }> = [];
    let partFails = true;
    mocks.request.mockImplementation(async (path: string, options: RequestInit = {}) => {
      sent.push({ path, body: typeof options.body === 'string' ? JSON.parse(options.body) : null });
      if (path === '/api/v1/recordings') return { recording_id: 'rec1', status: 'awaiting_audio' };
      if (path.endsWith('/segments')) return { segment_id: 'seg1', sequence: 0, state: 'uploading', part_size: 8, part_count: 1, received_parts: [] };
      if (path.endsWith('/finalize')) return { recording_id: 'rec1', status: 'queued' };
      if (path.endsWith('/parts/1') && partFails) { partFails = false; throw new Error('Network unreachable.'); }
      return { segment_id: 'seg1', sequence: 0, state: 'uploading', part_size: 8, part_count: 1, received_parts: [1] };
    });
    expect(await recorder.upload()).toBeNull();
    expect(recorder.state).toBe('review');
    expect(recorder.error).toBe('Network unreachable.');
    expect(await store.drafts(ACCOUNT)).toHaveLength(1);

    // Reopened later: the draft can no longer change, and the retry repeats the same request.
    const [draft] = await store.drafts(ACCOUNT);
    await recorder.dispose();
    const reopened = new LibraryRecorder(env());
    await reopened.recover(draft);
    expect(reopened.locked).toBe(true);
    await reopened.setTitle('Something else');
    await reopened.resume();
    expect(recorders).toHaveLength(1);
    const view = await reopened.upload();
    expect(view?.recording_id).toBe('rec1');
    const creates = sent.filter((s) => s.path === '/api/v1/recordings').map((s) => s.body);
    const segments = sent.filter((s) => s.path.endsWith('/segments')).map((s) => s.body);
    expect(creates).toHaveLength(2);
    expect(creates[1]).toEqual(creates[0]);
    expect(creates[0]).toMatchObject({ title: 'Standup' });
    expect(segments[1]).toEqual(segments[0]);
    expect(reopened.state).toBe('complete');
    expect(await store.drafts(ACCOUNT)).toEqual([]);
  });

  it('reports a denied microphone and stores nothing', async () => {
    const recorder = new LibraryRecorder(env({ getUserMedia: async () => { throw new DOMException('denied', 'NotAllowedError'); } }));
    await recorder.start();
    expect(recorder.state).toBe('error');
    expect(recorder.error).toContain('Microphone access was denied');
    expect(await store.drafts(ACCOUNT)).toEqual([]);
    expect(wakeLock.acquire).not.toHaveBeenCalled();
  });
});
