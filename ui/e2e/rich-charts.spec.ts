import { mkdirSync } from 'node:fs';
import path from 'node:path';
import { expect, test, type Locator, type Page } from '@playwright/test';

const captureDir = process.env.RICH_CHARTS_CAPTURE_DIR;
const URL = '/rich-deliverable-fixture?scenario=chart-quality&surface=standalone&capture=viewer';

async function open(page: Page, query = '') {
  const problems: string[] = [];
  page.on('pageerror', (error) => problems.push(`pageerror: ${error.message}`));
  // The fixture route has no controller behind it; only unrelated API fetches may fail.
  page.on('console', (message) => {
    if (message.type() === 'error' && !message.text().startsWith('Failed to load resource')) problems.push(`console: ${message.text()}`);
  });
  // The browser reports a ResizeObserver loop as a window error event, not a thrown exception.
  await page.addInitScript(() => {
    window.addEventListener('error', (event) => {
      (window as unknown as { __errors: string[] }).__errors = [...((window as unknown as { __errors?: string[] }).__errors ?? []), event.message];
    });
  });
  await page.goto(`${URL}${query}`);
  const ready = page.locator('[data-chart-ready="true"]');
  // A cold dev server re-optimises chart.js on first use and drops the first load; reload once.
  try {
    await expect(ready).toHaveCount(4, { timeout: 20_000 });
  } catch {
    await page.reload();
    await expect(ready).toHaveCount(4, { timeout: 60_000 });
  }
  return problems;
}

const card = (page: Page, index: number) => page.locator('[data-rich-block-type="chart"]').nth(index);
const stackedCard = (page: Page) => card(page, 0);

async function expectClean(page: Page, problems: string[]) {
  const errors = await page.evaluate(() => (window as unknown as { __errors?: string[] }).__errors ?? []);
  expect(errors).toEqual([]);
  expect(problems).toEqual([]);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
}

async function swatch(row: Locator) {
  return row.locator('.swatch').first().evaluate((node) => getComputedStyle(node).backgroundColor);
}

async function longPress(target: Locator) {
  await target.evaluate(async (node) => {
    const init = { bubbles: true, pointerType: 'touch', isPrimary: true } as PointerEventInit;
    node.dispatchEvent(new PointerEvent('pointerdown', init));
    await new Promise((resolve) => setTimeout(resolve, 650));
    node.dispatchEvent(new PointerEvent('pointerup', init));
    node.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }));
  });
}

const isPhone = (page: Page) => (page.viewportSize()?.width ?? 0) < 600;

async function expandLegend(page: Page) {
  const toggle = stackedCard(page).locator('.rich-chart-legend-toggle');
  if (await toggle.count()) await toggle.click();
  await expect(stackedCard(page).getByTestId('rich-chart-legend-table')).toBeVisible();
}

test.describe('legend layout', () => {
  test('many series use a table on wide charts and a collapsed control on phones; few series stay inline', async ({ page }) => {
    const problems = await open(page);
    const legend = stackedCard(page).locator('.rich-chart-legend');
    if (isPhone(page)) {
      await expect(legend).toHaveAttribute('data-legend-mode', 'collapsed');
      await expect(stackedCard(page).getByTestId('rich-chart-legend-table')).toHaveCount(0);
      await expect(stackedCard(page).locator('.rich-chart-legend-toggle')).toContainText('22 series');
      await expandLegend(page);
      await expect(stackedCard(page).locator('.rich-chart-legend-toggle')).toHaveAttribute('aria-expanded', 'true');
    } else {
      // The reading column of a standalone document is narrower than a sidebar needs.
      await expect(legend).toHaveAttribute('data-legend-mode', /^table-/);
      await expect(legend).not.toHaveAttribute('data-legend-mode', 'collapsed');
      await expect(stackedCard(page).getByTestId('rich-chart-legend-table')).toBeVisible();
      await expect(stackedCard(page).locator('.rich-chart-legend-table thead th')).toHaveText(['Series', 'Last', 'Max', 'Total']);
    }
    await expect(stackedCard(page).locator('.rich-chart-legend-table tbody tr')).toHaveCount(22);
    // Few series keep the compact inline legend.
    await expect(card(page, 2).locator('.rich-chart-legend')).toHaveAttribute('data-legend-mode', 'inline');
    await expect(card(page, 2).locator('.rich-chart-legend-pill')).toHaveCount(3);
    await expectClean(page, problems);
  });

  test('clicking a column header sorts the legend', async ({ page }) => {
    await open(page);
    await expandLegend(page);
    const rows = stackedCard(page).locator('.rich-chart-legend-table tbody tr .label');
    await stackedCard(page).locator('.rich-chart-legend-table thead').getByRole('button', { name: /^Series/ }).click();
    const ascending = await rows.allTextContents();
    expect(ascending).toEqual([...ascending].sort((a, b) => a.localeCompare(b)));
    await stackedCard(page).locator('.rich-chart-legend-table thead').getByRole('button', { name: /^Series/ }).click();
    expect(await rows.allTextContents()).toEqual([...ascending].reverse());
  });
});

test.describe('isolation', () => {
  test('a click isolates one series, a second click restores all, and the data table follows', async ({ page }) => {
    const problems = await open(page);
    await expandLegend(page);
    const rows = stackedCard(page).locator('.rich-chart-legend-table tbody tr');
    const food = rows.filter({ hasText: 'Jídlo a potraviny' });
    await food.getByRole('button').click();
    await expect(food.getByRole('button')).toHaveAttribute('aria-pressed', 'true');
    await expect(stackedCard(page).locator('.rich-chart-legend-table tbody tr.inactive')).toHaveCount(21);
    await expect(stackedCard(page).getByRole('button', { name: 'Show all' })).toBeVisible();
    await stackedCard(page).locator('.rich-chart-fallback summary').click();
    await expect(stackedCard(page).locator('.rich-chart-fallback thead th')).toHaveText(['Month', 'Jídlo a potraviny']);
    await food.getByRole('button').click();
    await expect(stackedCard(page).locator('.rich-chart-legend-table tbody tr.inactive')).toHaveCount(0);
    await expect(stackedCard(page).getByRole('button', { name: 'Show all' })).toHaveCount(0);
    await expectClean(page, problems);
  });

  test('modifier-click on desktop and long-press on touch add and remove series', async ({ page }) => {
    await open(page);
    await expandLegend(page);
    const rows = stackedCard(page).locator('.rich-chart-legend-table tbody tr');
    const food = rows.filter({ hasText: 'Jídlo a potraviny' });
    const animals = rows.filter({ hasText: 'Zvířata' });
    await food.getByRole('button').click();
    if (isPhone(page)) await longPress(animals.getByRole('button'));
    else await animals.getByRole('button').click({ modifiers: ['ControlOrMeta'] });
    await expect(stackedCard(page).locator('.rich-chart-legend-table tbody tr.inactive')).toHaveCount(20);
    await expect(stackedCard(page).getByTestId('rich-chart-legend-filter')).toHaveText('2 shown');
    if (isPhone(page)) await longPress(animals.getByRole('button'));
    else await animals.getByRole('button').click({ modifiers: ['ControlOrMeta'] });
    await expect(stackedCard(page).locator('.rich-chart-legend-table tbody tr.inactive')).toHaveCount(21);
    await stackedCard(page).getByRole('button', { name: 'Show all' }).click();
    await expect(stackedCard(page).locator('.rich-chart-legend-table tbody tr.inactive')).toHaveCount(0);
  });

  test('inline pills isolate too and are keyboard operable', async ({ page }) => {
    await open(page);
    const pills = card(page, 2).locator('.rich-chart-legend-pill');
    await pills.nth(1).focus();
    await page.keyboard.press('Enter');
    await expect(pills.nth(1)).toHaveAttribute('aria-pressed', 'true');
    await expect(pills.nth(0)).toHaveAttribute('aria-pressed', 'false');
    await card(page, 2).getByRole('button', { name: 'Show all' }).press('Enter');
    await expect(pills.nth(0)).toHaveAttribute('aria-pressed', 'true');
  });
});

test.describe('tooltip and axes', () => {
  test('lists non-zero series by value, descending, with a total', async ({ page }) => {
    const problems = await open(page);
    const canvas = stackedCard(page).locator('canvas');
    const tooltip = stackedCard(page).getByTestId('rich-chart-tooltip');
    let box = { x: 0, y: 0, width: 0, height: 0 };
    let read!: { values: string[]; total: string; x: number; width: number; height: number };
    // The first layout pass can move or redraw the chart right after load; retry the whole gesture until it settles.
    await expect(async () => {
      await canvas.scrollIntoViewIfNeeded();
      box = (await canvas.boundingBox())!;
      const point = { x: box.width * 0.6, y: box.height * 0.5 };
      if (isPhone(page)) await page.touchscreen.tap(box.x + point.x, box.y + point.y);
      else await canvas.hover({ position: point });
      await expect(tooltip).toBeVisible({ timeout: 1500 });
      read = await tooltip.evaluate((node) => {
        const rect = node.getBoundingClientRect();
        return {
          values: [...node.querySelectorAll('.tip-row:not(.tip-total):not(.tip-more) .tip-value')].map((item) => item.textContent ?? ''),
          total: node.querySelector('.tip-total')?.textContent ?? '',
          x: rect.x, width: rect.width, height: rect.height,
        };
      });
      expect(read.width).toBeGreaterThan(0);
    }).toPass({ timeout: 20_000 });
    const numbers = read.values.map((value) => Number.parseFloat(value.replace(/\s/g, '').replace(',', '.')));
    expect(numbers.length).toBeGreaterThan(1);
    expect(numbers.length).toBeLessThanOrEqual(isPhone(page) ? 4 : 12);
    expect(numbers).toEqual([...numbers].sort((a, b) => b - a));
    expect(numbers.every((value) => value !== 0)).toBe(true);
    expect(read.total).toContain('Total');
    // The panel stays inside the chart and does not cover all of it on a phone.
    expect(read.x).toBeGreaterThanOrEqual(box.x - 1);
    expect(read.x + read.width).toBeLessThanOrEqual(box.x + box.width + 1);
    if (isPhone(page)) expect(read.height).toBeLessThan(box.height * 0.6);
    await expectClean(page, problems);
  });

  test('the data table lists months chronologically although series mention them out of order', async ({ page }) => {
    await open(page);
    await stackedCard(page).locator('.rich-chart-fallback summary').click();
    const labels = await stackedCard(page).locator('.rich-chart-fallback tbody tr th').allTextContents();
    expect(labels).toHaveLength(24);
    expect(labels[0]).toBe('2024-11');
    expect(labels[23]).toBe('2026-10');
    expect(labels).toEqual([...labels].sort());
  });
});

test.describe('colours', () => {
  test('a series keeps its colour across charts with different series sets and after isolation', async ({ page }) => {
    await open(page);
    await expandLegend(page);
    const inTable = stackedCard(page).locator('.rich-chart-legend-table tbody tr').filter({ hasText: 'Jídlo a potraviny' });
    const inPill = card(page, 1).locator('.rich-chart-legend-pill').filter({ hasText: 'Jídlo a potraviny' });
    const colour = await swatch(inTable);
    expect(await swatch(inPill)).toBe(colour);
    await inTable.getByRole('button').click();
    expect(await swatch(inTable)).toBe(colour);
    await inTable.getByRole('button').click();
    const all = await stackedCard(page).locator('.rich-chart-legend-table tbody tr').evaluateAll((nodes) =>
      nodes.map((node) => getComputedStyle(node.querySelector('.swatch')!).backgroundColor));
    expect(new Set(all).size).toBe(22);
  });

  test('colours follow the theme and skin live', async ({ page }) => {
    await open(page);
    await expandLegend(page);
    const row = stackedCard(page).locator('.rich-chart-legend-table tbody tr').first();
    const before = await swatch(row);
    const tooltipSurface = () => stackedCard(page).getByTestId('rich-chart-tooltip').evaluate((node) => getComputedStyle(node).backgroundColor);
    const surfaceBefore = await tooltipSurface();
    // Flip the document to the other mode.
    await page.evaluate(() => {
      const root = document.querySelector('[data-testid="rich-deliverable"]')!;
      const next = root.getAttribute('data-viewer-theme') === 'light' ? 'dark' : 'light';
      root.setAttribute('data-viewer-theme', next);
      root.setAttribute('data-resolved-theme', next);
    });
    await expect.poll(() => swatch(row)).not.toBe(before);
    expect(await tooltipSurface()).not.toBe(surfaceBefore);
    const light = await swatch(row);
    // A custom skin changes the accent token the palette is derived from.
    await page.addStyleTag({ content: '[data-testid="rich-deliverable"] { --rich-accent: rgb(37 99 235) !important; }' });
    await page.evaluate(() => document.querySelector('[data-testid="rich-deliverable"]')!.setAttribute('data-theme-family', 'blue-skin'));
    await expect.poll(() => swatch(row)).not.toBe(light);
  });
});

test.describe('other chart types', () => {
  test('line and donut render without overflow, with the formatted donut legend', async ({ page }) => {
    const problems = await open(page);
    await expect(card(page, 3).locator('[data-chart-category="Chrome"]')).toBeVisible();
    await expect(card(page, 2).locator('canvas')).toBeVisible();
    await expectClean(page, problems);
  });

  test('a drawn time line has no second shape behind it, and a tap leaves nothing behind', async ({ page }) => {
    const problems = await open(page);
    const line = card(page, 2);
    // Once Chart.js has drawn the series, the static loading shape is gone.
    await expect(line.locator('.rich-chart-canvas.chart-ready')).toBeVisible();
    await expect(line.getByTestId('rich-chart-baseline')).toHaveCount(0);

    const canvas = line.locator('canvas');
    const tooltip = line.getByTestId('rich-chart-tooltip');
    const tapCentre = async () => {
      await canvas.evaluate((element) => element.scrollIntoView({ block: 'center' }));
      const box = (await canvas.boundingBox())!;
      const point = { x: box.x + box.width * 0.5, y: box.y + box.height * 0.5 };
      if (isPhone(page)) await page.touchscreen.tap(point.x, point.y);
      else await page.mouse.click(point.x, point.y);
    };
    await canvas.evaluate((element) => element.scrollIntoView({ block: 'center' }));
    const height = await line.evaluate((element) => element.getBoundingClientRect().height);
    await tapCentre();
    await expect(tooltip).toBeVisible();
    // The tap shows the tooltip only; nothing is added below the chart.
    expect(await line.evaluate((element) => element.getBoundingClientRect().height)).toBe(height);

    if (isPhone(page)) {
      // A touch tooltip behaves like hover: scrolling hides it...
      await line.evaluate((element) => {
        // The viewer may scroll inside a panel rather than the window.
        let scroller = element.parentElement;
        while (scroller && !(scroller.scrollHeight > scroller.clientHeight && /auto|scroll/.test(getComputedStyle(scroller).overflowY))) {
          scroller = scroller.parentElement;
        }
        const target = scroller ?? document.scrollingElement!;
        const before = target.scrollTop;
        target.scrollTo({ top: before - 120, behavior: 'instant' });
        if (target.scrollTop === before) throw new Error('the page did not scroll');
      });
      await expect(tooltip).toBeHidden();
      // ...and so does a tap outside the chart.
      await tapCentre();
      await expect(tooltip).toBeVisible();
      const outside = (await page.getByRole('heading').first().boundingBox())!;
      await page.touchscreen.tap(outside.x + 4, outside.y + outside.height / 2);
      await expect(tooltip).toBeHidden();
    }
    await expectClean(page, problems);
  });
});

test.describe('captures', () => {
  test.skip(!captureDir, 'set RICH_CHARTS_CAPTURE_DIR to capture screenshots');

  const skins = [
    { name: 'dark', theme: 'dark', family: 'classic', css: '' },
    { name: 'light', theme: 'light', family: 'classic', css: '' },
    { name: 'gruvbox-light', theme: 'light', family: 'gruvbox', css: '' },
    { name: 'blue-dark', theme: 'dark', family: 'classic', css: ':root { --color-accent: 59 130 246 !important; }' },
  ];
  for (const skin of skins) {
    test(`screenshot ${skin.name}`, async ({ page }, testInfo) => {
      await open(page, `&theme=${skin.theme}`);
      await page.evaluate((family) => { document.documentElement.dataset.themeFamily = family; }, skin.family);
      if (skin.css) await page.addStyleTag({ content: skin.css });
      if (isPhone(page)) await stackedCard(page).locator('.rich-chart-legend-toggle').click();
      await page.waitForTimeout(600);
      mkdirSync(captureDir!, { recursive: true });
      const canvas = stackedCard(page).locator('canvas');
      const box = (await canvas.boundingBox())!;
      if (isPhone(page)) await page.touchscreen.tap(box.x + box.width * 0.5, box.y + box.height * 0.4);
      else await canvas.hover({ position: { x: box.width * 0.5, y: box.height * 0.4 } });
      await page.waitForTimeout(400);
      await page.screenshot({ path: path.join(captureDir!, `${testInfo.project.name}-${skin.name}-stacked.png`), fullPage: false,
        clip: undefined });
      await card(page, 2).scrollIntoViewIfNeeded();
      await card(page, 3).screenshot({ path: path.join(captureDir!, `${testInfo.project.name}-${skin.name}-donut.png`) });
      await card(page, 2).screenshot({ path: path.join(captureDir!, `${testInfo.project.name}-${skin.name}-line.png`) });
    });
  }
});
