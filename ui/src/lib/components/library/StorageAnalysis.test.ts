import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import StorageAnalysis from './StorageAnalysis.svelte';
import StorageStrip from './StorageStrip.svelte';
import type { StorageBreakdown, StorageDimension, StorageLineages, StorageScope, StorageSummary } from '$lib/library';

const mocks = vi.hoisted(() => ({ summary: vi.fn(), breakdown: vi.fn(), lineages: vi.fn(), growth: vi.fn(), projects: vi.fn() }));
vi.mock('$lib/api/client', () => ({
  api: {
    library: { storage: { summary: mocks.summary, breakdown: mocks.breakdown, lineages: mocks.lineages, growth: mocks.growth } },
    projects: { list: mocks.projects },
  },
}));
vi.mock('$lib/stores/auth', async () => {
  const { writable } = await import('svelte/store');
  return { auth: writable({ status: 'authenticated', user: { email: 'admin@example.com', role: 'admin' } }) };
});

const computed = '2026-12-04T10:00:00Z';
const unmeasured = { stored_bytes: 0, measured_objects: 0, measured_original_bytes: 0 };
function summary(scope: StorageScope): StorageSummary {
  return {
    scope, computed_at: computed, objects: 8, original_bytes: 9_350, ...unmeasured,
    categories: [
      { category: 'head', objects: 4, original_bytes: 5_900, ...unmeasured },
      { category: 'older', objects: 3, original_bytes: 3_400, ...unmeasured },
      { category: 'temporary', objects: 1, original_bytes: 50, ...unmeasured },
    ],
    inventory_at: null, inventory: null,
  };
}
function lineages(scope: StorageScope): StorageLineages {
  const row = { kind: 'deliverable' as const, format: 'rich', project_id: null, first_created_at: computed, last_created_at: computed };
  return {
    scope, computed_at: computed, order: 'total_bytes',
    items: scope === 'instance'
      ? [
        { ...row, id: 'dlv_foreign', lineage_id: 'dlv_foreign', title: null, owner_email: 'alice@example.com', revision_count: 2, head_bytes: 4_500, original_bytes: 7_500 },
        { ...row, id: 'dlv_own', lineage_id: 'dlv_own', title: 'Admin notes', owner_email: 'admin@example.com', revision_count: 1, head_bytes: 80, original_bytes: 80 },
      ]
      : [{ ...row, id: 'dlv_plan', lineage_id: 'dlv_plan', title: 'Release plan', owner_email: 'admin@example.com', revision_count: 2, head_bytes: 4_500, original_bytes: 7_500 }],
  };
}
function breakdown(scope: StorageScope, dimension: StorageDimension): StorageBreakdown {
  const rows = {
    kind: [{ key: 'deliverable', label: null, objects: 3, original_bytes: 7_700 }],
    purpose: [{ key: 'artifact_write', label: null, objects: 3, original_bytes: 900 }],
    mime: [{ key: 'application/vnd.cognis.rich+json', label: null, objects: 2, original_bytes: 7_500 }, { key: 'application/pdf', label: null, objects: 1, original_bytes: 4_000 }],
    project: [{ key: 'proj-1', label: 'Storage project', objects: 6, original_bytes: 8_600 }, { key: null, label: null, objects: 2, original_bytes: 750 }],
    owner: [{ key: 'alice@example.com', label: null, objects: 8, original_bytes: 9_350, stored_bytes: 3_072 }],
    access_age: [
      { key: '30d', label: null, objects: 2, original_bytes: 4_500 },
      { key: '90d', label: null, objects: 0, original_bytes: 0 },
      { key: '365d', label: null, objects: 0, original_bytes: 0 },
      { key: 'older', label: null, objects: 0, original_bytes: 0 },
      { key: 'never', label: null, objects: 6, original_bytes: 4_850 },
    ],
  }[dimension].map((row) => ({ stored_bytes: 0, ...row }));
  return {
    scope, computed_at: computed, dimension, rows, other: dimension === 'mime' ? { keys: 2, objects: 2, original_bytes: 2, stored_bytes: 0 } : null,
    ...(dimension === 'access_age' ? { access_tracking_started_at: '2026-12-01T08:00:00Z' } : {}),
  };
}

beforeEach(() => {
  mocks.summary.mockReset().mockImplementation(async (scope: StorageScope) => summary(scope));
  mocks.lineages.mockReset().mockImplementation(async (scope: StorageScope) => lineages(scope));
  mocks.breakdown.mockReset().mockImplementation(async (scope: StorageScope, dimension: StorageDimension) => breakdown(scope, dimension));
  mocks.growth.mockReset().mockImplementation(async (scope: StorageScope) => ({
    scope, computed_at: computed,
    days: [{ day: '2026-12-03', objects: 3, original_bytes: 1_200 }, { day: '2026-12-04', objects: 3, original_bytes: 5_050 }],
    snapshots: [],
  }));
  mocks.projects.mockReset().mockResolvedValue([{ project_id: 'proj-1', name: 'Storage project' }]);
});
afterEach(cleanup);

describe('Library storage analysis', () => {
  it('shows totals, documents, breakdowns and growth for my content', async () => {
    const onOpen = vi.fn();
    render(StorageAnalysis, { isAdmin: false, onOpen });
    expect(await screen.findByRole('group', { name: 'Original size' })).toHaveTextContent('9.1 KB');
    expect(screen.getByRole('group', { name: 'Stored size' })).toHaveTextContent('Stored size — Not measured yet');
    expect(screen.getByText('Sizes are original, before compression. Stored size is what object storage holds after compression.')).toBeInTheDocument();
    expect(screen.getByRole('group', { name: 'Older revisions' })).toHaveTextContent('3.3 KB 3 items');
    expect(screen.getByRole('group', { name: 'Temporary uploads' })).toHaveTextContent('50 B 1 item');
    expect(screen.getByRole('group', { name: 'Compression ratio' })).toHaveTextContent('Compression ratio — Not measured yet');
    expect(screen.queryByRole('radio', { name: 'Instance' })).toBeNull();
    const biggest = await screen.findByRole('table', { name: 'Biggest documents' });
    expect(within(biggest).queryByRole('columnheader', { name: 'Owner' })).toBeNull();
    await fireEvent.click(within(biggest).getByRole('button', { name: 'Release plan' }));
    expect(onOpen).toHaveBeenCalledWith('deliverable', 'dlv_plan');
    expect(within(await screen.findByRole('list', { name: 'By project' })).getByText('Storage project')).toBeInTheDocument();
    expect(within(screen.getByRole('list', { name: 'By project' })).getByText('No project')).toBeInTheDocument();
    const types = within(screen.getByRole('list', { name: 'By file type' }));
    expect(types.getByText('Rich document')).toBeInTheDocument();
    expect(types.getByText('PDF')).toBeInTheDocument();
    expect(types.getByText('Other (2)')).toBeInTheDocument();
    expect(screen.queryByRole('list', { name: 'By owner' })).toBeNull();
    expect(await screen.findByRole('button', { name: /Dec 4, 2026.*4\.9 KB/ })).toBeInTheDocument();
    const opened = within(screen.getByRole('list', { name: 'By last opened' }));
    expect(opened.getByText('Opened in the last 30 days').parentElement).toHaveTextContent('4.4 KB');
    expect(opened.getByText('Not opened since tracking began').parentElement).toHaveTextContent('4.7 KB');
    expect(screen.getByText(/Opening is recorded since/)).toBeInTheDocument();
    expect(mocks.breakdown.mock.calls.map(([, dimension]) => dimension).sort()).toEqual(['access_age', 'kind', 'mime', 'project', 'purpose']);
    expect(mocks.summary).toHaveBeenCalledWith('mine');
  });

  it('charts the five largest rows of a breakdown and sums the rest, with the full list on request', async () => {
    mocks.breakdown.mockImplementation(async (scope: StorageScope, dimension: StorageDimension) => dimension !== 'project'
      ? breakdown(scope, dimension)
      : {
        scope, computed_at: computed, dimension, other: null,
        rows: [7, 6, 5, 4, 3, 2, 1].map((size) => ({ key: `proj-${size}`, label: `Project ${size}`, objects: 1, original_bytes: size * 1_024, stored_bytes: 0 })),
      });
    render(StorageAnalysis, { isAdmin: false, onOpen: vi.fn() });
    const legend = within(await screen.findByRole('list', { name: 'By project' }));
    expect(legend.getAllByRole('listitem').map((item) => item.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
      'Project 7 7.0 KB 25%', 'Project 6 6.0 KB 21%', 'Project 5 5.0 KB 18%', 'Project 4 4.0 KB 14%', 'Project 3 3.0 KB 11%', 'Other (2) 3.0 KB 11%',
    ]);
    expect(screen.getByRole('img', { name: /^By project: / })).toBeInTheDocument();
    expect(screen.queryByRole('list', { name: 'By project, full list' })).toBeNull();
    await fireEvent.click(within(screen.getByRole('region', { name: 'By project' })).getByRole('button', { name: 'Show full list' }));
    const full = within(await screen.findByRole('list', { name: 'By project, full list' }));
    expect(full.getByText('Project 1')).toBeInTheDocument();
    expect(full.getAllByRole('listitem')).toHaveLength(7);
  });

  it('shows the measured compression ratio, its coverage and stored bytes per inventory day', async () => {
    // 9,000 of 9,350 original bytes measured, stored as 3,000: ratio 3, coverage 96.3 %.
    mocks.summary.mockImplementation(async (scope: StorageScope) => ({
      ...summary(scope), stored_bytes: 3_000, measured_objects: 7, measured_original_bytes: 9_000, inventory_at: computed,
    }));
    mocks.growth.mockImplementation(async (scope: StorageScope) => ({
      scope, computed_at: computed, days: [],
      snapshots: [
        { day: '2026-12-03', objects: 7, original_bytes: 8_000, stored_bytes: 2_048, measured_objects: 7, measured_original_bytes: 8_000 },
        { day: '2026-12-04', objects: 8, original_bytes: 9_350, stored_bytes: 3_000, measured_objects: 7, measured_original_bytes: 9_000 },
      ],
    }));
    render(StorageAnalysis, { isAdmin: false, onOpen: vi.fn() });
    const ratio = await screen.findByRole('group', { name: 'Compression ratio' });
    // 9,000 - 3,000 = 6,000 bytes saved, shown as 5.9 KB.
    await waitFor(() => expect(ratio).toHaveTextContent('Compression ratio 3× 5.9 KB saved'));
    expect(screen.getByRole('group', { name: 'Stored size' })).toHaveTextContent('Stored size 2.9 KB 96.3% measured');
    expect(await screen.findByRole('button', { name: /Dec 3, 2026.*2\.0 KB/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Dec 4, 2026.*2\.9 KB/ })).toBeInTheDocument();
    expect(screen.queryByRole('list', { name: 'Object storage' })).toBeNull();
  });

  it('says when nothing has been measured or inventoried yet', async () => {
    render(StorageAnalysis, { isAdmin: true, onOpen: vi.fn() });
    await fireEvent.click(await screen.findByRole('radio', { name: 'Instance' }));
    expect(await screen.findByText('The daily storage inventory has not run yet.')).toBeInTheDocument();
    expect(screen.getByText('No inventory in this period yet')).toBeInTheDocument();
  });

  it('reports orphaned and missing objects to an admin, without deleting anything', async () => {
    mocks.summary.mockImplementation(async (scope: StorageScope) => ({
      ...summary(scope), stored_bytes: 9_350, measured_objects: 8, measured_original_bytes: 9_350, inventory_at: computed,
      inventory: scope === 'instance' ? {
        day: '2026-12-04', computed_at: computed, other_objects: 12, other_bytes: 4_096,
        orphan_objects: 2, orphan_bytes: 1_024, missing_objects: 3, missing_original_bytes: 2_048,
      } : null,
    }));
    render(StorageAnalysis, { isAdmin: true, onOpen: vi.fn() });
    await fireEvent.click(await screen.findByRole('radio', { name: 'Instance' }));
    const report = await screen.findByRole('region', { name: 'Object storage' });
    expect(report).toHaveTextContent('Orphaned objects1.0 KB · 2 items');
    expect(report).toHaveTextContent('Missing objects3 items · 2.0 KB original');
    expect(report).toHaveTextContent('Other files4.0 KB · 12 items');
    expect(report).toHaveTextContent('Reported only; nothing is deleted.');
    expect(screen.getByRole('group', { name: 'Compression ratio' })).toHaveTextContent('1× 0 B saved');
    expect(screen.getByRole('group', { name: 'Stored size' })).toHaveTextContent('9.1 KB After compression');
  });

  it('lets an admin see owners and sizes of the instance without other people\'s titles', async () => {
    const onOpen = vi.fn();
    render(StorageAnalysis, { isAdmin: true, onOpen });
    await fireEvent.click(await screen.findByRole('radio', { name: 'Instance' }));
    await waitFor(() => expect(mocks.summary).toHaveBeenLastCalledWith('instance'));
    const biggest = await screen.findByRole('table', { name: 'Biggest documents' });
    expect(within(biggest).getByRole('columnheader', { name: 'Owner' })).toBeInTheDocument();
    const foreign = within(biggest).getByText('alice@example.com').closest('tr')!;
    expect(within(foreign).getByText('Title not shown')).toBeInTheDocument();
    expect(within(foreign).queryByRole('button')).toBeNull();
    await fireEvent.click(within(biggest).getByRole('button', { name: 'Admin notes' }));
    expect(onOpen).toHaveBeenCalledWith('deliverable', 'dlv_own');
    const owners = within(await screen.findByRole('list', { name: 'By owner' }));
    expect(owners.getByText('alice@example.com').parentElement).toHaveTextContent('9.1 KB original · 3.0 KB stored');
  });

  it('reflows owner, revisions and latest size under the title on a narrow screen', async () => {
    vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({
      matches: true, media: '', onchange: null, addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    }));
    try {
      render(StorageAnalysis, { isAdmin: true, onOpen: vi.fn() });
      await fireEvent.click(await screen.findByRole('radio', { name: 'Instance' }));
      const biggest = await screen.findByRole('table', { name: 'Biggest documents' });
      await waitFor(() => expect(within(biggest).getAllByRole('columnheader').map((cell) => cell.textContent?.trim())).toEqual(['Document', 'All revisions']));
      const foreign = within(biggest).getByText('alice@example.com').closest('tr')!;
      expect(foreign).toHaveTextContent('Rich document · 2 revisions · latest 4.4 KB');
      expect(within(foreign).getByText('Title not shown')).toBeInTheDocument();
      expect(foreign).toHaveTextContent('7.3 KB');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('analyses a chosen project, or the current one inside a project', async () => {
    render(StorageAnalysis, { isAdmin: false, onOpen: vi.fn() });
    await fireEvent.click(await screen.findByRole('radio', { name: 'Project' }));
    await waitFor(() => expect(mocks.summary).toHaveBeenLastCalledWith('project:proj-1'));
    expect(screen.getByRole('combobox', { name: 'Project' })).toHaveValue('proj-1');
    cleanup();
    mocks.summary.mockClear();
    render(StorageAnalysis, { projectId: 'proj-9', isAdmin: false, onOpen: vi.fn() });
    expect(await screen.findByRole('radio', { name: 'This project' })).toBeChecked();
    await waitFor(() => expect(mocks.summary).toHaveBeenCalledWith('project:proj-9'));
  });

  it('names a failed section, stops announcing it as loading and retries it', async () => {
    mocks.lineages.mockRejectedValueOnce(new Error('Network unavailable'));
    render(StorageAnalysis, { isAdmin: false, onOpen: vi.fn() });
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Could not load biggest documents');
    const biggest = screen.getByRole('region', { name: 'Biggest documents' });
    expect(within(biggest).getByText('Unavailable')).toBeInTheDocument();
    expect(within(biggest).queryByRole('status')).toBeNull();
    await fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('table', { name: 'Biggest documents' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says projects are loading, not missing, while the list loads', async () => {
    let resolve: (value: unknown) => void = () => {};
    mocks.projects.mockReturnValueOnce(new Promise((done) => { resolve = done; }));
    render(StorageAnalysis, { isAdmin: false, onOpen: vi.fn() });
    await fireEvent.click(await screen.findByRole('radio', { name: 'Project' }));
    expect(await screen.findByText('Loading projects…')).toBeInTheDocument();
    expect(screen.queryByText('No projects')).toBeNull();
    resolve([]);
    expect(await screen.findByText('No projects')).toBeInTheDocument();
  });

  it('retries loading the project list', async () => {
    mocks.projects.mockRejectedValueOnce(new Error('Network unavailable'));
    render(StorageAnalysis, { isAdmin: false, onOpen: vi.fn() });
    await fireEvent.click(await screen.findByRole('radio', { name: 'Project' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Projects could not be loaded.');
    await fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('combobox', { name: 'Project' })).toHaveValue('proj-1');
    await waitFor(() => expect(mocks.summary).toHaveBeenLastCalledWith('project:proj-1'));
  });
});

describe('Library storage strip', () => {
  it('summarises the scope and opens the analysis', async () => {
    const onOpen = vi.fn();
    render(StorageStrip, { scope: 'project:proj-1', onOpen });
    const total = await screen.findByRole('button', { name: 'Original size: 9.1 KB, 8 items' });
    expect(screen.getByRole('button', { name: 'Older revisions: 3.3 KB, 3 items' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Temporary uploads: 50 B, 1 item' })).toBeInTheDocument();
    expect(mocks.summary).toHaveBeenCalledWith('project:proj-1');
    await fireEvent.click(total);
    expect(onOpen).toHaveBeenCalledOnce();
  });

  it('reports a failure with a retry', async () => {
    mocks.summary.mockRejectedValueOnce(new Error('Network unavailable'));
    render(StorageStrip, { scope: 'mine', onOpen: vi.fn() });
    const alert = await screen.findByRole('alert');
    await fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('button', { name: 'Original size: 9.1 KB, 8 items' })).toBeInTheDocument();
  });
});
