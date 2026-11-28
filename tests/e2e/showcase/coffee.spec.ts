import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { parseEnv } from 'node:util';
import { expect, test } from '../../../ui/node_modules/@playwright/test';

test.use({ screenshot: 'only-on-failure', trace: 'retain-on-failure' });

test('Coffee Lab: filters, row rating, live consumption and the Actions run view', async ({ page, context, browser }, info) => {
  // Five real action runs go through the local workflow stack; each can take most of a minute.
  test.setTimeout(420_000);
  const manifestPath = resolve(process.env.SHOWCASE_MANIFEST!);
  const runtime = dirname(manifestPath);
  const seed = JSON.parse(readFileSync(manifestPath, 'utf8'));
  const coffee = JSON.parse(readFileSync(resolve(runtime, 'coffee.json'), 'utf8'));
  const base = new URL(seed.base_url);
  if (!['localhost', '127.0.0.1', '[::1]'].includes(base.hostname)
      || new URL(coffee.view_url).origin !== base.origin) {
    throw new Error('Coffee Lab regression tests require the isolated loopback showcase');
  }
  const privateEnv = parseEnv(readFileSync(resolve(runtime, 'private.env'), 'utf8'));
  const login = await page.request.post(`${seed.base_url}/api/auth/login`, { data: {
    email: seed.users.owner_email, password: privateEnv.SHOWCASE_OWNER_PASSWORD, mode: 'native',
  } });
  expect(login.ok()).toBeTruthy();
  const ownerToken = (await login.json()).token;
  await context.setExtraHTTPHeaders({ Authorization: `Bearer ${ownerToken}` });
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.context().setExtraHTTPHeaders({});
  const browserLogin = await page.request.post(`${seed.base_url}/api/auth/login`, { data: {
    email: seed.users.owner_email, password: privateEnv.SHOWCASE_OWNER_PASSWORD,
  } });
  expect(browserLogin.status()).toBe(200);
  await page.context().setExtraHTTPHeaders({ Authorization: `Bearer ${ownerToken}` });
  const formOpenedAt = await page.evaluate(() => Date.now());
  await page.goto(`${seed.base_url}/library/deliverable/${coffee.deliverable_id}`);
  await expect(page.getByRole('heading', { name: 'Good coffee. A living ledger.' })).toBeVisible();
  await expect(page.locator('.rich-filter-group')).toHaveCount(0);
  await page.screenshot({ path: info.outputPath(`coffee-overview-${info.project.name}.png`), fullPage: true });
  await page.getByRole('tab', { name: 'Studio', exact: true }).click();
  const asOf = page.getByLabel('As of', { exact: true });
  await expect(asOf).not.toHaveValue('');
  expect(Math.abs(await asOf.evaluate((input: HTMLInputElement) =>
    new Date(input.value).getTime()) - formOpenedAt)).toBeLessThanOrEqual(60_000);
  await expect(page.getByText('One image, up to 6 MB.', { exact: true })).toBeVisible();
  for (const input of await page.locator('.rich-card input:not([type="file"]):not([type="radio"])').all()) {
    expect(await input.evaluate(element => {
      const card = element.closest('.rich-card')!.getBoundingClientRect();
      const bounds = element.getBoundingClientRect();
      return bounds.left >= card.left && bounds.right <= card.right;
    })).toBe(true);
  }
  await page.getByRole('tab', { name: 'Bags', exact: true }).click();
  const purchases = page.locator('[data-rich-block-type="data_table"]');
  const compactTable = (await purchases.locator('.scroll').boundingBox())!.width < 640;
  await expect(purchases).toContainText(compactTable ? 'Ethiopia' : 'Atlas Roastery');
  if (info.project.use.isMobile) await page.locator('.rich-filter-group > summary').click();
  await page.getByRole('searchbox', { name: 'Find a roaster' }).fill('Atlas');
  await expect(purchases).not.toContainText(compactTable ? 'Colombia' : 'Forge Coffee');
  await page.getByRole('group', { name: 'Origins', exact: true }).getByRole('button', { name: 'Ethiopia', exact: true }).click();
  await page.getByRole('group', { name: 'Process', exact: true }).getByRole('button', { name: 'Washed', exact: true }).click();
  await page.getByLabel('period start', { exact: true }).fill('2026-01-01');
  await page.getByLabel('period start', { exact: true }).press('Tab');
  await page.getByRole('group', { name: 'Rated only', exact: true }).getByRole('button', { name: 'Off', exact: true }).click();
  await expect(purchases).toContainText('Ethiopia');
  const row = purchases.locator('tbody > tr:not(.detail-row)').first();
  const trigger = info.project.use.isMobile
    ? row.getByRole('button', { name: /^Rate purchase · / })
    : row.locator('summary');
  await trigger.click();
  const purchaseId = (await trigger.getAttribute('aria-label'))!.split(' · ')[1];
  const targetRating = info.project.name === 'coffee' ? 1 : info.project.name === 'coffee-phone' ? 2 : 3;
  // Overview's average rating is unfiltered: every purchase's latest rating, including this one.
  const fixtureRatings = new Map<string, number>(
    JSON.parse(readFileSync(resolve(runtime, 'coffee-data/ratings.json'), 'utf8'))
      .map((rating: { purchase: string; stars: number }) => [rating.purchase, rating.stars]));
  fixtureRatings.set(purchaseId, targetRating);
  const selectedRatings = [...fixtureRatings.values()];
  const expectedAverage = Number((selectedRatings.reduce((sum: number, rating: number) => sum + rating, 0) / selectedRatings.length).toFixed(2));
  const ratingDialog = page.getByRole('dialog', { name: /^Rate purchase · / });
  const rating = ratingDialog.getByRole('form');
  const submitRating = ratingDialog.getByRole('button', { name: 'Rate purchase', exact: true });
  if (info.project.use.isMobile) {
    expect(await ratingDialog.evaluate(element => element.closest('.rich-data-table') === null)).toBe(true);
    await expect(submitRating).toBeInViewport({ ratio: 1 });
    await expect.poll(() => submitRating.evaluate(element => {
      const bounds = element.getBoundingClientRect();
      return element.contains(document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2));
    })).toBe(true);
    await page.screenshot({ path: info.outputPath('rate-sheet-390.png') });
    await page.setViewportSize({ width: 390, height: 430 });
    await expect(submitRating).toBeInViewport({ ratio: 1 });
    await page.setViewportSize({ width: 390, height: 844 });
  }
  await rating.getByRole('group', { name: 'Stars' }).getByRole('radio', { name: `${targetRating} of 5 stars`, exact: true }).check();
  const admitted = page.waitForResponse(response =>
    response.url().includes('/actions/rate/runs') && response.request().method() === 'POST');
  await ratingDialog.getByRole('button', { name: 'Rate purchase', exact: true }).click();
  const admission = await admitted;
  expect(admission.status()).toBe(200);
  const run = await admission.json();
  await ratingDialog.getByRole('button', { name: 'View run', exact: true }).click();
  const panel = page.getByRole('dialog', { name: 'Actions', exact: true });
  await expect(panel).toContainText(/completed/i, { timeout: 120_000 });
  await panel.getByRole('button', { name: 'Close', exact: true }).click();
  if (info.project.use.isMobile) await ratingDialog.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(row.getByRole('cell', { name: String(targetRating), exact: true })).toBeVisible();
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  const average = page.getByRole('article').filter({ hasText: 'Average rating' }).locator('strong');
  await expect.poll(async () => Number(await average.innerText())).toBe(expectedAverage);
  const replay = await page.request.post(admission.url(), {
    headers: { Authorization: `Bearer ${ownerToken}` }, data: admission.request().postDataJSON(),
  });
  expect(replay.status()).toBe(200);
  expect((await replay.json()).run_id).toBe(run.run_id);
  await page.reload();
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();

  const peer = await context.newPage();
  await peer.goto(coffee.view_url);
  const stock = (view: typeof page) => view.getByRole('article')
    .filter({ hasText: 'Estimated stock' }).locator('strong');
  await expect(stock(page)).toHaveText(/^\d[\d,.]*$/);
  const before = Number((await stock(page).innerText()).replace(/[^\d.-]/g, ''));
  expect(Number.isFinite(before)).toBe(true);
  await expect(stock(peer)).toHaveText(await stock(page).innerText());
  await page.getByRole('tab', { name: 'Insights', exact: true }).click();
  const consumption = page.locator('[data-rich-block-type="chart"]')
    .filter({ hasText: 'Studio rhythm · grams per day, weekly' });
  await consumption.getByText('Chart data table', { exact: true }).click();
  const weeklyColumn = (await consumption.locator('thead th').allTextContents()).indexOf('Grams per day');
  expect(weeklyColumn).toBeGreaterThan(0);
  const currentWeek = consumption.locator('tbody tr').filter({
    has: page.getByRole('rowheader', { name: '2026-11-09', exact: true }),
  }).locator('td').nth(weeklyColumn - 1);
  const weeklyBefore = Number((await currentWeek.innerText()).replace(/[^\d.-]/g, ''));
  expect(Number.isFinite(weeklyBefore)).toBe(true);
  await page.getByRole('tab', { name: 'Studio', exact: true }).click();
  await page.getByRole('button', { name: 'Simulate a day', exact: true }).click();
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  await expect.poll(async () =>
    Number((await stock(page).innerText()).replace(/[^\d.-]/g, '')),
  { timeout: 120_000 }).toBe(before - 76);
  await expect.poll(async () =>
    Number((await stock(peer).innerText()).replace(/[^\d.-]/g, '')),
  { timeout: 30_000 }).toBe(before - 76);
  await page.getByRole('tab', { name: 'Insights', exact: true }).click();
  await consumption.getByText('Chart data table', { exact: true }).click();
  await expect.poll(async () => Math.abs(
    Number((await currentWeek.innerText()).replace(/[^\d.-]/g, '')) - weeklyBefore - 76 / 7,
  ), { timeout: 30_000 }).toBeLessThan(0.1);
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  await peer.close();

  const member = await browser.newContext();
  const memberPage = await member.newPage();
  await memberPage.goto(seed.base_url);
  await memberPage.getByLabel('Email', { exact: true }).fill(seed.users.reviewer_email);
  await memberPage.getByLabel('Password', { exact: true }).fill(privateEnv.SHOWCASE_REVIEWER_PASSWORD!);
  await memberPage.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(memberPage.getByTestId('control-center')).toBeVisible();
  await memberPage.goto(coffee.view_url);
  await memberPage.getByRole('tab', { name: 'Studio', exact: true }).click();
  await expect(memberPage.getByRole('button', { name: 'Simulate a day', exact: true })).toBeEnabled();
  const memberSource = await memberPage.request.post(`${seed.base_url}/api/v1/feedback/sources/resolve`, { data: {
    source: { kind: 'document', content_ref: coffee.deliverable_id }, context: { kind: 'standalone' },
  } });
  expect(memberSource.ok()).toBeTruthy();
  expect((await memberSource.json()).capabilities).toMatchObject({ read: true, comment: true, act: true });
  const memberAdmission = memberPage.waitForResponse(response =>
    response.url().includes('/actions/simulate/runs') && response.request().method() === 'POST');
  await memberPage.getByRole('button', { name: 'Simulate a day', exact: true }).click();
  const memberRun = await memberAdmission;
  expect(memberRun.status()).toBe(200);
  expect((await memberRun.json()).surface).toBe('project');
  await expect.poll(async () =>
    Number((await stock(page).innerText()).replace(/[^\d.-]/g, '')),
  { timeout: 120_000 }).toBe(before - 152);
  await member.close();

  const resolved = await page.request.post(`${seed.base_url}/api/v1/feedback/sources/resolve`, {
    data: {
      source: { kind: 'document', content_ref: coffee.deliverable_id },
      context: { kind: 'standalone' },
    },
  });
  expect(resolved.ok()).toBeTruthy();
  const source = await resolved.json();
  const shared = await page.request.post(
    `${seed.base_url}/api/v1/feedback/subjects/${source.subject_id}/public-shares`,
    { data: {
      source: source.source, expected_content_digest: source.content_digest,
      allow_comments: true, allow_actions: true,
      expires_at: new Date(Date.now() + 86_400_000).toISOString(),
    } },
  );
  expect(shared.ok()).toBeTruthy();
  const guest = await browser.newContext();
  const guestPage = await guest.newPage();
  await guestPage.goto(`${seed.base_url}/feedback#${encodeURIComponent((await shared.json()).share_token)}/studio`);
  await expect(guestPage.getByRole('button', { name: 'Simulate a day', exact: true })).toBeEnabled();
  const guestAdmission = guestPage.waitForResponse(response =>
    response.url().includes('/actions/simulate/runs') && response.request().method() === 'POST');
  await guestPage.getByRole('button', { name: 'Simulate a day', exact: true }).click();
  const guestRun = await guestAdmission;
  expect(guestRun.status()).toBe(200);
  expect((await guestRun.json()).surface).toBe('link');
  await expect.poll(async () =>
    Number((await stock(page).innerText()).replace(/[^\d.-]/g, '')),
  { timeout: 120_000 }).toBe(before - 228);
  await guest.close();
  for (const name of ['Overview', 'Studio', 'Bags', 'Insights']) {
    await page.getByRole('tab', { name, exact: true }).click();
    await expect(page.getByText('Data unavailable.')).toHaveCount(0);
    await page.screenshot({ path: info.outputPath(`coffee-${name.toLowerCase()}-${info.project.name}.png`), fullPage: true });
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect(errors).toEqual([]);
});
