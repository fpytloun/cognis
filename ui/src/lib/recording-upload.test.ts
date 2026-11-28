import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
  ApiError: (await importOriginal<typeof import('$lib/api/client')>()).ApiError,
  request: mocks.request,
}));

import { planRecordedUpload, recordingMimeType, sendRecordedUpload, uploadRecording } from './recording-upload';

// SHA-256 test vectors (FIPS 180-2).
const ABC = 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad';
const ABCABC = 'bbb59da3af939f7af5f360f2ceb80a496e3bae1cd87dde426db0ae40677e1c2c';

function file(text: string, name = 'meeting.m4a', type = 'audio/mp4'): File {
  return new File([text], name, { type, lastModified: Date.parse('2026-11-25T10:00:00Z') });
}

type Call = { path: string; method: string; body?: unknown; headers?: Record<string, string> };

function server({ status = 'awaiting_audio', received = [] as number[], partSize = 4, failPart = 0 } = {}) {
  const calls: Call[] = [];
  let count = 0;
  mocks.request.mockImplementation(async (path: string, options: RequestInit = {}) => {
    const method = options.method ?? 'GET';
    calls.push({ path, method, body: typeof options.body === 'string' ? JSON.parse(options.body) : options.body, headers: options.headers as Record<string, string> });
    if (path === '/api/v1/recordings') return { recording_id: 'rec1', status };
    const session = () => ({ segment_id: 'seg1', sequence: 0, state: 'uploading', part_size: partSize, part_count: count, received_parts: received });
    if (path.endsWith('/segments')) {
      count = Math.ceil((calls.at(-1)!.body as { size_bytes: number }).size_bytes / partSize);
      return session();
    }
    if (path.includes('/parts/')) {
      const part = Number(path.split('/').pop());
      if (part === failPart) { failPart = 0; throw new Error('network down'); }
      received = [...received, part];
      return session();
    }
    if (path.endsWith('/complete')) return session();
    if (path.endsWith('/finalize')) return { recording_id: 'rec1', status: 'queued' };
    throw new Error(`unexpected ${method} ${path}`);
  });
  return calls;
}

beforeEach(() => {
  mocks.request.mockReset();
  // jsdom has no media decoder; report a 90 s file.
  vi.spyOn(window, 'Audio').mockImplementation(function audioStub() {
    const audio = document.createElement('audio');
    Object.defineProperty(audio, 'duration', { value: 90 });
    Object.defineProperty(audio, 'src', { set() { queueMicrotask(() => audio.onloadedmetadata?.(new Event('loadedmetadata'))); } });
    return audio;
  });
  globalThis.URL.createObjectURL ??= () => 'blob:x';
  globalThis.URL.revokeObjectURL ??= () => undefined;
});
afterEach(() => vi.restoreAllMocks());

describe('uploadRecording', () => {
  it('declares the whole-file hash and sends each part with its own hash', async () => {
    const calls = server({ partSize: 3 });
    const result = await uploadRecording(file('abc'), { clientRecordingId: 'client0001' });
    expect(result.status).toBe('queued');
    const create = calls[0].body as Record<string, unknown>;
    expect(create).toMatchObject({ client_recording_id: 'client0001', source_client: 'upload', duration_ms: 90_000, tracks: [{ track_id: 'file', kind: 'file' }] });
    expect(create.started_at).toBe('2026-11-25T09:58:30.000Z');
    expect(calls[1].body).toMatchObject({ sha256: ABC, size_bytes: 3, mime_type: 'audio/mp4', duration_ms: 90_000 });
    expect(calls[2].headers?.['X-Cognis-Part-SHA256']).toBe(ABC);
    expect(calls.map((c) => c.path.split('/').slice(-1)[0])).toEqual(['recordings', 'segments', '1', 'complete', 'finalize']);
  });

  it('hashes every part separately', async () => {
    const calls = server({ partSize: 3 });
    await uploadRecording(file('abcabc'), { clientRecordingId: 'client0001' });
    const parts = calls.filter((c) => c.path.includes('/parts/'));
    expect(parts.map((c) => c.headers?.['X-Cognis-Part-SHA256'])).toEqual([ABC, ABC]);
    expect((calls[1].body as { sha256: string }).sha256).toBe(ABCABC);
  });

  it('resumes after a failed part and skips parts the server already stored', async () => {
    const calls = server({ partSize: 3, failPart: 2 });
    const source = file('abcabcabc');
    await expect(uploadRecording(source, { clientRecordingId: 'client0001' })).rejects.toThrow('network down');
    const storedBefore = calls.filter((c) => c.path.includes('/parts/')).map((c) => c.path.split('/').pop());
    expect(storedBefore).toEqual(['1', '2']);

    const retry = server({ partSize: 3, received: [1] });
    await uploadRecording(source, { clientRecordingId: 'client0001' });
    expect((retry[0].body as { client_recording_id: string }).client_recording_id).toBe('client0001');
    expect(retry.filter((c) => c.path.includes('/parts/')).map((c) => c.path.split('/').pop())).toEqual(['2', '3']);
  });

  it('reconciles a recording that an earlier attempt already finalized', async () => {
    const calls = server({ status: 'queued' });
    const result = await uploadRecording(file('abc'), { clientRecordingId: 'client0001' });
    expect(result.status).toBe('queued');
    expect(calls).toHaveLength(1);
  });

  it('uploads browser capture sessions as ordered segments on one timeline with their gaps', async () => {
    const calls: Call[] = [];
    mocks.request.mockImplementation(async (path: string, options: RequestInit = {}) => {
      calls.push({ path, method: options.method ?? 'GET', body: typeof options.body === 'string' ? JSON.parse(options.body) : options.body });
      if (path === '/api/v1/recordings') return { recording_id: 'rec1', status: 'awaiting_audio' };
      if (path.endsWith('/segments')) {
        const { sequence } = calls.at(-1)!.body as { sequence: number };
        return { segment_id: `seg${sequence}`, sequence, state: 'uploading', part_size: 8, part_count: 1, received_parts: [] };
      }
      if (path.endsWith('/finalize')) return { recording_id: 'rec1', status: 'queued' };
      return { segment_id: 'any', sequence: 0, state: 'uploading', part_size: 8, part_count: 1, received_parts: [1] };
    });
    const segments = [
      { blob: new Blob(['abc']), offsetMs: 0, durationMs: 4_000, recordedMs: 4_200, after: 'start' as const },
      { blob: new Blob(['abcabc']), offsetMs: 10_000, durationMs: 3_000, recordedMs: 3_100, after: 'paused' as const },
      // A live WebM session: the browser cannot tell its length, the server measures it.
      { blob: new Blob(['abc']), offsetMs: 20_000, durationMs: null, recordedMs: 5_000, after: 'interrupted' as const },
    ];
    const plan = await planRecordedUpload(segments, { clientRecordingId: 'client0002', startedAt: new Date('2026-11-26T10:00:00Z'), mimeType: 'audio/webm;codecs=opus', title: ' Standup ' });
    await sendRecordedUpload(plan, segments.map((s) => s.blob));

    expect(calls[0].body).toMatchObject({
      client_recording_id: 'client0002', source_client: 'pwa', title: 'Standup',
      started_at: '2026-11-26T10:00:00.000Z', ended_at: '2026-11-26T10:00:25.000Z', duration_ms: 12_000,
      tracks: [{ track_id: 'mic', kind: 'microphone' }],
      gaps: [{ at_ms: 4_000, duration_ms: 6_000, reason: 'paused' }, { at_ms: 13_000, duration_ms: 7_000, reason: 'interrupted' }],
    });
    const declared = calls.filter((c) => c.path.endsWith('/segments')).map((c) => c.body);
    expect(declared).toEqual([
      { sequence: 0, offset_ms: 0, duration_ms: 4_000, mime_type: 'audio/webm', sha256: ABC, size_bytes: 3 },
      { sequence: 1, offset_ms: 10_000, duration_ms: 3_000, mime_type: 'audio/webm', sha256: ABCABC, size_bytes: 6 },
      { sequence: 2, offset_ms: 20_000, duration_ms: null, mime_type: 'audio/webm', sha256: ABC, size_bytes: 3 },
    ]);
    expect(calls.filter((c) => c.path.endsWith('/complete')).map((c) => c.path)).toEqual([
      '/api/v1/recordings/rec1/segments/seg0/complete', '/api/v1/recordings/rec1/segments/seg1/complete', '/api/v1/recordings/rec1/segments/seg2/complete',
    ]);
    expect(calls.at(-1)!.path).toBe('/api/v1/recordings/rec1/finalize');
  });

  it('accepts known audio extensions when the browser gives no type', () => {
    expect(recordingMimeType(file('x', 'call.mp3', ''))).toBe('audio/mpeg');
    expect(recordingMimeType(file('x', 'notes.txt', 'text/plain'))).toBeNull();
  });
});
