import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { parseEnv } from 'node:util';
import { expect, test } from '../../../ui/node_modules/@playwright/test';

test.use({ screenshot: 'only-on-failure', trace: 'retain-on-failure' });

test('Add a bag reads a label and updates stock and the live table once', async ({ page, context }, info) => {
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
  const token = (await login.json()).token;
  await context.setExtraHTTPHeaders({ Authorization: `Bearer ${token}` });
  const revisionUrl = `${seed.base_url}/api/v1/deliverables/${coffee.deliverable_id}/revisions`;
  const initialRevisions = await page.request.get(revisionUrl);
  expect(initialRevisions.ok()).toBeTruthy();
  const revisions = await initialRevisions.json();
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(coffee.view_url);

  const stock = page.getByRole('article').filter({ hasText: 'Estimated stock' }).locator('strong');
  await expect(stock).toHaveText(/^\d[\d,.]*$/);
  const before = Number((await stock.innerText()).replace(/[^\d.-]/g, ''));
  expect(Number.isFinite(before)).toBe(true);
  const priceRows = page.locator('[data-rich-block-type="chart"]')
    .filter({ hasText: 'What a kilo costs' }).locator('tbody');
  await expect(priceRows.locator('tr').first()).toBeAttached();
  const priceBefore = await priceRows.textContent();
  await page.getByRole('tab', { name: 'Studio', exact: true }).click();
  const form = page.getByRole('form', { name: 'Add a bag', exact: true });
  const [chooser] = await Promise.all([
    page.waitForEvent('filechooser'),
    form.getByRole('button', { name: 'Choose file', exact: true }).click(),
  ]);
  await chooser.setFiles(resolve(runtime, 'coffee-data', 'label-1.png'));
  await form.getByRole('radio', { name: 'Bought it myself', exact: true }).check();
  const uploaded = page.waitForResponse(response =>
    response.url().includes('/uploads/label') && response.request().method() === 'POST');
  const admitted = page.waitForResponse(response =>
    response.url().includes('/actions/add_bag/runs') && response.request().method() === 'POST');
  await form.getByRole('button', { name: 'Add a bag', exact: true }).click();
  expect((await uploaded).status()).toBe(200);
  const admission = await admitted;
  expect(admission.status()).toBe(200);
  const request = admission.request().postDataJSON();
  const artifactId = request.inputs.label[0];
  expect(artifactId).toMatch(/^art_[0-9a-f]{32}$/);
  const run = await admission.json();
  await form.getByRole('button', { name: 'View run' }).click();
  const panel = page.getByRole('dialog', { name: 'Actions', exact: true });
  await expect(panel).toContainText(/completed/i, { timeout: 120_000 });
  await expect(panel).toContainText('Yirgacheffe');
  await expect(panel).toContainText(/region=Yirgacheffe\s*\[review\]/i);
  await panel.screenshot({ path: info.outputPath(`add-bag-run-${info.project.name}.png`) });
  await panel.getByRole('button', { name: 'Close', exact: true }).click();
  await page.getByRole('tab', { name: 'Bags', exact: true }).click();

  const table = page.locator('[data-rich-block-type="data_table"]');
  const bagId = `bag-${artifactId.slice(4, 12)}`;
  const detailButton = table.getByRole('button', { name: `Details · ${bagId}`, exact: true });
  const row = table.locator('tbody > tr:not(.detail-row)').filter({
    has: page.getByRole('button', { name: `Details · ${bagId}`, exact: true }),
  });
  await expect(row).toHaveCount(1);
  await expect(row).toContainText('Yirgacheffe');
  if (info.project.use.isMobile) {
    await detailButton.click();
    const details = table.locator(`dl[aria-label="Details · ${bagId}"]`);
    await expect(details).toContainText(bagId);
    await expect(details.getByRole('img', { name: 'Needs review: yes', exact: true })).toHaveText('Review');
    await detailButton.click();
  } else {
    await expect(row).toContainText(bagId);
    await expect(row.getByRole('img', { name: 'Needs review: yes', exact: true })).toHaveText('Review');
  }
  const thumbnail = row.locator('img');
  await expect(thumbnail).toBeVisible();
  await expect.poll(() => thumbnail.evaluate(image =>
    image instanceof HTMLImageElement && image.complete && image.naturalWidth > 0)).toBe(true);
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  await expect.poll(async () =>
    Number((await stock.innerText()).replace(/[^\d.-]/g, '')),
  { timeout: 120_000 }).toBe(before + 750);
  await expect(priceRows).toHaveText(priceBefore!);

  const replay = await page.request.post(admission.url(), {
    headers: { Authorization: `Bearer ${token}` }, data: request,
  });
  expect(replay.status()).toBe(200);
  expect((await replay.json()).run_id).toBe(run.run_id);
  await expect(stock).toHaveText(String(before + 750));
  const finalRevisions = await page.request.get(revisionUrl);
  expect(finalRevisions.ok()).toBeTruthy();
  expect(await finalRevisions.json()).toEqual(revisions);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect(errors).toEqual([]);
  await stock.scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath(`add-bag-stock-${info.project.name}.png`) });
  await page.getByRole('tab', { name: 'Bags', exact: true }).click();
  await expect(row).toHaveCount(1);
  await thumbnail.scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath(`add-bag-${info.project.name}.png`) });
});
