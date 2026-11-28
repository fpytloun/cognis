import { devices, expect, test, type Page } from '@playwright/test';

/** Viewport scroll and the gap between the sticky page bar and the document content top. */
async function contentTop(page: Page) {
  return page.evaluate(() => {
    const bar = document.querySelector('.rich-page-navigation')!.getBoundingClientRect();
    const content = document.querySelector('[id*="-pages-panel-"]')!.getBoundingClientRect();
    return { scroll: Math.round(window.scrollY), gap: Math.round(content.top - bar.bottom) };
  });
}

/** Each date or time field that extends past the card or filter that holds it. */
async function overflowingDateFields(page: Page) {
  return page.evaluate(() => Array.from(document.querySelectorAll<HTMLInputElement>(
    'input[type="date"], input[type="time"], input[type="datetime-local"]',
  )).filter(input => input.getClientRects().length > 0).flatMap(input => {
    const card = input.closest('form, fieldset, [data-rich-block-type]')!.getBoundingClientRect();
    const box = input.getBoundingClientRect();
    const style = getComputedStyle(input);
    const appearance = style.appearance || style.getPropertyValue('-webkit-appearance');
    return box.left < card.left - 1 || box.right > card.right + 1 || appearance !== 'none'
      ? [`${input.type} ${Math.round(box.width)}px in ${Math.round(card.width)}px, appearance ${appearance}`] : [];
  }));
}

const fixtureUrl = process.env.COGNIS_RICH_LIVE_FIXTURE_URL;
test.skip(!fixtureUrl, 'Requires the disposable pages controller fixture');

test('each page evaluates when first shown and returns without evaluating again', async ({ browser, request }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  const page = await context.newPage();
  try {
    await request.post(fixtureUrl!, { data: { operation: 'reset' } });
    const fixture = await (await request.get(fixtureUrl!)).json();
    await context.setExtraHTTPHeaders({ Authorization: `Bearer ${fixture.access_token}` });
    const loads: string[] = [];
    page.on('request', item => {
      const url = new URL(item.url());
      if (url.pathname.endsWith('/data')) loads.push(url.searchParams.get('page') ?? 'document');
    });
    const pageTab = (name: string) => page.getByRole('tablist', { name: 'Document pages' }).getByRole('tab', { name, exact: true });
    const allBeans = page.locator('.rich-metric').filter({ hasText: 'All beans' });
    const rows = page.locator('.rich-data-table tbody tr');
    const loadsAfter = async (action: () => Promise<void>) => {
      const before = loads.length;
      await action();
      // The opening document event and the fixture reset's source events also revalidate.
      await page.waitForTimeout(1000);
      return loads.slice(before);
    };
    const opened = await loadsAfter(async () => {
      await page.goto(`${fixture.view_url}#overview`);
      await expect(allBeans).toContainText('1000');
    });
    expect(new Set(opened)).toEqual(new Set(['overview']));
    expect(await loadsAfter(async () => {
      await pageTab('Data').click();
      await expect(rows).toHaveCount(3);
    })).toEqual(['data']);
    expect(await loadsAfter(async () => {
      await pageTab('Overview').click();
      await expect(allBeans).toContainText('1000');
      await pageTab('Data').click();
      await expect(rows).toHaveCount(3);
    })).toEqual([]);

    // Params are document-wide: a filter reloads the shown page now and every other page
    // when it is shown next, with the same value on each page.
    const filtered = await loadsAfter(async () => {
      await page.getByRole('searchbox', { name: 'Find coffee' }).fill('Alpha');
      await expect(rows).toHaveCount(2);
    });
    expect(new Set(filtered)).toEqual(new Set(['data']));
    expect(await loadsAfter(async () => {
      await pageTab('Shared').click();
      await expect(page.getByRole('searchbox', { name: 'Find coffee' })).toHaveValue('Alpha');
      await expect(page.locator('.rich-metric').filter({ hasText: 'Matching beans' })).toContainText('500');
    })).toEqual(['shared']);
    expect(await loadsAfter(async () => {
      await pageTab('Overview').click();
      await expect(allBeans).toContainText('1000');
    })).toEqual(['overview']);

    // A source write reloads the shown page, and a loaded page revalidates when shown again.
    await pageTab('Data').click();
    await expect(rows).toHaveCount(2);
    await request.post(fixtureUrl!, { data: { operation: 'deliver' } });
    await expect(rows).toHaveCount(3);
    await pageTab('Overview').click();
    await expect(allBeans).toContainText('1500');
    await expect(page.locator('.rich-metric').filter({ hasText: 'Recorded stock' })).toContainText('625');
    expect(loads).not.toContain('document');
  } finally { await context.close(); }
});

for (const width of [390, 1440]) {
  test(`pages, local/shared filters, tabs and actions at ${width}px`, async ({ browser, browserName, request }, info) => {
    // Phone WebKit runs as an iPhone: Safari user agent, touch and its device pixel ratio.
    const phone = browserName === 'webkit' ? { ...devices['iPhone 13'], viewport: { width, height: 844 } }
      : { viewport: { width, height: 844 }, isMobile: true, hasTouch: true };
    const context = await browser.newContext({
      ...(width === 390 ? phone : { viewport: { width, height: 844 } }),
      reducedMotion: 'reduce',
    });
    const page = await context.newPage();
    const errors: string[] = [];
    // WebKit reports a spec-defined notice when lazy page content resizes the observed
    // document root during observer delivery; the notification moves to the next frame.
    const deferredResizeNotice = 'ResizeObserver loop completed with undelivered notifications.';
    page.on('pageerror', error => { if (error.message !== deferredResizeNotice) errors.push(error.message); });
    try {
      await request.post(fixtureUrl!, { data: { operation: 'reset' } });
      const fixture = await (await request.get(fixtureUrl!)).json();
      await context.setExtraHTTPHeaders({ Authorization: `Bearer ${fixture.access_token}` });
      await page.goto(`${fixture.view_url}#data`);
      const pageTab = (name: string) => page.getByRole('tablist', { name: 'Document pages' }).getByRole('tab', { name, exact: true });
      await expect(pageTab('Data')).toHaveAttribute('aria-selected', 'true');
      const filters = page.locator('.rich-filter-group');
      const filterToggle = filters.locator('summary');
      if (width === 390) {
        // A bordered button with an icon, even before any filter is active.
        await expect(filterToggle).toBeVisible();
        await expect(filterToggle).toHaveText('Filters');
        await expect(filters).not.toHaveAttribute('open');
        await expect(filterToggle.locator('svg')).toBeVisible();
        expect(await filterToggle.evaluate(node => parseFloat(getComputedStyle(node).borderTopWidth))).toBeGreaterThan(0);
        await expect(page.getByRole('searchbox', { name: 'Find coffee' })).toBeHidden();
        await filterToggle.click();
      } else {
        await expect(filterToggle).toBeHidden();
      }
      await page.getByRole('searchbox', { name: 'Find coffee' }).fill('Alpha');
      await expect(page.locator('.rich-data-table tbody tr')).toHaveCount(2);
      await expect(filters.getByLabel('1 active filters')).toHaveText('1');
      if (width === 390) {
        await expect(filterToggle).toHaveText('Filters1');
        // The badge digit must be readable against its own background.
        expect(await filters.locator('.filter-count').evaluate(node => {
          const style = getComputedStyle(node);
          return style.color !== style.backgroundColor;
        })).toBe(true);
        await page.screenshot({ path: info.outputPath(`filters-open-${width}.png`) });
      }
      await pageTab('Shared').click();
      if (width === 390) await filterToggle.click();
      await expect(page.getByRole('searchbox', { name: 'Find coffee' })).toHaveValue('Alpha');
      await expect(page.locator('.rich-metric')).toContainText('500');
      await expect(filters.getByLabel('1 active filters')).toHaveText('1');
      await pageTab('Studio').click();
      if (width === 390) {
        await expect(filterToggle).toHaveText('Filters');
        await filterToggle.click();
      }
      await expect(filters.locator('.filter-count')).toHaveCount(0);
      // The date range filter is a preset range picker; the action keeps its date field.
      await expect(page.getByRole('group', { name: 'Dates' }).getByRole('button', { name: 'Previous range' })).toBeVisible();
      await expect(page.getByLabel('As of', { exact: true })).toBeVisible();
      expect(await overflowingDateFields(page)).toEqual([]);
      await page.screenshot({ path: info.outputPath(`studio-${width}.png`), fullPage: true });
      await expect(page.getByRole('button', { name: 'Save filters as defaults' })).toHaveCount(0);
      await pageTab('Overview').click();
      await expect(page.getByText('Unfiltered content stays put.')).toBeVisible();
      await expect(page.locator('.rich-metric').filter({ hasText: 'All beans' })).toContainText('1000');
      await expect(page.getByText('Filters', { exact: true })).toHaveCount(0);
      await expect(page.locator('.rich-filter-group')).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Save filters as defaults' })).toHaveCount(0);
      expect(new URL(page.url()).hash).toBe('#overview');
      await page.goBack();
      await expect(pageTab('Studio')).toHaveAttribute('aria-selected', 'true');
      await pageTab('Data').click();
      const tocTrigger = page.getByRole('button', { name: 'Open table of contents' }).first();
      if (await tocTrigger.isVisible()) await tocTrigger.click();
      const toc = width === 390
        ? page.getByRole('dialog', { name: 'Table of contents' })
        : page.getByRole('complementary', { name: 'Table of contents' });
      await expect(toc.getByRole('button', { name: 'Selected purchases', exact: true })).toBeVisible();
      await expect(toc.getByText('Studio notes')).toHaveCount(0);
      await toc.getByRole('button', { name: 'Selected purchases', exact: true }).click();
      expect(new URL(page.url()).hash).toBe('#data');
      await page.reload();
      await expect(pageTab('Data')).toHaveAttribute('aria-selected', 'true');
      await expect(page.locator('.rich-data-table tbody tr')).toHaveCount(2);
      await page.getByRole('link', { name: 'Jump to selected purchases' }).click();
      expect(new URL(page.url()).hash).toBe('#data');
      await page.reload();
      await expect(pageTab('Data')).toHaveAttribute('aria-selected', 'true');
      const views = page.getByRole('tablist', { name: 'Purchase views' });
      await views.getByRole('tab', { name: 'Notes' }).focus();
      await page.keyboard.press('End');
      await expect(views.getByRole('tab', { name: 'Chart' })).toHaveAttribute('aria-selected', 'true');
      const canvas = page.locator('[data-rich-block-type="chart"] canvas');
      await expect.poll(() => canvas.evaluate(node => {
        const el = node as HTMLCanvasElement;
        return el.width > 0 && el.getBoundingClientRect().width > 200
          && el.getContext('2d')!.getImageData(0, 0, el.width, el.height).data.some(value => value !== 0);
      })).toBe(true);
      await page.keyboard.press('Home');
      await expect(page.getByText('Alternative notes.')).toBeVisible();
      await page.keyboard.press('ArrowRight');
      await expect(canvas).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      await page.screenshot({ path: info.outputPath(`pages-${width}.png`), fullPage: true });
      if (width === 390) {
        await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
        await expect.poll(async () => {
          const bar = await page.locator('.rich-page-navigation').boundingBox();
          return bar !== null && bar.y >= 0 && bar.y + bar.height <= 844;
        }).toBe(true);
        await page.screenshot({ path: info.outputPath(`pages-sticky-${width}.png`) });
      }
      if (width === 1440) {
        // The page bar starts in the same column as the content.
        const firstTab = (await pageTab('Overview').boundingBox())!;
        const columns = await page.evaluate(() => {
          const document_ = document.querySelector('[id*="-pages-panel-"]')!.closest('.rich-document')!;
          const padding = parseFloat(getComputedStyle(document_).paddingLeft);
          return [document_.getBoundingClientRect().left + padding];
        });
        expect(columns.map(left => Math.round(Math.abs(left - firstTab.x)))).toEqual([0]);
        await page.screenshot({ path: info.outputPath(`page-bar-${width}.png`) });
      }
      // At the top the content starts right under the unstuck header and page bar.
      await page.evaluate(() => window.scrollTo(0, 0));
      const atContentTop = await contentTop(page);
      expect(atContentTop.scroll).toBe(0);
      expect(atContentTop.gap).toBeGreaterThanOrEqual(0);
      await page.evaluate(() => window.scrollTo(0, 400));
      await expect.poll(async () => (await contentTop(page)).scroll).toBeGreaterThan(100);
      await pageTab('Data').click();
      await expect.poll(() => contentTop(page)).toEqual(atContentTop);
      await page.evaluate(() => window.scrollTo(0, 300));
      await expect.poll(async () => (await contentTop(page)).scroll).toBeGreaterThan(100);
      const dataScroll = (await contentTop(page)).scroll;
      await pageTab('Shared').click();
      await expect.poll(() => contentTop(page)).toEqual(atContentTop);
      await page.goBack();
      await expect(pageTab('Data')).toHaveAttribute('aria-selected', 'true');
      await expect.poll(async () => Math.abs((await contentTop(page)).scroll - dataScroll)).toBeLessThanOrEqual(2);
      // Leaving right after a restore lands at the next page's top and stays there while it renders.
      await pageTab('Shared').click();
      await expect.poll(() => contentTop(page)).toEqual(atContentTop);
      // Late content, like a live block whose data arrives after the switch, grows the page.
      await page.locator('[id*="-pages-panel-"]').evaluate(panel => {
        panel.append(Object.assign(document.createElement('div'), { style: 'height: 900px' }));
      });
      await page.waitForTimeout(1600);
      expect(await contentTop(page)).toEqual(atContentTop);
      await pageTab('Studio').click();
      const action = page.getByRole('form', { name: 'Calibrate stock', exact: true });
      await action.getByRole('spinbutton', { name: 'Grams', exact: true }).fill('850');
      await action.getByRole('button', { name: 'Calibrate stock', exact: true }).click();
      await page.getByRole('button', { name: 'Confirm and run', exact: true }).click();
      await expect(action).toContainText('Queued');
      // A source write while another page is shown must reach that page's blocks.
      await request.post(fixtureUrl!, { data: { operation: 'deliver' } });
      await pageTab('Overview').click();
      await expect(page.locator('.rich-metric').filter({ hasText: 'Recorded stock' })).toContainText('625');
      await expect(page.locator('.rich-metric').filter({ hasText: 'All beans' })).toContainText('1500');
      expect(errors).toEqual([]);
    } finally { await context.close(); }
  });
}
