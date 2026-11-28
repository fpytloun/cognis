import { expect, test, type Page } from '@playwright/test';

const entry = '/e2e/fixtures/row-action-pending/index.html';

// Screenshots wait for finite animations (the changed-cell flash); the spinner never ends.
async function settled(page: Page) {
  await page.evaluate(async () => {
    await Promise.allSettled(document.getAnimations()
      .filter(animation => animation.effect && Number.isFinite(animation.effect.getComputedTiming().endTime))
      .map(animation => animation.finished));
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  });
}

async function openRatingForm(page: Page, narrow: boolean) {
  const row = page.locator('tbody tr').first();
  await expect(row.locator('td').first()).toContainText('A', { timeout: 60_000 });
  const trigger = narrow
    ? row.getByRole('button', { name: 'Rate · A', exact: true })
    : row.locator('summary[aria-haspopup="dialog"]').and(row.getByLabel(/^Rate · A/));
  await trigger.click();
  const form = page.getByRole('form', { name: 'Rate · A', exact: true });
  await form.getByRole('radio', { name: '5 of 5 stars' }).check();
  // On phones the submit button lives in the sheet footer, outside the form.
  const submit = (narrow ? page.getByRole('dialog', { name: 'Rate · A' }) : form).getByRole('button', { name: 'Rate', exact: true });
  return { row, form, submit };
}

for (const width of [390, 1440]) {
  test.describe(`${width}px`, () => {
    test.use({ viewport: { width, height: 900 } });
    const narrow = width === 390;
    test.setTimeout(120_000);

    test('a rating shows as pending within 100 ms, then as saved once the data arrived', async ({ page }, info) => {
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.goto(`${entry}?delay=3000`);
      const { row, form, submit } = await openRatingForm(page, narrow);
      const stars = row.locator('td').nth(2);
      await expect(stars).toHaveText('3');
      // Time from the click to the first paint-visible change, measured in the page.
      await page.evaluate(() => {
        const table = document.querySelector('tbody')!;
        const timing = { click: 0, shown: 0 };
        (window as unknown as { timing: typeof timing }).timing = timing;
        document.addEventListener('click', () => { timing.click ||= performance.now(); }, { capture: true, once: true });
        new MutationObserver(() => {
          if (!timing.shown && table.querySelector('tr')?.children[2]?.textContent?.trim() === '5') timing.shown = performance.now();
        }).observe(table, { subtree: true, childList: true, characterData: true });
      });
      await submit.click();
      await expect(stars).toHaveText('5', { timeout: 500 });
      const timing = await page.evaluate(() => (window as unknown as { timing: { click: number; shown: number } }).timing);
      expect(timing.shown - timing.click).toBeLessThan(100);
      const marker = row.locator('.row-state');
      await expect(marker).toHaveText('Saving…');
      expect(await page.getByText('Saved', { exact: true }).count()).toBe(0);
      if (narrow) await page.getByRole('dialog', { name: 'Rate · A' }).getByRole('button', { name: 'Close', exact: true }).click();
      else await form.getByRole('radio', { name: '5 of 5 stars' }).press('Escape');
      await expect(marker).toHaveText('Saving…');
      await settled(page);
      await page.screenshot({ path: info.outputPath(`pending-${width}.png`) });
      await expect(marker).toHaveText('Saved', { timeout: 8000 });
      await expect(stars).toHaveText('5');
      await settled(page);
      await page.screenshot({ path: info.outputPath(`saved-${width}.png`) });
      await expect(marker).toHaveCount(0, { timeout: 5000 });
      await expect(stars).toHaveText('5');
      expect(errors).toEqual([]);
    });

    test('a failed run reverts the rating and shows the error with a refresh hint', async ({ page }, info) => {
      await page.goto(`${entry}?delay=800&fail=1`);
      const { row, form, submit } = await openRatingForm(page, narrow);
      const stars = row.locator('td').nth(2);
      await submit.click();
      await expect(stars).toHaveText('5', { timeout: 500 });
      if (narrow) await page.getByRole('dialog', { name: 'Rate · A' }).getByRole('button', { name: 'Close', exact: true }).click();
      else await form.getByRole('radio', { name: '5 of 5 stars' }).press('Escape');
      const marker = page.locator('.row-state.failed');
      await expect(marker).toContainText('Not saved · Revision conflict. Refresh the data and try again.', { timeout: 8000 });
      await expect(stars).toHaveText('3');
      await expect(page.getByText('Saved', { exact: true })).toHaveCount(0);
      await settled(page);
      await page.screenshot({ path: info.outputPath(`failed-${width}.png`) });
    });

    test('every declared row action icon is visible inside the pinned actions column', async ({ page }, info) => {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(`${entry}?delay=50`);
      const rowA = page.locator('tbody tr').first();
      await expect(rowA.locator('td').first()).toContainText('A', { timeout: 60_000 });
      const cell = rowA.locator('td.row-action-cell');
      // `when` reads the undeclared `source` column: only the manual row A offers removal.
      const trigger = (row: typeof cell, name: RegExp) => row.locator('summary:visible, button:visible').filter({ has: page.locator('svg') }).and(row.getByLabel(name));
      await expect(trigger(cell, /^Remove · A/)).toHaveCount(1);
      await expect(page.locator('tbody tr').nth(1).getByLabel(/^Remove · /)).toHaveCount(0);
      const box = (await cell.boundingBox())!;
      const scroller = (await page.locator('.rich-data-table').first().boundingBox())!;
      for (const name of [/^Rate · A/, /^Edit · A/, /^Remove · A/]) {
        const icon = (await trigger(cell, name).boundingBox())!;
        expect(icon.x).toBeGreaterThanOrEqual(box.x);
        expect(icon.x + icon.width).toBeLessThanOrEqual(Math.min(box.x + box.width, scroller.x + scroller.width) + 0.5);
      }
      await settled(page);
      await page.screenshot({ path: info.outputPath(`row-actions-${width}.png`) });
    });
  });
}

test('desktop filters fit one compact line and a multi-select dropdown reads its selection', async ({ page }, info) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`${entry}?filters=1`);
  await expect(page.locator('tbody tr').first()).toContainText('A', { timeout: 60_000 });
  const controls = page.locator('.filter-controls').first();
  // One line: every control's vertical center sits within a few pixels of the first.
  const centers = await controls.locator('input, summary, .choices button, .time-range-picker').evaluateAll(items =>
    items.map(item => { const box = item.getBoundingClientRect(); return box.top + box.height / 2; }));
  expect(centers.length).toBeGreaterThan(6);
  expect(Math.max(...centers) - Math.min(...centers)).toBeLessThan(4);
  // Three short choices stay segmented; the eleven origins collapse into one dropdown.
  await expect(controls.getByRole('group', { name: 'Hodnocení' }).getByRole('button')).toHaveCount(3);
  const origin = controls.getByLabel(/^Původ: /);
  await expect(origin).toHaveAccessibleName(/Původ: (All|Vše)$/);
  await origin.click();
  const menu = page.getByRole('menu', { name: 'Původ' });
  await page.getByRole('searchbox', { name: /Původ/ }).fill('ke');
  await expect(menu.getByRole('menuitemcheckbox')).toHaveText(['Keňa']);
  await menu.getByRole('menuitemcheckbox', { name: 'Keňa' }).click();
  await page.getByRole('searchbox', { name: /Původ/ }).fill('');
  await menu.getByRole('menuitemcheckbox', { name: 'Etiopie' }).click();
  await expect(origin).toHaveAccessibleName(/Původ: Keňa \+1$/);
  await settled(page);
  await page.screenshot({ path: info.outputPath('filters-1440.png') });
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: /^(Clear selection|Zrušit výběr): Původ$/ }).click();
  await expect(origin).toHaveAccessibleName(/Původ: (All|Vše)$/);
});
