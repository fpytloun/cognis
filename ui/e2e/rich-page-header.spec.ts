import { devices, expect, test, type Browser, type BrowserContext, type Locator, type Page } from '@playwright/test';
import { installLibraryFixture, installLibraryRoutes, libraryCatalog } from './library-fixture';
import { pagesFixtures, type PagesFixtureName } from './fixtures/rich-pages-fixtures';

const surfaces = ['chat card', 'chat fullscreen', 'library', 'standalone'] as const;
type Surface = typeof surfaces[number];

/** A desktop window, or a phone: an iPhone profile in WebKit, a touch viewport in Chromium. */
async function newContext(browser: Browser, browserName: string, width: number): Promise<BrowserContext> {
  if (width >= 600) return browser.newContext({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
  const phone = browserName === 'webkit'
    ? { ...devices['iPhone 13'], viewport: { width, height: 844 } }
    : { viewport: { width, height: 844 }, isMobile: true, hasTouch: true };
  return browser.newContext({ ...phone, reducedMotion: 'reduce' });
}

async function open(page: Page, surface: Surface, fixture: PagesFixtureName) {
  if (surface === 'standalone') {
    await page.goto(`/rich-deliverable-fixture?fixture=${fixture}&surface=standalone&capture=viewer`);
    return;
  }
  if (surface === 'library') {
    await installLibraryFixture(page);
    await installLibraryRoutes(page, [{ ...libraryCatalog[0], id: 'chat-flow-review', lineage_id: 'chat-flow-review' }]);
    const payload = pagesFixtures[fixture];
    await page.route('**/api/v1/library/deliverables/chat-flow-review/content', route => route.fulfill({ json: {
      deliverable_id: 'chat-flow-review', title: payload.title, format: 'rich', status: 'delivered', lineage_id: 'chat-flow-review',
      revision: 1, version: 1, latest_deliverable_id: 'chat-flow-review', latest_revision: 1, revision_count: 1, is_latest: true,
      content: payload.title, rich_payload: payload,
    } }));
    await page.goto('/library/deliverable/chat-flow-review');
    return;
  }
  await page.goto(`/chat-deliverable-fixture?fixture=${fixture}&narrow`);
  if (surface === 'chat fullscreen') await page.getByRole('button', { name: 'Open fullscreen' }).click();
}

/** The part of the page that holds the document under test. */
function scopeOf(page: Page, surface: Surface): Locator {
  return surface === 'chat fullscreen' ? page.getByTestId('rich-deliverable-full-view')
    : surface === 'chat card' ? page.getByTestId('rich-deliverable').first() : page.locator('body');
}

const pageTab = (scope: Locator, name: string) =>
  scope.getByRole('tablist', { name: 'Document pages' }).getByRole('tab', { name, exact: true });

/** Nearest ancestor background that paints, i.e. the surface behind the page bar. */
async function surfaceBehind(bar: Locator) {
  return bar.evaluate(node => {
    const bg = (element: Element) => getComputedStyle(element).backgroundColor;
    let parent = node.parentElement;
    while (parent && /rgba\(.*, 0\)|transparent/.test(bg(parent))) parent = parent.parentElement;
    return { bar: bg(node), behind: parent ? bg(parent) : bg(document.body) };
  });
}

/** Scroll position of the surface that scrolls the document. */
async function scrollSurface(page: Page, surface: Surface, top: number) {
  await page.evaluate(({ surface, top }) => {
    const target = surface === 'chat fullscreen' ? document.querySelector<HTMLElement>('[data-testid="rich-deliverable-full-view"]')!
      : (() => {
        let element = document.querySelector<HTMLElement>('.rich-page-navigation')!.parentElement;
        while (element && !(/(auto|scroll)/.test(getComputedStyle(element).overflowY) && element.scrollHeight > element.clientHeight)) element = element.parentElement;
        return element;
      })();
    if (target) target.scrollTop = top;
    else window.scrollTo(0, top);
  }, { surface, top });
}

for (const width of [1440, 390]) {
  test.describe(`${width}px`, () => {
    for (const fixture of ['testar', 'coffee'] as const) {
      for (const surface of surfaces) {
        test(`${fixture} on ${surface}: one header above a flat, sticky page bar`, async ({ browser, browserName }, info) => {
          const context = await newContext(browser, browserName, width);
          const page = await context.newPage();
          const errors: string[] = [];
          page.on('pageerror', error => { if (!/ResizeObserver loop/.test(error.message)) errors.push(error.message); });
          try {
            await open(page, surface, fixture);
            const scope = scopeOf(page, surface);
            const bar = scope.locator('.rich-page-navigation').first();
            await expect(bar).toBeVisible();
            const header = scope.getByTestId('rich-document-header');
            await expect(header).toHaveCount(1);
            const headerText = await header.innerText();
            // Document search covers the header like the rest of the document.
            await expect(header.locator('xpath=ancestor::*[@data-find-scope]')).toHaveCount(1);
            const tabs: string[] = pagesFixtures[fixture].pages.map(entry => entry.title);

            for (const title of tabs) {
              await pageTab(scope, title).click();
              await expect(pageTab(scope, title)).toHaveAttribute('aria-selected', 'true');
              // The same header, once, above the page bar.
              await expect(header).toHaveCount(1);
              expect(await header.innerText()).toBe(headerText);
              const [headerBox, barBox] = [await header.boundingBox(), await bar.boundingBox()];
              expect(headerBox!.y + headerBox!.height).toBeLessThanOrEqual(barBox!.y + 1);
            }
            // The first page does not repeat the header inside its content.
            await pageTab(scope, tabs[0]).click();
            const heading = (pagesFixtures[fixture].pages[0].blocks[0] as { title: string }).title;
            await expect(scope.getByText(heading, { exact: true })).toHaveCount(1);

            // No grey box: the bar paints the surface behind it.
            const paint = await surfaceBehind(bar);
            expect(paint.bar).toBe(paint.behind);

            // Content below the page bar, never above it.
            const content = scope.locator('[id*="-pages-panel-"]').first();
            expect((await content.boundingBox())!.y).toBeGreaterThanOrEqual((await bar.boundingBox())!.y + (await bar.boundingBox())!.height - 1);

            // The comment count is not wedged between header and page bar.
            const chip = scope.getByRole('button', { name: /\d+ (open|comments?)/i });
            if (await chip.count()) {
              expect((await chip.first().boundingBox())!.y).not.toBeGreaterThan((await header.boundingBox())!.y + (await header.boundingBox())!.height);
            }

            // Scrolled past the header, the bar stays in view.
            await pageTab(scope, tabs[tabs.length - 1]).click();
            // A short page cannot scroll past the header, so give it room to.
            await scope.locator('[id*="-pages-panel-"]').first().evaluate(panel => {
              panel.append(Object.assign(document.createElement('div'), { style: 'height: 2400px' }));
            });
            await scrollSurface(page, surface, 900);
            const stuck = await bar.boundingBox();
            expect(stuck!.y).toBeGreaterThanOrEqual(-1);
            expect(stuck!.y).toBeLessThan(140);
            expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
            await page.screenshot({ path: info.outputPath(`${fixture}-${surface.replace(' ', '-')}-${width}-scrolled.png`) });
            await scrollSurface(page, surface, 0);
            await pageTab(scope, tabs[0]).click();
            await page.screenshot({ path: info.outputPath(`${fixture}-${surface.replace(' ', '-')}-${width}.png`) });
            expect(errors).toEqual([]);
          } finally { await context.close(); }
        });
      }
    }

    for (const surface of surfaces) {
      test(`mermaid on ${surface}: fits the width and opens a zoomable viewer`, async ({ browser, browserName }, info) => {
        const context = await newContext(browser, browserName, width);
        const page = await context.newPage();
        try {
          await open(page, surface, 'testar');
          const scope = scopeOf(page, surface);
          await pageTab(scope, '1. MongoDB on edge').click();
          const diagram = scope.locator('.rich-mermaid').first();
          await expect(diagram.locator('svg')).toBeVisible({ timeout: 20_000 });
          const fit = await diagram.evaluate(node => {
            const svg = node.querySelector('svg')!.getBoundingClientRect();
            const box = node.getBoundingClientRect();
            const view = node.querySelector('svg')!.viewBox.baseVal;
            return { svgRight: svg.right, boxRight: box.right, overflow: node.scrollWidth - node.clientWidth,
              ratio: svg.width / svg.height, natural: view.width / view.height };
          });
          expect(fit.svgRight).toBeLessThanOrEqual(fit.boxRight + 1);
          expect(fit.overflow).toBeLessThanOrEqual(1);
          expect(Math.abs(fit.ratio - fit.natural) / fit.natural).toBeLessThan(0.02);
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
          await diagram.scrollIntoViewIfNeeded();
          await page.screenshot({ path: info.outputPath(`mermaid-${surface.replace(' ', '-')}-${width}.png`) });

          const enlarge = diagram.getByRole('button', { name: 'Enlarge diagram' });
          // Touch taps on a phone; the keyboard on a desktop, including inside the fullscreen view.
          if (width < 600) await enlarge.tap(); else { await enlarge.focus(); await page.keyboard.press('Enter'); }
          const viewer = page.getByRole('dialog', { name: 'Data path' });
          await expect(viewer).toBeVisible();
          const image = viewer.locator('.svg-image');
          await expect(image.locator('svg text, svg foreignObject').first()).toBeAttached();
          const canvas = viewer.locator('.image-canvas');
          const fitted = (await image.boundingBox())!.width;
          expect(fitted).toBeLessThanOrEqual((await canvas.boundingBox())!.width + 1);
          await viewer.getByRole('button', { name: 'Zoom in' }).first().click();
          await expect.poll(async () => (await image.boundingBox())!.width).toBeGreaterThan(fitted * 1.5);
          // Zoomed past the screen, the canvas pans.
          expect(await canvas.evaluate(node => node.scrollWidth > node.clientWidth + 1)).toBe(true);
          await page.screenshot({ path: info.outputPath(`mermaid-zoomed-${surface.replace(' ', '-')}-${width}.png`) });
          await page.keyboard.press('Escape');
          await expect(viewer).toBeHidden();
        } finally { await context.close(); }
      });
    }
  });
}
