import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import DeleteResourceDialog from './DeleteResourceDialog.svelte';
import TrashView from './TrashView.svelte';
import TrashedResourceNotice from './TrashedResourceNotice.svelte';
import type { DeletionImpact, TrashEntry } from '$lib/library';
import { trashChanges } from '$lib/library-trash';

const mocks = vi.hoisted(() => ({
  deletionImpact: vi.fn(), trash: vi.fn(), trashList: vi.fn(), restore: vi.fn(), deleteNow: vi.fn(), confirm: vi.fn(),
}));
vi.mock('$lib/api/client', () => {
  class ApiError extends Error {
    code: string; status: number; details: Record<string, unknown> | null;
    constructor(message: string, options: { code?: string; status: number; details?: Record<string, unknown> | null }) {
      super(message); this.code = options.code ?? 'request_error'; this.status = options.status; this.details = options.details ?? null;
    }
  }
  return {
    ApiError,
    api: { library: { deletionImpact: mocks.deletionImpact, trash: mocks.trash, trashList: mocks.trashList, restore: mocks.restore, deleteNow: mocks.deleteNow } },
  };
});
vi.mock('$lib/stores/confirm', () => ({ confirmAction: mocks.confirm }));
vi.mock('$lib/stores/auth', async () => {
  const { readable } = await import('svelte/store');
  return { auth: readable({ status: 'authenticated', user: { email: 'owner@example.com', role: 'user' } }) };
});

const { ApiError } = await import('$lib/api/client');
const FILE = 'art_00000000000000000000000000000001';

function impact(overrides: Partial<DeletionImpact> = {}): DeletionImpact {
  return {
    kind: 'artifact', ref: FILE, scope: 'document', lineage_id: FILE, title: 'chart.png',
    items: [{ kind: 'artifact', id: FILE, lineage_id: FILE, revision: 1, original_bytes: 2048 }],
    original_bytes: 2048, stored_bytes: null, in_use: [], links: [], exclusive_dependencies: [], dependency_links: [], impact_digest: 'digest-1',
    ...overrides,
  };
}

function entry(overrides: Partial<TrashEntry> = {}): TrashEntry {
  return {
    trash_id: 'trash_1', kind: 'deliverable', lineage_id: 'dlv_1', scope: 'document', owner_email: 'owner@example.com',
    project_id: null, title: 'Release plan', item_count: 3, original_bytes: 4096, stored_bytes: null,
    actor_kind: 'agent', actor_email: 'owner@example.com', actor_agent_id: 'lumi', rule_id: null, chat_attachments_allowed: false,
    state: 'trashed', trashed_at: '2026-12-01T10:00:00Z', purge_after: '2099-12-08T10:00:00Z', restored_at: null, purged_at: null,
    ...overrides,
  };
}

afterEach(cleanup);
beforeEach(() => { for (const mock of Object.values(mocks)) mock.mockReset(); });

describe('DeleteResourceDialog', () => {
  it('lists every use and offers no delete while the file is in use', async () => {
    mocks.deletionImpact.mockResolvedValue(impact({
      in_use: [
        { target_id: FILE, user_kind: 'document', ref_kind: 'media', blocking: true, user_id: 'dlv_report', title: 'Quarterly report', owner_email: 'owner@example.com' },
        { target_id: FILE, user_kind: 'chat', ref_kind: 'chat_attachment', blocking: true, user_id: 'conv_1', title: 'Planning chat', owner_email: 'owner@example.com' },
        { target_id: FILE, user_kind: 'document', ref_kind: 'media', blocking: true, owner_email: 'alice@example.com' },
        { target_id: FILE, user_kind: 'document', ref_kind: 'embed', blocking: true, owner_email: 'alice@example.com' },
      ],
    }));
    render(DeleteResourceDialog, { kind: 'artifact', id: FILE, name: 'chart.png', onClose: vi.fn(), onDeleted: vi.fn() });

    const uses = await screen.findByTestId('delete-in-use');
    expect(within(uses).getByRole('link', { name: 'Quarterly report' })).toHaveAttribute('href', '/library/deliverable/dlv_report');
    expect(within(uses).getByRole('link', { name: 'Planning chat' })).toHaveAttribute('href', '/chat/conv_1');
    expect(uses).toHaveTextContent('Documents (2) of alice@example.com');
    expect(screen.getByText(/Delete the chat to remove its attachments/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Move to Trash' })).toBeNull();
    expect(mocks.trash).not.toHaveBeenCalled();
  });

  it('warns about broken links and trashes with the previewed digest and the file choice', async () => {
    mocks.deletionImpact.mockResolvedValue(impact({
      kind: 'deliverable', ref: 'dlv_plan', lineage_id: 'dlv_plan', title: 'Plan',
      links: [{ target_id: 'dlv_plan', user_kind: 'document', ref_kind: 'url_link', blocking: false, user_id: 'dlv_notes', title: 'Notes', owner_email: 'owner@example.com' }],
      exclusive_dependencies: [{ kind: 'artifact', id: FILE, lineage_id: FILE, revision: 1, original_bytes: 1024 }],
    }));
    const result = { entry: entry(), items: [] };
    mocks.trash.mockResolvedValue(result);
    const onDeleted = vi.fn();
    render(DeleteResourceDialog, { kind: 'deliverable', id: 'dlv_plan', name: 'Plan', onClose: vi.fn(), onDeleted });

    expect(await screen.findByTestId('delete-links')).toHaveTextContent('Links to it will stop working in: Document Notes');
    await fireEvent.click(screen.getByRole('checkbox', { name: /Also delete the file only this document uses/ }));
    await fireEvent.click(screen.getByRole('button', { name: 'Move to Trash' }));
    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith(result));
    expect(mocks.trash).toHaveBeenCalledWith('deliverable', 'dlv_plan', { scope: 'document', include_exclusive_dependencies: true, impact_digest: 'digest-1' });
  });

  it('shows a use that appeared after the preview instead of deleting', async () => {
    mocks.deletionImpact.mockResolvedValue(impact());
    const use = { target_id: FILE, user_kind: 'knowledgebase', ref_kind: 'kb_source', blocking: true, user_id: 'kb_1', title: 'Handbook', owner_email: 'owner@example.com' };
    mocks.trash.mockRejectedValue(new ApiError('in use', { code: 'in_use', status: 409, details: { in_use: [use] } }));
    const onDeleted = vi.fn();
    render(DeleteResourceDialog, { kind: 'artifact', id: FILE, name: 'chart.png', onClose: vi.fn(), onDeleted });

    await fireEvent.click(await screen.findByRole('button', { name: 'Move to Trash' }));
    expect(await screen.findByRole('link', { name: 'Handbook' })).toHaveAttribute('href', '/knowledge/kb_1');
    expect(screen.getByRole('heading', { name: 'chart.png is in use' })).toBeInTheDocument();
    expect(onDeleted).not.toHaveBeenCalled();
  });
});

describe('TrashView', () => {
  it('restores an entry and deletes one permanently after confirmation', async () => {
    mocks.trashList.mockResolvedValue({ entries: [entry(), entry({ trash_id: 'trash_2', title: 'Old export', actor_kind: 'person', kind: 'artifact', item_count: 1 })], next_cursor: null });
    mocks.restore.mockResolvedValue({ entry: entry({ state: 'restored' }), items: [], head_id: 'dlv_1' });
    mocks.deleteNow.mockResolvedValue(entry({ trash_id: 'trash_2', state: 'purged' }));
    mocks.confirm.mockResolvedValue(true);
    render(TrashView, { onOpen: vi.fn() });

    const plan = (await screen.findByText('Release plan')).closest('tr') as HTMLElement;
    expect(plan).toHaveTextContent('Document, 3 revisions');
    expect(plan).toHaveTextContent('Agent lumi');
    const exported = screen.getByText('Old export').closest('tr') as HTMLElement;
    expect(exported).toHaveTextContent('You');

    await fireEvent.click(within(plan).getByRole('button', { name: 'Restore' }));
    await waitFor(() => expect(screen.queryByText('Release plan')).toBeNull());
    expect(mocks.restore).toHaveBeenCalledWith('trash_1');

    await fireEvent.click(within(exported).getByRole('button', { name: 'Delete now' }));
    await waitFor(() => expect(screen.queryByText('Old export')).toBeNull());
    expect(mocks.deleteNow).toHaveBeenCalledWith('trash_2');
    expect(screen.getByText('Trash is empty')).toBeInTheDocument();
  });

  it('reloads after an Undo elsewhere and ignores the older answer', async () => {
    let answerFirst: (page: { entries: TrashEntry[]; next_cursor: null }) => void = () => {};
    mocks.trashList
      .mockImplementationOnce(() => new Promise((resolve) => { answerFirst = resolve; }))
      .mockResolvedValueOnce({ entries: [], next_cursor: null });
    render(TrashView, { onOpen: vi.fn() });
    trashChanges.update((value) => value + 1);
    expect(await screen.findByText('Trash is empty')).toBeInTheDocument();
    answerFirst({ entries: [entry()], next_cursor: null });
    await Promise.resolve();
    expect(screen.queryByText('Release plan')).toBeNull();
    expect(screen.getByText('Trash is empty')).toBeInTheDocument();
  });

  it('offers Delete now only for the owner', async () => {
    mocks.trashList.mockResolvedValue({ entries: [entry({ owner_email: 'alice@example.com', project_id: 'proj_1' })], next_cursor: null });
    render(TrashView, { projectId: 'proj_1', onOpen: vi.fn() });

    const row = (await screen.findByText('Release plan')).closest('tr') as HTMLElement;
    expect(within(row).getByRole('button', { name: 'Restore' })).toBeEnabled();
    expect(within(row).queryByRole('button', { name: 'Delete now' })).toBeNull();
    expect(mocks.trashList).toHaveBeenCalledWith({ projectId: 'proj_1', cursor: undefined });
  });
});

describe('TrashedResourceNotice', () => {
  it('names the deadline and restores for someone who may', async () => {
    const onRestored = vi.fn();
    mocks.restore.mockResolvedValue({ entry: entry(), items: [], head_id: 'dlv_1' });
    render(TrashedResourceNotice, {
      error: new ApiError('in trash', { code: 'in_trash', status: 404, details: { purge_after: '2099-12-08T10:00:00Z', trash_id: 'trash_1' } }),
      onRestored,
    });
    expect(screen.getByTestId('resource-in-trash')).toHaveTextContent('It can be restored until');
    await fireEvent.click(screen.getByRole('button', { name: 'Restore' }));
    await waitFor(() => expect(onRestored).toHaveBeenCalled());
    expect(mocks.restore).toHaveBeenCalledWith('trash_1');
  });

  it('asks a reader without restore rights to ask the owner', () => {
    render(TrashedResourceNotice, {
      error: new ApiError('in trash', { code: 'in_trash', status: 404, details: { purge_after: '2099-12-08T10:00:00Z', trash_id: null } }),
      onRestored: vi.fn(),
    });
    expect(screen.getByTestId('resource-in-trash')).toHaveTextContent('Ask its owner to restore it.');
    expect(screen.queryByRole('button', { name: 'Restore' })).toBeNull();
  });
});
