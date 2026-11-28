import { expect, test, type Locator, type Page } from '@playwright/test';
import { chooseView, expectView, installLibraryFixture, libraryCatalog } from './library-fixture';

const shots = '/tmp/library-card-shots';

async function openLibrary(page: Page, kind: 'deliverable' | 'artifact') {
  await installLibraryFixture(page);
  await page.goto(`/library?lib_kind=${kind}&lib_group=none&lib_view=1`);
  await expect(page.getByTestId('resource-row').first()).toBeVisible({ timeout: 30_000 });
}

async function loadAll(page: Page) {
  const more = page.getByRole('button', { name: 'Load more resources' });
  while (await more.isVisible().catch(() => false)) {
    const before = await page.getByTestId('resource-row').count();
    await more.click();
    await expect.poll(() => page.getByTestId('resource-row').count()).toBeGreaterThan(before);
    await expect(page.getByText('Loading resources…')).toHaveCount(0);
  }
}

const box = async (locator: Locator) => (await locator.boundingBox())!;
const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

for (const kind of ['deliverable', 'artifact'] as const) {
  test(`${kind} cards use the full width and keep star and arrow in a small bottom row`, async ({ page }, info) => {
    await openLibrary(page, kind);
    await loadAll(page);
    const rows = page.getByTestId('resource-row');
    for (const index of [0, 1, 2]) {
      const row = rows.nth(index);
      const frame = await box(row);
      const title = await box(row.getByRole('link').first());
      const thumb = await box(row.getByTestId('resource-thumb'));
      const star = await box(row.getByRole('button', { name: /favorites$/ }));
      const actions = await box(row.getByTestId('resource-actions'));
      // Title spans everything to the right of the thumbnail; no side column steals width.
      expect(title.width).toBeGreaterThanOrEqual(frame.width - thumb.width - 32 - 12 - 4);
      expect(thumb.width).toBe(thumb.height);
      expect(thumb.width).toBeGreaterThanOrEqual(38);
      expect(thumb.width).toBeLessThanOrEqual(48);
      expect(star.width).toBeLessThanOrEqual(32);
      expect(star.height).toBeLessThanOrEqual(32);
      expect(star.y).toBeGreaterThanOrEqual(title.y + title.height - 1);
      expect(star.y + star.height).toBeLessThanOrEqual(actions.y + actions.height + 2);
      expect(star.x + star.width).toBeLessThanOrEqual(frame.x + frame.width);
    }
    expect(await overflow(page)).toBeLessThanOrEqual(0);
    await page.screenshot({ path: `${shots}/${info.project.name}-${kind}.png`, fullPage: false });
  });
}

test('Deliverables and Files share one card structure and spacing', async ({ page }) => {
  const layout = async (kind: 'deliverable' | 'artifact') => {
    await page.goto(`/library?lib_kind=${kind}&lib_group=none&lib_view=1`);
    const row = page.getByTestId('resource-row').first();
    await expect(row).toBeVisible();
    const frame = await box(row);
    const thumb = await box(row.getByTestId('resource-thumb'));
    const title = await box(row.getByRole('link').first());
    return { thumbX: thumb.x - frame.x, thumbW: thumb.width, titleX: title.x - frame.x, right: frame.width - (title.x - frame.x) - title.width };
  };
  await installLibraryFixture(page);
  expect(await layout('deliverable')).toEqual(await layout('artifact'));
});

test('sharing icons are distinct and labelled; private items show none', async ({ page }) => {
  await openLibrary(page, 'deliverable');
  await loadAll(page);
  const byMe = page.getByTestId('sharing-by-me');
  const withMe = page.getByTestId('sharing-with-me');
  await expect(byMe.first()).toHaveAccessibleName('Shared with project members');
  await expect(withMe).toHaveCount(1);
  await expect(withMe).toHaveAccessibleName('Shared with you by colleague@cognis.test');
  const icon = (locator: Locator) => locator.locator('svg').evaluate((node) => node.getAttribute('class') ?? '');
  expect(await icon(byMe.first())).not.toBe(await icon(withMe));
  // The private deliverable has neither indicator.
  const privateRow = page.getByTestId('resource-row').filter({ hasText: 'Research notes' });
  await expect(privateRow.getByTestId('sharing-by-me')).toHaveCount(0);
  await expect(privateRow.getByTestId('sharing-with-me')).toHaveCount(0);
  // The owner appears on hover or tap.
  await withMe.click();
  await expect(page.getByText('Shared with you by colleague@cognis.test').first()).toBeVisible();
});

test('favorites toggle from the card without opening it', async ({ page }) => {
  await openLibrary(page, 'deliverable');
  const row = page.getByTestId('resource-row').first();
  await row.getByRole('button', { name: 'Add to favorites' }).click();
  await expect(row.getByRole('button', { name: 'Remove from favorites' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByTestId('library-resource-modal')).toHaveCount(0);
  await row.getByRole('link').first().click();
  await expect(page.getByTestId('library-resource-modal')).toBeVisible();
});

test('previews: images load without layout shift, failures and other kinds show a type icon', async ({ page }, info) => {
  await installLibraryFixture(page);
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAFElEQVR4nGP8z8Dwn4EIwESMolGFlCkEAGQ8Af+mPIyFAAAAAElFTkSuQmCC', 'base64');
  await page.route('**/api/v1/artifacts/att_photo/bytes**', async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 600));
    await route.fulfill({ status: 200, contentType: 'image/png', body: png });
  });
  await page.goto('/library?lib_kind=artifact&lib_group=none&lib_view=1');
  await expect(page.getByTestId('resource-row').first()).toBeVisible({ timeout: 30_000 });
  await loadAll(page);
  const photo = page.getByTestId('resource-row').filter({ hasText: 'Gallery wall' });
  await photo.scrollIntoViewIfNeeded();
  const before = await box(photo);
  const thumbBefore = await box(photo.getByTestId('resource-thumb'));
  const image = photo.getByTestId('resource-thumb-image');
  await expect(image).toHaveCSS('opacity', '1', { timeout: 10_000 });
  expect(await image.evaluate((node: HTMLImageElement) => node.naturalWidth)).toBeGreaterThan(0);
  expect(await image.getAttribute('loading')).toBe('lazy');
  expect(await box(photo)).toEqual(before);
  expect(await box(photo.getByTestId('resource-thumb'))).toEqual(thumbBefore);
  const kindOf = (title: string) => page.getByTestId('resource-row').filter({ hasText: title }).getByTestId('resource-thumb');
  // Failed thumbnail (404 for an item the viewer cannot read) falls back to the icon.
  await expect(kindOf('Corrupt scan')).toHaveAttribute('data-kind', 'image');
  await expect(page.getByTestId('resource-row').filter({ hasText: 'Corrupt scan' }).getByTestId('resource-thumb-image')).toHaveCount(0);
  await expect(kindOf('architectural plan')).toHaveAttribute('data-kind', 'pdf');
  await expect(kindOf('cost breakdown')).toHaveAttribute('data-kind', 'spreadsheet');
  await expect(kindOf('validation results')).toHaveAttribute('data-kind', 'json');
  await expect(kindOf('all stations')).toHaveAttribute('data-kind', 'archive');
  await expect(kindOf('Controller dump')).toHaveAttribute('data-kind', 'generic');
  await page.screenshot({ path: `${shots}/${info.project.name}-files-all.png`, fullPage: true });
});

test('a slow avatar image keeps its slot filled and the row does not move', async ({ page }) => {
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAFElEQVR4nGP8z8Dwn4EIwESMolGFlCkEAGQ8Af+mPIyFAAAAAElFTkSuQmCC', 'base64');
  const row = libraryCatalog[0];
  const original = row.agent_avatar_url;
  row.agent_avatar_url = '/api/v1/images/img_slow_avatar';
  try {
    await installLibraryFixture(page);
    await page.route('**/api/v1/images/img_slow_avatar', async (route) => {
      await new Promise((resolve) => setTimeout(resolve, 1500));
      await route.fulfill({ status: 200, contentType: 'image/png', body: png });
    });
    await page.goto('/library?lib_kind=deliverable&lib_group=none&lib_view=1');
    const card = page.getByTestId('resource-row').filter({ hasText: 'Release readiness review' });
    const slot = card.getByTestId('resource-agent').locator('img');
    await expect(slot).toBeVisible({ timeout: 30_000 });
    const loaded = () => slot.evaluate((node: HTMLImageElement) => node.complete && node.naturalWidth > 0);
    expect(await loaded()).toBe(false);
    const before = { card: await box(card), slot: await box(slot) };
    expect(before.slot.width).toBeCloseTo(18, 0);
    expect(before.slot.height).toBeCloseTo(18, 0);
    // The reserved slot is painted, not transparent, while the image is pending.
    expect(await slot.evaluate((node) => getComputedStyle(node).backgroundColor)).not.toMatch(/rgba\(0, 0, 0, 0\)|transparent/);
    await expect.poll(loaded, { timeout: 10_000 }).toBe(true);
    expect({ card: await box(card), slot: await box(slot) }).toEqual(before);
  } finally {
    row.agent_avatar_url = original;
  }
});

test('agent and project marks render, with fallbacks', async ({ page }) => {
  await openLibrary(page, 'deliverable');
  await loadAll(page);
  const cognis = page.getByTestId('resource-row').filter({ hasText: 'Release readiness review' });
  const agent = cognis.getByTestId('resource-agent');
  await expect(agent).toContainText('LaForge');
  expect((await box(agent.locator('div, img').first())).width).toBeLessThanOrEqual(18.5);
  await expect(agent.locator('div').first()).toHaveText('L');
  await expect(cognis.getByTestId('resource-project').getByTestId('project-library-icon')).toBeVisible();
  const detached = page.getByTestId('resource-row').filter({ hasText: 'Research notes' });
  await expect(detached.getByTestId('resource-project')).toHaveCount(0);
});

test('the view icon sits next to Filters, switches the list and the choice survives a reload', async ({ page }, info) => {
  await installLibraryFixture(page);
  await page.goto('/library');
  await expect(page.getByTestId('resource-row').first()).toBeVisible({ timeout: 30_000 });
  const menu = page.getByTestId('library-view-menu');
  await expectView(page, 'none');
  await menu.click();
  const options = page.getByRole('menuitemradio');
  await expect(options).toHaveText(['List', 'By project', 'By conversation / task', 'Project / conversation / task tree']);
  await expect(page.getByRole('menuitemradio', { name: 'List' })).toHaveAttribute('aria-checked', 'true');
  await page.screenshot({ path: `${shots}/${info.project.name}-view-menu.png` });
  const panel = await box(page.getByRole('menu', { name: 'View' }));
  expect(panel.x).toBeGreaterThanOrEqual(0);
  expect(panel.x + panel.width).toBeLessThanOrEqual(page.viewportSize()!.width);
  await page.getByRole('menuitemradio', { name: 'By project' }).click();
  await expect(page.getByRole('menu', { name: 'View' })).toBeHidden();
  await expectView(page, 'project');
  // Grouped rows are folders, not resource cards.
  await expect(page.getByTestId('resource-row')).toHaveCount(0);
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.reload();
  await expectView(page, 'project');
  await expect(page.getByTestId('resource-row')).toHaveCount(0);
  // The saved preference restores the view when the Library is opened without a query string.
  await page.goto('/library');
  await expectView(page, 'project');
  // Tabbing away from the open menu closes it.
  await menu.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('menu', { name: 'View' })).toBeVisible();
  await page.getByRole('button', { name: /^Filters/ }).focus();
  await expect(page.getByRole('menu', { name: 'View' })).toBeHidden();
  await chooseView(page, 'none');
  await expect(page.getByTestId('resource-row').first()).toBeVisible();
  await page.reload();
  await expectView(page, 'none');
  // The sheet has no second View control.
  await page.getByRole('button', { name: /^Filters/ }).click();
  await expect(page.getByRole('combobox', { name: 'View', exact: true })).toHaveCount(0);
});

test('toolbar fits one row and every control works', async ({ page }, info) => {
  await openLibrary(page, 'deliverable');
  const search = page.getByRole('searchbox');
  const favorites = page.getByRole('button', { name: 'Favorites', exact: true });
  const filters = page.getByRole('button', { name: /^Filters/ });
  const viewMenu = page.getByTestId('library-view-menu');
  const [s, f, g, v] = [await box(search), await box(favorites), await box(filters), await box(viewMenu)];
  expect(Math.abs(s.y + s.height / 2 - (f.y + f.height / 2))).toBeLessThanOrEqual(4);
  expect(Math.abs(f.y - g.y)).toBeLessThanOrEqual(1);
  expect(Math.abs(v.y - g.y)).toBeLessThanOrEqual(1);
  expect(f.width).toBe(g.width);
  expect(v.width).toBe(g.width);
  expect(v.height).toBe(g.height);
  expect(v.x + v.width).toBeLessThanOrEqual(g.x);
  expect(g.x + g.width).toBeLessThanOrEqual((page.viewportSize()?.width ?? 0));
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-toolbar.png` });

  await search.fill('security');
  await expect(page.getByTestId('resource-row')).toHaveCount(1);
  await search.fill('');
  await expect(page.getByTestId('resource-row')).toHaveCount(4);

  await favorites.click();
  await expect(favorites).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByText('No matching resources')).toBeVisible();
  await favorites.click();
  await expect(page.getByTestId('resource-row')).toHaveCount(4);

  await filters.click();
  const sheet = page.getByRole('dialog', { name: 'Library filters' });
  await expect(sheet).toBeVisible();
  await page.screenshot({ path: `${shots}/${info.project.name}-filters.png` });
  await sheet.getByRole('combobox', { name: 'Ownership' }).selectOption('shared');
  await sheet.getByRole('combobox', { name: 'Sort resources' }).selectOption('created');
  await expect(sheet.getByRole('combobox', { name: 'View', exact: true })).toHaveCount(0);
  await sheet.getByRole('button', { name: 'Done' }).click();
  await expect(sheet).toBeHidden();
  await chooseView(page, 'project');
  const chips = page.getByRole('list', { name: 'Active filters' });
  await expect(chips.getByRole('button', { name: 'Remove Shared with me' })).toBeVisible();
  await expect(chips.getByRole('button', { name: 'Remove Recently created' })).toBeVisible();
  await expect(chips.getByRole('button', { name: 'Remove By project' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Filters (1)' })).toBeVisible();
  await page.screenshot({ path: `${shots}/${info.project.name}-chips.png` });
  await chips.getByRole('button', { name: 'Remove Shared with me' }).click();
  await chips.getByRole('button', { name: 'Remove Recently created' }).click();
  await chips.getByRole('button', { name: 'Remove By project' }).click();
  await expect(chips).toHaveCount(0);
  await expect(page.getByTestId('resource-row')).toHaveCount(4);
  expect(await overflow(page)).toBeLessThanOrEqual(0);

  await page.getByRole('button', { name: 'New artifact' }).click();
  await expect(page.getByRole('dialog').first()).toBeVisible();
});
