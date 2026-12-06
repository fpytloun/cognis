import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ResourceRow from './ResourceRow.svelte';
import { fileKind, sharingLabel, thumbnailPath, type LibraryItem } from '$lib/library';

const mocks = vi.hoisted(() => ({ item: vi.fn(), favorite: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { library: mocks } }));
vi.mock('$lib/stores/auth', async () => {
  const { readable } = await import('svelte/store');
  return { auth: readable({ user: { email: 'owner@cognis.test', role: 'user' } }) };
});
vi.mock('$lib/document-comment-counts', () => ({ watchDocumentCommentCount: () => () => {} }));

const base: LibraryItem = {
  id: 'dlv_0123456789abcdef0123456789abcdef', kind: 'deliverable', title: 'Quarterly report', format: 'rich',
  owner_email: 'owner@cognis.test', agent_id: 'a1', agent_name: 'Lumi', project_id: 'p1', project_name: 'Lumilens',
  conversation_id: null, conversation_title: null, task_id: null, task_title: null, source_title: 'Task: Evening summary',
  lineage_id: null, revision: 3, created_at: '2026-11-19T10:00:00Z', updated_at: '2026-11-19T10:00:00Z',
  size_bytes: 10, status: 'delivered', origin: 'agent', is_readonly: false, is_favorite: false, sharing: [],
  agent_avatar_url: null, project_avatar_url: null, project_icon: 'house', project_color: '#336699',
};

describe('ResourceRow', () => {
  beforeEach(() => {
    mocks.item.mockReset();
    mocks.favorite.mockReset().mockImplementation(async (_kind, _id, favorite: boolean) => ({ ...base, is_favorite: favorite }));
  });

  it('opens in place on a plain click and keeps modified clicks as links', async () => {
    const onOpen = vi.fn();
    render(ResourceRow, { item: base, onOpen });
    const link = screen.getByRole('link', { name: 'Quarterly report' });
    expect(link).toHaveAttribute('href', `/library/deliverable/${base.id}`);
    await fireEvent.click(link);
    expect(onOpen).toHaveBeenCalledWith(base);
    onOpen.mockClear();
    await fireEvent.click(link, { ctrlKey: true });
    expect(onOpen).not.toHaveBeenCalled();
  });

  it('toggles the favorite without opening the item', async () => {
    const onOpen = vi.fn();
    render(ResourceRow, { item: base, onOpen });
    await fireEvent.click(screen.getByRole('button', { name: 'Add to favorites' }));
    expect(mocks.favorite).toHaveBeenCalledWith('deliverable', base.id, true);
    expect(await screen.findByRole('button', { name: 'Remove from favorites' })).toHaveAttribute('aria-pressed', 'true');
    expect(onOpen).not.toHaveBeenCalled();
  });

  it('shows no sharing indicator for private items', () => {
    render(ResourceRow, { item: base });
    expect(screen.queryByTestId('sharing-by-me')).toBeNull();
    expect(screen.queryByTestId('sharing-with-me')).toBeNull();
  });

  it('offers Delete where the person may move the item to Trash', async () => {
    const onDelete = vi.fn();
    const managed = { ...base, owner_email: 'colleague@cognis.test', is_readonly: true, can_trash: true };
    render(ResourceRow, { item: managed, onDelete });
    await fireEvent.click(screen.getByRole('button', { name: 'Delete Quarterly report' }));
    expect(onDelete).toHaveBeenCalledWith(managed);
    cleanup();
    render(ResourceRow, { item: { ...managed, can_trash: false }, onDelete });
    expect(screen.queryByRole('button', { name: 'Delete Quarterly report' })).toBeNull();
  });

  it('marks items shared with me and names the owner', () => {
    render(ResourceRow, { item: { ...base, owner_email: 'colleague@cognis.test', is_readonly: true } });
    expect(screen.getByTestId('sharing-with-me')).toHaveAccessibleName('Shared with you by colleague@cognis.test');
    expect(screen.queryByTestId('sharing-by-me')).toBeNull();
  });

  it('marks items I share and names the kinds of sharing', () => {
    render(ResourceRow, { item: { ...base, sharing: ['project', 'link'] } });
    expect(screen.getByTestId('sharing-by-me')).toHaveAccessibleName('Shared with project members, a link');
    expect(screen.queryByTestId('sharing-with-me')).toBeNull();
  });

  it('shows open comments to the owner only and a fixed-size type tile', () => {
    render(ResourceRow, { item: { ...base, open_comments: 2 } });
    expect(screen.getByTestId('resource-comments')).toHaveTextContent('2');
    expect(screen.getByTestId('resource-thumb')).toHaveAttribute('data-kind', 'rich');
  });

  it('renders the agent and project marks with their fallbacks', () => {
    render(ResourceRow, { item: base });
    expect(within('resource-agent')).toHaveTextContent('Lumi');
    expect(within('resource-agent').textContent).toContain('L');
    expect(screen.getByTestId('project-library-icon')).toBeInTheDocument();
  });

  it('previews small raster files and falls back to the type icon when the image fails', async () => {
    const image: LibraryItem = { ...base, id: 'art_0123456789abcdef0123456789abcdef', kind: 'artifact', title: 'plan.png', format: 'image/png', size_bytes: 5000 };
    render(ResourceRow, { item: image });
    const preview = screen.getByTestId('resource-thumb-image');
    expect(preview).toHaveAttribute('loading', 'lazy');
    expect(preview.getAttribute('src')).toBe(`/api/v1/artifacts/${image.id}/bytes?mode=download`);
    await fireEvent.error(preview);
    expect(screen.queryByTestId('resource-thumb-image')).toBeNull();
    expect(screen.getByTestId('resource-thumb')).toHaveAttribute('data-kind', 'image');
  });
});

function within(testId: string) { return screen.getByTestId(testId); }

describe('library presentation helpers', () => {
  it('picks one file kind from format then extension', () => {
    const kind = (format: string, title: string, k: LibraryItem['kind'] = 'artifact') => fileKind({ kind: k, format, title });
    expect(kind('application/pdf', 'a.pdf')).toBe('pdf');
    expect(kind('text/csv', 'a.csv')).toBe('spreadsheet');
    expect(kind('application/json', 'a.json')).toBe('json');
    expect(kind('application/octet-stream', 'bundle.zip')).toBe('archive');
    expect(kind('application/octet-stream', 'main.py')).toBe('code');
    expect(kind('application/octet-stream', 'mystery.bin')).toBe('generic');
    expect(kind('rich', 'x', 'deliverable')).toBe('rich');
  });

  it('previews only small raster artifacts, never other kinds or oversized files', () => {
    expect(thumbnailPath({ id: 'art_1', kind: 'artifact', format: 'image/jpeg', size_bytes: 1000 })).toContain('/art_1/bytes');
    expect(thumbnailPath({ id: 'art_1', kind: 'artifact', format: 'image/png', size_bytes: 50_000_000 })).toBeNull();
    expect(thumbnailPath({ id: 'art_1', kind: 'artifact', format: 'image/svg+xml', size_bytes: 10 })).toBeNull();
    expect(thumbnailPath({ id: 'art_1', kind: 'artifact', format: 'application/pdf', size_bytes: 10 })).toBeNull();
    expect(thumbnailPath({ id: 'dlv_1', kind: 'deliverable', format: 'rich', size_bytes: 10 })).toBeNull();
  });

  it('labels sharing only when there is some', () => {
    expect(sharingLabel({ is_readonly: false, owner_email: 'a', sharing: [] })).toBeNull();
    expect(sharingLabel({ is_readonly: true, owner_email: 'b@x', sharing: [] })).toBe('Shared with you by b@x');
  });
});
