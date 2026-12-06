import { expect, test, type Page } from '@playwright/test';
import type { LibraryItem, TrashEntry } from '../src/lib/library';
import { installLibraryFixture, installLibraryRoutes, libraryCatalog } from './library-fixture';

const shots = '/tmp/library-trash-shots';
const OWNER = 'owner@cognis.test';
const itemId = (url: string) => { const parts = new URL(url).pathname.split('/'); return parts[parts.length - 2]; };
const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

/** A server-shaped Trash: the floor plan is in use, everything else moves to Trash and back. */
async function installTrash(page: Page): Promise<void> {
  const catalog: LibraryItem[] = libraryCatalog.map((item) => ({ ...item }));
  await installLibraryRoutes(page, catalog);
  const trashed = new Map<string, { item: LibraryItem; entry: TrashEntry }>();
  const impact = (item: LibraryItem) => ({
    kind: item.kind, ref: item.id, scope: 'document', lineage_id: item.id, title: item.title,
    items: [{ kind: item.kind, id: item.id, lineage_id: item.id, revision: 1, original_bytes: item.size_bytes ?? 0 }],
    original_bytes: item.size_bytes ?? 0, stored_bytes: null,
    in_use: item.id === 'att_floor_plan' ? [
      { target_id: item.id, user_kind: 'document', ref_kind: 'media', blocking: true, user_id: 'dlv_station_health', title: 'Exhibit health · Weekly demonstration report', owner_email: OWNER },
      { target_id: item.id, user_kind: 'document', ref_kind: 'media', blocking: true, owner_email: 'colleague@cognis.test' },
    ] : [],
    links: [], exclusive_dependencies: [], dependency_links: [], impact_digest: `digest-${item.id}`,
  });
  await page.route('**/api/v1/library/items/*/*/deletion-impact**', (route) => {
    const id = itemId(route.request().url());
    const item = catalog.find((row) => row.id === id);
    return item ? route.fulfill({ json: impact(item) }) : route.fulfill({ status: 404, json: { detail: { code: 'not_found', message: 'Not found' } } });
  });
  await page.route('**/api/v1/library/items/*/*/trash', (route) => {
    const id = itemId(route.request().url());
    const index = catalog.findIndex((row) => row.id === id);
    const item = catalog[index];
    expect(route.request().postDataJSON()).toEqual({ scope: 'document', include_exclusive_dependencies: false, impact_digest: `digest-${id}` });
    const entry: TrashEntry = {
      trash_id: `trash_${id}`, kind: item.kind, lineage_id: item.id, scope: 'document', owner_email: OWNER, project_id: item.project_id,
      title: item.title, item_count: 1, original_bytes: item.size_bytes ?? 0, stored_bytes: null, actor_kind: 'person', actor_email: OWNER,
      actor_agent_id: null, rule_id: null, chat_attachments_allowed: false, state: 'trashed', trashed_at: '2026-12-05T10:00:00Z',
      purge_after: '2099-12-12T10:00:00Z', restored_at: null, purged_at: null,
    };
    catalog.splice(index, 1);
    trashed.set(entry.trash_id, { item, entry });
    return route.fulfill({ status: 201, json: { entry, items: impact(item).items } });
  });
  await page.route('**/api/v1/library/trash**', (route) => {
    const path = new URL(route.request().url()).pathname;
    const restore = path.match(/\/trash\/([^/]+)\/restore$/);
    if (restore) {
      const found = trashed.get(restore[1])!;
      trashed.delete(restore[1]);
      catalog.unshift(found.item);
      return route.fulfill({ json: { entry: { ...found.entry, state: 'restored' }, items: [], head_id: found.item.id } });
    }
    return route.fulfill({ json: { entries: [...trashed.values()].map((row) => row.entry), next_cursor: null } });
  });
}

test('delete is refused while in use, then a delete goes to Trash and comes back', async ({ page }, info) => {
  await installLibraryFixture(page);
  await installTrash(page);
  await page.goto('/library?lib_kind=artifact&lib_group=none&lib_view=1');

  const plan = page.getByTestId('resource-row').filter({ hasText: 'Ground floor — architectural plan.pdf' });
  await plan.getByRole('button', { name: 'Delete Ground floor — architectural plan.pdf' }).click({ timeout: 30_000 });
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByRole('heading', { name: 'Ground floor — architectural plan.pdf is in use' })).toBeVisible();
  await expect(dialog.getByRole('link', { name: 'Exhibit health · Weekly demonstration report' })).toHaveAttribute('href', '/library/deliverable/dlv_station_health');
  await expect(dialog.getByTestId('delete-in-use')).toContainText('of colleague@cognis.test');
  await expect(dialog.getByRole('button', { name: 'Move to Trash' })).toHaveCount(0);
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-in-use.png` });
  await dialog.getByRole('button', { name: 'Close' }).click();

  const csv = page.getByTestId('resource-row').filter({ hasText: 'Kitchen materials — cost breakdown.csv' });
  await csv.getByRole('button', { name: 'Delete Kitchen materials — cost breakdown.csv' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Move to Trash' }).click();
  await expect(page.getByText(/Kitchen materials — cost breakdown\.csv is in Trash until/)).toBeVisible();
  await expect(csv).toHaveCount(0);

  await page.getByRole('tab', { name: 'Trash' }).click();
  await expect(page).toHaveURL(/lib_tab=trash/);
  const trash = page.getByTestId('trash-view');
  const row = trash.getByRole('row').filter({ hasText: 'Kitchen materials — cost breakdown.csv' });
  await expect(row).toContainText('You');
  await expect(row.getByRole('button', { name: 'Delete now' })).toBeVisible();
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-trash.png`, fullPage: true });
  await row.getByRole('button', { name: 'Restore' }).click();
  await expect(trash.getByText('Trash is empty')).toBeVisible();

  await page.getByRole('tab', { name: 'Files' }).click();
  await expect(page.getByTestId('resource-row').filter({ hasText: 'Kitchen materials — cost breakdown.csv' })).toBeVisible();
});

test('opening trashed content shows the restore deadline and restores it', async ({ page }) => {
  await installLibraryFixture(page);
  let inTrash = true;
  await page.route('**/api/v1/library/items/deliverable/dlv_release_review', (route) => inTrash
    ? route.fulfill({ status: 404, json: { detail: { code: 'in_trash', message: 'dlv_release_review is in Trash.', details: { purge_after: '2099-12-12T10:00:00Z', trash_id: 'trash_1' } } } })
    : route.fallback());
  await page.route('**/api/v1/library/trash/trash_1/restore', (route) => {
    inTrash = false;
    return route.fulfill({ json: { entry: {}, items: [], head_id: 'dlv_release_review' } });
  });
  await page.goto('/library/deliverable/dlv_release_review');
  const notice = page.getByTestId('resource-in-trash');
  await expect(notice).toContainText('It can be restored until', { timeout: 30_000 });
  await expect(notice).toContainText('In Trash');
  await notice.getByRole('button', { name: 'Restore' }).click();
  await expect(notice).toHaveCount(0);
  await expect(page.getByTestId('resource-reader')).toBeVisible();
});
