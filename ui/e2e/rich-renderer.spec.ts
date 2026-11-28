import { expect, test } from '@playwright/test';

const fixtureUrl = process.env.COGNIS_RICH_LIVE_FIXTURE_URL;
test.skip(!fixtureUrl, 'Requires the disposable Rich renderer fixture');

for (const width of [1440, 390]) {
  test(`Rich renderer at ${width}px`, async ({ browser, request }, info) => {
    const fixture = await (await request.get(fixtureUrl!)).json();
    const context = await browser.newContext({
      viewport: { width, height: 1000 }, isMobile: width === 390, hasTouch: width === 390,
      reducedMotion: 'reduce',
      extraHTTPHeaders: { Authorization: `Bearer ${fixture.access_token}` },
    });
    const page = await context.newPage();
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    try {
      await page.goto(`${new URL(fixtureUrl!).origin}/api/v1/deliverables/${fixture.deliverable_id}/view`);
      await expect(page.getByRole('heading', { name: 'A compact living dashboard' })).toBeVisible();
      await expect(page.locator('p[role="status"] time')).toBeVisible();
      await expect(page.getByText('Loading data…')).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Save filters as defaults' })).toHaveCount(0);
      if (width === 390) await page.getByText('Filters', { exact: true }).click();
      await page.getByRole('button', { name: 'Kenya', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Save filters as defaults' })).toHaveCount(1);
      await expect(page.getByRole('button', { name: 'Save filters as defaults' })).toBeEnabled();
      const filters = page.locator('.filter-controls');
      if (width === 1440) {
        const positions = await filters.locator('.rich-filter').evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().top));
        expect(new Set(positions).size).toBeLessThan(5);
      }
      const reading = page.locator('.rich-metric').first();
      await expect(reading.locator('em')).toHaveText('-272');
      await expect(page.locator('.rich-metric').nth(1).locator('em')).toHaveText('+28.89');
      const metricGap = await reading.evaluate(node => {
        const value = node.querySelector('strong')!.getBoundingClientRect();
        const delta = node.querySelector('em')!.getBoundingClientRect();
        return delta.left - value.right;
      });
      expect(metricGap).toBeLessThan(24);
      const cards = page.locator('[data-rich-block-type="action"]');
      await expect(cards).toHaveCount(2);
      const heights = await cards.evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().height));
      if (width === 1440) expect(heights[0]).toBeGreaterThan(heights[1]);
      const summary = page.locator('summary').filter({ hasText: 'Sources · live after every write' });
      await summary.focus();
      await page.keyboard.press('Enter');
      await expect(summary.locator('..')).toHaveAttribute('open', '');
      await expect(page.getByText('Synthetic source ledger.')).toBeVisible();
      const nested = page.locator('summary').filter({ hasText: 'Source details' });
      await expect(nested.locator('.when-closed')).toBeVisible();
      await expect(nested.locator('.when-open')).toBeHidden();
      await page.keyboard.press('Space');
      await expect(summary.locator('..')).not.toHaveAttribute('open', '');
      await page.evaluate(() => document.fonts.ready);
      await expect.poll(() => page.getByRole('img', { name: 'House blend label', exact: true }).evaluate(node => (node as HTMLImageElement).naturalWidth)).toBe(300);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await page.screenshot({ path: info.outputPath(`rich-renderer-${width}.png`), fullPage: true });
      await page.getByRole('button', { name: 'Enlarge House blend label' }).click();
      const dialog = page.getByRole('dialog');
      await expect(dialog).toBeVisible();
      await expect.poll(() => dialog.getByRole('img').evaluate(node => (node as HTMLImageElement).naturalWidth)).toBe(300);
      await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
      await page.screenshot({ path: info.outputPath(`rich-image-${width}.png`) });
      await page.keyboard.press('Escape');
      await expect(dialog).toHaveCount(0);
      expect(errors).toEqual([]);
    } finally {
      await context.close();
    }
  });
}
