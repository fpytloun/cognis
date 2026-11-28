import { expect, test, type Locator, type Page } from '@playwright/test';

/**
 * The shared time-range picker inside each real consumer, in an app-like shell with a sidebar,
 * a sticky header and page content. Desktop popovers keep quick and absolute panes side by side,
 * stay in the viewport next to the trigger and paint above the page; phones use a bottom sheet.
 */
const surfaces = ['usage', 'work', 'library', 'rich-filter', 'rich-action'] as const;
type Surface = typeof surfaces[number];

async function openSurface(page: Page, surface: Surface, theme: string): Promise<void> {
  // Library facets are the only API reads; this fixture has no backend.
  await page.route(url => url.pathname.startsWith('/api/'), route => route.fulfill({
    json: { groups: [], items: [], next_cursor: null },
  }));
  // Rich documents follow the system scheme; keep it consistent with the app theme.
  await page.emulateMedia({ colorScheme: theme as 'light' | 'dark' });
  await page.goto(`/e2e/fixtures/time-range/index.html?surface=${surface}&theme=${theme}`);
  if (surface === 'library') await page.getByRole('button', { name: /^Filters/ }).click();
  // Phone Rich documents fold filters into a compact disclosure.
  if (surface === 'rich-filter') {
    const group = page.locator('.rich-filter-group');
    await group.waitFor();
    if (!await group.evaluate(node => (node as HTMLDetailsElement).open)) await group.locator('> summary').click();
  }
  if (surface === 'rich-action') {
    await page.getByRole('cell', { name: 'Weekly' }).waitFor();
    await page.getByRole('row', { name: /Weekly/ }).locator('summary, button[aria-haspopup="dialog"]').first().click();
  }
}

function box(locator: Locator) {
  return locator.evaluate(node => {
    const rect = node.getBoundingClientRect();
    return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom };
  });
}

async function hits(locator: Locator): Promise<boolean> {
  return locator.evaluate(node => {
    const rect = node.getBoundingClientRect();
    const target = document.elementFromPoint(rect.left + rect.width / 2, rect.top + Math.min(12, rect.height / 2));
    return node.contains(target);
  });
}

// The dev server compiles each consumer's module graph on first load; do that outside the timed tests.
test.beforeAll(async ({ browser, baseURL }) => {
  test.setTimeout(600_000);
  const page = await browser.newPage();
  await page.route(url => url.pathname.startsWith('/api/'), route => route.fulfill({ json: { groups: [], items: [], next_cursor: null } }));
  for (const surface of surfaces) {
    await page.goto(`${baseURL}/e2e/fixtures/time-range/index.html?surface=${surface}`);
    await page.locator('.time-range-picker, .rich-filter-group, [data-testid="resource-browser"], table').first()
      .waitFor({ timeout: 300_000 });
  }
  await page.close();
});

for (const theme of ['light', 'dark']) {
  for (const surface of surfaces) {
    test(`${surface} ${theme}: picker panes stay separate and on top`, async ({ page, isMobile }, testInfo) => {
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      await openSurface(page, surface, theme);
      const trigger = page.locator('.time-range-picker .trigger').last();
      await trigger.click();
      const panel = page.locator('.time-range-panel').last();
      const dialog = page.locator('[role="dialog"]').filter({ has: panel }).last();
      const quick = panel.locator(':scope > section').first();
      const absolute = panel.locator(':scope > section').nth(1);
      await expect(absolute.locator('[role="grid"], table').first()).toBeVisible();
      // Two animation frames for anchoring and the sheet transition to settle.
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
      await page.waitForTimeout(350);
      await page.screenshot({ path: testInfo.outputPath(`${surface}-${theme}.png`) });

      const viewport = page.viewportSize()!;
      const [q, a, d] = [await box(quick), await box(absolute), await box(dialog)];
      expect(d.left).toBeGreaterThanOrEqual(-1);
      expect(d.right).toBeLessThanOrEqual(viewport.width + 1);
      expect(d.top).toBeGreaterThanOrEqual(-1);
      expect(d.bottom).toBeLessThanOrEqual(viewport.height + 1);
      if (isMobile) {
        expect(q.bottom).toBeLessThanOrEqual(a.top + 1);
      } else {
        expect(q.right).toBeLessThanOrEqual(a.left + 1);
        expect(Math.abs(q.top - a.top)).toBeLessThanOrEqual(2);
        const sidebar = await box(page.getByTestId('sidebar'));
        expect(d.left).toBeGreaterThanOrEqual(sidebar.right - 1);
        const anchor = await box(trigger);
        expect(d.top >= anchor.bottom - 1 || d.bottom <= anchor.top + 1).toBe(true);
        expect(await dialog.evaluate(node => node.scrollHeight <= node.clientHeight + 1)).toBe(true);
      }
      expect(await hits(quick)).toBe(true);
      expect(await hits(absolute.locator('[role="grid"], table').first())).toBe(true);

      await absolute.getByRole('button', { name: /\b15\b/ }).first().click();
      await expect(dialog).toBeVisible();
      expect(errors).toEqual([]);
    });
  }
}
