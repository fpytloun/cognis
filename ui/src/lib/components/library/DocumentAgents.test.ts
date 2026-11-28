import { render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { LibraryItem } from '$lib/library';
import DocumentAgents from './DocumentAgents.svelte';
import { notifyDocumentAccessChanged } from '$lib/document-sharing-context';

const mocks = vi.hoisted(() => ({ sharing: vi.fn(), people: vi.fn(), item: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: {
  artifactDocuments: { sharing: mocks.sharing, people: mocks.people }, library: { item: mocks.item },
} }));

const document: LibraryItem = {
  id: 'dlv_11111111111111111111111111111111', kind: 'deliverable', title: 'Family finances', format: 'rich',
  owner_email: 'owner@test.local', agent_id: 'riker', agent_name: 'Riker', project_id: null, project_name: null,
  conversation_id: null, conversation_title: null, task_id: null, task_title: null, lineage_id: null, revision: 1,
  created_at: '2026-11-26T00:00:00Z', updated_at: '2026-11-26T00:00:00Z', size_bytes: 10, status: 'delivered',
  origin: 'agent', is_readonly: false,
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.sharing.mockResolvedValue({ owner_agent_id: 'riker', agents: [
    { agent_id: 'riker', name: 'Riker', explicit: false, inherited: false, avatar_url: null },
  ] });
  mocks.people.mockResolvedValue({ kind: 'deliverable', lineage_id: document.id, items: [
    { principal_email: 'partner@test.local', allow_comments: true, allow_actions: false, version: 1, revoked: false },
    { principal_email: 'former@test.local', allow_comments: false, allow_actions: false, version: 2, revoked: true },
  ] });
  mocks.item.mockResolvedValue({ ...document, sharing: ['people'] });
});

describe('Document access avatars', () => {
  it('shows people the document is shared with and an active public link', async () => {
    mocks.item.mockResolvedValue({ ...document, sharing: ['people', 'link'] });
    render(DocumentAgents, { item: { ...document, sharing: ['people', 'link'] }, canManage: true });
    expect(await screen.findByLabelText('partner@test.local · Can view and comment')).toBeTruthy();
    expect(screen.queryByLabelText(/former@test\.local/)).toBeNull();
    expect(screen.getByLabelText('Active public link')).toBeTruthy();
    expect(screen.getByLabelText('Riker · Owner')).toBeTruthy();
  });

  it('reloads people and the link marker after a sharing change', async () => {
    render(DocumentAgents, { item: { ...document, sharing: ['people'] }, canManage: true });
    await screen.findByLabelText('partner@test.local · Can view and comment');
    mocks.people.mockResolvedValue({ kind: 'deliverable', lineage_id: document.id, items: [
      { principal_email: 'partner@test.local', allow_comments: true, allow_actions: false, version: 2, revoked: true },
    ] });
    mocks.item.mockResolvedValue({ ...document, sharing: ['link'] });
    notifyDocumentAccessChanged();
    expect(await screen.findByLabelText('Active public link')).toBeTruthy();
    await waitFor(() => expect(screen.queryByLabelText(/partner@test\.local/)).toBeNull());
  });

  it('shows a public link created after the listed item was loaded', async () => {
    mocks.item.mockResolvedValue({ ...document, sharing: ['link'] });
    render(DocumentAgents, { item: { ...document, sharing: [] }, canManage: true });
    expect(await screen.findByLabelText('Active public link')).toBeTruthy();
  });

  it('shows no link avatar without an active public link', async () => {
    render(DocumentAgents, { item: { ...document, sharing: ['people'] }, canManage: true });
    await screen.findByLabelText('partner@test.local · Can view and comment');
    expect(screen.queryByLabelText('Active public link')).toBeNull();
  });
});
