/** Upload an audio file as a recording through the resumable recording ingest. */
import { sha256 } from '@noble/hashes/sha2.js';
import { bytesToHex } from '@noble/hashes/utils.js';
import { request } from '$lib/api/client';
import type { RecordingUploadSession, RecordingView } from '$lib/types/api';

export const RECORDING_UPLOAD_TYPES = [
  'audio/mp4', 'audio/x-m4a', 'audio/m4a', 'audio/aac', 'audio/mpeg', 'audio/mp3', 'audio/wav', 'audio/x-wav',
  'audio/wave', 'audio/flac', 'audio/x-flac', 'audio/ogg', 'audio/opus', 'audio/webm',
];
const EXTENSION_TYPES: Record<string, string> = {
  m4a: 'audio/mp4', mp4: 'audio/mp4', aac: 'audio/aac', mp3: 'audio/mpeg', wav: 'audio/wav', flac: 'audio/flac',
  ogg: 'audio/ogg', oga: 'audio/ogg', opus: 'audio/ogg', webm: 'audio/webm',
};
const HASH_BLOCK = 4 * 1024 * 1024;

export type UploadPhase = 'reading' | 'hashing' | 'uploading' | 'finishing';
export type UploadProgress = { phase: UploadPhase; done: number; total: number };

export function recordingMimeType(file: File): string | null {
  const declared = file.type.toLowerCase();
  if (RECORDING_UPLOAD_TYPES.includes(declared)) return declared;
  const extension = file.name.split('.').pop()?.toLowerCase() ?? '';
  return EXTENSION_TYPES[extension] ?? null;
}

/** Duration from the browser's own decoder; the server verifies it within 2 s. */
export function audioDurationMs(file: Blob): Promise<number> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const audio = new Audio();
    const done = (fn: () => void) => { URL.revokeObjectURL(url); audio.removeAttribute('src'); fn(); };
    audio.preload = 'metadata';
    audio.onloadedmetadata = () => {
      const seconds = audio.duration;
      done(() => Number.isFinite(seconds) && seconds > 0
        ? resolve(Math.round(seconds * 1000))
        : reject(new Error('The length of this audio file could not be read.')));
    };
    audio.onerror = () => done(() => reject(new Error('This browser cannot read this audio file.')));
    audio.src = url;
  });
}

async function hashBlob(blob: Blob, onBytes: (n: number) => void, signal?: AbortSignal): Promise<string> {
  const hash = sha256.create();
  for (let start = 0; start < blob.size; start += HASH_BLOCK) {
    signal?.throwIfAborted();
    const block = new Uint8Array(await blob.slice(start, start + HASH_BLOCK).arrayBuffer());
    hash.update(block);
    onBytes(block.length);
  }
  return bytesToHex(hash.digest());
}

export function newClientRecordingId(): string {
  return crypto.randomUUID().replaceAll('-', '');
}

/**
 * Upload one file as a one-segment recording.
 *
 * Retrying with the same `clientRecordingId` is safe: create, segment declaration
 * and parts are idempotent, stored parts are skipped, and a recording that was
 * already finalized is returned as it is.
 */
export async function uploadRecording(
  file: File,
  { clientRecordingId, title, projectId, onProgress, signal }: {
    clientRecordingId: string; title?: string; projectId?: string;
    onProgress?: (p: UploadProgress) => void; signal?: AbortSignal;
  },
): Promise<RecordingView> {
  const mime = recordingMimeType(file);
  if (!mime) throw new Error('Choose an M4A, MP3, WAV, FLAC, Ogg or WebM audio file.');
  onProgress?.({ phase: 'reading', done: 0, total: file.size });
  const durationMs = await audioDurationMs(file);
  let hashed = 0;
  const fileSha = await hashBlob(file, (n) => { hashed += n; onProgress?.({ phase: 'hashing', done: hashed, total: file.size }); }, signal);
  const startedAt = new Date(file.lastModified - durationMs);
  const created = await request<RecordingView>('/api/v1/recordings', {
    method: 'POST', signal,
    body: JSON.stringify({
      client_recording_id: clientRecordingId,
      title: title?.trim() || null,
      source_client: 'upload',
      started_at: startedAt.toISOString(),
      ended_at: new Date(startedAt.getTime() + durationMs).toISOString(),
      duration_ms: durationMs,
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      tracks: [{ track_id: 'file', kind: 'file' }],
      ...(projectId ? { project_id: projectId } : {}),
    }),
  });
  // An earlier attempt got this far and the acknowledgment was lost.
  if (created.status !== 'awaiting_audio') return created;
  const base = `/api/v1/recordings/${encodeURIComponent(created.recording_id)}`;
  await uploadSegment(base, file, { sequence: 0, offset_ms: 0, duration_ms: durationMs, mime_type: mime, sha256: fileSha }, {
    signal, onBytes: (done) => onProgress?.({ phase: 'uploading', done, total: file.size }),
  });
  onProgress?.({ phase: 'finishing', done: file.size, total: file.size });
  return request<RecordingView>(`${base}/finalize`, { method: 'POST', signal, body: JSON.stringify({}) });
}

type SegmentDeclaration = { sequence: number; offset_ms: number; duration_ms: number | null; mime_type: string; sha256: string };

/** Declare one segment, send the parts the server does not have yet and complete it. */
async function uploadSegment(
  base: string, blob: Blob, declaration: SegmentDeclaration,
  { signal, onBytes }: { signal?: AbortSignal; onBytes: (done: number) => void },
): Promise<void> {
  let session = await request<RecordingUploadSession>(`${base}/segments`, {
    method: 'POST', signal, body: JSON.stringify({ ...declaration, size_bytes: blob.size }),
  });
  const segment = `${base}/segments/${encodeURIComponent(session.segment_id)}`;
  let sent = session.received_parts.length * session.part_size;
  onBytes(Math.min(sent, blob.size));
  for (let part = 1; part <= session.part_count; part++) {
    if (session.received_parts.includes(part)) continue;
    const body = blob.slice((part - 1) * session.part_size, part * session.part_size);
    const partSha = bytesToHex(sha256(new Uint8Array(await body.arrayBuffer())));
    session = await request<RecordingUploadSession>(`${segment}/parts/${part}`, {
      method: 'PUT', signal, body, timeoutMs: 0,
      headers: { 'Content-Type': 'application/octet-stream', 'X-Cognis-Part-SHA256': partSha },
    });
    sent += body.size;
    onBytes(Math.min(sent, blob.size));
  }
  await request<RecordingUploadSession>(`${segment}/complete`, { method: 'POST', signal, timeoutMs: 0 });
}

/** One recorded capture session, ready to upload as a segment. */
export type RecordedSegment = {
  blob: Blob; offsetMs: number; after: 'start' | 'paused' | 'interrupted';
  /** Decoded length, or null when the browser cannot read it (live WebM); the server measures it then. */
  durationMs: number | null;
  /** Wall-clock capture time, used for the timeline when the decoded length is unknown. */
  recordedMs: number;
};

const lengthMs = (s: RecordedSegment) => s.durationMs ?? s.recordedMs;

/**
 * Everything the server is told about a browser recording. It is fixed at the
 * first upload attempt and kept with the draft, because the server accepts a
 * retry only with the same create payload and segment declarations.
 */
export type RecordedUploadPlan = {
  create: Record<string, unknown>;
  segments: Array<SegmentDeclaration & { size_bytes: number }>;
};

export async function planRecordedUpload(
  segments: RecordedSegment[],
  { clientRecordingId, startedAt, mimeType, title, projectId, onProgress, signal }: {
    clientRecordingId: string; startedAt: Date; mimeType: string; title?: string; projectId?: string;
    onProgress?: (p: UploadProgress) => void; signal?: AbortSignal;
  },
): Promise<RecordedUploadPlan> {
  const total = segments.reduce((sum, s) => sum + s.blob.size, 0);
  const mime = mimeType.split(';', 1)[0].trim().toLowerCase();
  let hashed = 0;
  const hashes: string[] = [];
  for (const segment of segments) {
    hashes.push(await hashBlob(segment.blob, (n) => { hashed += n; onProgress?.({ phase: 'hashing', done: hashed, total }); }, signal));
  }
  const last = segments.at(-1);
  const end = last ? last.offsetMs + lengthMs(last) : 0;
  const gaps = segments.slice(1).flatMap((segment, i) => {
    const at = segments[i].offsetMs + lengthMs(segments[i]);
    const reason = segment.after === 'interrupted' ? 'interrupted' : 'paused';
    return segment.offsetMs > at ? [{ at_ms: at, duration_ms: segment.offsetMs - at, reason }] : [];
  });
  return {
    create: {
      client_recording_id: clientRecordingId,
      title: title?.trim() || null,
      source_client: 'pwa',
      started_at: startedAt.toISOString(),
      ended_at: new Date(startedAt.getTime() + end).toISOString(),
      duration_ms: segments.reduce((sum, s) => sum + lengthMs(s), 0),
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      tracks: [{ track_id: 'mic', kind: 'microphone' }],
      gaps,
      ...(projectId ? { project_id: projectId } : {}),
    },
    segments: segments.map((segment, sequence) => ({
      sequence, offset_ms: segment.offsetMs, duration_ms: segment.durationMs, mime_type: mime,
      sha256: hashes[sequence], size_bytes: segment.blob.size,
    })),
  };
}

/**
 * Send a planned browser recording: one segment per capture session.
 *
 * A retry with the same plan continues where the last attempt stopped. Each blob
 * must still match its planned size; the server checks the hash.
 */
export async function sendRecordedUpload(
  plan: RecordedUploadPlan, blobs: Blob[],
  { onProgress, signal }: { onProgress?: (p: UploadProgress) => void; signal?: AbortSignal } = {},
): Promise<RecordingView> {
  if (blobs.length !== plan.segments.length || blobs.some((blob, i) => blob.size !== plan.segments[i].size_bytes)) {
    throw new Error('The audio on this device no longer matches the upload that was started.');
  }
  const total = blobs.reduce((sum, blob) => sum + blob.size, 0);
  const created = await request<RecordingView>('/api/v1/recordings', { method: 'POST', signal, body: JSON.stringify(plan.create) });
  if (created.status !== 'awaiting_audio') return created;
  const base = `/api/v1/recordings/${encodeURIComponent(created.recording_id)}`;
  let before = 0;
  for (const [i, { size_bytes: _size, ...declaration }] of plan.segments.entries()) {
    const offset = before;
    await uploadSegment(base, blobs[i], declaration, { signal, onBytes: (done) => onProgress?.({ phase: 'uploading', done: offset + done, total }) });
    before += blobs[i].size;
  }
  onProgress?.({ phase: 'finishing', done: total, total });
  return request<RecordingView>(`${base}/finalize`, { method: 'POST', signal, body: JSON.stringify({}) });
}
