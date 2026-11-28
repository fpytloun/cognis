import { describe, expect, it, vi } from 'vitest';

import type { AttachmentRef } from '$lib/types/api';
import type { AttachmentBlobStore, StoredAttachmentBlob } from './attachment-blobs';
import type { DocumentLease } from '$lib/document-coordination';

const mocks = vi.hoisted(() => ({
  signedUrl: vi.fn(async () => { throw new Error('Artifact not found'); }),
  recording: vi.fn(async (id: string) => ({ recording_id: id })),
}));
vi.mock('$lib/api/client', () => ({
  api: {
    artifacts: { signedUrl: mocks.signedUrl },
    recordings: { get: mocks.recording },
  },
}));

import { AttachmentUploadManager } from './attachment-uploads';

const lease: DocumentLease = {
  owner: 'recording-test-owner', epoch: 'recording-test-epoch', signal: new AbortController().signal,
  assertCurrent() {}, async validate() {},
};

function blobs(): AttachmentBlobStore {
  const rows = new Map<string, StoredAttachmentBlob>();
  return {
    put: async (row: StoredAttachmentBlob) => { rows.set(row.local_id, row); return true; },
    get: async (id: string) => rows.get(id) ?? null,
    delete: async (id: string) => { rows.delete(id); },
    prune: async () => {},
  } as unknown as AttachmentBlobStore;
}

describe('AttachmentUploadManager with a recording', () => {
  it('accepts a readable recording that has no signed URL', async () => {
    const recording: AttachmentRef = {
      artifact_id: 'rec_kitchen', kind: 'recording', mime_type: 'application/vnd.cognis.recording+json',
      filename: 'Měření oken', size_bytes: 0,
    };
    const uploads = new AttachmentUploadManager(blobs(), vi.fn());
    const [result] = await uploads.prepare([recording], lease);
    expect(result.error).toBeNull();
    expect(mocks.recording).toHaveBeenCalledWith('rec_kitchen');
  });

  it('rejects a recording the caller can no longer read', async () => {
    mocks.recording.mockRejectedValueOnce(new Error('Recording not found'));
    const recording: AttachmentRef = {
      artifact_id: 'rec_gone', kind: 'recording', mime_type: 'application/vnd.cognis.recording+json',
      filename: 'Gone', size_bytes: 0,
    };
    const uploads = new AttachmentUploadManager(blobs(), vi.fn());
    const [result] = await uploads.prepare([recording], lease);
    expect(result.error?.message).toBe('Recording not found');
  });
});
