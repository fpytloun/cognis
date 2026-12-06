import { expect, type Locator, type Page } from '@playwright/test';
import type { LibraryItem } from '../src/lib/library';
import { installTaskCockpitFixture } from './task-cockpit-fixture';

/**
 * The reader's floating toolbar keeps Edit, favourites, Share link, Download and Show details in its ⋯ menu at
 * every width. Opens that menu (when it is closed) and returns the item with this name.
 */
export async function menuItem(scope: Locator | Page, name: string | RegExp): Promise<Locator> {
  const more = scope.getByLabel(/^More (document )?actions$/).first();
  const open = await more.evaluate(node => (node.closest('details') as HTMLDetailsElement | null)?.open ?? false);
  if (!open) await more.click();
  return scope.getByRole('button', { name, exact: typeof name === 'string' });
}

/** The sharing dialog opens on "Share with people" when the document supports it; link controls live on "Public links". */
export async function openPublicLinks(page: Page): Promise<Locator> {
  const dialog = page.getByRole('dialog', { name: 'Share document', exact: true });
  await dialog.waitFor();
  const links = dialog.getByRole('tab', { name: 'Public links', exact: true });
  // Without people sharing the dialog has only link controls and no tabs.
  if (await links.count() && await links.getAttribute('aria-selected') !== 'true') await links.click();
  return dialog;
}

/** Details open collapsed at every width: opens the panel from the toolbar toggle, or the ⋯ menu where there is none. */
export async function showDetails(page: Page, toolbar: Locator): Promise<void> {
  if (await page.getByRole('complementary', { name: 'Document details' }).isVisible()) return;
  const toggle = toolbar.getByTestId('document-details-toggle');
  if (await toggle.isVisible()) await toggle.click();
  else await (await menuItem(toolbar, 'Show details')).click();
}

const OWNER = 'owner@cognis.test';
function document(id: string, title: string, project: string | null, conversation: string | null, revision = 1): LibraryItem {
  return {
    id, title, kind: 'deliverable', format: 'markdown', owner_email: OWNER,
    agent_id: 'agent-stage39', agent_name: 'LaForge', agent_avatar_url: null,
    project_avatar_url: null, project_icon: project === 'cognis' ? 'cognis' : project === 'home' ? 'house' : null, project_color: project ? '#5b7fd1' : null,
    sharing: project === 'cognis' ? ['project'] : [],
    project_id: project, project_name: project ? ({ cognis: 'Cognis', home: 'House renovation', museum: 'Museum demo' }[project] ?? project) : null,
    conversation_id: conversation, conversation_title: conversation,
    task_id: null, task_title: null, lineage_id: id, revision,
    created_at: '2026-10-13T14:30:00Z', updated_at: '2026-10-17T06:20:00Z',
    size_bytes: 4200, status: 'delivered', origin: 'agent', is_readonly: false, can_trash: true,
  };
}
export const libraryCatalog: LibraryItem[] = [
  document('dlv_release_review', 'Release readiness review — October', 'cognis', 'Release planning', 3),
  document('dlv_library_design', 'Library: a home for finished work', 'cognis', 'Product design', 2),
  document('dlv_access_review', 'Content access and sharing security review', 'cognis', 'Release planning'),
  { ...document('dlv_station_health', 'Exhibit health · Weekly demonstration report', 'museum', 'Exhibit reliability'), agent_name: 'Riker' },
  { ...document('dlv_renovation', 'Kitchen renovation — materials and budget', 'home', 'Kitchen renovation'), agent_name: 'Riker' },
  // A real-shaped ID: the Rich viewer mounts the audio control only for `dlv_` + 32 hex characters.
  document('dlv_5e5ea4c4c0a14b1d9a6d4a2b5c3e7f10', 'Research notes: local inference options', null, null),
  { ...document('dlv_shared_report', 'Exhibit maintenance — September summary', 'museum', 'Demonstration review'), owner_email: 'colleague@cognis.test', is_readonly: true, can_trash: false },
  { ...document('att_floor_plan', 'Ground floor — architectural plan.pdf', 'home', 'Kitchen renovation'), kind: 'artifact', format: 'application/pdf', origin: 'user', agent_name: null, size_bytes: 284000 },
  { ...document('att_requirements', 'Library requirements and acceptance notes.txt', 'cognis', 'Product design'), kind: 'artifact', format: 'text/plain', origin: 'user', agent_name: null, size_bytes: 1800 },
  { ...document('art_budget', 'Kitchen materials — cost breakdown.csv', 'home', 'Kitchen renovation'), kind: 'artifact', format: 'text/csv', size_bytes: 8200 },
  { ...document('art_report', 'Release validation results.json', 'cognis', 'Release planning'), kind: 'artifact', format: 'application/json', size_bytes: 12300 },
  { ...document('att_photo', 'Gallery wall — site photo.png', 'museum', 'Exhibit reliability'), kind: 'artifact', format: 'image/png', origin: 'other', agent_name: null, size_bytes: 91000, sharing: ['link'] },
  { ...document('att_broken_photo', 'Corrupt scan.jpg', null, null), kind: 'artifact', format: 'image/jpeg', origin: 'other', agent_name: null, size_bytes: 4000 },
  { ...document('att_archive', 'Exhibit exports — all stations.zip', 'museum', 'Exhibit reliability'), kind: 'artifact', format: 'application/zip', size_bytes: 3_400_000 },
  { ...document('att_unknown', 'Controller dump.bin', null, null), kind: 'artifact', format: 'application/octet-stream', size_bytes: 900 },
];

/** Mirrors the server's conversation folders: a schedule or same-title task folds its runs. */
function folderOf(item: LibraryItem & { schedule_id?: string }): { id: string; kind: 'conversation' | 'schedule' | 'title' | null } {
  if (item.schedule_id) return { id: `schedule:${item.schedule_id}`, kind: 'schedule' };
  if (item.task_id) return { id: `title:${item.project_id ?? ''}:${item.task_title}`, kind: 'title' };
  const id = item.source_id ?? item.conversation_id ?? '';
  return { id, kind: id ? 'conversation' : null };
}

/** Storage analysis over the catalog: every item is the head of its own document. */
function storageFixture(section: string, params: URLSearchParams, catalog: LibraryItem[]) {
  const scope = params.get('scope') ?? 'mine';
  const computed_at = '2026-10-17T06:20:00Z';
  const owned = catalog.filter((item) => scope === 'instance' || item.owner_email === OWNER);
  const bytes = owned.reduce((sum, item) => sum + item.size_bytes, 0);
  if (section === 'summary') {
    return { scope, computed_at, objects: owned.length + 3, original_bytes: bytes + 912_000, categories: [
      { category: 'head', objects: owned.length, original_bytes: bytes },
      { category: 'older', objects: 2, original_bytes: 900_000 },
      { category: 'temporary', objects: 1, original_bytes: 12_000 },
    ] };
  }
  if (section === 'breakdown') {
    const dimension = params.get('dimension') ?? 'kind';
    const mime = (item: LibraryItem) => item.kind === 'artifact' ? item.format : 'text/markdown';
    const key = (item: LibraryItem) => ({ kind: item.kind, mime: mime(item), project: item.project_id, owner: item.owner_email, purpose: item.kind === 'deliverable' ? null : 'artifact_write' } as Record<string, string | null>)[dimension];
    const rows = new Map<string | null, { key: string | null; label: string | null; objects: number; original_bytes: number }>();
    for (const item of owned) {
      const row = rows.get(key(item)) ?? { key: key(item), label: dimension === 'project' ? item.project_name : null, objects: 0, original_bytes: 0 };
      row.objects += 1;
      row.original_bytes += item.size_bytes;
      rows.set(row.key, row);
    }
    return { scope, computed_at, dimension, rows: [...rows.values()].sort((a, b) => b.original_bytes - a.original_bytes), other: null };
  }
  if (section === 'lineages') {
    const order = params.get('order') ?? 'total_bytes';
    const items = owned
      .filter((item) => order === 'total_bytes' || item.revision > 1)
      .map((item) => ({ kind: item.kind, id: item.id, lineage_id: item.lineage_id ?? item.id,
        title: scope === 'instance' && item.owner_email !== OWNER ? null : item.title, format: item.format,
        owner_email: item.owner_email, project_id: item.project_id, revision_count: item.revision,
        head_bytes: item.size_bytes, original_bytes: item.size_bytes * item.revision,
        first_created_at: item.created_at, last_created_at: item.updated_at }))
      .sort((a, b) => order === 'total_bytes' ? b.original_bytes - a.original_bytes : b.revision_count - a.revision_count);
    return { scope, computed_at, order, items: items.slice(0, Number(params.get('limit') ?? 10)) };
  }
  const days = Number(params.get('days') ?? 30);
  return { scope, computed_at, days: Array.from({ length: days }, (_, index) => {
    const day = new Date(Date.UTC(2026, 9, 17 - (days - 1 - index)));
    return { day: day.toISOString().slice(0, 10), objects: index % 3, original_bytes: (index % 3) * 150_000 };
  }) };
}

export async function installLibraryRoutes(page: Page, catalog = libraryCatalog) {
  const favorites = new Set<string>();
  const key = (item: LibraryItem) => `${item.kind}:${item.lineage_id || item.id}`;
  const metadata = (item: LibraryItem) => ({ ...item, is_favorite: favorites.has(key(item)) });
  await page.route('**/api/v1/library/**', async (route) => {
    const url = new URL(route.request().url());
    const params = url.searchParams;
    const storage = url.pathname.match(/\/library\/storage\/(summary|breakdown|lineages|growth)$/);
    if (storage) return route.fulfill({ json: storageFixture(storage[1], params, catalog) });
    const content = url.pathname.match(/\/deliverables\/([^/]+)\/content$/);
    const exact = url.pathname.match(/\/items\/(deliverable|artifact)\/([^/]+)$/);
    const favorite = url.pathname.match(/\/items\/(deliverable|artifact)\/([^/]+)\/favorite$/);
    if (favorite) {
      const item = catalog.find(row => row.kind === favorite[1] && row.id === favorite[2]);
      if (!item) return route.fulfill({ status: 404, json: { detail: 'Item unavailable' } });
      if (route.request().postDataJSON().favorite) favorites.add(key(item));
      else favorites.delete(key(item));
      return route.fulfill({ json: metadata(item) });
    }
    if (url.pathname.endsWith('/sharing')) {
      const id = url.pathname.split('/').at(-2);
      const item = catalog.find(row => row.id === id);
      return route.fulfill({ json: {
        owner_agent_id: item?.agent_id ?? null, project_id: item?.project_id ?? null,
        agents: item?.agent_id ? [{ agent_id: item.agent_id, name: item.agent_name || 'Agent', inherited: true, explicit: false }] : [],
      } });
    }
    if (content) {
      const row = catalog.find((item) => item.id === content[1]);
      return route.fulfill({ json: { deliverable_id: row?.id, title: row?.title, format: 'markdown', status: 'delivered',
        lineage_id: row?.lineage_id, revision: row?.revision, version: 1,
        latest_deliverable_id: row?.id, latest_revision: row?.revision, revision_count: row?.revision, is_latest: true,
        content: '# Release readiness\n\nThe October release is ready for final acceptance. The review covers content ownership, revision history, and shared project access.\n\n## Validation\n\n- Content access checks passed.\n- Revision history is linear and stable.\n- Shared documents retain their privacy boundaries.\n\n## Next steps\n\nComplete human evaluation of the Library on desktop and mobile before release.' } });
    }
    if (exact) {
      const row = catalog.find((item) => item.id === exact[2]);
      return row ? route.fulfill({ json: metadata(row) }) : route.fulfill({ status: 404, json: { detail: 'Item unavailable' } });
    }
    let items = catalog.filter((item) => item.kind === (params.get('kind') ?? 'deliverable'));
    if (params.get('favorites') === 'true') items = items.filter(item => favorites.has(key(item)));
    if (params.has('source_id')) items = items.filter((item) => (item.source_id ?? (item.task_id ? `task:${item.task_id}` : item.conversation_id) ?? '') === params.get('source_id'));
    for (const field of ['project_id', 'conversation_id', 'agent_id', 'format'] as const) {
      if (params.has(field)) items = items.filter((item) => (item[field] ?? '') === params.get(field));
    }
    if (params.get('origin') && params.get('origin') !== 'all') items = items.filter((item) => item.origin === params.get('origin'));
    if (params.get('ownership') === 'mine') items = items.filter((item) => item.owner_email === OWNER);
    if (params.get('ownership') === 'shared') items = items.filter((item) => item.owner_email !== OWNER);
    if (params.get('q')) items = items.filter((item) => item.title?.toLowerCase().includes(params.get('q')!.toLowerCase()));
    if (params.has('group_id')) items = items.filter((item) => folderOf(item).id === params.get('group_id'));
    if (url.pathname.endsWith('/groups')) {
      const by = params.get('group_by') ?? 'project';
      type Folder = { id: string; label: string; count: number; kind?: string | null; runs?: number; at?: string; sources?: Set<string> };
      const groups = new Map<string, Folder>();
      for (const item of items) {
        const folder = folderOf(item);
        const id = by === 'conversation' ? folder.id : by === 'run' ? item.source_id ?? '' : by === 'format' ? item.format : item[`${by}_id` as 'project_id' | 'agent_id'] ?? '';
        const label = by === 'format' ? item.format : by === 'project' ? item.project_name : by === 'agent' ? item.agent_name
          : by === 'conversation' && folder.kind !== 'conversation' ? item.task_title : item.source_title ?? (item.task_title ? `Task: ${item.task_title}` : item.conversation_title);
        const at = by === 'run' ? item.run_at ?? item.updated_at : item.updated_at;
        const group = groups.get(id) ?? { id, label: label ?? `No ${by}`, count: 0, at, sources: new Set<string>(), ...(by === 'conversation' ? { kind: folder.kind } : {}) };
        group.count++;
        group.sources!.add(item.source_id ?? '');
        if (at > group.at!) group.at = at;
        groups.set(id, group);
      }
      const sorted = [...groups.values()].map(({ sources, ...group }) => by === 'conversation' ? { ...group, runs: sources!.size } : group)
        .sort((a, b) => b.at!.localeCompare(a.at!));
      const start = Number(params.get('cursor') ?? 0);
      const size = Number(params.get('limit') ?? 100);
      return route.fulfill({ json: { groups: sorted.slice(start, start + size), next_cursor: sorted.length > start + size ? String(start + size) : null } });
    }
    const offset = Number(params.get('cursor') ?? 0);
    const limit = Number(params.get('limit') ?? 4);
    return route.fulfill({ json: { items: items.slice(offset, offset + limit).map(metadata), next_cursor: items.length > offset + limit ? String(offset + limit) : null } });
  });
  await page.route('**/api/v1/deliverables/*/revisions', (route) => {
    const id = new URL(route.request().url()).pathname.split('/').at(-2);
    const row = catalog.find((item) => item.id === id);
    return route.fulfill({ json: { lineage_id: id, latest_deliverable_id: id, revisions: [{ deliverable_id: id, title: row?.title, revision: row?.revision ?? 1, format: 'markdown', status: 'delivered', is_latest: true }] } });
  });
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAFElEQVR4nGP8z8Dwn4EIwESMolGFlCkEAGQ8Af+mPIyFAAAAAElFTkSuQmCC', 'base64');
  await page.route('**/api/v1/artifacts/*/bytes**', (route) => route.request().url().includes('att_photo')
    ? route.fulfill({ status: 200, contentType: 'image/png', body: png })
    : route.fulfill({ status: 404, json: { detail: 'Artifact not found' } }));
  await page.route('**/api/v1/artifacts/*/signed-url**', (route) => route.fulfill({ json: { url: 'data:text/plain,Library%20requirements%20and%20acceptance%20notes', expires_at: null } }));
  await page.route('**/api/v1/artifacts/*/revisions', (route) => {
    const id = new URL(route.request().url()).pathname.split('/').at(-2);
    return route.fulfill({ json: { lineage_id: id, latest_artifact_id: id, latest_revision: 1, revisions: [{ artifact_id: id, revision: 1, is_latest: true }] } });
  });
  await page.route('**/api/v1/artifacts/*/text-preview', (route) => route.fulfill({ json: { content: 'Library requirements\n\nKeep finished work easy to find.\nDistinguish user uploads from agent outputs.\nPreserve revision history and source permissions.', truncated: false } }));
}

export async function installLibraryFixture(page: Page) {
  await installTaskCockpitFixture(page);
  await page.route('**/api/auth/me', (route) => route.fulfill({ json: { email: OWNER, name: 'Filip', role: 'user' } }));
  await page.routeWebSocket('**/api/ws', (socket) => {
    socket.send(JSON.stringify({ type: 'authenticated' }));
    socket.onMessage((message) => { if (JSON.parse(String(message)).type === 'ping') socket.send(JSON.stringify({ type: 'pong' })); });
  });
  await installLibraryRoutes(page);
}

export const viewLabels = {
  none: 'List',
  project: 'By project',
  conversation: 'By conversation / task',
  project_conversation: 'Project / conversation / task tree',
} as const;

/** Picks a Library view mode from the toolbar view menu. */
export async function chooseView(page: Page, mode: keyof typeof viewLabels) {
  await page.getByTestId('library-view-menu').click();
  await page.getByRole('menuitemradio', { name: viewLabels[mode] }).click();
}

export async function expectView(page: Page, mode: keyof typeof viewLabels) {
  await expect(page.getByTestId('library-view-menu')).toHaveAttribute('aria-label', `View: ${viewLabels[mode]}`);
}
