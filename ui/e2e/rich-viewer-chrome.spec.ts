import { expect, test, type Page } from '@playwright/test';
import { installLibraryFixture, installLibraryRoutes, libraryCatalog } from './library-fixture';

const surfaces = ['chat card', 'chat fullscreen', 'library', 'standalone'] as const;
type Surface = typeof surfaces[number];

async function open(page: Page, surface: Surface) {
  if (surface === 'standalone') {
    await page.goto('/rich-deliverable-fixture?scenario=publication-report&surface=standalone&capture=viewer');
    return;
  }
  await installLibraryFixture(page);
  await installLibraryRoutes(page, [{ ...libraryCatalog[0], id: 'chat-flow-review', lineage_id: 'chat-flow-review' }]);
  if (surface === 'library') {
    await page.goto('/library/deliverable/chat-flow-review');
    return;
  }
  await page.goto('/chat-deliverable-fixture?favorites&sources&narrow');
  if (surface === 'chat fullscreen') await page.getByRole('button', { name: 'Open fullscreen' }).click();
}

// Every header icon button reports the same box, frame and radius.
async function iconButtonStyles(page: Page, surface: Surface) {
  // The chat card stays mounted behind its fullscreen overlay, so scope to the surface under test.
  const scope = surface === 'chat card' ? page.getByTestId('chat-document-footer')
    : surface === 'chat fullscreen' ? page.getByTestId('rich-deliverable-full-view') : page.locator('body');
  return scope.locator('[data-find-actions] .document-icon-action').evaluateAll(nodes => nodes
    .filter(node => (node as HTMLElement).offsetParent !== null)
    .map(node => {
      const box = node.getBoundingClientRect();
      const style = getComputedStyle(node);
      const icon = node.querySelector('svg')?.getBoundingClientRect();
      const label = node.getAttribute('aria-label') ?? node.className;
      return `${Math.round(box.width)}x${Math.round(box.height)} border ${style.borderTopWidth} radius ${style.borderTopLeftRadius} icon ${Math.round(icon?.width ?? 0)}`
        + ` [${label}]`;
    }));
}

for (const width of [1440, 390]) {
  test.describe(`${width}px`, () => {
    test.use({ viewport: { width, height: 900 }, hasTouch: width < 600 });

    for (const surface of surfaces) {
      test(`${surface}: header icon buttons share one size and frame`, async ({ page }) => {
        await open(page, surface);
        await expect(page.locator('[data-find-actions] .document-icon-action').first()).toBeVisible();
        const styles = await iconButtonStyles(page, surface);
        expect(styles.length).toBeGreaterThanOrEqual(2);
        // Compare geometry only; the label after the box description names the button for failure output.
        const geometry = styles.map(entry => entry.replace(/ \[.*\]$/, ''));
        expect(new Set(geometry), styles.join('\n')).toHaveProperty('size', 1);
      });
    }

    test('chat card menu: every item has an icon of one size, and Actions is absent without actions', async ({ page }) => {
      await open(page, 'chat card');
      const footer = page.getByTestId('chat-document-footer');
      await footer.getByTitle('More document actions').click();
      const menu = footer.locator('.chat-document-menu');
      await expect(menu).toBeVisible();
      await expect(menu.getByRole('button', { name: 'Actions', exact: true })).toHaveCount(0);
      const items = await menu.locator(':scope > :is(a, button, details, div)').evaluateAll(nodes => nodes
        .filter(node => (node as HTMLElement).offsetParent !== null && !node.matches('select, .revision-bar'))
        .map(node => {
          const icon = node.querySelector('svg');
          const box = icon?.getBoundingClientRect();
          return { label: node.textContent?.trim().slice(0, 30), size: box ? `${Math.round(box.width)}x${Math.round(box.height)}` : 'none' };
        }));
      expect(items.length).toBeGreaterThanOrEqual(3);
      expect(items.filter(item => item.size === 'none')).toEqual([]);
      expect(new Set(items.map(item => item.size)).size).toBe(1);
    });
  });
}

test.describe('sources, borders and contents', () => {
  test.use({ viewport: { width: 1440, height: 900 } });

  test('source items show type and host, grouped under Sources', async ({ page }, testInfo) => {
    await open(page, 'chat card');
    const sources = page.locator('[data-rich-block-type="source_list"]');
    await expect(sources.getByRole('heading', { name: 'Sources' })).toBeVisible();
    const pr = sources.locator('li', { hasText: 'Importer #6772' });
    await expect(pr).toContainText('GitHub PR · github.com');
    await expect(pr).toContainText('Mapping and encoding fix.');
    await expect(sources.locator('li', { hasText: 'Config answer' })).toContainText('Email · mail.google.com');
    await expect(sources.locator('li', { hasText: 'BLR/SJC' })).toContainText('Slack · acme.slack.com');
    await expect(sources.locator('li', { hasText: 'Plain link' })).toContainText('Web · example.org');
    await expect(pr.getByRole('link')).toHaveAttribute('title', 'https://github.com/acme/importer/pull/6772');
    await sources.scrollIntoViewIfNeeded();
    await testInfo.attach('sources.png', { body: await page.screenshot(), contentType: 'image/png' });
  });

  for (const target of [
    { name: 'chat card', open: (page: Page) => open(page, 'chat card') },
    { name: 'standalone report', open: (page: Page) => open(page, 'standalone') },
    { name: 'standalone pulse', open: async (page: Page) => { await page.goto('/rich-deliverable-fixture?scenario=daily-pulse-v2&surface=standalone&capture=viewer'); } },
  ]) {
    test(`${target.name}: adjacent blocks never stack two rules`, async ({ page }, testInfo) => {
      await target.open(page);
      await expect(page.locator('.rich-block-list').first()).toBeVisible();
      const doubles = await page.evaluate(() => {
        const sideRule = (element: Element, side: 'Top' | 'Bottom') => parseFloat(getComputedStyle(element)[`border${side}Width` as 'borderTopWidth']) > 0
          && getComputedStyle(element)[`border${side}Style` as 'borderTopStyle'] !== 'none';
        // A fully framed box is a card with its own gap, not a divider rule.
        const rule = (element: Element, side: 'Top' | 'Bottom') => sideRule(element, side) && !(sideRule(element, 'Top') && sideRule(element, 'Bottom'));
        const edge = (element: Element, side: 'Top' | 'Bottom') => {
          for (let node: Element | null = element; node; node = side === 'Top' ? node.firstElementChild : node.lastElementChild) {
            if (rule(node, side)) return true;
          }
          return false;
        };
        const found: string[] = [];
        for (const list of document.querySelectorAll('.rich-block-list')) {
          const children = Array.from(list.children).filter(child => (child as HTMLElement).offsetParent !== null);
          children.slice(1).forEach((next, index) => {
            if (edge(children[index], 'Bottom') && edge(next, 'Top')) {
              const type = (element: Element) => element.querySelector('[data-rich-block-type]')?.getAttribute('data-rich-block-type');
              found.push(`${type(children[index])} → ${type(next)}`);
            }
          });
        }
        // The last row of a table never closes with its own rule.
        for (const cell of document.querySelectorAll('tbody tr:last-child td')) {
          if (parseFloat(getComputedStyle(cell).borderBottomWidth) > 0) found.push('table last row rule');
        }
        for (const item of document.querySelectorAll('.rich-sources li')) {
          if (parseFloat(getComputedStyle(item).borderTopWidth) > 0) found.push('source hairline');
        }
        return found;
      });
      expect(doubles).toEqual([]);
      await testInfo.attach(`${target.name}.png`, { body: await page.screenshot({ fullPage: true }), contentType: 'image/png' });
    });
  }

  test('contents popover stays inside a short window', async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 420 });
    await open(page, 'chat card');
    await page.getByRole('button', { name: 'Open table of contents' }).first().click();
    const box = (await page.getByRole('dialog', { name: 'Table of contents' }).boundingBox())!;
    expect(box.y).toBeGreaterThanOrEqual(0);
    expect(box.y + box.height).toBeLessThanOrEqual(420);
  });

  test('contents open as a popover anchored at the contents button, inside the document', async ({ page }, testInfo) => {
    await open(page, 'chat card');
    const trigger = page.getByRole('button', { name: 'Open table of contents' }).first();
    await trigger.click();
    const toc = page.getByRole('dialog', { name: 'Table of contents' });
    await expect(toc).toBeVisible();
    const [panel, button, card, viewport] = await Promise.all([
      toc.boundingBox(), trigger.boundingBox(),
      page.getByTestId('chat-deliverable-preview').boundingBox(),
      page.evaluate(() => ({ width: innerWidth, height: innerHeight })),
    ]);
    expect(panel && button && card).toBeTruthy();
    expect(panel!.y).toBeGreaterThanOrEqual(button!.y + button!.height - 1);
    // Right-aligned to the button, inset by the viewport margin.
    const rightGap = button!.x + button!.width - (panel!.x + panel!.width);
    expect(rightGap).toBeGreaterThanOrEqual(-1);
    expect(rightGap).toBeLessThanOrEqual(16);
    expect(panel!.y).toBeLessThanOrEqual(button!.y + button!.height + 16);
    expect(panel!.x).toBeGreaterThanOrEqual(card!.x);
    expect(panel!.x + panel!.width).toBeLessThanOrEqual(card!.x + card!.width);
    expect(panel!.y + panel!.height).toBeLessThanOrEqual(viewport.height);
    expect(panel!.height).toBeLessThan(viewport.height - 80);
    await testInfo.attach('toc-popover.png', { body: await page.screenshot(), contentType: 'image/png' });
    await page.keyboard.press('Escape');
    await expect(toc).toBeHidden();
  });
});

test.describe('phone contents', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true });

  test('contents keep the full-height sheet', async ({ page }) => {
    await open(page, 'chat card');
    await page.getByRole('button', { name: 'Open table of contents' }).first().tap();
    const toc = page.getByRole('dialog', { name: 'Table of contents' });
    await expect(toc).toBeVisible();
    const box = (await toc.boundingBox())!;
    expect(box.y).toBe(0);
    expect(Math.round(box.height)).toBe(844);
  });
});
