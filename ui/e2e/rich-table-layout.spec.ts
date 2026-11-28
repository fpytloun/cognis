import { expect, test, type Page } from '@playwright/test';

const entry = '/e2e/fixtures/data-table/index.html';

// Text of every cell whose content is cut off: wider than the box that shows it.
function clippedTexts(page: Page) {
  return page.locator('table').evaluate(table => [...table.querySelectorAll<HTMLElement>('th, td')]
    .filter(cell => !cell.closest('.detail-row'))
    .flatMap(cell => [cell, ...cell.querySelectorAll<HTMLElement>('*')])
    .filter(node => getComputedStyle(node).overflowX !== 'visible' && node.scrollWidth > node.clientWidth + 1)
    .map(node => node.textContent?.trim() ?? ''));
}

// Number of lines the visible text runs over in the table (0 when it is not shown).
function lines(page: Page, text: string) {
  return page.locator('table').evaluate((table, wanted) => {
    const walker = document.createTreeWalker(table, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node.textContent?.trim() !== wanted) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const tops = new Set([...range.getClientRects()].filter(rect => rect.width > 0).map(rect => Math.round(rect.top)));
      return tops.size;
    }
    return -1;
  }, text);
}

function scrollTo(page: Page, left: number) {
  return page.locator('.scroll, .rich-table-wrap').first().evaluate((node, x) => { node.scrollLeft = x; }, left);
}

const cases = [
  // A phone renders a data_table as a scrolling table; a table stacks into cards there.
  { block: 'data_table', widths: [390, 1440], overflow: 390 },
  { block: 'table', widths: [390, 660, 1440], overflow: 660 },
];

for (const { block, widths, overflow } of cases) {
  const url = (name: string) => `${entry}?case=${name}${block === 'table' ? '&block=table' : ''}`;
  for (const width of widths) {
    test.describe(`${block} ${width}px`, () => {
      test.use({ viewport: { width, height: 800 } });

      test('short values and headers are never truncated', async ({ page }, info) => {
        await page.goto(url('cars'));
        await expect(page.getByRole('table').locator('tbody > tr')).toHaveCount(2);
        const clipped = await clippedTexts(page);
        // 'Bez závad, …' is a short value in a free-text column: it keeps one line too.
        const short = ['Vůz', 'SPZ', 'STK do', 'Servisní historie', 'Audi A4 Avant', 'Škoda Octavia Combi', '7XY 4321', '5AB 1234', '11/2026', 'Bez závad, nová baterie 2025'];
        for (const text of short) expect(clipped).not.toContain(text);
        const stacked = block === 'table' && width < 640;
        for (const text of stacked ? ['Audi A4 Avant', '7XY 4321'] : short) expect(await lines(page, text)).toBe(1);
        // The service history column wraps (declared `wrap: true`) instead of widening the table.
        expect(await lines(page, 'Velký servis 2024, rozvody 2023, spojka 2021')).toBeGreaterThan(1);
        await page.screenshot({ path: info.outputPath(`${block}-${width}.png`) });
      });

      test('the first column stays in view while the table scrolls sideways', async ({ page }, info) => {
        test.skip(width !== overflow, 'only this width overflows as a table');
        await page.goto(url('cars'));
        const label = page.getByRole('table').getByText('Audi A4 Avant', { exact: true });
        const before = await label.boundingBox();
        await scrollTo(page, 400);
        await expect.poll(() => page.locator('.scroll, .rich-table-wrap').first().evaluate(node => node.scrollLeft)).toBeGreaterThan(50);
        const after = await label.boundingBox();
        expect(after!.x).toBeCloseTo(before!.x, 0);
        // The frozen label stays on top of the cells scrolling under it.
        const point = { x: after!.x + 4, y: after!.y + after!.height / 2 };
        expect(await page.evaluate(({ x, y }) => document.elementFromPoint(x, y)?.textContent?.trim(), point)).toBe('Audi A4 Avant');
        // Its cell is opaque in the reader's styles, so the scrolled cells do not show through.
        const background = await label.evaluate(node => getComputedStyle(node.closest('td')!).backgroundColor);
        expect(background).toMatch(/^rgb\(|^color\(srgb [\d.]+ [\d.]+ [\d.]+\)$/);
        if (block === 'data_table') {
          await page.getByRole('button', { name: 'Details · 7XY 4321', exact: true }).click();
          await expect(page.locator('dl[aria-label="Details · 7XY 4321"]')).toContainText('kontrola brzd');
        }
        await page.screenshot({ path: info.outputPath(`${block}-${width}-scrolled.png`) });
      });

      test('scrolled both ways, the header and the frozen column stay readable', async ({ page }, info) => {
        test.skip(width !== overflow, 'only this width overflows as a table');
        await page.goto(url('fleet'));
        const scroller = page.locator('.scroll, .rich-table-wrap').first();
        await scroller.evaluate(node => { node.scrollLeft = 400; node.scrollTop = 600; });
        await expect.poll(() => scroller.evaluate(node => node.scrollTop)).toBeGreaterThan(300);
        const frame = (await scroller.boundingBox())!;
        // The topmost painted element at the frame's top-left is the frozen header cell.
        const topLeft = await page.evaluate(({ x, y }) => document.elementFromPoint(x, y)?.closest('th')?.textContent?.trim(), { x: frame.x + 8, y: frame.y + 8 });
        expect(topLeft).toContain('SPZ');
        // A frozen body cell is painted on the left edge under the header.
        const leftCell = await page.evaluate(({ x, y }) => document.elementFromPoint(x, y)?.closest('td')?.textContent?.trim(), { x: frame.x + 40, y: frame.y + frame.height / 2 });
        expect(leftCell).toMatch(/^\d+AB \d{4}$/);
        // The totals row stays readable under the frozen first column.
        if (block === 'data_table') await expect(page.locator('tfoot')).toContainText('400');
        await page.screenshot({ path: info.outputPath(`${block}-${width}-fleet.png`) });
      });

      test('the sideways scroll hint fades into the table surface, never a bright bar', async ({ page }) => {
        test.skip(width !== overflow || block !== 'data_table', 'only a scrolling data_table draws the hint');
        await page.goto(url('cars'));
        const frame = page.locator('.scroll-frame');
        await expect(frame).toHaveClass(/overflow-right/);
        const hint = await frame.evaluate(element => {
          const style = getComputedStyle(element, '::after');
          const probe = document.createElement('span');
          probe.style.color = 'var(--rich-muted)';
          element.append(probe);
          const muted = getComputedStyle(probe).color;
          probe.remove();
          return { opacity: Number(style.opacity), background: style.backgroundImage, muted };
        });
        expect(hint.opacity).toBeGreaterThan(0);
        expect(hint.background).toContain('linear-gradient');
        // Fading from the muted text colour drew a bright vertical bar across the header and every row.
        expect(hint.background).not.toContain(hint.muted);
      });

      test('freeze_first_column: false lets the first column scroll away', async ({ page }) => {
        test.skip(width !== overflow, 'only this width overflows as a table');
        await page.goto(url('cars-unfrozen'));
        const label = page.getByRole('table').getByText('Audi A4 Avant', { exact: true });
        const before = await label.boundingBox();
        await scrollTo(page, 100);
        await expect.poll(async () => (await label.boundingBox())!.x).toBeLessThan(before!.x - 50);
      });
    });
  }
}
