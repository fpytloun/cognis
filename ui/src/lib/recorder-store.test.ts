import 'fake-indexeddb/auto';
import { IDBFactory } from 'fake-indexeddb';
import { describe, expect, it } from 'vitest';
import { RecorderStore, type RecordingDraft } from './recorder-store';

function draft(account: string, draftId: string, startedAt = '2026-11-26T10:00:00.000Z'): RecordingDraft {
  return {
    account, draftId, startedAt, mimeType: 'audio/mp4', title: '', updatedAt: startedAt,
    sessions: [{ sequence: 0, offsetMs: 0, durationMs: null, recordedMs: 0, after: 'start', closed: false }],
  };
}

const text = (blob: Blob) => blob.text();

describe('RecorderStore', () => {
  it('returns the audio of each session in recording order and survives a new connection', async () => {
    const factory = new IDBFactory();
    const first = new RecorderStore(factory);
    const d = draft('ann@example.com', 'draft-0001');
    await first.put(d);
    // Chunks can be written out of order; they read back by index.
    await first.addChunk(d, 0, 1, new Blob(['b']));
    await first.addChunk(d, 0, 0, new Blob(['a']));
    await first.addChunk(d, 0, 10, new Blob(['c']));
    await first.addChunk(d, 1, 0, new Blob(['z']));

    const reopened = new RecorderStore(factory);
    expect(await text(await reopened.sessionBlob(d, 0))).toBe('abc');
    expect(await text(await reopened.sessionBlob(d, 1))).toBe('z');
    expect((await reopened.sessionBlob(d, 0)).type).toBe('audio/mp4');
    expect(await reopened.drafts('ann@example.com')).toEqual([d]);
  });

  it('keeps each account to its own drafts', async () => {
    const store = new RecorderStore(new IDBFactory());
    await store.put(draft('ann@example.com', 'draft-0002', '2026-11-26T11:00:00.000Z'));
    await store.put(draft('ann@example.com', 'draft-0001'));
    await store.put(draft('bob@example.com', 'draft-0003'));
    expect((await store.drafts('ann@example.com')).map((d) => d.draftId)).toEqual(['draft-0001', 'draft-0002']);
    expect((await store.drafts('bob@example.com')).map((d) => d.draftId)).toEqual(['draft-0003']);
    expect(await store.drafts('ann@example.co')).toEqual([]);
  });

  it('removes one draft with all its audio and nothing else', async () => {
    const store = new RecorderStore(new IDBFactory());
    const gone = draft('ann@example.com', 'draft-0001');
    const kept = draft('ann@example.com', 'draft-0002');
    await store.put(gone); await store.put(kept);
    await store.addChunk(gone, 0, 0, new Blob(['x']));
    await store.addChunk(gone, 3, 2, new Blob(['y']));
    await store.addChunk(kept, 0, 0, new Blob(['k']));

    await store.remove('ann@example.com', 'draft-0001');
    expect((await store.drafts('ann@example.com')).map((d) => d.draftId)).toEqual(['draft-0002']);
    expect((await store.sessionBlob(gone, 0)).size).toBe(0);
    expect((await store.sessionBlob(gone, 3)).size).toBe(0);
    expect(await text(await store.sessionBlob(kept, 0))).toBe('k');
  });
});
