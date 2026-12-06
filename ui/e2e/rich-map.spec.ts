import { expect, test, type Page } from '@playwright/test';

// One 1x1 PNG for every tile request; the map must never ask any other origin.
const TILE = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==', 'base64');

async function open(page: Page, search = '') {
  const foreign: string[] = [];
  const tiles: string[] = [];
  page.on('request', request => {
    const url = new URL(request.url());
    if (!['http:', 'https:'].includes(url.protocol)) return;
    if (url.origin !== 'http://127.0.0.1:6131') foreign.push(url.origin);
  });
  await page.route('**/map-tiles/**', route => {
    tiles.push(new URL(route.request().url()).pathname);
    return route.fulfill({ status: 200, contentType: 'image/png', body: TILE });
  });
  await page.goto(`/e2e/fixtures/rich-map/index.html${search}`);
  const map = page.locator('[data-rich-block-type="map"]');
  // The first load compiles the dev bundle.
  await expect(search ? map.locator('.leaflet-tile').first() : map.locator('.rich-map-cluster').first())
    .toBeVisible({ timeout: 60_000 });
  return { map, foreign, tiles };
}

const mobile = (page: Page) => (page.viewportSize()?.width ?? 1440) < 768;

test('draws clustered points from document data with tiles only from Cognis', async ({ page }) => {
  const { map, foreign, tiles } = await open(page);
  // 306 located points of 308 rows; two have no coordinates.
  await expect(map.locator('.map-footer')).toContainText('306 points');
  await expect(map.locator('.map-footer')).toContainText('2 places without coordinates');
  // Clusters of the old and new zoom coexist while the fit animates; count once it settles.
  await expect.poll(async () => {
    const counts = await map.locator('.rich-map-cluster').allInnerTexts();
    return counts.reduce((sum, count) => sum + Number(count), 0) + await map.locator('.rich-map-marker').count();
  }).toBe(306);
  await expect.poll(() => tiles.length).toBeGreaterThan(0);
  expect(tiles.every(path => /^\/api\/v1\/deliverables\/dlv_c+\/map-tiles\/\d+\/\d+\/\d+\.png$/.test(path))).toBe(true);
  // The initial view fits the data: the map is zoomed in on central Europe, not the world.
  const zoom = Number(await map.locator('.leaflet-tile').first().evaluate(tile => (tile.getAttribute('src') ?? '').split('/').slice(-3)[0]));
  expect(zoom).toBeGreaterThanOrEqual(5);
  await expect(map.getByRole('link', { name: 'OpenStreetMap' })).toHaveAttribute('href', 'https://www.openstreetmap.org/copyright');
  expect(foreign).toEqual([]);
});

test('search finds a place without diacritics, shows it and its link sets the param', async ({ page }) => {
  const { map } = await open(page);
  await map.getByRole('combobox', { name: 'Search places' }).fill('trebic');
  await map.getByRole('option', { name: /Třebíč/ }).click();
  const details = mobile(page) ? page.getByRole('dialog', { name: 'Třebíč' }) : map.getByRole('dialog', { name: 'Třebíč' });
  await expect(details).toBeVisible();
  await expect(details).toContainText('Lived here 1920–1950');
  await expect(map.locator('.rich-map-marker.active')).toBeVisible();
  await details.getByRole('button', { name: 'Open person' }).click();
  await expect.poll(() => page.evaluate(() => (window as unknown as { __mapParams: Record<string, unknown> }).__mapParams.person)).toBe('T1');
});

test('a category filter hides its points', async ({ page }) => {
  const { map } = await open(page);
  await map.getByRole('button', { name: /Marriage/ }).click();
  await expect(map.getByRole('button', { name: /Marriage/ })).toHaveAttribute('aria-pressed', 'false');
  const total = async () => {
    const counts = await map.locator('.rich-map-cluster').allInnerTexts();
    return counts.reduce((sum, count) => sum + Number(count), 0) + await map.locator('.rich-map-marker').count();
  };
  // 100 of the 306 located points are marriages.
  await expect.poll(total).toBe(206);
});

test('add mode opens the add form prefilled with the clicked position', async ({ page }) => {
  const { map } = await open(page);
  const canvas = map.locator('.map-canvas');
  // Outside add mode a click on the map opens nothing.
  const box = (await canvas.boundingBox())!;
  await page.mouse.click(box.x + 30, box.y + box.height - 30);
  await expect(page.getByRole('dialog', { name: 'Add place' })).toHaveCount(0);
  await map.getByRole('button', { name: 'Add place' }).click();
  await expect(map.getByRole('status').filter({ hasText: 'Click the map' })).toBeVisible();
  await page.mouse.click(box.x + 30, box.y + box.height - 30);
  const form = page.getByRole('dialog', { name: 'Add place' });
  await expect(form).toBeVisible();
  const lat = Number(await form.getByLabel('Lat').inputValue());
  const lon = Number(await form.getByLabel('Lon').inputValue());
  expect(lat).toBeGreaterThan(40); expect(lat).toBeLessThan(55);
  expect(lon).toBeGreaterThan(5); expect(lon).toBeLessThan(25);
  expect(String(lat).split('.')[1]?.length ?? 0).toBeLessThanOrEqual(6);
  await form.getByLabel('Label').fill('New cottage');
  await form.getByRole('button', { name: 'Add place' }).click();
  await expect(form).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => (window as unknown as { __mapRuns: { action: string; inputs: Record<string, unknown> }[] }).__mapRuns))
    .toEqual([{ action: 'add_place', inputs: { lat, lon, label: 'New cottage' } }]);
  await expect(map.locator('.map-footer')).toContainText('307 points');
});

test('moving a point prefills the move form and cancelling restores it', async ({ page }) => {
  const { map } = await open(page);
  await map.getByRole('combobox', { name: 'Search places' }).fill('trebic');
  await map.getByRole('option', { name: /Třebíč/ }).click();
  const details = mobile(page) ? page.getByRole('dialog', { name: 'Třebíč' }) : map.getByRole('dialog', { name: 'Třebíč' });
  await details.getByRole('button', { name: 'Move' }).click();
  const pin = map.getByRole('button', { name: 'Move: Třebíč' });
  await expect(pin).toBeVisible();
  const before = (await pin.boundingBox())!;
  if (mobile(page)) {
    // Phones place the point with a tap.
    await page.touchscreen.tap(before.x + 80, before.y + 60);
  } else {
    await page.mouse.move(before.x + before.width / 2, before.y + before.height / 2);
    await page.mouse.down();
    await page.mouse.move(before.x + 80, before.y + 60, { steps: 8 });
    await page.mouse.up();
  }
  const form = page.getByRole('dialog', { name: 'Move place' });
  await expect(form).toBeVisible();
  await expect(form.getByLabel('Id')).toHaveValue('trebic');
  const lat = Number(await form.getByLabel('Lat').inputValue());
  const lon = Number(await form.getByLabel('Lon').inputValue());
  expect(lat).toBeLessThan(49.215);
  expect(lon).toBeGreaterThan(15.882);
  await form.getByRole('button', { name: 'Close' }).click();
  await expect(form).toHaveCount(0);
  await expect(map.getByRole('button', { name: 'Move: Třebíč' })).toHaveCount(0);
  expect(await page.evaluate(() => (window as unknown as { __mapRuns: unknown[] }).__mapRuns)).toEqual([]);
});

test('details use a bottom sheet on phones and a card on wide screens', async ({ page }) => {
  const { map } = await open(page);
  await map.getByRole('combobox', { name: 'Search places' }).fill('Place 12');
  await map.getByRole('option', { name: /^Place 12\b/ }).first().click();
  if (mobile(page)) {
    await expect(page.getByRole('dialog', { name: 'Place 12' })).toBeVisible();
    await expect(map.locator('.map-details-card')).toHaveCount(0);
  } else {
    const card = map.locator('.map-details-card');
    await expect(card).toBeVisible();
    // Escape closes a form opened from the card first, then the card.
    await card.getByRole('button', { name: 'Edit' }).click();
    const form = page.getByRole('dialog', { name: 'Edit place' });
    await expect(form).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(form).toHaveCount(0);
    await expect(card).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(card).toHaveCount(0);
  }
});

test('an empty map shows the world and takes its first point', async ({ page }) => {
  const { map } = await open(page, '?empty=1');
  await expect(map.locator('.map-footer')).toContainText('0 points');
  await map.getByRole('button', { name: 'Add place' }).click();
  const box = (await map.locator('.map-canvas').boundingBox())!;
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
  const form = page.getByRole('dialog', { name: 'Add place' });
  await expect(form).toBeVisible();
  expect(Number.isFinite(Number(await form.getByLabel('Lat').inputValue()))).toBe(true);
  await form.getByRole('button', { name: 'Add place' }).click();
  await expect(map.locator('.map-footer')).toContainText('1 point');
  await expect(map.locator('.rich-map-marker')).toHaveCount(1);
});
