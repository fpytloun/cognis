import { expect, test } from '@playwright/test';
import type { LibraryItem } from '../src/lib/library';
import { longReport } from './fixtures/rich-pages-fixtures';

const OWNER = 'owner@cognis.test';
function item(id: string, kind: 'deliverable' | 'artifact', title: string, extra: Partial<LibraryItem> = {}): LibraryItem {
  return {
    id, title, kind, format: kind === 'deliverable' ? 'markdown' : 'text/plain', owner_email: OWNER,
    agent_id: 'agent-1', agent_name: 'Riker', project_id: null, project_name: null,
    conversation_id: null, conversation_title: null, task_id: null, task_title: null,
    lineage_id: id, revision: 1, created_at: '2026-11-27T08:00:00Z', updated_at: '2026-11-27T08:00:00Z',
    size_bytes: 400, status: 'buffered', origin: 'agent', is_readonly: false, ...extra,
  };
}
const items = [
  item('dlv_kava', 'deliverable', 'Káva', { icon: { kind: 'name', name: 'activity', alt: 'Coffee' } }),
  item('dlv_kava2', 'deliverable', 'Káva', { revision: 2, icon: { kind: 'name', name: 'activity', alt: 'Coffee' } }),
  item('dlv_paged', 'deliverable', 'Long paged report', { format: 'rich' }),
  item('art_notes', 'artifact', 'Notes'),
];

const pageErrors: string[] = [];
test.beforeEach(async ({ page }) => {
  pageErrors.length = 0;
  page.on('pageerror', (error) => pageErrors.push(error.stack ?? error.message));
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url());
    const exact = url.pathname.match(/\/library\/items\/(deliverable|artifact)\/([^/]+)$/);
    // Empty shapes for every collection a document viewer lists (runs, comments, details).
    let body: unknown = { items: [], threads: [], data: [], media: [], can_act: false, can_inspect: false };
    if (url.pathname.endsWith('/auth/me')) body = { email: OWNER, role: 'user' };
    else if (exact) body = items.find((row) => row.id === exact[2]);
    else if (url.pathname.endsWith('/content') && url.pathname.includes('/library/') && url.pathname.includes('dlv_paged')) {
      body = { deliverable_id: 'dlv_paged', title: 'Long paged report', format: 'rich', status: 'buffered', lineage_id: 'dlv_paged',
        revision: 1, latest_deliverable_id: 'dlv_paged', latest_revision: 1, revision_count: 1, is_latest: true,
        content: 'Long paged report', rich_payload: { version: 1, ...longReport } };
    } else if (url.pathname.endsWith('/content') && url.pathname.includes('/library/')) {
      body = { deliverable_id: 'dlv_kava', title: 'Káva', format: 'markdown', status: 'buffered', lineage_id: 'dlv_kava',
        revision: 1, latest_deliverable_id: 'dlv_kava', latest_revision: 1, revision_count: 1, is_latest: true,
        content: '# Káva\n\nZásoby: 259 g.\n\n## Nákup\n\nDvě kila.\n\n## Příprava\n\nMlít na hrubo.\n\n## Úklid\n\nVyplachovat.' };
    } else if (url.pathname.endsWith('/details')) body = { data: [], media: [], size_bytes: 400, can_view_source: false, source: null, errors: {} };
    else if (url.pathname.includes('/actions')) body = { items: [], can_act: false, can_inspect: false };
    else if (url.pathname.endsWith('/revisions')) body = { revisions: [] };
    else if (url.pathname.endsWith('/text-preview') || url.pathname.includes('/preview')) body = { content: 'Notes body', truncated: false };
    await route.fulfill({ json: body });
  });
});

test('a deliverable window shows no follow-up panel, no raw status and the deliverable icon in the dock', async ({ page }, testInfo) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-deliverable:dlv_kava');
  await expect(win.getByTestId('resource-reader')).toBeVisible();
  await expect(page.getByText('Change follow-up')).toHaveCount(0);
  await expect(page.getByText('Internal conversation link')).toHaveCount(0);
  await expect(win).not.toContainText(/buffered/i);
  await expect(page.getByTestId('workspace-dock-restore-deliverable:dlv_kava').locator('[data-icon-state="named"]')).toHaveCount(1);
  await expect(page.getByTestId('workspace-dock-restore-artifact:art_notes').locator('[data-icon-state="fallback"] svg')).toHaveCount(1);
  await expect(page.getByTestId('activity-avatar')).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath('doc-window-after.png') });
  expect(pageErrors).toEqual([]);
});

test('the document controls live in the window title bar, with one close button and one sidebar toggle', async ({ page }, testInfo) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-deliverable:dlv_kava');
  const header = win.getByTestId('workspace-window-drag-deliverable:dlv_kava');
  await expect(win.getByTestId('resource-reader')).toBeVisible();
  // The controls are in the title bar; the document has no strip or capsule of its own.
  await expect(header.getByTestId('document-toolbar')).toHaveCount(1);
  await expect(win.getByTestId('resource-reader').getByTestId('document-toolbar')).toHaveCount(0);
  await expect(win.locator('[data-document-toolbar-host]')).toHaveCount(0);
  await expect(header.getByRole('button', { name: 'Open table of contents' })).toBeVisible();
  // One close: the window's.
  await expect(win.getByRole('button', { name: /^Close( resource)?$/ })).toHaveCount(1);
  await expect(header.getByTestId('deliverable-icon')).toHaveCount(1);
  await expect(header.getByRole('heading', { name: 'Káva' })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('doc-window-titlebar.png') });

  // The sidebar toggle is the window's own, sized and placed like the chat window's.
  const toggle = header.getByTestId('workspace-window-inspector-deliverable:dlv_kava');
  const external = header.getByTestId('workspace-window-external-deliverable:dlv_kava');
  const box = (await toggle.boundingBox())!;
  const link = (await external.boundingBox())!;
  expect(box.width).toBeCloseTo(link.width, 0);
  expect(box.height).toBeCloseTo(link.height, 0);
  expect(box.x + box.width).toBeLessThanOrEqual(link.x);
  for (const button of await header.getByTestId('document-toolbar').getByRole('button').all()) {
    const name = (await button.getAttribute('aria-label')) ?? (await button.innerText());
    expect(Math.abs((await button.boundingBox())!.width - link.width), name).toBeLessThan(0.5);
  }
  const controls = (await header.getByTestId('document-toolbar').boundingBox())!;
  expect(controls.x + controls.width).toBeLessThanOrEqual(box.x);
  await expect(win.getByRole('button', { name: 'Hide details panel' })).toHaveCount(0);
  const sidebar = win.getByTestId('document-sidebar');
  // Details open collapsed, and the collapsed default is not something the window remembers.
  await expect(sidebar).toHaveCount(0);
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await toggle.click();
  await expect(sidebar).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await toggle.click();
  await expect(sidebar).toHaveCount(0);
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  // The choice belongs to the window: it survives minimizing and restoring.
  await win.getByRole('button', { name: 'Minimize', exact: true }).click();
  await page.getByTestId('workspace-dock-restore-deliverable:dlv_kava').click();
  await expect(win.getByTestId('document-sidebar')).toHaveCount(0);
  await toggle.click();
  await expect(win.getByTestId('document-sidebar')).toBeVisible();
  expect(pageErrors).toEqual([]);
});

test('Escape dismisses the title-bar menu before it closes the window', async ({ page }) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-deliverable:dlv_kava');
  const header = win.getByTestId('workspace-window-drag-deliverable:dlv_kava');
  await header.getByTitle('More document actions').click();
  await expect(win.getByText('Share link')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(win.getByText('Share link')).toBeHidden();
  await expect(win).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(win).toHaveCount(0);
});

test('search opens in the title bar, can be used without dragging the window, and Escape closes only it', async ({ page }) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-deliverable:dlv_kava');
  const header = win.getByTestId('workspace-window-drag-deliverable:dlv_kava');
  await header.getByTitle('More document actions').click();
  await header.getByRole('button', { name: 'Search in document' }).click();
  const field = header.getByRole('searchbox', { name: 'Find in document' });
  await expect(field).toBeVisible();
  const before = (await win.boundingBox())!;
  const box = (await field.boundingBox())!;
  await field.fill('Káva Káva Káva');
  await page.mouse.move(box.x + 6, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + 70, box.y + box.height / 2 + 40, { steps: 4 });
  await page.mouse.up();
  // The press selected text in the field instead of starting a window drag.
  expect(await win.boundingBox()).toEqual(before);
  expect(await field.evaluate((el: HTMLInputElement) => (el.selectionEnd ?? 0) - (el.selectionStart ?? 0))).toBeGreaterThan(0);
  await page.keyboard.press('Escape');
  await expect(field).toHaveCount(0);
  await expect(win).toBeVisible();
});

test('closing the sidebar from the window ends the docked comments, so the toolbar state stays truthful', async ({ page }) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-deliverable:dlv_kava');
  const header = win.getByTestId('workspace-window-drag-deliverable:dlv_kava');
  await header.getByRole('button', { name: /comments/i }).first().click();
  await expect(header.getByRole('button', { name: 'Hide comments' })).toBeVisible();
  await header.getByTestId('workspace-window-inspector-deliverable:dlv_kava').click();
  await expect(win.getByTestId('document-sidebar')).toHaveCount(0);
  await expect(header.getByRole('button', { name: 'Hide comments' })).toHaveCount(0);
  await header.getByRole('button', { name: /comments/i }).first().click();
  await expect(win.getByRole('tab', { name: /Comments/ })).toHaveAttribute('aria-selected', 'true');
});

test('an artifact window carries its controls in the title bar too', async ({ page }) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-artifact:art_notes');
  const header = win.getByTestId('workspace-window-drag-artifact:art_notes');
  await expect(win.getByTestId('resource-reader')).toBeVisible();
  await expect(header.getByTestId('document-toolbar')).toHaveCount(1);
  await expect(win.getByTestId('resource-reader').getByTestId('document-toolbar')).toHaveCount(0);
  await expect(win.getByRole('button', { name: /^Close( resource)?$/ })).toHaveCount(1);
  await expect(win.getByRole('button', { name: 'Hide details panel' })).toHaveCount(0);
});

for (const { width, touch } of [{ width: 360, touch: false }, { width: 556, touch: false }, { width: 360, touch: true }, { width: 556, touch: true }, { width: 566, touch: true }, { width: 741, touch: true }, { width: 960, touch: true }]) {
  // The title bar switches to its compact layout at 540px of content width (a 557px window less its padding).
  const compact = width <= 556;
test.describe(`${width}px window, ${touch ? 'tablet' : 'pointer'}`, () => {
  test.use({ hasTouch: touch, isMobile: touch });
test('the document controls stay clear of the window buttons', async ({ page }, testInfo) => {
  await page.goto(touch ? '/?device=tablet' : '/');
  const key = 'deliverable:dlv_kava';
  const win = page.getByTestId(`workspace-window-${key}`);
  await expect(win.getByTestId('document-toolbar')).toBeVisible();
  await page.evaluate((windowKey) => {
    const manager = (window as unknown as { __manager: { setSafeRect(r: object): void; applyPreset(k: string, p: string): void } }).__manager;
    manager.setSafeRect({ x: 0, y: 0, width: 1000, height: 700 });
    manager.applyPreset(windowKey, 'maximize');
  }, key);
  await page.evaluate((w) => {
    const manager = (window as unknown as { __manager: { setSafeRect(r: object): void } }).__manager;
    manager.setSafeRect({ x: 0, y: 0, width: w, height: 700 });
  }, width);
  await expect.poll(async () => (await win.boundingBox())?.width).toBe(width);
  const header = win.getByTestId(`workspace-window-drag-${key}`);
  const controls = (await header.getByTestId('document-toolbar').boundingBox())!;
  const toggle = (await header.getByTestId(`workspace-window-inspector-${key}`).boundingBox())!;
  expect(controls.x + controls.width).toBeLessThanOrEqual(toggle.x);
  expect(await header.evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true);
  // "Open full page" gives its button to the document controls and moves into the layout menu, so no
  // action is lost; the layout menu itself stays.
  if (compact) await expect(header.getByTestId(`workspace-window-external-${key}`)).toBeHidden();
  else await expect(header.getByTestId(`workspace-window-external-${key}`)).toBeVisible();
  await expect(header.getByTestId(`workspace-window-menu-${key}`)).toBeVisible();
  await header.getByTestId(`workspace-window-menu-${key}`).click();
  if (compact) await expect(win.getByTestId(`workspace-window-external-menu-${key}`)).toBeVisible();
  else await expect(win.getByTestId(`workspace-window-external-menu-${key}`)).toBeHidden();
  await page.keyboard.press('Escape');
  const bar = (await header.boundingBox())!;
  // The compact controls are 28px, even on touch: six of them fit before the window's buttons.
  if (compact) expect(toggle.x - bar.x).toBeGreaterThanOrEqual(6 * 28);
  // Expanded, the controls are the full 32px size and still end before the window's toggle.
  else expect(controls.width).toBeGreaterThanOrEqual(4 * 32 - 1);
  await page.screenshot({ path: testInfo.outputPath(`doc-window-narrow-${width}${touch ? '-touch' : ''}.png`) });

  // Search keeps a usable field and stays clear of the window buttons.
  await header.getByTitle('More document actions').click();
  await header.getByRole('button', { name: 'Search in document' }).click();
  const searchbox = header.getByRole('searchbox', { name: 'Find in document' });
  // The text area itself (not just the outer box) stays readable once the field's padding is taken out.
  await expect.poll(() => searchbox.evaluate((el) => {
    const style = getComputedStyle(el);
    return el.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  })).toBeGreaterThanOrEqual(40);
  expect((await searchbox.boundingBox())!.width).toBeGreaterThanOrEqual(70);
  const find = (await header.locator('[data-find-bar]').boundingBox())!;
  expect(find.x + find.width).toBeLessThanOrEqual(toggle.x);
  // The count leaves the row but stays the live region, and the field says nothing was found.
  await searchbox.fill('zzzzzz');
  await expect(header.getByRole('status').filter({ hasText: 'No matches' })).toBeAttached();
  await expect(header.locator('[data-find-bar][data-attention]')).toHaveCount(1);
  await page.screenshot({ path: testInfo.outputPath(`doc-window-narrow-search-${width}${touch ? '-touch' : ''}.png`) });
});
});
}

test('a closed sidebar stays closed on the next revision of the document', async ({ page }) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-deliverable:dlv_kava');
  const header = win.getByTestId('workspace-window-drag-deliverable:dlv_kava');
  const toggle = header.getByTestId('workspace-window-inspector-deliverable:dlv_kava');
  await toggle.click();
  await expect(win.getByTestId('document-sidebar')).toBeVisible();
  await toggle.click();
  await expect(win.getByTestId('document-sidebar')).toHaveCount(0);
  await page.evaluate(() => {
    const manager = (window as unknown as { __manager: { navigateDocument(k: string, i: object): void } }).__manager;
    manager.navigateDocument('deliverable:dlv_kava', {
      kind: 'deliverable', entityId: 'dlv_kava2', title: 'Káva', canonicalHref: '/library/deliverable/dlv_kava2',
    });
  });
  const next = page.getByTestId('workspace-window-deliverable:dlv_kava2');
  await expect(next.getByTestId('resource-reader')).toBeVisible();
  await expect(next.getByTestId('document-sidebar')).toHaveCount(0);
});

test('comments and the overflow menu work from the title bar', async ({ page }, testInfo) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-deliverable:dlv_kava');
  const header = win.getByTestId('workspace-window-drag-deliverable:dlv_kava');
  await expect(header.getByTestId('document-toolbar')).toBeVisible();
  const names = await header.getByTestId('document-toolbar').locator('button, summary').evaluateAll(
    (nodes) => nodes.map((node) => node.getAttribute('aria-label') ?? node.textContent?.trim() ?? ''),
  );
  testInfo.annotations.push({ type: 'controls', description: names.join(' | ') });
  await header.getByRole('button', { name: /comment/i }).first().click();
  await expect(win.getByRole('tab', { name: /Comments/ })).toHaveAttribute('aria-selected', 'true');
  await header.getByTitle('More document actions').click();
  await expect(win.getByRole('menu').or(win.getByText('Share link'))).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('doc-window-menu.png') });
  await expect(win.getByText(/Hide details|Show details/)).toHaveCount(0);
  expect(pageErrors).toEqual([]);
});

test('a window shows its page tabs and keeps them in view while the document scrolls: its title bar has no capsule menu to carry them', async ({ page }) => {
  await page.goto('/');
  const win = page.getByTestId('workspace-window-deliverable:dlv_kava');
  await expect(win.getByTestId('resource-reader')).toBeVisible();
  await page.evaluate(() => {
    const manager = (window as unknown as { __manager: { navigateDocument(k: string, i: object): void } }).__manager;
    manager.navigateDocument('deliverable:dlv_kava', {
      kind: 'deliverable', entityId: 'dlv_paged', title: 'Long paged report', canonicalHref: '/library/deliverable/dlv_paged',
    });
  });
  const next = page.getByTestId('workspace-window-deliverable:dlv_paged');
  const tabs = next.locator('.rich-page-navigation');
  await expect(tabs).toBeVisible();
  await expect(tabs.getByRole('tab')).toHaveCount(3);
  expect(await tabs.evaluate(node => getComputedStyle(node).position)).toBe('sticky');
  await next.getByTestId('resource-reader').locator('main').evaluate(node => { node.scrollTop = 900; });
  await page.waitForTimeout(400);
  const [frame, bar] = await Promise.all([next.boundingBox(), tabs.boundingBox()]);
  expect(bar!.y, 'the tabs stay inside the window while it scrolls').toBeGreaterThanOrEqual(frame!.y);
  expect(bar!.y).toBeLessThan(frame!.y + 200);
  expect(pageErrors).toEqual([]);
});
