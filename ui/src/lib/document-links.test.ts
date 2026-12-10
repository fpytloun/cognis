import { beforeEach, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ deliverables: { revisions: vi.fn() }, artifacts: { revisions: vi.fn() } }));
vi.mock('$lib/api/client', () => ({ api }));

import { documentRevisionRef } from './document-links';

const first = 'dlv_' + '1'.repeat(32);
const second = 'dlv_' + '2'.repeat(32);

beforeEach(() => {
  vi.resetAllMocks();
  api.deliverables.revisions.mockResolvedValue({
    lineage_id: first, latest_deliverable_id: second,
    revisions: [{ deliverable_id: second, revision: 2 }, { deliverable_id: first, revision: 1 }],
  });
});

it('opens the newest revision from any revision of the document', async () => {
  expect(await documentRevisionRef(first, null)).toBe(second);
});

it('opens the requested revision and refuses one that is unavailable', async () => {
  expect(await documentRevisionRef(second, '1')).toBe(first);
  await expect(documentRevisionRef(second, '3')).rejects.toThrow('Revision 3 is unavailable.');
  await expect(documentRevisionRef(second, 'x')).rejects.toThrow('Unknown revision.');
});

it('opens the newest revision the reader may read, not an unreadable head', async () => {
  const artifact = 'art_' + '3'.repeat(32);
  const head = 'art_' + '4'.repeat(32);
  api.artifacts.revisions.mockResolvedValue({
    lineage_id: artifact, latest_artifact_id: head, latest_revision: 3,
    revisions: [{ artifact_id: artifact, revision: 1 }, { artifact_id: 'art_' + '5'.repeat(32), revision: 2 }],
  });
  expect(await documentRevisionRef(artifact, null)).toBe('art_' + '5'.repeat(32));
});
