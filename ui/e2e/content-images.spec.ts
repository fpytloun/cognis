import { expect, test, type Locator, type Page } from '@playwright/test';

const qrSvg = '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="240" viewBox="0 0 240 240">'
  + '<rect width="240" height="240" fill="white"/><rect x="20" y="20" width="200" height="200" fill="black"/></svg>';

async function signIn(page: Page, signed: string[]) {
  await page.route('**/api/auth/me', route => route.fulfill({ json: {
    email: 'reader@example.com', name: 'Reader', role: 'user', is_active: true,
    force_password_change: false, mfa_enabled: false,
  } }));
  await page.routeWebSocket('**/api/ws', socket => {
    socket.send(JSON.stringify({ type: 'authenticated' }));
    socket.onMessage(message => {
      if (JSON.parse(String(message)).type === 'ping') socket.send(JSON.stringify({ type: 'pong' }));
    });
  });
  await page.route('**/api/v1/artifacts/*/signed-url**', route => {
    signed.push(new URL(route.request().url()).pathname.split('/').slice(-2)[0]);
    return route.fulfill({ json: { url: `data:image/svg+xml;utf8,${encodeURIComponent(qrSvg)}`, expires_at: null } });
  });
}

/** The image is loaded, visible, and sits between the text written before and after it. */
async function expectInline(container: Locator, image: Locator, before: string, after: string) {
  await expect(image).toBeVisible();
  await expect.poll(() => image.evaluate((node: HTMLImageElement) => node.complete && node.naturalWidth)).toBe(240);
  const box = (await image.boundingBox())!;
  const above = (await container.getByText(before).boundingBox())!;
  const below = (await container.getByText(after).boundingBox())!;
  expect(box.y).toBeGreaterThanOrEqual(above.y + above.height);
  expect(box.y + box.height).toBeLessThanOrEqual(below.y);
  expect(box.width).toBeGreaterThan(0);
}

for (const viewport of [{ width: 1440, height: 1000 }, { width: 390, height: 844 }]) {
  test(`stored images render inline in a reply and a delivered task result at ${viewport.width}px`, async ({ page }, info) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setViewportSize(viewport);
    const signed: string[] = [];
    await signIn(page, signed);
    await page.goto('/chat-deliverable-fixture?content-image&inline');

    const reply = page.locator('[data-message-role=assistant]').first();
    await expectInline(reply, reply.getByRole('img', { name: 'QR payment' }), 'The deposit is overdue.', 'Scan it to pay.');
    // The inline image is not repeated as an attachment; the invoice still is.
    await expect(reply.getByRole('button', { name: 'View qr-payment.png' })).toHaveCount(0);
    await expect(reply.getByText('invoice.pdf')).toBeVisible();

    const result = page.getByTestId('rich-deliverable');
    await expectInline(result, result.getByRole('img', { name: 'QR payment' }), 'Amount 32 213 CZK, due 1 December.', 'Reply by Friday.');
    expect(new Set(signed)).toEqual(new Set([`art_${'a'.repeat(32)}`]));
    await page.screenshot({ path: info.outputPath(`content-images-${viewport.width}.png`), fullPage: true });
    expect(errors).toEqual([]);
  });
}

test('a reader who cannot open the file keeps the alt text', async ({ page }) => {
  await signIn(page, []);
  await page.route('**/api/v1/artifacts/*/signed-url**', route => route.fulfill({
    status: 404, json: { detail: { code: 'not_found', message: 'Artifact not found' } },
  }));
  await page.goto('/chat-deliverable-fixture?content-image&inline');
  const reply = page.locator('[data-message-role=assistant]').first();
  await expect(reply.getByText('QR payment')).toBeVisible();
  await expect(reply.locator('.chat-markdown img')).toHaveCount(0);
});
