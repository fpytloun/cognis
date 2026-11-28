import { chromium, webkit, devices, expect, test } from '@playwright/test';
import { verifiedChromiumLaunchOptions } from '../scripts/lib/verified-chromium.mjs';

// The disposable real-API coffee fixture with COGNIS_RICH_CHAT_FIXTURE=1: the real document-chat
// service, routes, actions and live data, with a scripted agent in place of the model.
const base = process.env.COGNIS_RICH_CHAT_URL;
test.skip(!base, 'Requires the disposable real-API document-chat fixture');

for (const variant of [
  { name: 'chromium-1440', phone: false, webkit: false },
  { name: 'chromium-390', phone: true, webkit: false },
  { name: 'webkit-iphone-390', phone: true, webkit: true },
]) {
  test(`${variant.name}: the agent answers and runs an action that updates the document live`, async ({}, info) => {
    expect(['localhost', '127.0.0.1']).toContain(new URL(base!).hostname);
    const browser = await (variant.webkit ? webkit : chromium).launch({
      ...(variant.webkit ? {} : await verifiedChromiumLaunchOptions()), headless: true,
    });
    const context = await browser.newContext({
      ...(variant.phone ? {
        viewport: { width: 390, height: 844 }, deviceScaleFactor: 2,
        isMobile: true, hasTouch: true, userAgent: devices['iPhone 13'].userAgent,
      } : { viewport: { width: 1440, height: 1000 } }),
      colorScheme: 'dark',
    });
    try {
      const page = await context.newPage();
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      const settle = () => page.evaluate(() => new Promise(resolve =>
        requestAnimationFrame(() => requestAnimationFrame(resolve))));
      const reset = await page.request.post(`${base}/fixture`, { data: { operation: 'reset' } });
      expect(reset.ok()).toBeTruthy();
      const { history_revision_number: historyRevision } = await reset.json();
      const fixture = await (await page.request.get(`${base}/fixture`)).json();
      await context.setExtraHTTPHeaders({ Authorization: `Bearer ${fixture.access_token}` });
      await page.goto(fixture.view_url);
      const stock = page.locator('.rich-metric').filter({ hasText: 'Recorded stock' });
      await expect(stock).toContainText('375');
      await page.getByTestId('document-toolbar').getByRole('button', { name: 'Chat about this document' }).click();
      const panel = page.getByTestId('document-chat-panel');
      await expect(panel).toContainText("Hi, I'm the barista.");
      const box = (await page.getByTestId('document-chat-float').boundingBox())!;
      expect(box.width).toBe(variant.phone ? 390 : 320);
      await settle();
      await page.screenshot({ path: info.outputPath(`standalone-${variant.name}-greeting.png`) });

      await panel.getByRole('button', { name: 'How fresh are my beans?' }).click();
      await expect(panel.getByText('fresh', { exact: true })).toHaveJSProperty('tagName', 'STRONG');
      await expect(panel.getByTestId('document-chat-waiting')).toHaveCount(0);

      const composer = panel.getByRole('textbox', { name: 'Message about this document' });
      await composer.fill('Check the ledger for 250 g');
      await panel.getByRole('button', { name: 'Send message' }).click();
      await expect(panel.getByTestId('document-chat-event')).toHaveText('Ran Check the ledger');
      await expect(panel).toContainText('250 g delivered is now recorded');
      // The action's state change reaches the open document without a reload.
      await expect(stock).toContainText('625');
      await settle();
      await page.screenshot({ path: info.outputPath(`standalone-${variant.name}-action.png`) });

      // The agent corrects a declared data source; the table shows it without a reload.
      const purchase = page.locator('.rich-data-table');
      await expect(purchase).toContainText('20');
      await expect(purchase).not.toContainText('18');
      await composer.fill('Set the price of purchase 2 to 18');
      await panel.getByRole('button', { name: 'Send message' }).click();
      await expect(panel.getByTestId('document-chat-event').last()).toHaveText(`Updated history · revision ${historyRevision + 1}`);
      await expect(purchase).toContainText('18');
      await settle();
      await page.screenshot({ path: info.outputPath(`standalone-${variant.name}-source.png`) });

      // The conversation is the reader's: a new visit shows the same history.
      await page.reload();
      await page.getByTestId('document-toolbar').getByRole('button', { name: 'Chat about this document' }).click();
      await expect(page.getByTestId('document-chat-panel')).toContainText('250 g delivered is now recorded');
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      expect(errors).toEqual([]);
    } finally {
      await context.close();
      await browser.close();
    }
  });
}
