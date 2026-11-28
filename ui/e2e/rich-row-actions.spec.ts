import { chromium, webkit, devices, expect, test } from '@playwright/test';
import { writeFileSync } from 'node:fs';
import { verifiedChromiumLaunchOptions } from '../scripts/lib/verified-chromium.mjs';

const base = process.env.COGNIS_RICH_ROW_ACTION_URL;
test.skip(!base, 'Requires the disposable real-API row-action fixture');

for (const variant of [
  { name: 'chromium-desktop', phone: false, webkit: false },
  { name: 'chromium-phone', phone: true, webkit: false },
  { name: 'webkit-phone', phone: true, webkit: true },
]) {
  test(`${variant.name}: compact pinned row action submits once and refreshes`, async ({}, info) => {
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
      async function capture(filename: string, fullPage = false) {
        await page.evaluate(async () => {
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          await Promise.allSettled(document.getAnimations()
            .filter(animation => animation.playState === 'running' && animation.effect
              && Number.isFinite(animation.effect.getComputedTiming().endTime))
            .map(animation => animation.finished));
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        });
        await page.screenshot({ path: info.outputPath(filename), fullPage });
      }
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      expect((await page.request.post(`${base}/fixture`, { data: { operation: 'reset' } })).ok()).toBeTruthy();
      const fixture = await (await page.request.get(`${base}/fixture`)).json();
      await context.setExtraHTTPHeaders({ Authorization: `Bearer ${fixture.access_token}` });
      const runsUrl = `${base}/api/v1/deliverables/${fixture.deliverable_id}/action-runs`;
      async function runs() {
        const response = await page.request.get(runsUrl);
        expect(response.status(), await response.text()).toBe(200);
        return response.json();
      }
      const before = await runs();
      await page.goto(fixture.view_url);
      const table = page.getByRole('table').nth(0);
      const baseline = page.getByRole('table').nth(1);
      const row = table.locator('tbody tr').first();
      const trigger = variant.phone
        ? row.getByRole('button', { name: 'Rate purchase · 1', exact: true })
        : row.locator('summary[aria-haspopup="dialog"]');
      await expect(trigger).toBeVisible();
      await expect(row.locator('td').nth(5)).toHaveText('3');
      await expect(baseline.locator('tbody tr').first()).toBeVisible();
      await expect(row.getByRole('img', { name: 'Coffee label' })).toBeVisible();
      await expect(baseline.getByRole('img', { name: 'Coffee label' })).toBeVisible();
      const geometry = await row.evaluate(element => {
        const scroll = element.closest('.scroll')!;
        const trigger = element.lastElementChild!.querySelector('button, summary')!;
        return {
          row: element.getBoundingClientRect().height,
          baseline: document.querySelectorAll('table')[1].querySelector('tbody tr')!.getBoundingClientRect().height,
          rows: Array.from(element.closest('tbody')!.rows, row => row.getBoundingClientRect().height),
          baselines: Array.from(document.querySelectorAll('table')[1].querySelectorAll('tbody tr'),
            row => row.getBoundingClientRect().height),
          left: trigger.getBoundingClientRect().left, right: trigger.getBoundingClientRect().right,
          containerLeft: scroll.getBoundingClientRect().left, containerRight: scroll.getBoundingClientRect().right,
          scrollLeft: scroll.scrollLeft,
          overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        };
      });
      expect(Math.abs(geometry.row - geometry.baseline)).toBeLessThanOrEqual(4);
      for (let index = 0; index < geometry.rows.length; index++) {
        expect(Math.abs(geometry.rows[index] - geometry.baselines[index])).toBeLessThanOrEqual(4);
      }
      expect(geometry.scrollLeft).toBe(0);
      expect(geometry.left).toBeGreaterThanOrEqual(geometry.containerLeft);
      expect(geometry.right).toBeLessThanOrEqual(geometry.containerRight);
       expect(geometry.overflow).toBe(0);
       expect(await row.locator('.row-action-cell').evaluate(element => getComputedStyle(element).backgroundColor))
         .not.toBe('rgba(0, 0, 0, 0)');
      expect(await table.getByRole('columnheader', { name: 'Actions', exact: true })
        .evaluate(element => getComputedStyle(element).textTransform)).toBe('none');
      await capture('rows.png', true);
      await trigger.click();
       const form = page.getByRole('form', { name: 'Rate purchase · 1', exact: true });
       const stars = form.getByRole('group', { name: 'Stars', exact: true });
       await expect(stars.getByRole('radio', { name: '3 of 5 stars' })).toBeChecked();
       await expect(stars.getByRole('radio')).toHaveCount(5);
       await expect(form.getByRole('spinbutton')).toHaveCount(0);
       const cups = form.getByRole('radiogroup', { name: 'Cups' });
       await expect(cups.getByRole('radio', { name: '2', exact: true })).toBeChecked();
       await cups.getByRole('radio', { name: '3', exact: true }).check();
       await cups.getByRole('radio', { name: '3', exact: true }).press('ArrowLeft');
       await expect(cups.getByRole('radio', { name: '2', exact: true })).toBeChecked();
       const roast = form.getByRole('radiogroup', { name: 'Roast' });
       await expect(roast.getByRole('radio', { name: 'Medium', exact: true })).toBeChecked();
       await roast.getByRole('radio', { name: 'Dark', exact: true }).check();
       await expect(form.getByRole('combobox', { name: 'Method' })).toHaveValue('"Filter"');
       await form.getByRole('combobox', { name: 'Method' }).selectOption({ label: 'Espresso' });
      const dialog = page.getByRole('dialog', { name: /^Rate purchase/ });
      await expect(dialog).toBeVisible();
      if (!variant.phone) {
        expect(await dialog.locator('.primitive-card').evaluate(element => getComputedStyle(element).backgroundColor))
          .toMatch(/^rgb\(/);
      }
      await expect.poll(async () => {
        const box = await dialog.boundingBox();
        return !!box && box.x >= 0 && box.y >= 0
          && box.x + box.width <= (variant.phone ? 390 : 1440);
      }).toBe(true);
       await capture('form.png');
       if (!variant.phone) {
         await stars.getByRole('radio', { name: '5 of 5 stars' }).hover();
         await expect(stars.locator('svg[fill="currentColor"]')).toHaveCount(5);
         await capture('stars-hover.png');
         await cups.hover();
         await expect(stars.locator('svg[fill="currentColor"]')).toHaveCount(3);
       }
       await stars.getByRole('radio', { name: '4 of 5 stars' }).check();
       await expect(stars.getByRole('radio', { name: '4 of 5 stars' })).toBeChecked();
       await stars.getByRole('radio', { name: '4 of 5 stars' }).press('ArrowRight');
       await expect(stars.getByRole('radio', { name: '5 of 5 stars' })).toBeChecked();
       let release!: () => void;
       const admissionGate = new Promise<void>(resolve => release = resolve);
       await page.route('**/actions/rate/runs', async route => {
         await admissionGate;
         await route.continue();
       });
      const response = page.waitForResponse(value =>
        value.request().method() === 'POST' && value.url().endsWith('/actions/rate/runs'));
       await form.getByRole('button', { name: 'Rate purchase', exact: true }).click();
       await expect(form.getByRole('button', { name: 'Starting…', exact: true })).toBeDisabled();
       await expect(stars.getByRole('radio', { name: '5 of 5 stars' })).toBeDisabled();
       await expect(cups.getByRole('radio', { name: '2', exact: true })).toBeDisabled();
       await expect(form.getByRole('combobox', { name: 'Method' })).toBeDisabled();
       await capture('admitting.png');
       release();
      const admitted = await response;
      expect(admitted.status()).toBe(200);
      const run = await admitted.json();
      const list = await runs();
      expect(list.items.length).toBe(before.items.length + 1);
      expect(list.items.find((item: { run_id: string }) => item.run_id === run.run_id).inputs)
         .toEqual({ purchase: 1, stars: 5, cups: 2, roast: 'Dark', method: 'Espresso' });
       await expect(form.getByText('Saving…', { exact: true })).toBeVisible();
       await expect(form.getByRole('button', { name: 'Rate purchase', exact: true })).toBeDisabled();
       await capture('admitted.png');
      expect((await page.request.post(`${base}/fixture`, { data: { operation: 'finish-action' } })).ok()).toBeTruthy();
      await expect(row.locator('td').nth(5)).toHaveText('5');
      await expect(table.locator('tbody tr').nth(1).locator('td').nth(5)).toHaveText('4');
      expect((await (await page.request.get(runsUrl)).json()).items.length).toBe(before.items.length + 1);
      if (variant.phone) await dialog.getByRole('button', { name: 'Close', exact: true }).click();
       else await stars.getByRole('radio', { name: '5 of 5 stars' }).press('Escape');
      await expect(form).not.toBeVisible();
      await expect(trigger).toBeFocused();
       await capture('refreshed.png', true);
       const plainRow = page.getByRole('table').nth(2).locator('tbody tr').first();
       const plainTrigger = variant.phone
         ? plainRow.getByRole('button', { name: 'Rate purchase · 1', exact: true })
         : plainRow.locator('summary[aria-haspopup="dialog"]');
       await plainTrigger.click();
       const plainForm = page.getByRole('form', { name: 'Rate purchase · 1', exact: true });
       await expect(plainForm.getByRole('radio', { name: '5 of 5 stars' })).toBeChecked();
       if (variant.phone) await page.getByRole('dialog', { name: 'Rate purchase · 1' }).getByRole('button', { name: 'Close', exact: true }).click();
       else await plainForm.getByRole('radio', { name: '5 of 5 stars' }).press('Escape');
       expect((await page.request.post(`${base}/fixture`, { data: { operation: 'reset' } })).ok()).toBeTruthy();
       await expect(row.locator('td').nth(5)).toHaveText('3');
       await trigger.click();
       await expect(form.getByRole('radio', { name: '3 of 5 stars' })).toBeChecked();
       if (variant.phone) await page.getByRole('dialog', { name: 'Rate purchase · 1' }).getByRole('button', { name: 'Close', exact: true }).click();
       else await form.getByRole('radio', { name: '3 of 5 stars' }).press('Escape');
       const card = page.getByRole('form', { name: 'Rate purchase', exact: true });
       await expect(card.getByRole('radio', { name: '4 of 5 stars' })).toBeChecked();
       await expect(card.getByRole('radiogroup', { name: 'Cups' }).getByRole('radio', { name: '2', exact: true })).toBeChecked();
       await card.scrollIntoViewIfNeeded();
       await capture('action-card.png');
       await page.getByLabel('More document actions', { exact: true }).click();
       const actionsEntry = page.getByRole('button', { name: 'Actions', exact: true });
       await expect(actionsEntry.locator('svg')).toBeVisible();
       const icon = await actionsEntry.locator('svg').boundingBox();
       const neighbourIcon = page.getByRole('button', { name: 'Copy document', exact: true }).locator('svg');
       const neighbour = await neighbourIcon.boundingBox();
       expect(icon).not.toBeNull();
       expect(neighbour).not.toBeNull();
       expect(Math.abs(icon!.width - neighbour!.width)).toBeLessThanOrEqual(1);
       await expect.poll(async () => {
         const [actionBox, neighbourBox] = await Promise.all([
           actionsEntry.locator('svg').boundingBox(), neighbourIcon.boundingBox(),
         ]);
         return actionBox && neighbourBox ? Math.abs(actionBox.x - neighbourBox.x) : Infinity;
       }).toBeLessThanOrEqual(1);
       await actionsEntry.click();
       const panel = page.getByRole('dialog', { name: 'Actions', exact: true });
       await panel.locator('summary').filter({ hasText: /^Rate purchase$/ }).click();
       await expect(panel.getByRole('form', { name: 'Rate purchase', exact: true })
         .getByRole('radio', { name: '4 of 5 stars' })).toBeChecked();
       const panelSelect = panel.getByRole('combobox', { name: 'Method' });
       expect(await panelSelect.evaluate(element => getComputedStyle(element).borderTopStyle)).toBe('solid');
       expect(await panelSelect.evaluate(element => getComputedStyle(element).backgroundColor)).toMatch(/^rgb\(/);
       await capture('actions-panel.png');
       expect((await runs()).items.length).toBe(before.items.length + 1);
       await panel.getByRole('button', { name: 'Close', exact: true }).click();
       const direct = page.getByRole('table').nth(3).locator('tbody tr');
       for (let index = 0; index < 2; index++) {
         expect(Math.abs((await direct.nth(index).boundingBox())!.height - geometry.baselines[index])).toBeLessThanOrEqual(4);
       }
       const mark = direct.first().getByRole('button', { name: 'Mark purchase', exact: true });
       const directIds: string[] = [];
       for (let index = 0; index < 2; index++) {
         const admission = page.waitForResponse(response =>
           response.request().method() === 'POST' && response.url().endsWith('/actions/mark/runs'));
         await mark.click();
         const admitted = await admission;
         expect(admitted.status()).toBe(200);
         directIds.push((await admitted.json()).run_id);
         await expect(mark).toBeEnabled();
         expect((await runs()).items.length).toBe(before.items.length + index + 2);
       }
       expect(directIds[0]).not.toBe(directIds[1]);
       await capture('direct-actions.png');
      writeFileSync(info.outputPath('geometry.json'), JSON.stringify(geometry, null, 2));
      expect(errors).toEqual([]);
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
