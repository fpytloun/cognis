import { expect, test } from '@playwright/test';

const entry = '/e2e/fixtures/data-table/index.html';

for (const width of [1440, 390]) {
  test.describe(`${width}px`, () => {
    test.use({ viewport: { width, height: 900 } });

    test('a table that fits on one page without hidden columns has no pagination or details', async ({ page }, info) => {
      await page.goto(`${entry}?case=short`);
      const table = page.getByRole('table');
      await expect(table.locator('tbody > tr')).toHaveCount(5);
      await expect(page.getByRole('navigation', { name: 'Table pages' })).toHaveCount(0);
      await expect(page.getByRole('button', { name: /^Details/ })).toHaveCount(0);
      await page.screenshot({ path: info.outputPath(`short-${width}.png`) });
    });

    test('a paged table with priority-3 columns shows the whole record in the detail', async ({ page }, info) => {
      await page.goto(`${entry}?case=long`);
      await expect(page.getByRole('navigation', { name: 'Table pages' })).toBeVisible();
      await expect(page.getByText('1 / 3')).toBeVisible();
      await expect(page.getByRole('button', { name: /^Details/ })).toHaveCount(10);
      await page.getByRole('button', { name: 'Details · row-1', exact: true }).click();
      await expect(page.locator('dl[aria-label="Details · row-1"] dt')).toHaveText(['Id', 'Count', 'Owner', 'Region']);
      await expect(page.locator('dl[aria-label="Details · row-1"] dd')).toHaveText(['row-1', '0', 'owner-1', 'region-1']);
      await page.screenshot({ path: info.outputPath(`long-${width}.png`) });
    });

    test('clipped cells keep the table responsive and open their detail', async ({ page }, info) => {
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.goto(`${entry}?case=clipped`);
      await expect(page.getByRole('table').locator('tbody > tr')).toHaveCount(12);
      if (width === 1440) {
        // Every cell fits at full width; narrowing the view clips the notes and offers details.
        await expect(page.getByRole('button', { name: /^Details/ })).toHaveCount(0);
        await page.setViewportSize({ width: 700, height: 900 });
      }
      await page.getByRole('button', { name: 'Details · bag-2', exact: true }).click();
      await expect(page.locator('dl[aria-label="Details · bag-2"]')).toContainText('honeyed finish');
      await page.getByRole('button', { name: 'Tasting notes' }).click();
      await page.setViewportSize({ width: width === 390 ? 360 : 640, height: 900 });
      await expect(page.locator('dl[aria-label="Details · bag-2"]')).toContainText('honeyed finish');
      // New content in the same cell is re-measured without the column changing width.
      const setTasting = (value: string) => page.evaluate(next => (
        window as unknown as { setCell: (row: number, key: string, value: string) => void }
      ).setCell(1, 'tasting', next), value);
      const detail = page.locator('dl[aria-label="Details · bag-2"]');
      await setTasting('Cocoa');
      await expect(detail).toContainText('Cocoa');
      await setTasting('Molasses, dried fig, black tea and a long, slightly smoky finish');
      await expect(detail).toContainText('smoky finish');
      expect(errors).toEqual([]);
      await page.screenshot({ path: info.outputPath(`clipped-${width}.png`) });
    });
  });
}
