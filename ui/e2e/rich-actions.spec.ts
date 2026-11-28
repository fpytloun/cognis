import { expect, test } from '@playwright/test';

const fixtureUrl = process.env.COGNIS_RICH_LIVE_FIXTURE_URL;
test.skip(!fixtureUrl, 'Requires the disposable real-API coffee fixture');

test('guest file actions require Allow actions and use the lower size limit', async ({ browser, request }, info) => {
  const fixture = await (await request.get(fixtureUrl!)).json();
  const createdShares = await request.post(new URL('/fixture/guest', fixture.view_url).href);
  expect(createdShares.ok()).toBeTruthy();
  const shares = await createdShares.json();
  const deniedContext = await browser.newContext({ viewport: { width: 390, height: 900 }, isMobile: true, hasTouch: true });
  const denied = await deniedContext.newPage();
  const deniedErrors: string[] = [];
  denied.on('pageerror', error => deniedErrors.push(error.message));
  const deniedActions = denied.waitForResponse(response => response.url().includes('/public/feedback/action-runs?'));
  await denied.goto(shares.denied_url);
  const deniedList = await deniedActions;
  expect(deniedList.status()).toBe(200);
  expect((await deniedList.json()).can_act).toBe(false);
  await expect(denied.getByRole('heading', { name: 'Coffee inventory' })).toBeVisible();
  const deniedAction = denied.getByRole('button', { name: 'Check the ledger', exact: true });
  await expect(deniedAction).toBeDisabled();
  await expect(denied.getByText('Loading data…', { exact: true })).toHaveCount(0);
  await expect(denied.getByRole('form', { name: 'Save coffee label' })).toHaveCount(0);
  await expect(denied.getByText('Coffee label', { exact: true })).toBeVisible();
  const deniedFileCard = denied.getByRole('article').filter({ has: denied.getByText('Coffee label', { exact: true }) });
  await expect(deniedFileCard).toContainText('Running actions is not permitted for this view.');
  expect(deniedErrors).toEqual([]);
  await deniedAction.scrollIntoViewIfNeeded();
  await denied.screenshot({ path: info.outputPath('guest-denied-390.png'), fullPage: true });
  await deniedContext.close();

  const allowedContext = await browser.newContext({ viewport: { width: 390, height: 900 }, isMobile: true, hasTouch: true });
  const allowed = await allowedContext.newPage();
  const errors: string[] = [];
  allowed.on('pageerror', error => errors.push(error.message));
  await allowed.goto(shares.allowed_url);
  const form = allowed.getByRole('form', { name: 'Save coffee label' });
  await expect(form.getByRole('button', { name: 'Save coffee label', exact: true })).toBeEnabled();
  const png = Buffer.from(await allowed.evaluate(async () => {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 32;
    const context = canvas.getContext('2d')!;
    context.fillStyle = '#b0855c'; context.fillRect(0, 0, 32, 32);
    const blob = await new Promise<Blob>(resolve => canvas.toBlob(value => resolve(value!), 'image/png'));
    return Array.from(new Uint8Array(await blob.arrayBuffer()));
  }));
  const input = form.locator('input[type="file"][aria-label="Photo"]');
  await input.setInputFiles({
    name: 'oversized.png', mimeType: 'image/png',
    buffer: Buffer.concat([png, Buffer.alloc(5 * 1024 * 1024 + 1 - png.length)]),
  });
  const rejected = allowed.waitForResponse(response => response.url().includes('/public/feedback/actions/upload_label/uploads/photo'));
  await form.getByRole('button', { name: 'Save coffee label', exact: true }).click();
  expect((await rejected).status()).toBe(413);
  await expect(form.getByRole('alert')).toContainText('5242880');

  await input.setInputFiles({ name: 'guest-label.png', mimeType: 'image/png', buffer: png });
  await expect.poll(() => form.getByAltText('Preview of guest-label.png')
    .evaluate((image: HTMLImageElement) => image.naturalWidth)).toBe(32);
  const uploaded = allowed.waitForResponse(response => response.url().includes('/public/feedback/actions/upload_label/uploads/photo'));
  const admitted = allowed.waitForResponse(response => response.url().includes('/public/feedback/actions/upload_label/runs'));
  await form.getByRole('button', { name: 'Save coffee label', exact: true }).click();
  const upload = await uploaded; expect(upload.status()).toBe(200);
  const ref = await upload.json();
  const submission = await admitted; expect(submission.status()).toBe(200);
  const run = await submission.json();
  expect(run.inputs.photo).toEqual([ref]);
  expect(run.surface).toBe('link');
  expect(run.triggered_by).toMatch(/^guest:/);
  const revisions = await request.get(new URL(`/api/v1/artifacts/${ref.artifact_id}/revisions`, fixture.view_url).href, {
    headers: { Authorization: `Bearer ${fixture.access_token}` },
  });
  expect(revisions.ok()).toBeTruthy();
  expect((await revisions.json()).revisions).toEqual(expect.arrayContaining([
    expect.objectContaining({ artifact_id: ref.artifact_id, owner_email: 'coffee-test@localhost.invalid' }),
  ]));
  expect((await request.post(fixtureUrl!, { data: { operation: 'finish-action' } })).ok()).toBeTruthy();
  await form.getByRole('button', { name: 'View run' }).click();
  const panel = allowed.getByRole('dialog', { name: 'Actions' });
  await expect(panel).toContainText('Completed');
  await expect(panel.getByRole('link', { name: 'guest-label.png' })).toBeVisible();
  expect(errors).toEqual([]);
  await allowed.screenshot({ path: info.outputPath('guest-allowed-390.png'), fullPage: true });
  await allowedContext.close();
});

for (const width of [1440, 390]) {
  test(`file action uploads a label at ${width}px`, async ({ browser, request }, info) => {
    const fixture = await (await request.get(fixtureUrl!)).json();
    const context = await browser.newContext({
      viewport: { width, height: 900 }, isMobile: width === 390, hasTouch: width === 390,
      extraHTTPHeaders: { Authorization: `Bearer ${fixture.access_token}` },
    });
    const page = await context.newPage();
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture.view_url);
    const form = page.getByRole('form', { name: 'Save coffee label' });
    await expect(form.getByRole('button', { name: 'Save coffee label', exact: true })).toBeEnabled();
    const png = Buffer.from(await page.evaluate(async () => {
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 32;
      const context = canvas.getContext('2d')!;
      context.fillStyle = '#b0855c'; context.fillRect(0, 0, 32, 32);
      const blob = await new Promise<Blob>(resolve => canvas.toBlob(value => resolve(value!), 'image/png'));
      return Array.from(new Uint8Array(await blob.arrayBuffer()));
    }));
    const bmp = Buffer.alloc(54 + 32 * 32 * 4);
    bmp.write('BM', 0); bmp.writeUInt32LE(bmp.length, 2); bmp.writeUInt32LE(54, 10);
    bmp.writeUInt32LE(40, 14); bmp.writeInt32LE(32, 18); bmp.writeInt32LE(32, 22);
    bmp.writeUInt16LE(1, 26); bmp.writeUInt16LE(32, 28); bmp.writeUInt32LE(32 * 32 * 4, 34);
    for (let index = 54; index < bmp.length; index += 4) {
      bmp[index] = 0x5c; bmp[index + 1] = 0x85; bmp[index + 2] = 0xb0; bmp[index + 3] = 0xff;
    }
    const name = width === 1440 ? 'synthetic-label.bmp' : 'synthetic-label.png';
    const mimeType = width === 1440 ? 'image/bmp' : 'image/png';
    const image = width === 1440 ? bmp : png;
    const preview = `Preview of ${name}`;
    const picker = form.locator('input[type="file"][aria-label="Photo"]');
    await picker.setInputFiles({ name, mimeType, buffer: image });
    await expect(form.getByAltText(preview)).toBeVisible();
    await expect.poll(() => form.getByAltText(preview).evaluate((element: HTMLImageElement) => element.naturalWidth)).toBe(32);
    await picker.setInputFiles({ name: 'too-large.png', mimeType: 'image/png', buffer: Buffer.alloc(6 * 1024 * 1024 + 1) });
    await expect(form.getByRole('alert')).toContainText('at most');
    await expect(form.getByAltText(preview)).toHaveCount(0);
    await form.getByRole('button', { name: 'Save coffee label', exact: true }).click();
    await expect(form.getByText('Choose a file for photo.')).toBeVisible();
    await picker.setInputFiles({ name, mimeType, buffer: image });
    await expect(form.getByAltText(preview)).toBeVisible();
    await expect.poll(() => form.getByAltText(preview).evaluate((element: HTMLImageElement) => element.naturalWidth)).toBe(32);
    const uploaded = page.waitForResponse(response => response.url().includes('/uploads/photo') && response.request().method() === 'POST');
    const admitted = page.waitForResponse(response => response.url().includes('/actions/upload_label/runs') && response.request().method() === 'POST');
    await form.getByRole('button', { name: 'Save coffee label', exact: true }).click();
    const upload = await uploaded; expect(upload.status()).toBe(200);
    const ref = await upload.json();
    const submission = await admitted; expect(submission.status()).toBe(200);
    expect((await submission.json()).inputs.photo).toEqual([ref]);
    await expect(form).toContainText('Queued');
    await form.getByRole('button', { name: 'View run' }).click();
    const panel = page.getByRole('dialog', { name: 'Actions' });
    await expect(panel.getByRole('link', { name })).toBeVisible();
    await expect(panel.getByAltText(name)).toBeVisible();
    await expect.poll(() => panel.getByAltText(name).evaluate((element: HTMLImageElement) => element.naturalWidth)).toBe(32);
    const completed = await request.post(fixtureUrl!, { data: { operation: 'finish-action' } });
    expect(completed.ok()).toBeTruthy();
    await expect(panel).toContainText('Completed');
    const run = await request.get(new URL(`/api/v1/deliverables/${fixture.deliverable_id}/action-runs`, fixture.view_url).href, {
      headers: { Authorization: `Bearer ${fixture.access_token}` },
    });
    expect(run.ok()).toBeTruthy();
    expect((await run.json()).items.find((value: { inputs: { photo?: unknown } }) => value.inputs.photo).outcome_summary).toContain(ref.artifact_id);
    await expect(panel.getByAltText(name)).toBeVisible();
    await expect.poll(() => panel.getByAltText(name).evaluate((element: HTMLImageElement) => element.naturalWidth)).toBe(32);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(errors).toEqual([]);
    await page.screenshot({ path: info.outputPath(`file-action-${width}.png`), fullPage: true });
    await context.close();
  });

  test(`action admission, confirmation and live run view at ${width}px`, async ({ page, request, context }, info) => {
    await page.setViewportSize({ width, height: 900 });
    const fixture = await (await request.get(fixtureUrl!)).json();
    await context.setExtraHTTPHeaders({ Authorization: `Bearer ${fixture.access_token}` });
    const errors: string[] = [];
    page.on('pageerror', error => { errors.push(error.message); console.error(error.message); });
    await page.goto(fixture.view_url);
    await expect(page.getByRole('button', { name: 'Comments', exact: true })).toBeVisible();
    const form = page.getByRole('form', { name: 'Check the ledger' });
     await expect(form.getByRole('spinbutton', { name: 'Grams' })).toBeVisible();
    await form.getByRole('spinbutton').fill('400');
    await form.getByRole('button', { name: 'Check the ledger' }).click();
    const confirm = page.getByRole('dialog', { name: 'Confirm action' });
    await expect(confirm).toBeVisible();
    await confirm.getByRole('button', { name: 'Cancel' }).click();
    await expect(confirm).not.toBeVisible();
    await form.getByRole('button', { name: 'Check the ledger' }).click();
    const admission = page.waitForResponse(response => response.url().includes('/actions/check/runs') && response.request().method() === 'POST');
    await confirm.getByRole('button', { name: 'Confirm and run' }).click();
    const response = await admission;
    expect(response.status()).toBe(200);
    const run = await response.json();
    expect(run.inputs.grams).toBe(400);
    await form.getByRole('button', { name: 'View run' }).click();
    const sheet = page.getByRole('dialog', { name: 'Actions' });
    await expect(sheet).toBeVisible();
    const completion = await request.post(fixtureUrl!, { data: { operation: 'finish-action' } });
    expect(completion.status()).toBe(200);
    await expect(sheet).toContainText(/completed/i);
    await expect(sheet).toContainText('checked');
    await expect(sheet.getByRole('button', { name: 'Inspect task' })).toBeVisible();
    await sheet.getByRole('button', { name: 'Close', exact: true }).click();
    await page.getByLabel('More document actions', { exact: true }).click();
    await page.getByRole('button', { name: 'Actions', exact: true }).click();
    await expect(sheet).toBeVisible();
    await expect(sheet.getByRole('table', { name: 'Action runs' })).toContainText('Check the ledger');
    await expect(sheet).toBeInViewport({ ratio: 1 });
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    await page.screenshot({ path: info.outputPath(`actions-${width}.png`), fullPage: true });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    expect(errors).toEqual([]);
  });
}

for (const width of [1280, 390]) {
  test(`row action retains typed key, validates input and opens its run at ${width}px`, async ({ page, request, context }) => {
    await page.setViewportSize({ width, height: 848 });
    await request.post(fixtureUrl!, { data: { operation: 'reset' } });
    const fixture = await (await request.get(fixtureUrl!)).json();
    await context.setExtraHTTPHeaders({ Authorization: `Bearer ${fixture.access_token}` });
    await page.goto(fixture.view_url);
    if (width < 640) await page.getByRole('button', { name: 'Rate purchase · 2', exact: true }).click();
    else await page.locator('summary[aria-label="Rate purchase · 2"]').click();
    const form = page.getByRole('form', { name: 'Rate purchase · 2', exact: true });
    await expect(form).toBeVisible();
    await expect(form.getByRole('combobox')).toHaveCount(0);
     await form.getByRole('radiogroup', { name: 'Stars' }).getByRole('radio', { name: '5', exact: true }).check();
    const admitted = page.waitForResponse(response => response.url().includes('/actions/rate/runs') && response.request().method() === 'POST');
    await form.getByRole('button', { name: 'Rate purchase', exact: true }).click();
    const response = await admitted;
    expect(response.status()).toBe(200);
    const run = await response.json();
    expect(run.inputs).toEqual({ purchase: 2, stars: 5 });
    const invalid = await request.post(`${new URL(fixtureUrl!).origin}/api/v1/deliverables/${fixture.deliverable_id}/actions/rate/runs`, {
      headers: { Authorization: `Bearer ${fixture.access_token}` },
      data: { idempotency_key: crypto.randomUUID(), inputs: { purchase: '../other-document', stars: 5 } },
    });
    expect(invalid.status()).toBe(422);
    await form.getByRole('button', { name: 'View run' }).click();
    const panel = page.getByRole('dialog', { name: 'Actions' });
    await expect(panel).toBeVisible();
    await expect(panel).toContainText('Rate purchase');
    await request.post(fixtureUrl!, { data: { operation: 'finish-action' } });
    await expect(panel).toContainText(/completed/i);
    await expect(panel).toContainText('rated');
  });
}
