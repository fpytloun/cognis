import { beforeEach, describe, expect, it, vi } from 'vitest';
import 'fake-indexeddb/auto';

const mocks = vi.hoisted(() => ({
  sendMessage: vi.fn(),
  messageAdmission: vi.fn(),
  executeCommand: vi.fn(),
  settleAll: vi.fn(async (refs: unknown[]): Promise<Array<{ ref: unknown; server: object | null; error: unknown }>> => (
    refs.map((ref) => ({ ref, server: { ...(ref as object), artifact_id: 'art_uploaded' }, error: null })))),
  forget: vi.fn(),
}));

vi.mock('./api', () => ({
  chatV2Api: { sendMessage: mocks.sendMessage, messageAdmission: mocks.messageAdmission, executeCommand: mocks.executeCommand },
}));
vi.mock('./attachment-uploads', () => ({
  attachmentUploads: { settleAll: mocks.settleAll, forget: mocks.forget, isDurable: async () => true },
  isLocalAttachment: (ref: { local_id?: string }) => Boolean(ref.local_id),
  isUnsendableAttachment: (ref: { local_id?: string; upload_state?: string }) => Boolean(ref.local_id)
    && (ref.upload_state === 'failed' || ref.upload_state === 'rejected'),
  toServerAttachment: (ref: object) => ref,
}));

import { MemoryChatV2Outbox as RawMemoryOutbox, CoordinatedOutbox, type OutboxEntry } from './outbox';
import { documentCoordination } from '$lib/document-coordination';
import { drainConversationOutbox, updateFailedOutboxEntry } from './outbox-send';

function entry(id: string, createdAt: string, extra: Partial<OutboxEntry> = {}): OutboxEntry {
  return {
    client_txn_id: id,
    client_message_id: `m-${id}`,
    conversation_id: 'conv-1',
    content: id,
    attachments: [],
    status: 'pending',
    created_at: createdAt,
    updated_at: createdAt,
    ...extra,
  };
}

const admittedResponse = { kind: 'accepted' };
function MemoryChatV2Outbox() {
  // A shared durable-store stand-in; real IndexedDB is exercised in WK tests.
  const shared = new RawMemoryOutbox();
  shared.isDurable = () => true;
  return new CoordinatedOutbox(shared, documentCoordination());
}

describe('drainConversationOutbox', () => {
  beforeEach(async () => {
    localStorage.clear();
    await documentCoordination().beginLogin();
    await documentCoordination().verified('outbox@cognis.test');
    mocks.sendMessage.mockReset();
    mocks.messageAdmission.mockReset().mockRejectedValue(Object.assign(new Error('Not admitted'), { status: 404 }));
    mocks.executeCommand.mockReset();
    mocks.settleAll.mockClear();
    mocks.forget.mockClear();
  });

  it('manually retries a rejected attachment send with its original identity and files', async () => {
    const outbox = MemoryChatV2Outbox();
    const attachment = { artifact_id: 'att_uploaded', kind: 'image' as const, mime_type: 'image/png', filename: 'input.png', size_bytes: 123 };
    await outbox.put(entry('attachment-send', '2026-01-01T00:00:01Z', {
      status: 'failed', retryable: false, last_error: 'Validation error', attachments: [attachment],
    }));
    const failed = (await outbox.get('attachment-send'))!;
    expect(await updateFailedOutboxEntry(outbox, failed, 'retry')).toBe(true);
    mocks.sendMessage.mockResolvedValue(admittedResponse);
    await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true, onAdmitted: () => undefined });
    expect(mocks.sendMessage.mock.calls).toEqual([['conv-1', 'attachment-send', {
      content: 'attachment-send', attachments: [attachment], client_message_id: 'm-attachment-send', chat_mode: undefined,
    }]]);
    expect(await outbox.get('attachment-send')).toMatchObject({ status: 'acked', admitted: admittedResponse });
  });

  it('discards only an unadmitted failed entry and retains upload receipts', async () => {
    const outbox = MemoryChatV2Outbox();
    await outbox.put(entry('failed-send', '2026-01-01T00:00:01Z', { status: 'failed', retryable: false }));
    expect(await updateFailedOutboxEntry(outbox, (await outbox.get('failed-send'))!, 'discard')).toBe(true);
    expect(await outbox.get('failed-send')).toBeNull();
    expect(mocks.forget).not.toHaveBeenCalled();
  });

  it.each(['retry', 'discard'] as const)('reconciles accepted response loss before %s', async action => {
    const outbox = MemoryChatV2Outbox();
    await outbox.put(entry('lost-response', '2026-01-01T00:00:01Z', { status: 'failed', retryable: true }));
    const failed = (await outbox.get('lost-response'))!;
    const admission = { conversation_id: 'conv-1', client_txn_id: 'lost-response', client_message_id: 'm-lost-response', turn_id: 'accepted-turn', status: 'running' };
    mocks.messageAdmission.mockResolvedValue(admission);
    await expect(updateFailedOutboxEntry(outbox, failed, action)).rejects.toThrow('already accepted');
    expect(await outbox.get('lost-response')).toEqual(failed);
    const receipt = {
      status: 'accepted' as const, conversation_id: 'conv-1', client_txn_id: failed.client_txn_id,
      client_message_id: failed.client_message_id, server_time: '2026-01-01T00:00:02Z',
    };
    await outbox.update(failed.client_txn_id, { status: 'acked', admitted: receipt });
    expect(await updateFailedOutboxEntry(outbox, failed, action)).toBe(false);
    expect(await outbox.get('lost-response')).toMatchObject({ status: 'acked', admitted: receipt });
  });

  it('retains a failed transaction when its admission cannot be checked', async () => {
    const outbox = MemoryChatV2Outbox();
    await outbox.put(entry('offline-send', '2026-01-01T00:00:01Z', { status: 'failed', retryable: false }));
    const failed = (await outbox.get('offline-send'))!;
    mocks.messageAdmission.mockRejectedValue(new TypeError('Failed to fetch'));
    await expect(updateFailedOutboxEntry(outbox, failed, 'discard')).rejects.toThrow('Failed to fetch');
    expect(await outbox.get('offline-send')).toEqual(failed);
  });

  it('keeps feedback delivery recovery separate from ordinary message retries', async () => {
    const outbox = MemoryChatV2Outbox();
    await outbox.put(entry('feedback-send', '2026-01-01T00:00:01Z', {
      status: 'failed', retryable: false,
      feedback: { creation_key: 'feedback-send', preflight_id: 'reviewed-feedback', manifest_hash: 'a'.repeat(64) },
    }));
    const failed = (await outbox.get('feedback-send'))!;
    await expect(updateFailedOutboxEntry(outbox, failed, 'retry')).rejects.toThrow('Check delivery');
    expect(await outbox.get('feedback-send')).toEqual(failed);
  });

  it('sends in order and stops at a transient failure so later messages never overtake', async () => {
    const outbox = MemoryChatV2Outbox();
    await outbox.put(entry('b', '2026-01-01T00:00:02Z'));
    await outbox.put(entry('a', '2026-01-01T00:00:01Z'));
    await outbox.put(entry('c', '2026-01-01T00:00:03Z'));
    mocks.sendMessage
      .mockResolvedValueOnce(admittedResponse)
      .mockRejectedValueOnce(Object.assign(new TypeError('Failed to fetch'), { status: 0 }));
    const admitted: string[] = [];
    const failed: Array<[string, boolean]> = [];

    const result = await drainConversationOutbox({
      outbox,
      conversationId: 'conv-1',
      isCurrent: () => true,
      onAdmitted: (item) => { admitted.push(item.client_txn_id); },
      onFailed: (item, _error, retryable) => { failed.push([item.client_txn_id, retryable]); },
    });

    expect(admitted).toEqual(['a']);
    expect(failed).toEqual([['b', true]]);
    expect(result).toEqual({ sentAny: true, retryRemaining: true });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(2);
    // Receipts settle queued sibling windows without duplicating a network send.
    expect(await outbox.get('a')).toMatchObject({ status: 'acked', admitted: admittedResponse });
    expect(await outbox.get('b')).toMatchObject({ status: 'failed', retryable: true });
  });

  it('skips permanent rejections and finishes uploads before sending', async () => {
    const outbox = MemoryChatV2Outbox();
    await outbox.put(entry('a', '2026-01-01T00:00:01Z', { retryable: false }));
    await outbox.put(entry('b', '2026-01-01T00:00:02Z', {
      attachments: [{ artifact_id: 'local:x', local_id: 'x', kind: 'image', mime_type: 'image/png', filename: 'p.png', size_bytes: 1 }],
    }));
    mocks.sendMessage.mockResolvedValue(admittedResponse);

    const result = await drainConversationOutbox({
      outbox,
      conversationId: 'conv-1',
      isCurrent: () => true,
      onAdmitted: () => undefined,
    });

    expect(result.retryRemaining).toBe(false);
    expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
    const [, txnId, body] = mocks.sendMessage.mock.calls[0];
    expect(txnId).toBe('b');
    expect(body.attachments).toEqual([expect.objectContaining({ artifact_id: 'art_uploaded' })]);
  });

  it('keeps finished uploads, marks the failed one and recovers by sending without it', async () => {
    const outbox = MemoryChatV2Outbox();
    const done = { artifact_id: 'local:a', local_id: 'a', kind: 'image' as const, mime_type: 'image/png', filename: 'a.png', size_bytes: 1 };
    const broken = { ...done, artifact_id: 'local:b', local_id: 'b', filename: 'b.zip' };
    await outbox.put(entry('mixed', '2026-01-01T00:00:01Z', { content: 'see files', attachments: [done, broken] }));
    mocks.settleAll.mockImplementationOnce(async () => [
      { ref: done, server: { ...done, artifact_id: 'art_a', local_id: undefined }, error: null },
      { ref: broken, server: null, error: Object.assign(new Error('Files must be 200 MB or smaller.'), { status: 413 }) },
    ]);
    const failures: Array<[string, boolean]> = [];
    await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true,
      onAdmitted: () => undefined, onFailed: (item, _error, retryable) => { failures.push([item.client_txn_id, retryable]); } });

    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(failures).toEqual([['mixed', false]]);
    const failed = (await outbox.get('mixed'))!;
    expect(failed).toMatchObject({ status: 'failed', retryable: false, content: 'see files' });
    expect(failed.attachments).toEqual([
      expect.objectContaining({ artifact_id: 'art_a' }),
      expect.objectContaining({ artifact_id: 'local:b', upload_state: 'failed', upload_error: 'Files must be 200 MB or smaller.' }),
    ]);

    expect(await updateFailedOutboxEntry(outbox, failed, 'send_without_failed')).toBe(true);
    mocks.sendMessage.mockResolvedValue(admittedResponse);
    await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true, onAdmitted: () => undefined });
    expect(mocks.sendMessage).toHaveBeenCalledOnce();
    const [, txnId, body] = mocks.sendMessage.mock.calls[0];
    expect(txnId).toBe('mixed');
    expect(body).toMatchObject({ content: 'see files', attachments: [expect.objectContaining({ artifact_id: 'art_a' })] });
    expect(body.attachments).toHaveLength(1);
  });

  it('refuses send without failed for an attachment-only message and keeps the files for Retry', async () => {
    const outbox = MemoryChatV2Outbox();
    const broken = { artifact_id: 'local:b', local_id: 'b', kind: 'file' as const, mime_type: 'application/zip',
      filename: 'b.zip', size_bytes: 1, upload_state: 'failed' as const, upload_error: 'Upload failed (502)' };
    await outbox.put(entry('only-file', '2026-01-01T00:00:01Z', { content: '', attachments: [broken] }));
    await outbox.update('only-file', { status: 'failed', retryable: false, last_error: 'Upload failed (502)' });
    const failed = (await outbox.get('only-file'))!;

    await expect(updateFailedOutboxEntry(outbox, failed, 'send_without_failed')).rejects.toThrow('Nothing left to send');
    expect(await outbox.get('only-file')).toMatchObject({ status: 'failed', attachments: [broken] });
    expect(await updateFailedOutboxEntry(outbox, failed, 'retry')).toBe(true);
    expect((await outbox.get('only-file'))?.attachments).toEqual([broken]);
  });

  it('reports a reloaded memory-only file as failed with its attachment state and sends the next message', async () => {
    const outbox = MemoryChatV2Outbox();
    const big = { artifact_id: 'local:big', local_id: 'big', kind: 'file' as const, mime_type: 'application/zip',
      filename: 'big.zip', size_bytes: 80 * 1024 * 1024 };
    await outbox.put(entry('queued', '2026-01-01T00:00:01Z', { content: 'archive', attachments: [big] }));
    await outbox.put(entry('later', '2026-01-01T00:00:02Z', { content: 'next' }));
    // After a reload nothing holds the bytes: the upload manager reports it missing.
    mocks.settleAll.mockImplementationOnce(async () => [{ ref: big, server: null,
      error: Object.assign(new Error('Attach again'), { status: 410, code: 'attachment_missing' }) }]);
    mocks.sendMessage.mockResolvedValue(admittedResponse);
    const projected: Array<{ id: string; retryable: boolean; attachments: unknown }> = [];

    const result = await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true,
      onAdmitted: () => undefined,
      onFailed: (item, _error, retryable) => {
        projected.push({ id: item.client_message_id, retryable, attachments: item.attachments });
      } });

    expect(projected).toEqual([{ id: 'm-queued', retryable: false, attachments: [
      expect.objectContaining({ artifact_id: 'local:big', upload_state: 'failed', upload_error: 'Attach again' }),
    ] }]);
    expect(await outbox.get('queued')).toMatchObject({ status: 'failed', retryable: false });
    expect(mocks.sendMessage).toHaveBeenCalledOnce();
    expect(mocks.sendMessage.mock.calls[0][1]).toBe('later');
    expect(result).toEqual({ sentAny: true, retryRemaining: false });
  });

  it('needs the user when a permanent and a transient attachment failure are mixed', async () => {
    const outbox = MemoryChatV2Outbox();
    const gone = { artifact_id: 'local:gone', local_id: 'gone', kind: 'file' as const, mime_type: 'application/zip', filename: 'gone.zip', size_bytes: 1 };
    const flaky = { ...gone, artifact_id: 'local:flaky', local_id: 'flaky', filename: 'flaky.zip' };
    await outbox.put(entry('mixed-fail', '2026-01-01T00:00:01Z', { attachments: [flaky, gone] }));
    await outbox.put(entry('after', '2026-01-01T00:00:02Z'));
    mocks.settleAll.mockImplementationOnce(async () => [
      { ref: flaky, server: null, error: Object.assign(new Error('Upload failed (502)'), { status: 502 }) },
      { ref: gone, server: null, error: Object.assign(new Error('Attach again'), { status: 410 }) },
    ]);
    mocks.sendMessage.mockResolvedValue(admittedResponse);

    const result = await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true, onAdmitted: () => undefined });

    expect(await outbox.get('mixed-fail')).toMatchObject({ status: 'failed', retryable: false });
    expect(mocks.sendMessage.mock.calls.map((call) => call[1])).toEqual(['after']);
    expect(result.retryRemaining).toBe(false);
  });

  it('retries an entry whose attachment failed transiently and sends all files', async () => {
    const outbox = MemoryChatV2Outbox();
    const photo = { artifact_id: 'local:p', local_id: 'p', kind: 'image' as const, mime_type: 'image/png', filename: 'p.png', size_bytes: 1 };
    await outbox.put(entry('flaky', '2026-01-01T00:00:01Z', { attachments: [photo] }));
    mocks.settleAll.mockImplementationOnce(async () => [
      { ref: photo, server: null, error: Object.assign(new Error('Network error'), { status: 0 }) },
    ]);
    const first = await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true, onAdmitted: () => undefined });
    expect(first.retryRemaining).toBe(true);
    expect(await outbox.get('flaky')).toMatchObject({ status: 'failed', retryable: true });

    mocks.sendMessage.mockResolvedValue(admittedResponse);
    await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true, onAdmitted: () => undefined });
    expect(mocks.sendMessage.mock.calls[0][2].attachments).toEqual([expect.objectContaining({ artifact_id: 'art_uploaded' })]);
    expect(await outbox.get('flaky')).toMatchObject({ status: 'acked' });
  });

  it('sends stored content verbatim as a message, never as a command', async () => {
    const outbox = MemoryChatV2Outbox();
    // A one-shot "/plan /yolo on" is stored as content "/yolo on" with plan mode.
    await outbox.put(entry('a', '2026-01-01T00:00:01Z', { content: '/yolo on', chat_mode: 'plan' }));
    mocks.sendMessage.mockResolvedValue(admittedResponse);

    await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true, onAdmitted: () => undefined });

    expect(mocks.executeCommand).not.toHaveBeenCalled();
    expect(mocks.sendMessage).toHaveBeenCalledWith('conv-1', 'a', expect.objectContaining({
      content: '/yolo on',
      chat_mode: 'plan',
      client_message_id: 'm-a',
    }));
  });

  it('reports a failure even after the view stopped being current', async () => {
    const outbox = MemoryChatV2Outbox();
    await outbox.put(entry('a', '2026-01-01T00:00:01Z'));
    let current = true;
    mocks.sendMessage.mockImplementation(async () => {
      current = false; // the modal closes while the request is in flight
      throw Object.assign(new Error('rejected'), { status: 422 });
    });
    const onFailed = vi.fn();

    await drainConversationOutbox({
      outbox,
      conversationId: 'conv-1',
      isCurrent: () => current,
      onAdmitted: () => undefined,
      onFailed,
    });

    expect(onFailed).toHaveBeenCalledWith(expect.objectContaining({ client_txn_id: 'a' }), expect.any(Error), false);
  });

  it('reports the in-flight entry for the whole send, including attachment uploads', async () => {
    const outbox = MemoryChatV2Outbox();
    await outbox.put(entry('a', '2026-01-01T00:00:01Z', {
      attachments: [{ artifact_id: 'local:x', local_id: 'x', kind: 'image', mime_type: 'image/png', filename: 'p.png', size_bytes: 1 }],
    }));
    const seen: Array<string | null> = [];
    let inFlightDuringUpload: string | null = 'unset';
    let current: string | null = null;
    mocks.settleAll.mockImplementationOnce(async (refs: unknown[]) => {
      inFlightDuringUpload = current;
      return refs.map((ref) => ({ ref, server: { ...(ref as object), artifact_id: 'art_uploaded' }, error: null }));
    });
    mocks.sendMessage.mockResolvedValue(admittedResponse);

    await drainConversationOutbox({
      outbox,
      conversationId: 'conv-1',
      isCurrent: () => true,
      onAdmitted: () => undefined,
      onInFlight: (item) => { current = item?.client_txn_id ?? null; seen.push(current); },
    });

    expect(inFlightDuringUpload).toBe('a');
    expect(seen).toEqual(['a', null]);
  });

  it('tolerates owned entries without attachments without authorizing unowned legacy data', async () => {
    const legacy = entry('a', '2026-01-01T00:00:01Z');
    delete (legacy as Partial<OutboxEntry>).attachments;
    const outbox = MemoryChatV2Outbox();
    await outbox.put(legacy);
    mocks.sendMessage.mockResolvedValue(admittedResponse);

    await drainConversationOutbox({ outbox, conversationId: 'conv-1', isCurrent: () => true, onAdmitted: () => undefined });

    expect(mocks.sendMessage.mock.calls[0][2].attachments).toEqual([]);
  });
});
