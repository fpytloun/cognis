import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ResourceBranch from './ResourceBranch.svelte';
import { libraryQuery, originLabel, type LibraryItem, type LibraryPage } from '$lib/library';

const mocks = vi.hoisted(() => ({ list: vi.fn(), groups: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { library: mocks } }));

const item: LibraryItem = {
  id: 'att_branch_upload', title: 'Uploaded brief.txt', kind: 'artifact', format: 'text/plain',
  owner_email: 'reader@cognis.test', agent_id: null, agent_name: null,
  project_id: null, project_name: null, conversation_id: null, conversation_title: null,
  task_id: null, task_title: null, lineage_id: 'att_branch_upload', revision: 1,
  created_at: '2026-10-17T06:00:00Z', updated_at: '2026-10-17T06:00:00Z',
  size_bytes: 128, status: 'attached', origin: 'user', is_readonly: false,
};

describe('Library browsing', () => {
  beforeEach(() => {
    mocks.list.mockReset().mockResolvedValue({ items: [item], next_cursor: null });
    mocks.groups.mockReset().mockResolvedValue({ groups: [{ id: '', label: 'No project', count: 1 }], next_cursor: null });
  });

  it('preserves empty scope IDs and distinguishes upload origins', () => {
    const query = new URLSearchParams(libraryQuery({ kind: 'artifact', project_id: '', conversation_id: '', cursor: undefined }));
    expect(query.has('project_id')).toBe(true);
    expect(query.get('project_id')).toBe('');
    expect(query.has('cursor')).toBe(false);
    expect(originLabel('user')).toBe('User upload');
    expect(originLabel('agent')).toBe('Agent output');
  });

  it('loads folders before their contents and scopes unassigned children', async () => {
    render(ResourceBranch, { filters: { kind: 'artifact' }, levels: ['project'] });
    const folder = await screen.findByRole('button', { name: 'No project 1' });
    expect(mocks.list).not.toHaveBeenCalled();
    await fireEvent.click(folder);
    await screen.findByRole('link', { name: /Uploaded brief/ });
    expect(mocks.list).toHaveBeenCalledWith({ kind: 'artifact', project_id: '' }, undefined);
    expect(screen.getByText('User upload')).toBeInTheDocument();
  });

  it('appends a page and offers recovery after a failed request', async () => {
    mocks.list.mockResolvedValueOnce({ items: [item], next_cursor: 'page-two' }).mockRejectedValueOnce(new Error('Network unavailable'));
    render(ResourceBranch, { filters: { kind: 'artifact' } });
    await fireEvent.click(await screen.findByRole('button', { name: 'Load more resources' }));
    await screen.findByRole('alert');
    expect(screen.getByRole('link', { name: /Uploaded brief/ })).toBeInTheDocument();
    mocks.list.mockResolvedValueOnce({ items: [{ ...item, id: 'art_second_page', title: 'Generated summary' }], next_cursor: null });
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('link', { name: /Generated summary/ })).toBeInTheDocument();
    expect(screen.getAllByRole('link')).toHaveLength(2);
  });

  describe('task runs', () => {
    // Local time, so the expected "27. 11. 2020 08:00" label does not depend on the machine's zone.
    const at = (day: number, hour = 8) => new Date(2020, 10, day, hour, 0).toISOString();
    const folders = {
      groups: [
        { id: 'schedule:s1', label: 'Homelab watch', count: 41, kind: 'schedule', runs: 37, at: at(27) },
        { id: 'title:p1:Nightly cleanup', label: 'Nightly cleanup', count: 5, kind: 'title', runs: 3, at: at(26) },
        { id: 'title:p1:One-off', label: 'One-off', count: 1, kind: 'title', runs: 1, at: at(25) },
      ],
      next_cursor: null,
    };
    beforeEach(() => mocks.groups.mockResolvedValue(folders));

    it('shows one node per schedule or title with run and file counts, in server order', async () => {
      render(ResourceBranch, { filters: { kind: 'artifact', project_id: 'p1' }, levels: ['conversation'] });
      await screen.findByRole('button', { name: '⟳ Homelab watch · 37 runs · 41 files 41' });
      const names = screen.getAllByRole('button').map((button) => button.textContent?.replace(/\s+/g, ' ').trim());
      expect(names).toEqual([
        '⟳ Homelab watch · 37 runs · 41 files 41',
        'Nightly cleanup · 3 runs · 5 files 5',
        'Task: One-off 1',
      ]);
      expect(mocks.list).not.toHaveBeenCalled();
    });

    it('lists runs by date and pages older runs on request', async () => {
      mocks.groups.mockImplementation(async (_filters, by, cursor) => {
        if (by === 'conversation') return folders;
        return cursor
          ? { groups: [{ id: 'task:old', label: 'Task: Homelab watch', count: 1, at: at(1, 9) }], next_cursor: null }
          : { groups: [{ id: 'task:new', label: 'Task: Homelab watch', count: 2, at: at(27) }], next_cursor: 'older' };
      });
      render(ResourceBranch, { filters: { kind: 'artifact', project_id: 'p1' }, levels: ['conversation'] });
      await fireEvent.click(await screen.findByRole('button', { name: /Homelab watch · 37 runs/ }));
      await screen.findByRole('button', { name: '27. 11. 2020 08:00 2' });
      expect(mocks.groups).toHaveBeenCalledWith({ kind: 'artifact', project_id: 'p1', group_id: 'schedule:s1' }, 'run', undefined, 20);
      expect(screen.queryByText(/^Task: Homelab watch$/)).toBeNull();
      // 37 runs, one shown: the next click reveals a page of 20.
      await fireEvent.click(screen.getByRole('button', { name: 'Show 20 older' }));
      await screen.findByRole('button', { name: '1. 11. 2020 09:00 1' });
      expect(mocks.groups).toHaveBeenLastCalledWith({ kind: 'artifact', project_id: 'p1', group_id: 'schedule:s1' }, 'run', 'older', 20);
      expect(screen.queryByRole('button', { name: /Show .* older/ })).toBeNull();
    });

    it('lists the files directly, dated by run, when every run made one file', async () => {
      mocks.groups.mockResolvedValue({ groups: [{ id: 'schedule:s2', label: 'Daily digest', count: 2, kind: 'schedule', runs: 2, at: at(27) }], next_cursor: null });
      mocks.list.mockResolvedValue({ items: [
        { ...item, id: 'art_a', title: 'digest.md', run_at: at(27) },
        { ...item, id: 'art_b', title: 'digest.md', run_at: at(26, 18) },
      ], next_cursor: null });
      render(ResourceBranch, { filters: { kind: 'artifact' }, levels: ['conversation'] });
      await fireEvent.click(await screen.findByRole('button', { name: /Daily digest · 2 runs · 2 files/ }));
      await waitFor(() => expect(screen.getAllByTestId('resource-run').map((node) => node.textContent)).toEqual(['27. 11. 2020 08:00', '26. 11. 2020 18:00']));
      expect(mocks.groups).toHaveBeenCalledTimes(1);
      expect(mocks.list).toHaveBeenCalledWith({ kind: 'artifact', group_id: 'schedule:s2' }, undefined, 20);
    });

    it('keeps a single run as a plain task node', async () => {
      render(ResourceBranch, { filters: { kind: 'artifact' }, levels: ['conversation'] });
      await fireEvent.click(await screen.findByRole('button', { name: 'Task: One-off 1' }));
      await screen.findByRole('link', { name: /Uploaded brief/ });
      expect(mocks.list).toHaveBeenCalledWith({ kind: 'artifact', group_id: 'title:p1:One-off' }, undefined);
    });

    it('leaves the By project folders closed when searching', async () => {
      mocks.groups.mockResolvedValue({ groups: [{ id: 'p1', label: 'Homelab', count: 3 }], next_cursor: null });
      render(ResourceBranch, { filters: { kind: 'artifact', q: 'digest' }, levels: ['project'] });
      expect(await screen.findByRole('button', { name: 'Homelab 3' })).toHaveAttribute('aria-expanded', 'false');
      expect(mocks.list).not.toHaveBeenCalled();
    });

    it('opens the matching groups when searching, and lets the reader close one', async () => {
      render(ResourceBranch, { filters: { kind: 'artifact', q: 'digest' }, levels: ['conversation'] });
      await screen.findAllByRole('link', { name: /Uploaded brief/ });
      const schedule = screen.getByRole('button', { name: /Homelab watch · 37 runs/ });
      expect(schedule).toHaveAttribute('aria-expanded', 'true');
      await fireEvent.click(schedule);
      expect(schedule).toHaveAttribute('aria-expanded', 'false');
    });

    it('opens every loaded folder of a page when searching, however many', async () => {
      const many = Array.from({ length: 40 }, (_, i) => ({ id: `conv-${i}`, label: `Chat ${i}`, count: 1, kind: 'conversation', runs: 1 }));
      mocks.groups.mockResolvedValue({ groups: many, next_cursor: null });
      render(ResourceBranch, { filters: { kind: 'artifact', q: 'brief' }, levels: ['conversation'] });
      await waitFor(() => expect(mocks.list).toHaveBeenCalledTimes(40));
      expect(screen.getAllByRole('button', { name: /^Chat \d+ 1$/ }).every((button) => button.getAttribute('aria-expanded') === 'true')).toBe(true);
    });
  });

  it('ignores results from an obsolete filter request', async () => {
    let resolve!: (value: LibraryPage) => void;
    mocks.list.mockReturnValueOnce(new Promise<LibraryPage>((done) => { resolve = done; }));
    const view = render(ResourceBranch, { filters: { kind: 'artifact', q: 'old' } });
    await waitFor(() => expect(mocks.list).toHaveBeenCalledTimes(1));
    await view.rerender({ filters: { kind: 'artifact', q: 'new' } });
    await screen.findByRole('link', { name: /Uploaded brief/ });
    resolve({ items: [], next_cursor: null });
    await waitFor(() => expect(screen.getByRole('link', { name: /Uploaded brief/ })).toBeInTheDocument());
  });
});
