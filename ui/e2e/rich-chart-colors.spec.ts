import { mkdirSync } from 'node:fs';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';

const captureDir = process.env.RICH_CHARTS_CAPTURE_DIR;

const PALETTES = [
  { name: 'paper-light', family: 'paper', theme: 'light' },
  { name: 'classic-dark', family: 'classic', theme: 'dark' },
  { name: 'gruvbox-dark', family: 'gruvbox', theme: 'dark' },
] as const;

/** An account theme family renders the embedded viewer in the app's palette; none shows the independent reader palette. */
async function open(page: Page, theme = 'dark', family?: string) {
  const surface = family ? 'embedded' : 'standalone';
  await page.goto(`/rich-deliverable-fixture?scenario=chart-colors&surface=${surface}&capture=viewer&theme=${theme}`);
  if (family) {
    // The app projects its stored family on start; switch it afterwards, as the theme picker does.
    await expect(page.getByTestId('rich-deliverable')).toHaveAttribute('data-theme-family', /./);
    await page.evaluate(({ family, theme }) => {
      document.documentElement.dataset.themeFamily = family;
      document.documentElement.dataset.resolvedTheme = theme;
    }, { family, theme });
    await expect(page.getByTestId('rich-deliverable')).toHaveAttribute('data-theme-family', family);
    await expect(page.getByTestId('rich-deliverable')).toHaveAttribute('data-resolved-theme', theme);
  }
  const ready = page.locator('[data-chart-ready="true"]');
  try {
    await expect(ready).toHaveCount(3, { timeout: 20_000 });
  } catch {
    await page.reload();
    await expect(ready).toHaveCount(3, { timeout: 60_000 });
  }
}

const card = (page: Page, index: number) => page.locator('[data-rich-block-type="chart"]').nth(index);

/** Legend swatch colour by series label in one chart. */
async function swatches(page: Page, index: number): Promise<Record<string, string>> {
  return card(page, index).locator('.rich-chart-legend-pill').evaluateAll((pills) => Object.fromEntries(pills.map((pill) => [
    pill.querySelector('.label')?.textContent?.trim() ?? pill.textContent?.trim() ?? '',
    getComputedStyle(pill.querySelector('.swatch')!).backgroundColor,
  ])));
}

/** What a CSS colour resolves to inside the rich root, as computed `rgb()`. */
async function resolved(page: Page, color: string): Promise<string> {
  return page.locator('[data-testid="rich-deliverable"]').evaluate((root, value) => {
    const probe = document.createElement('span');
    probe.style.color = value;
    root.append(probe);
    const result = getComputedStyle(probe).color;
    probe.remove();
    return result;
  }, color);
}

test('a series keeps one colour across charts with different series sets, and after isolating', async ({ page }) => {
  await open(page);
  const first = await swatches(page, 0);
  const second = await swatches(page, 1);

  // "Bydlení" and "Elektronika" collide by hash; the document map still keeps "Elektronika" alike.
  expect(second.Elektronika).toBe(first.Elektronika);
  expect(first.Bydlení).not.toBe(first.Elektronika);
  expect(second.Doprava).not.toBe(second.Elektronika);
  // Hue-pinned and exact-pinned series.
  expect(first['Jídlo a potraviny']).toBe(await resolved(page, 'rgb(var(--chart-hue-cyan))'));
  expect(second['Jídlo a potraviny']).toBe(first['Jídlo a potraviny']);
  expect(first.Hypotéka).toBe('rgb(185, 28, 28)');
  expect(second.Hypotéka).toBe('rgb(185, 28, 28)');

  await card(page, 1).locator('.rich-chart-legend-pill').filter({ hasText: 'Elektronika' }).click();
  await expect(card(page, 1).getByRole('button', { name: 'Show all' })).toBeVisible();
  expect((await swatches(page, 1)).Elektronika).toBe(first.Elektronika);
  expect(await swatches(page, 0)).toEqual(first);
});

for (const palette of PALETTES) {
  test(`hue tokens follow the ${palette.name} theme; exact colours stay`, async ({ page }) => {
    await open(page, palette.theme, palette.family);
    const hues = await swatches(page, 2);
    for (const token of ['cyan', 'rose', 'amber', 'black', 'gray', 'violet']) {
      const label = token[0].toUpperCase() + token.slice(1);
      expect(hues[label]).toBe(await resolved(page, `rgb(var(--chart-hue-${token}))`));
    }
    expect(new Set(Object.values(hues)).size).toBe(6);
    expect((await swatches(page, 0)).Hypotéka).toBe('rgb(185, 28, 28)');
  });
}

test('the same token differs between Paper, Classic dark and Gruvbox dark, and switching themes recolours live', async ({ page }) => {
  await open(page, 'light', 'porcelain');
  const seen = new Set<string>();
  let previous = (await swatches(page, 2)).Cyan;
  for (const palette of PALETTES) {
    await page.evaluate(({ family, theme }) => {
      document.documentElement.dataset.themeFamily = family;
      document.documentElement.dataset.resolvedTheme = theme;
    }, palette);
    await expect.poll(async () => (await swatches(page, 2)).Cyan).not.toBe(previous);
    previous = (await swatches(page, 2)).Cyan;
    expect(previous).toBe(await resolved(page, 'rgb(var(--chart-hue-cyan))'));
    seen.add(previous);
  }
  expect(seen.size).toBe(3);
});

test.describe('captures', () => {
  test.skip(!captureDir, 'set RICH_CHARTS_CAPTURE_DIR to capture screenshots');

  for (const palette of [...PALETTES, { name: 'reader-dark', family: '', theme: 'dark' }]) {
    test(`screenshot ${palette.name}`, async ({ page }, testInfo) => {
      await open(page, palette.theme, palette.family || undefined);
      if (!palette.family) {
        // The independent reader palette: no account theme family on the page.
        await page.evaluate(() => { delete document.documentElement.dataset.themeFamily; });
      }
      await page.waitForTimeout(600);
      mkdirSync(captureDir!, { recursive: true });
      const prefix = `${testInfo.project.name}-${palette.name}`;
      for (const [index, name] of ['colliding', 'line', 'hues'].entries()) {
        await card(page, index).scrollIntoViewIfNeeded();
        await page.waitForTimeout(300);
        await card(page, index).screenshot({ path: path.join(captureDir!, `${prefix}-${name}.png`) });
      }
    });
  }
});
