import { describe, expect, it, vi } from 'vitest';

import type { AttachmentRef } from '$lib/types/api';
import { AttachmentBlobStore, type StoredAttachmentBlob } from './attachment-blobs';
import { IDBFactory } from 'fake-indexeddb';
import { sameSubmissionInput } from './submission-input';
import {
  ATTACH_AGAIN_MESSAGE,
  AttachmentUploadError,
  AttachmentUploadManager,
  MAX_CONCURRENT_UPLOADS,
  isLocalAttachment,
  toServerAttachment,
  type UploadTransport,
} from './attachment-uploads';
import type { AttachmentUploadLimits } from '$lib/types/api';
import { isRetryableSendError } from './outbox-retry';
import type { DocumentLease } from '$lib/document-coordination';

function testLease(): DocumentLease & { revoke(): void } {
  const controller = new AbortController();
  const assertCurrent = () => controller.signal.throwIfAborted();
  return { owner: 'attachment-test-owner', epoch: 'attachment-test-epoch', signal: controller.signal,
    assertCurrent, async validate() { assertCurrent(); }, revoke() { controller.abort(new Error('owner revoked')); } };
}

class MemoryBlobs {
  readonly records = new Map<string, StoredAttachmentBlob>();
  failPut = false;
  async put(record: StoredAttachmentBlob): Promise<boolean> {
    if (this.failPut) return false;
    this.records.set(record.local_id, record);
    return true;
  }
  async get(localId: string): Promise<StoredAttachmentBlob | null> {
    return this.records.get(localId) ?? null;
  }
  async delete(localId: string): Promise<void> {
    this.records.delete(localId);
  }
  async prune(): Promise<void> {}
}

function serverRef(filename: string): AttachmentRef {
  return { artifact_id: `art_${filename}`, kind: 'image', mime_type: 'image/png', filename, size_bytes: 3 };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function manager(
  transport: UploadTransport,
  blobs = new MemoryBlobs(),
  limits: AttachmentUploadLimits = { max_upload_bytes: 200 * 1024 * 1024, max_attachments_per_message: 20 },
) {
  let n = 0;
  return {
    blobs,
    uploads: new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, transport, () => `id${++n}`,
      undefined, undefined, async () => limits),
  };
}

const file = () => new File(['abc'], 'photo.png', { type: 'image/png' });

describe('AttachmentUploadManager', () => {
  it('retains staged logical identity across real byte/receipt persistence and progress patches', async () => {
    const factory = new IDBFactory(), lease = testLease(), upload = deferred<AttachmentRef>();
    const blobs = new AttachmentBlobStore(() => factory, 'logical-upload', lease);
    const transport = vi.fn<UploadTransport>(() => upload.promise);
    const uploads = new AttachmentUploadManager(blobs, transport);
    const ref = uploads.stage(file());
    const input = { text: 'image', attachments: [ref], chat_mode: null };
    await uploads.prepare([ref], lease);
    expect(sameSubmissionInput(input, {
      ...input, attachments: [{ ...ref, upload_progress: 0.5, upload_state: 'uploading' }],
    })).toBe(true);
    upload.resolve(serverRef('photo.png'));
    const resolved = await uploads.resolve(ref);
    expect(resolved.artifact_id).toBe('art_photo.png');
    const persisted = await blobs.get(ref.local_id!);
    expect(persisted?.result?.artifact_id).toBe(resolved.artifact_id);
    const reload = new AttachmentUploadManager(new AttachmentBlobStore(() => factory, 'logical-upload', lease), transport);
    expect(await reload.resolve(ref)).toEqual(resolved);
    expect(transport).toHaveBeenCalledOnce();
    expect(sameSubmissionInput(input, {
      ...input, attachments: [{ ...ref, local_id: crypto.randomUUID() }],
    })).toBe(false);
  });
  it('preparation waits for byte commit, without waiting for upload or uploading twice', async () => {
    const blobs = new MemoryBlobs(), committed = deferred<boolean>();
    const originalPut = blobs.put.bind(blobs);
    vi.spyOn(blobs, 'put').mockImplementation(async (record) => {
      const ok = await committed.promise;
      return ok && originalPut(record);
    });
    const transport = vi.fn<UploadTransport>(() => new Promise(() => {}));
    const { uploads } = manager(transport, blobs);
    const ref = uploads.stage(file()), lease = testLease();
    const done = vi.fn();
    const preparing = uploads.prepare([ref], lease).then(done);
    await Promise.resolve();
    expect(done).not.toHaveBeenCalled();
    expect(transport).not.toHaveBeenCalled();
    committed.resolve(true);
    await preparing;
    await uploads.prepare([ref], lease);
    expect(transport).toHaveBeenCalledOnce();
  });

  it('sends a file without saved bytes from memory, but not after a reload', async () => {
    const blobs = new MemoryBlobs();
    blobs.failPut = true;
    const { uploads } = manager(vi.fn<UploadTransport>(() => new Promise(() => {})), blobs);
    const ref = uploads.stage(file());
    expect(await uploads.prepare([ref], testLease())).toEqual([{ ref, error: null }]);

    const afterReload = new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, vi.fn());
    const states: Array<Partial<AttachmentRef>> = [];
    afterReload.onChange((_id, patch) => states.push(patch));
    const [result] = await afterReload.prepare([{ ...ref, upload_state: 'uploaded' }], testLease());
    expect(result.error).toMatchObject({ code: 'attachment_missing', message: ATTACH_AGAIN_MESSAGE });
    expect(states).toContainEqual({ upload_state: 'rejected', upload_error: ATTACH_AGAIN_MESSAGE });
  });

  it('authenticates and commits a library receipt, then reuses it after reload without bytes', async () => {
    const blobs = new MemoryBlobs(), ref = serverRef('library.png');
    const verify = vi.fn(async (item: AttachmentRef) => ({ artifact_id: item.artifact_id, url: 'not-persisted', expires_at: null }));
    const uploads = new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, vi.fn(),
      undefined, undefined, verify);
    expect(await uploads.isDurable(ref)).toBe(false);
    await uploads.prepare([ref], testLease());
    expect(await uploads.isDurable(ref)).toBe(true);
    const afterReload = new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, vi.fn(),
      undefined, undefined, verify);
    await afterReload.prepare([ref], testLease());
    expect(verify).toHaveBeenCalledOnce();
    expect(blobs.records.get(`server:${ref.artifact_id}`)).toMatchObject({ blob: null, result: ref });
    expect(JSON.stringify([...blobs.records.values()])).not.toContain('not-persisted');
  });

  it('rejects library receipt write failures and unauthorized artifact ids', async () => {
    const blobs = new MemoryBlobs(), ref = serverRef('library.png');
    blobs.failPut = true;
    const verify = vi.fn(async (item: AttachmentRef) => ({ artifact_id: item.artifact_id, url: '', expires_at: null }));
    const uploads = new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, vi.fn(),
      undefined, undefined, verify);
    const [unsaved] = await uploads.prepare([ref], testLease());
    expect(unsaved.error).toMatchObject({ code: 'upload_storage_unavailable' });
    expect(await uploads.isDurable(ref)).toBe(false);
    verify.mockRejectedValueOnce(new Error('Forbidden'));
    const [forbidden] = await uploads.prepare([ref], testLease());
    expect(forbidden.error?.message).toBe('Forbidden');
  });

  it('does not persist an authenticated response after owner revocation', async () => {
    const blobs = new MemoryBlobs(), ref = serverRef('library.png'), lease = testLease();
    const verified = deferred<{ artifact_id: string; url: string; expires_at: null }>();
    const verify = vi.fn(() => verified.promise);
    const uploads = new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, vi.fn(),
      undefined, undefined, verify);
    const preparing = uploads.prepare([ref], lease);
    const rejected = expect(preparing).rejects.toThrow('owner revoked');
    await vi.waitFor(() => expect(verify).toHaveBeenCalledOnce());
    lease.revoke();
    verified.resolve({ artifact_id: ref.artifact_id, url: '', expires_at: null });
    await rejected;
    expect(blobs.records.size).toBe(0);
  });

  it('stages a local placeholder immediately and reports progress', async () => {
    const pending = deferred<AttachmentRef>();
    const transport = vi.fn<UploadTransport>(async (_blob, _name, options) => {
      options.onProgress(0.5);
      return pending.promise;
    });
    const { uploads, blobs } = manager(transport);
    const patches: Array<Partial<AttachmentRef>> = [];
    uploads.onChange((_id, patch) => patches.push(patch));

    const ref = uploads.stage(file());

    expect(ref).toMatchObject({ artifact_id: 'local:id1', local_id: 'id1', upload_state: 'queued', filename: 'photo.png' });
    expect(isLocalAttachment(ref)).toBe(true);
    await vi.waitFor(() => expect(patches).toContainEqual({ upload_progress: 0.5 }));
    expect(await uploads.isDurable(ref)).toBe(true);

    pending.resolve(serverRef('photo.png'));
    await expect(uploads.resolve(ref)).resolves.toEqual(serverRef('photo.png'));
    expect(transport).toHaveBeenCalledTimes(1);
    expect(patches.at(-1)).toMatchObject({ upload_state: 'uploaded' });
    // Bytes are replaced by the durable server reference until admission.
    expect(blobs.records.get('id1')).toMatchObject({ blob: null, result: serverRef('photo.png') });
    uploads.forget([ref]);
    await Promise.resolve();
    expect(blobs.records.size).toBe(0);
  });

  it('reuses persisted results after a reload following a partial multi-file success', async () => {
    const blobs = new MemoryBlobs();
    const transport = vi.fn<UploadTransport>()
      .mockResolvedValueOnce(serverRef('a.png'))
      .mockRejectedValueOnce(new AttachmentUploadError('Network error', { status: 0 }));
    const first = manager(transport, blobs);
    const a = first.uploads.stage(new File(['a'], 'a.png', { type: 'image/png' }));
    const b = first.uploads.stage(new File(['b'], 'b.png', { type: 'image/png' }));
    const settled = await first.uploads.settleAll([a, b]);
    expect(settled.map((item) => item.server)).toEqual([serverRef('a.png'), null]);
    expect(settled[1].error).toBeInstanceOf(AttachmentUploadError);
    await new Promise((resolve) => setTimeout(resolve, 0));

    const retry = vi.fn<UploadTransport>(async () => serverRef('b.png'));
    const afterReload = new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, retry);
    const resumed = await afterReload.settleAll([a, b]);
    expect(resumed.map((item) => item.server)).toEqual([serverRef('a.png'), serverRef('b.png')]);
    expect(retry).toHaveBeenCalledTimes(1);
  });

  it('resolve awaits the in-flight upload instead of uploading twice', async () => {
    const pending = deferred<AttachmentRef>();
    const transport = vi.fn<UploadTransport>(() => pending.promise);
    const { uploads } = manager(transport);
    const ref = uploads.stage(file());
    const resolving = uploads.settleAll([ref, serverRef('existing.png')]);
    pending.resolve(serverRef('photo.png'));
    expect((await resolving).map((item) => item.server)).toEqual([serverRef('photo.png'), serverRef('existing.png')]);
    expect(transport).toHaveBeenCalledTimes(1);
  });

  it('re-uploads from the durable blob after a reload', async () => {
    const blobs = new MemoryBlobs();
    const first = manager(vi.fn<UploadTransport>(() => new Promise(() => undefined)), blobs);
    const ref = first.uploads.stage(file());
    await Promise.resolve();

    const transport = vi.fn<UploadTransport>(async () => serverRef('photo.png'));
    const afterReload = new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, transport);
    await expect(afterReload.resolve(ref)).resolves.toEqual(serverRef('photo.png'));
    expect(transport).toHaveBeenCalledTimes(1);
  });

  it('fails permanently when the file is gone after a reload', async () => {
    const { uploads } = manager(vi.fn<UploadTransport>());
    const missing: AttachmentRef = { ...serverRef('x.png'), artifact_id: 'local:gone', local_id: 'gone' };
    const error = await uploads.resolve(missing).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(AttachmentUploadError);
    expect(isRetryableSendError(error)).toBe(false);
  });

  it('marks network failures retryable and retries on demand', async () => {
    const transport = vi.fn<UploadTransport>()
      .mockRejectedValueOnce(new AttachmentUploadError('Network error', { status: 0 }))
      .mockResolvedValueOnce(serverRef('photo.png'));
    const { uploads } = manager(transport);
    const states: Array<string | undefined> = [];
    uploads.onChange((_id, patch) => { if (patch.upload_state) states.push(patch.upload_state); });
    const ref = uploads.stage(file());
    const error = await uploads.resolve(ref).catch((caught: unknown) => caught);
    expect(isRetryableSendError(error)).toBe(true);
    expect(states).toContain('failed');
    await expect(uploads.resolve(ref)).resolves.toEqual(serverRef('photo.png'));
  });

  it('reports non-durable staging when blob storage fails', async () => {
    const blobs = new MemoryBlobs();
    blobs.failPut = true;
    const { uploads } = manager(vi.fn<UploadTransport>(() => new Promise(() => undefined)), blobs);
    const ref = uploads.stage(file());
    expect(await uploads.isDurable(ref)).toBe(false);
  });

  it('cancel aborts the upload and drops the blob', async () => {
    let signal: AbortSignal | null = null;
    const transport = vi.fn<UploadTransport>((_b, _n, options) => {
      signal = options.signal;
      return new Promise(() => undefined);
    });
    const { uploads, blobs } = manager(transport);
    const ref = uploads.stage(file());
    await vi.waitFor(() => expect(transport).toHaveBeenCalledOnce());
    uploads.cancel(ref.local_id!);
    expect((signal as AbortSignal | null)?.aborted).toBe(true);
    await Promise.resolve();
    expect(blobs.records.size).toBe(0);
  });

  it('rejects a file over the advertised limit at pick time and never uploads it', async () => {
    const transport = vi.fn<UploadTransport>(async () => serverRef('ok.png'));
    const mib = 1024 * 1024;
    const { uploads } = manager(transport, new MemoryBlobs(), { max_upload_bytes: mib, max_attachments_per_message: 20 });
    await uploads.limits();
    const { staged } = uploads.stageFiles([
      new File([new Uint8Array(mib + 1)], 'big.zip', { type: 'application/zip' }),
      new File([new Uint8Array(mib)], 'ok.png', { type: 'image/png' }),
    ], 0);
    expect(staged.map((ref) => [ref.filename, ref.upload_state])).toEqual([['big.zip', 'rejected'], ['ok.png', 'queued']]);
    expect(staged[0].upload_error).toBe('Too large (max 1 MB)');
    await uploads.resolve(staged[1]);
    expect(transport).toHaveBeenCalledOnce();
    expect(transport.mock.calls[0][1]).toBe('ok.png');
    const [rejected] = await uploads.prepare([staged[0]], testLease());
    expect(rejected.error).toBeTruthy();
  });

  it('stages at most the per-message cap, counting attachments already in the composer', async () => {
    const { uploads } = manager(vi.fn<UploadTransport>(() => new Promise(() => {})), new MemoryBlobs(),
      { max_upload_bytes: 1024, max_attachments_per_message: 20 });
    const files = Array.from({ length: 25 }, (_, i) => new File(['x'], `img${i}.png`, { type: 'image/png' }));
    const first = uploads.stageFiles(files, 0);
    expect(first.staged).toHaveLength(20);
    expect(first.overCap).toBe(5);
    const more = uploads.stageFiles(files.slice(0, 3), 18);
    expect(more.staged.map((ref) => ref.filename)).toEqual(['img0.png', 'img1.png']);
    expect(more.overCap).toBe(1);
  });

  it('stages a pick at once while the limits request is pending, and rejects it once the limit is known', async () => {
    const mib = 1024 * 1024;
    const limits = deferred<AttachmentUploadLimits>();
    const transport = vi.fn<UploadTransport>(async (_blob, name) => serverRef(name));
    const uploads = new AttachmentUploadManager(new MemoryBlobs() as unknown as AttachmentBlobStore, transport,
      () => `id${transport.mock.calls.length}${Math.random()}`, undefined, undefined, () => limits.promise);
    const patches = new Map<string, Partial<AttachmentRef>>();
    uploads.onChange((id, patch) => patches.set(id, { ...patches.get(id), ...patch }));

    const { staged } = uploads.stageFiles([
      new File([new Uint8Array(mib + 1)], 'big.zip', { type: 'application/zip' }),
      new File(['x'], 'ok.png', { type: 'image/png' }),
    ], 0);

    expect(staged.map((ref) => [ref.filename, ref.upload_state])).toEqual([['big.zip', 'queued'], ['ok.png', 'queued']]);
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(transport).not.toHaveBeenCalled();
    limits.resolve({ max_upload_bytes: mib, max_attachments_per_message: 20 });
    await vi.waitFor(() => expect(patches.get(staged[1].local_id!)).toMatchObject({ upload_state: 'uploaded' }));
    expect(patches.get(staged[0].local_id!)).toMatchObject({ upload_state: 'rejected', upload_error: 'Too large (max 1 MB)' });
    expect(transport.mock.calls.map((call) => call[1])).toEqual(['ok.png']);
    const [result] = await uploads.prepare([staged[0]], testLease());
    expect(result.error?.message).toBe('Too large (max 1 MB)');
  });

  it('uploads and sends a file above the offline byte cap from memory', async () => {
    const blobs = new MemoryBlobs();
    // AttachmentBlobStore.put() refuses files above its cap; model that refusal.
    blobs.failPut = true;
    const transport = vi.fn<UploadTransport>(async () => serverRef('archive.zip'));
    const { uploads } = manager(transport, blobs);
    const ref = uploads.stage(new File(['zip-bytes'], 'archive.zip', { type: 'application/zip' }));
    const [prepared] = await uploads.prepare([ref], testLease());
    expect(prepared.error).toBeNull();
    const [settled] = await uploads.settleAll([ref]);
    expect(settled).toMatchObject({ server: serverRef('archive.zip'), error: null });
    expect(transport.mock.calls[0][0]).toBeInstanceOf(File);
  });

  it('keeps at most three uploads in flight and starts the next when one finishes', async () => {
    const pending: Array<ReturnType<typeof deferred<AttachmentRef>>> = [];
    let inFlight = 0, peak = 0;
    const transport = vi.fn<UploadTransport>(async (_blob, name) => {
      inFlight += 1; peak = Math.max(peak, inFlight);
      const upload = deferred<AttachmentRef>();
      pending.push(upload);
      try { return await upload.promise; } finally { inFlight -= 1; }
    });
    const { uploads } = manager(transport);
    const refs = Array.from({ length: 7 }, (_, i) => uploads.stage(new File(['x'], `f${i}.png`, { type: 'image/png' })));
    const settling = uploads.settleAll(refs);
    await vi.waitFor(() => expect(transport).toHaveBeenCalledTimes(MAX_CONCURRENT_UPLOADS));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(transport).toHaveBeenCalledTimes(3);
    pending[0].resolve(serverRef('f0.png'));
    await vi.waitFor(() => expect(transport).toHaveBeenCalledTimes(4));
    for (let i = 1; i < 7; i += 1) {
      await vi.waitFor(() => expect(pending.length).toBeGreaterThan(i));
      pending[i].resolve(serverRef(`f${i}.png`));
    }
    expect((await settling).every((item) => item.server)).toBe(true);
    expect(peak).toBe(3);
  });

  it('a cancelled queued upload frees nothing it did not hold', async () => {
    const transport = vi.fn<UploadTransport>(() => new Promise(() => {}));
    const { uploads } = manager(transport);
    const refs = Array.from({ length: 4 }, (_, i) => uploads.stage(new File(['x'], `q${i}.png`, { type: 'image/png' })));
    await vi.waitFor(() => expect(transport).toHaveBeenCalledTimes(3));
    uploads.cancel(refs[3].local_id!);
    uploads.stage(new File(['x'], 'late.png', { type: 'image/png' }));
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(transport).toHaveBeenCalledTimes(3);
  });

  it('Retry re-sends after a failure instead of reporting an uncertain outcome', async () => {
    const transport = vi.fn<UploadTransport>()
      .mockRejectedValueOnce(new AttachmentUploadError('Upload failed (502)', { status: 502 }))
      .mockResolvedValueOnce(serverRef('photo.png'));
    const { uploads } = manager(transport);
    const states: Array<Partial<AttachmentRef>> = [];
    uploads.onChange((_id, patch) => states.push(patch));
    const ref = uploads.stage(file());
    await expect(uploads.resolve(ref)).rejects.toMatchObject({ status: 502 });
    expect(states).toContainEqual(expect.objectContaining({ upload_state: 'failed', upload_error: 'Upload failed (502)' }));
    uploads.retry(ref.local_id!);
    await vi.waitFor(() => expect(states.at(-1)).toMatchObject({ upload_state: 'uploaded' }));
    expect(transport).toHaveBeenCalledTimes(2);
    expect(await uploads.resolve(ref)).toEqual(serverRef('photo.png'));
  });

  it('marks a memory-only file from a reloaded draft as attach again, and resumes saved ones', async () => {
    const blobs = new MemoryBlobs();
    const first = manager(vi.fn<UploadTransport>(() => new Promise(() => {})), blobs);
    const saved = first.uploads.stage(file());
    await first.uploads.isDurable(saved);
    const memoryOnly: AttachmentRef = { ...serverRef('big.zip'), artifact_id: 'local:big', local_id: 'big', upload_state: 'uploading' };
    const transport = vi.fn<UploadTransport>(async () => serverRef('photo.png'));
    const afterReload = new AttachmentUploadManager(blobs as unknown as AttachmentBlobStore, transport);
    const patches = new Map<string, Partial<AttachmentRef>>();
    afterReload.onChange((id, patch) => patches.set(id, { ...patches.get(id), ...patch }));
    await afterReload.recover([saved, memoryOnly]);
    expect(patches.get('big')).toEqual({ upload_state: 'rejected', upload_error: ATTACH_AGAIN_MESSAGE });
    await vi.waitFor(() => expect(patches.get(saved.local_id!)).toMatchObject({ upload_state: 'uploaded' }));
    expect(transport).toHaveBeenCalledOnce();
  });

  it('strips client-only fields from server payloads', () => {
    expect(toServerAttachment({
      ...serverRef('a.png'),
      local_id: 'x',
      upload_state: 'uploaded',
      upload_progress: 1,
      upload_error: null,
      blob_url: 'blob:x',
    })).toEqual(serverRef('a.png'));
  });
});
