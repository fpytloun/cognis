import { chromium, webkit, devices, expect, test } from '@playwright/test';
import { writeFileSync } from 'node:fs';
import { verifiedChromiumLaunchOptions } from '../scripts/lib/verified-chromium.mjs';

const base = process.env.COGNIS_RICH_TABLE_PRIORITIES_URL;
test.skip(!base, 'Requires the disposable real-API table-priorities fixture');

for (const variant of [
  { name: 'chromium-1440', phone: false, webkit: false },
  { name: 'chromium-390', phone: true, webkit: false },
  { name: 'webkit-390', phone: true, webkit: true },
]) {
  test(`${variant.name}: default columns, details, row height and scroll hints`, async ({}, info) => {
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
      const mutations: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      page.on('request', request => {
        if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(request.method())) mutations.push(new URL(request.url()).pathname);
      });
      const response = await page.request.get(`${base}/fixture`);
      expect(response.status()).toBe(200);
      const fixture = await response.json();
      await context.setExtraHTTPHeaders({ Authorization: `Bearer ${fixture.access_token}` });
      await page.goto(fixture.view_url);
      const section = page.locator('.rich-data-table').filter({ has: page.getByRole('heading', { name: 'Priority purchases', exact: true }) });
      const table = section.getByRole('table');
      const rows = table.locator('tbody > tr:not(.detail-row)');
      await expect(rows).toHaveCount(2);
      const expected = variant.phone ? ['Label', 'Coffee', 'Rating', 'Actions'] : ['Label', 'Coffee', 'Bag', 'Bought', 'Roaster', 'Process', 'g', 'EUR', 'Rating', 'Needs review', 'Actions'];
      await expect(table.getByRole('columnheader')).toHaveText(expected);
      await expect(rows.first().getByRole('img', { name: 'Coffee label', exact: true })).toBeVisible();
      await expect(rows.nth(1).getByRole('img', { name: 'Coffee label', exact: true })).toHaveCount(0);
      const geometry = await rows.evaluateAll(elements => elements.map(element => element.getBoundingClientRect().height));
      expect(Math.max(...geometry) - Math.min(...geometry)).toBeLessThanOrEqual(2);
      for (const height of geometry) expect(Math.abs(height - (variant.phone ? 69 : 57))).toBeLessThanOrEqual(2);
      const bounds = await section.locator('.scroll').boundingBox();
      for (const header of await table.getByRole('columnheader').all()) {
        const box = await header.boundingBox();
        expect(box!.x).toBeGreaterThanOrEqual(bounds!.x - 1);
        expect(box!.x + box!.width).toBeLessThanOrEqual(bounds!.x + bounds!.width + 1);
        const label = header.getByRole('button');
        if (await label.count()) {
          expect(await label.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
        }
      }
      for (const row of await rows.all()) {
        const action = row.locator('.row-action-cell');
        expect((await action.boundingBox())!.width).toBeLessThanOrEqual(56);
        const backgrounds = await row.locator('td').evaluateAll(cells =>
          cells.map(cell => getComputedStyle(cell).backgroundColor));
        expect(new Set(backgrounds).size).toBe(1);
        expect(backgrounds[0]).not.toBe('rgba(0, 0, 0, 0)');
      }
      const headerStart = (await table.getByRole('button', { name: 'Label', exact: true }).boundingBox())!.x;
      const thumbnailStart = (await rows.first().getByRole('img', { name: 'Coffee label', exact: true }).boundingBox())!.x;
      expect(Math.abs(headerStart - thumbnailStart)).toBeLessThanOrEqual(1);
      if (!variant.phone) {
        for (const name of ['Bag', 'Bought', 'g', 'EUR', 'Rating']) {
          const index = expected.indexOf(name);
          for (const row of await rows.all()) {
            const value = row.getByRole('cell').nth(index).locator('.cell-text');
            expect(await value.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
            expect(await value.textContent()).not.toMatch(/\.\.\.|…/);
          }
        }
      }
      for (const row of await rows.all()) {
        await row.hover();
        const backgrounds = await row.locator('td').evaluateAll(cells =>
          cells.map(cell => getComputedStyle(cell).backgroundColor));
        expect(new Set(backgrounds).size).toBe(1);
      }
      expect(await section.locator('.scroll').evaluate(element => element.scrollLeft)).toBe(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBe(0);
      async function capture(name: string) {
        await page.evaluate(async () => {
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          await Promise.allSettled(document.getAnimations()
            .filter(animation => animation.playState === 'running' && animation.effect
              && Number.isFinite(animation.effect.getComputedTiming().endTime))
            .map(animation => animation.finished));
        });
        await page.screenshot({ path: info.outputPath(name) });
      }
      await capture('default-columns.png');
      const detailButton = rows.first().getByRole('button', { name: 'Details · 1', exact: true });
      if (variant.phone) await detailButton.tap(); else await detailButton.click();
      await expect(detailButton).toHaveAttribute('aria-expanded', 'true');
      const details = section.locator('dl[aria-label="Details · 1"]');
      for (const text of ['Bag', 'Roaster', 'Origin', 'Process', 'g', 'EUR', 'Curator', 'Needs review', 'Washed', '250', '12.5', 'Studio curator']) {
        await expect(details.getByText(text, { exact: true })).toBeVisible();
      }
      await expect(details.getByRole('img', { name: 'Needs review: yes', exact: true })).toHaveText('Review');
      await capture('row-detail.png');
      await details.getByRole('img', { name: 'Needs review: yes', exact: true }).scrollIntoViewIfNeeded();
      await expect(details.getByRole('img', { name: 'Needs review: yes', exact: true })).toBeInViewport();
      if (variant.phone) {
        expect(await section.locator('.scroll').evaluate(element => element.scrollTop)).toBeGreaterThan(0);
        for (const header of await table.getByRole('columnheader').all()) {
          const style = await header.evaluate(element => {
            const computed = getComputedStyle(element);
            return { layer: Number(computed.zIndex), background: computed.backgroundColor };
          });
          expect(style.layer).toBeGreaterThanOrEqual(1);
          expect(style.background).not.toBe('rgba(0, 0, 0, 0)');
        }
      }
      await capture('row-detail-bottom.png');
      await detailButton.click();
      await expect(section.locator('dl')).toHaveCount(0);
      await rows.nth(1).getByRole('button', { name: 'Details · 2', exact: true }).click();
      await expect(section.locator('dl').getByRole('img', { name: 'Needs review: no', exact: true })).toHaveText('—');
      await rows.nth(1).getByRole('button', { name: 'Details · 2', exact: true }).click();
      const trigger = variant.phone
        ? rows.first().getByRole('button', { name: 'Rate purchase · 1', exact: true })
        : rows.first().locator('summary[aria-haspopup="dialog"]');
      await trigger.click();
      const dialog = page.getByRole('dialog', { name: 'Rate purchase · 1', exact: true });
      await expect(dialog).toBeVisible();
      await expect(dialog.getByRole('radio', { name: '3 of 5 stars' })).toBeChecked();
      if (variant.phone) {
        expect(await dialog.evaluate(element => element.closest('.row-action-cell') === null)).toBe(true);
        const submit = dialog.getByRole('button', { name: 'Rate purchase', exact: true });
        await expect(submit).toBeInViewport({ ratio: 1 });
        await expect.poll(() => submit.evaluate(element => {
          const box = element.getBoundingClientRect();
          return element.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
        })).toBe(true);
        const originalViewport = page.viewportSize()!;
        await page.setViewportSize({ width: 390, height: 430 });
        await expect(submit).toBeInViewport({ ratio: 1 });
        await expect.poll(() => submit.evaluate(element => {
          const box = element.getBoundingClientRect();
          return element.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
        })).toBe(true);
        await capture('row-action-short.png');
        await page.setViewportSize(originalViewport);
      }
      await capture('row-action.png');
      const actionSubmit = dialog.getByRole('button', { name: 'Rate purchase', exact: true });
      await actionSubmit.focus();
      await actionSubmit.press('Enter');
      const confirmation = page.getByRole('dialog', { name: 'Confirm action', exact: true });
      const confirm = confirmation.getByRole('button', { name: 'Confirm and run', exact: true });
      await expect(confirm).toBeInViewport({ ratio: 1 });
      await expect.poll(() => confirm.evaluate(element => {
        const box = element.getBoundingClientRect();
        return element.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
      })).toBe(true);
      await capture('row-action-confirmation.png');
      await confirmation.getByRole('button', { name: 'Cancel', exact: true }).click();
      await expect(dialog).toBeVisible();
      await expect(variant.phone ? actionSubmit : trigger).toBeFocused();
      await actionSubmit.press('Enter');
      await expect(confirmation).toBeVisible();
      await confirmation.getByRole('button', { name: 'Cancel', exact: true }).press('Escape');
      await expect(variant.phone ? actionSubmit : trigger).toBeFocused();
      if (variant.phone) await dialog.getByRole('button', { name: 'Close', exact: true }).click();
      else await dialog.getByRole('radio', { name: '3 of 5 stars' }).press('Escape');
      await expect(trigger).toBeFocused();
      const overflow = page.locator('.rich-data-table').filter({ has: page.getByRole('heading', { name: 'All columns', exact: true }) });
      await overflow.scrollIntoViewIfNeeded();
      const overflowHeights = await overflow.locator('tbody > tr').evaluateAll(elements => elements.map(element => element.getBoundingClientRect().height));
      expect(Math.max(...overflowHeights) - Math.min(...overflowHeights)).toBeLessThanOrEqual(2);
      await expect(overflow.locator('.scroll-frame')).toHaveClass(/overflow-right/);
      expect(await overflow.locator('.scroll').evaluate(element => element.scrollWidth > element.clientWidth)).toBe(true);
      const hint = await overflow.locator('.scroll-frame').evaluate(element => {
        const style = getComputedStyle(element, '::after');
        return { opacity: style.opacity, background: style.backgroundImage, width: style.width };
      });
      expect(Number(hint.opacity)).toBeGreaterThan(0);
      expect(hint.background).toContain('linear-gradient');
      await capture('overflow-hint.png');
      await overflow.locator('.scroll').evaluate(element => { element.scrollLeft = element.scrollWidth; });
      await expect(overflow.locator('.scroll-frame')).toHaveClass(/overflow-left/);
      await expect(overflow.locator('.scroll-frame')).not.toHaveClass(/overflow-right/);
      const booleans = page.locator('.rich-data-table').filter({ has: page.getByRole('heading', { name: 'Boolean values', exact: true }) });
      await expect(booleans.getByRole('img', { name: 'Stocked: no', exact: true })).toHaveText('—');
      await expect(booleans.getByRole('img', { name: 'Stocked: yes', exact: true })).toHaveText('✓');
      await booleans.scrollIntoViewIfNeeded();
      await capture('booleans.png');
      expect(mutations).toEqual([]);
      expect(errors).toEqual([]);
      writeFileSync(info.outputPath('geometry.json'), JSON.stringify({ geometry, overflowHeights, hint, viewport: page.viewportSize(), mutations }, null, 2));
    } catch (error) {
      const page = context.pages()[0];
      if (page && !page.isClosed()) await page.screenshot({ path: info.outputPath('failure.png'), fullPage: true });
      throw error;
    } finally {
      await context.close();
      await browser.close();
    }
  });
}
