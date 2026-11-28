import { expect, test, type Page } from '@playwright/test';
import { surfaces, type Surface } from './document-toolbar-surfaces';
import { installLibraryFixture, menuItem } from './library-fixture';

const toolbar = (page: Page) => page.getByTestId('document-toolbar').first();

/** The toolbar is on screen and its scroll behaviour has attached (it loads lazily). */
async function opened(surface: Surface, page: Page) {
  await surface.open(page);
  // The first load of a dev server compiles the viewer.
  await expect(toolbar(page)).toBeVisible({ timeout: 45_000 });
  await page.locator('[data-doc-scope]').first().waitFor({ state: 'attached' });
  await page.waitForTimeout(400);
}
/** Where the document's scroll viewport starts; a hidden toolbar sits above it, even inside a dialog. */
const viewportTop = (page: Page) => page.evaluate(() => {
  let node: HTMLElement | null = document.querySelector('[data-document-toolbar-host]')!.parentElement;
  while (node && !/(auto|scroll|overlay)/.test(getComputedStyle(node).overflowY)) node = node.parentElement;
  return node ? node.getBoundingClientRect().top : 0;
});

/** Scrolls whatever scrolls the document under the toolbar: the page, a dialog or an inner reader. */
async function scrollDocument(page: Page, top: number) {
  await page.evaluate(async (target) => {
    const host = document.querySelector('[data-document-toolbar-host]')!;
    let node: HTMLElement | null = host.parentElement;
    while (node && !/(auto|scroll|overlay)/.test(getComputedStyle(node).overflowY)) node = node.parentElement;
    (node ?? window).scrollTo({ top: target });
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }, top);
  await page.waitForTimeout(350);
}
const scrollPosition = (page: Page) => page.evaluate(() => {
  const host = document.querySelector('[data-document-toolbar-host]')!;
  let node: HTMLElement | null = host.parentElement;
  while (node && !/(auto|scroll|overlay)/.test(getComputedStyle(node).overflowY)) node = node.parentElement;
  return node ? node.scrollTop : window.scrollY;
});


/** True for a solid colour: `rgb(...)` without alpha, or an alpha of exactly 1. */
function isOpaque(color: string): boolean {
  const alpha = /\/\s*([\d.]+%?)\s*\)$/.exec(color)?.[1] ?? /^rgba\((?:[^,]+,){3}\s*([\d.]+)\)$/.exec(color)?.[1];
  return alpha === undefined || parseFloat(alpha) === 1;
}
const overlaps = (a: { x: number; width: number }, b: { x: number; width: number }) => a.x < b.x + b.width && b.x < a.x + a.width;

for (const surface of surfaces) {
  test.describe(surface.id, () => {
    // A PDF scrolls inside its own viewer, which no outer toolbar can observe, and an image fits its viewport.
    const scrolls = !/^(pdf|image)/.test(surface.id);

    test('one shared toolbar: same icons, inside the viewport, no horizontal overflow', async ({ page }, testInfo) => {
      const phone = (testInfo.project.use.viewport?.width ?? 1440) < 768;
      await opened(surface, page);
      await expect(toolbar(page)).toBeVisible();
      await expect(page.getByRole('toolbar', { name: 'Document toolbar' })).toHaveCount(1);
      const icons = await toolbar(page).locator('.document-icon-action').evaluateAll(nodes => nodes
        .filter(node => {
          const bar = node.closest('[role="toolbar"]')!.getBoundingClientRect();
          const box = node.getBoundingClientRect();
          return box.width > 0 && box.left >= bar.left && box.right <= bar.right && box.top >= bar.top && box.bottom <= bar.bottom;
        })
        .map(node => {
          const box = node.getBoundingClientRect();
          const icon = node.querySelector('svg')?.getBoundingClientRect();
          return `${Math.round(box.width)}x${Math.round(box.height)} icon ${Math.round(icon?.width ?? 0)} [${node.getAttribute('aria-label') ?? node.className}]`;
        }));
      expect(icons.length).toBeGreaterThanOrEqual(2);
      const expected = phone ? '44x44 icon 20' : '32x32 icon 18';
      expect(icons.map(entry => entry.replace(/ \[.*\]$/, '')), icons.join('\n')).toEqual(icons.map(() => expected));
      const box = (await toolbar(page).boundingBox())!;
      const viewport = page.viewportSize()!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(viewport.width);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
    });

    test('names the document only once its own title has scrolled away', async ({ page }, testInfo) => {
      await opened(surface, page);
      const title = page.getByTestId('document-toolbar-title').first();
      if (surface.titled) await expect(title).toBeHidden();
      else {
        await expect(title).toBeVisible();
        await expect(title).toHaveText(/floor-plan/);
      }
      if (!scrolls) return;
      await scrollDocument(page, 1600);
      await expect(title).toBeVisible();
      await expect(title).not.toHaveText('');
      if (!surface.titled) return;
      // The toolbar hides while reading down; a short scroll up brings it back to tap.
      await scrollDocument(page, 1450);
      await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
      const contents = page.getByTestId('document-title-contents');
      await title.click();
      if (!surface.toc) {
        // Without contents the title scrolls to the top; a document with pages opens the pages menu, whose "Top" does.
        if (surface.pages) await contents.getByRole('button', { name: 'Top', exact: true }).click();
        await expect.poll(() => scrollPosition(page)).toBeLessThan(5);
        await expect(title).toBeHidden();
        return;
      }
      // With contents the title opens them as a list: "Top" first, the section being read highlighted.
      await expect(contents).toBeVisible();
      // Pages are listed above "Top" at every width; they have their own spec.
      const rows = contents.locator('ol:not(.document-title-pages) button');
      await expect(rows.first()).toHaveText('Top');
      expect(await contents.locator('button[aria-current="location"]').count()).toBe(1);
      await rows.nth(1).focus();
      await page.keyboard.press('ArrowDown');
      await expect(rows.nth(2)).toBeFocused();
      await page.keyboard.press('Escape');
      await expect(contents).toHaveCount(0);
      await expect(title).toBeFocused();
      // Choosing a section jumps to it, below the toolbar, and closes the list.
      await title.click();
      const target = rows.nth(5);
      const label = ((await target.textContent()) ?? '').trim();
      await target.click();
      await expect(contents).toHaveCount(0);
      await page.waitForTimeout(1500);
      const landed = await page.evaluate(label => {
        const heading = [...document.querySelectorAll('h2, h3')].find(node => node.textContent?.trim() === label)!;
        const root = document.querySelector<HTMLElement>('[data-doc-scope]')!;
        return { top: heading.getBoundingClientRect().top, offset: parseFloat(getComputedStyle(root).getPropertyValue('--doc-toolbar-offset')) };
      }, label);
      expect(landed.top).toBeGreaterThanOrEqual(landed.offset - 2);
      expect(landed.top).toBeLessThan(landed.offset + 400);
      // "Top" returns to the start of the document.
      await scrollDocument(page, 1600);
      await title.click();
      await contents.getByRole('button', { name: 'Top', exact: true }).click();
      await expect.poll(() => scrollPosition(page)).toBeLessThan(5);
    });

    test('hides while reading down and returns going up, at every width', async ({ page }) => {
      test.skip(!scrolls, 'Nothing scrolls under the toolbar');
      await opened(surface, page);
      await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
      await scrollDocument(page, 500);
      await scrollDocument(page, 900);
      await expect(toolbar(page)).toHaveAttribute('data-hidden', 'true');
      await expect.poll(async () => { const box = (await toolbar(page).boundingBox())!; return box.y + box.height - await viewportTop(page); }).toBeLessThanOrEqual(0);
      await scrollDocument(page, 760);
      await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
      await expect.poll(async () => (await toolbar(page).boundingBox())!.y - await viewportTop(page)).toBeGreaterThanOrEqual(0);
      await scrollDocument(page, 1100);
      await expect(toolbar(page)).toHaveAttribute('data-hidden', 'true');
      await scrollDocument(page, 0);
      await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
    });

    test('is a translucent blurred capsule with nothing opaque behind it once the document scrolls', async ({ page }) => {
      await opened(surface, page);
      test.skip(!scrolls, 'Nothing scrolls under the toolbar');
      await scrollDocument(page, 600);
      await expect(toolbar(page)).toHaveClass(/floating/);
      const style = await toolbar(page).evaluate(node => {
        const glass = getComputedStyle(node, '::before');
        const host = getComputedStyle(node.closest('[data-document-toolbar-host]')!, '::before');
        return { background: glass.backgroundColor, blur: glass.backdropFilter || (glass as unknown as Record<string, string>).webkitBackdropFilter, band: host.content };
      });
      expect(isOpaque(style.background), style.background).toBe(false);
      expect(style.blur).toContain('blur');
      expect(style.band, 'no backing band behind the capsule').toBe('none');
    });

    if (surface.toc) {
      test('contents toggle sits on the left and the contents open from the left', async ({ page }, testInfo) => {
        const phone = (testInfo.project.use.viewport?.width ?? 1440) < 768;
        await opened(surface, page);
        const toggle = toolbar(page).getByRole('button', { name: 'Open table of contents' });
        const aside = page.locator('aside.rich-toc');
        await page.waitForTimeout(400);
        if (!phone && await aside.count()) {
          // A contents column carries its own toggle: the capsule never shows a second one.
          await expect(toggle).toHaveCount(0);
          await expect(page.getByRole('button', { name: /table of contents/ })).toHaveCount(1);
          await aside.getByRole('button', { name: 'Close table of contents' }).click();
          await expect(aside).toHaveCount(0);
        }
        await expect(toggle).toBeVisible();
        const first = await toolbar(page).locator('button, summary').evaluateAll(nodes =>
          (nodes.find(node => (node as HTMLElement).offsetParent !== null) as HTMLElement).getAttribute('aria-label'));
        expect(first).toBe('Open table of contents');
        const toggleBox = (await toggle.boundingBox())!;
        if (phone) {
          await toggle.click();
          const drawer = page.locator('nav.rich-toc-drawer.open');
          await expect(drawer).toBeVisible();
          await expect.poll(async () => (await drawer.boundingBox())!.x).toBeLessThanOrEqual(1);
          expect((await drawer.boundingBox())!.x).toBeLessThan(toggleBox.x + 1);
          // Choosing a section closes the sheet.
          await drawer.getByRole('button').nth(2).click();
          await expect(drawer).toHaveCount(0);
        } else {
          // The contents are closed here; the toggle opens them.
          await toggle.click();
          await page.waitForTimeout(400);
          if (await aside.count()) {
            // Wide readers keep the contents as a persistent panel left of the text.
            const body = (await page.locator('.rich-body').first().boundingBox())!;
            const sidebar = (await aside.boundingBox())!;
            expect(sidebar.x + sidebar.width).toBeLessThanOrEqual(body.x + 1);
            await expect(toggle).toHaveCount(0);
            await aside.getByRole('button', { name: 'Close table of contents' }).click();
            await expect(aside).toHaveCount(0);
            await expect(toggle).toBeVisible();
            await toggle.click();
            await expect(aside).toBeVisible();
          } else {
            // Readers beside the details panel are narrower: a popover opens at the toggle's left edge.
            const popover = page.locator('nav.rich-toc-drawer.open.popover');
            await expect(popover).toBeVisible();
            expect(Math.abs((await popover.boundingBox())!.x - toggleBox.x)).toBeLessThanOrEqual(4);
            await page.keyboard.press('Escape');
            await expect(popover).toHaveCount(0);
          }
        }
      });

      test('contents open or closed: the side contents stay narrow and the text keeps its reading width', async ({ page }, testInfo) => {
        test.skip((testInfo.project.use.viewport?.width ?? 1440) < 1024, 'Phones open the contents as a sheet');
        await opened(surface, page);
        const toggle = toolbar(page).getByRole('button', { name: 'Open table of contents' });
        const aside = page.locator('aside.rich-toc');
        const body = page.locator('.rich-body').first();
        await page.waitForTimeout(400);
        if (await aside.count()) await aside.getByRole('button', { name: 'Close table of contents' }).click();
        await expect(aside).toHaveCount(0);
        const closed = (await body.boundingBox())!.width;
        expect(closed, 'text width with contents closed').toBeGreaterThanOrEqual(560);
        await toggle.click();
        await page.waitForTimeout(400);
        // Readers beside the details panel open the contents as a popover instead of a column.
        test.skip(await aside.count() === 0, 'The contents open as a popover here');
        await expect(aside).toBeVisible();
        await page.waitForTimeout(300);
        const side = (await aside.boundingBox())!;
        const text = (await body.boundingBox())!;
        expect(side.width, 'contents column width').toBeGreaterThanOrEqual(180);
        expect(side.width, 'contents column width').toBeLessThanOrEqual(300);
        expect(text.width, 'text width with contents open').toBeGreaterThanOrEqual(560);
        expect(side.x + side.width).toBeLessThanOrEqual(text.x + 1);
        await page.screenshot({ path: testInfo.outputPath('contents-open.png') });
      });

      test('anchor jumps land below the toolbar', async ({ page }, testInfo) => {
        const phone = (testInfo.project.use.viewport?.width ?? 1440) < 768;
        await opened(surface, page);
        // A wide reader opens its contents column once the document has loaded; its own toggle replaces the capsule's.
        await page.waitForTimeout(800);
        if (phone) await toolbar(page).getByRole('button', { name: 'Open table of contents' }).click();
        if (!phone && !await page.locator('aside.rich-toc').count()) await toolbar(page).getByRole('button', { name: 'Open table of contents' }).click();
        await page.waitForTimeout(400);
        const scope = !phone && await page.locator('aside.rich-toc').count() ? page.locator('aside.rich-toc') : page.locator('nav.rich-toc-drawer.open');
        const items = scope.locator('ol button');
        await expect(items.first()).toBeVisible();
        const target = items.nth(4);
        const label = ((await target.textContent()) ?? '').trim();
        await target.click();
        await page.waitForTimeout(1500);
        const result = await page.evaluate(label => {
          const heading = [...document.querySelectorAll('h2, h3')].find(node => node.textContent?.trim() === label)!;
          const root = document.querySelector<HTMLElement>('[data-doc-scope]')!;
          return { top: heading.getBoundingClientRect().top, offset: parseFloat(getComputedStyle(root).getPropertyValue('--doc-toolbar-offset')) };
        }, label);
        expect(result.offset).toBeGreaterThan(40);
        expect(result.top).toBeGreaterThanOrEqual(result.offset - 2);
        expect(result.top).toBeLessThan(result.offset + 400);
      });
    }

    if (surface.pages) {
      test('the page bar scrolls away with the page at every width; nothing but the capsule floats', async ({ page }) => {
        await opened(surface, page);
        const bar = page.locator('.rich-page-navigation').first();
        await expect(bar).toBeVisible();
        await scrollDocument(page, 500);
        await scrollDocument(page, 700);
        expect(await bar.evaluate(node => getComputedStyle(node).position)).toBe('relative');
      });
    }
  });
}

test.describe('inline chat card', () => {
  test('keeps its compact header without the floating toolbar', async ({ page }) => {
    await installLibraryFixture(page);
    await page.goto('/chat-deliverable-fixture?favorites');
    const footer = page.getByTestId('chat-document-footer');
    await expect(footer).toBeVisible();
    await expect(page.getByRole('button', { name: 'Open fullscreen' })).toBeVisible();
    await expect(page.getByTestId('document-toolbar')).toHaveCount(0);
    await expect(page.getByRole('toolbar', { name: 'Document toolbar' })).toHaveCount(0);
  });

  test('the embedded card keeps the title in its own header', async ({ page }) => {
    await page.goto('/rich-deliverable-fixture?scenario=publication-report');
    const header = page.getByTestId('rich-deliverable-toolbar').first();
    await expect(header).toBeVisible();
    await expect(page.getByTestId('document-toolbar')).toHaveCount(0);
  });
});

test.describe('reduced motion', () => {
  test.use({ reducedMotion: 'reduce' });
  test('hides without an animation', async ({ page }) => {
    await surfaces.find(entry => entry.id === 'rich-standalone')!.open(page);
    await expect(toolbar(page)).toHaveCSS('transition-duration', '0s');
  });
});

export type { Surface };

test.describe('toolbar without a contents toggle', () => {
  test('keeps no empty slot on the left until the title appears', async ({ page }) => {
    const surface = surfaces.find(entry => entry.id === 'rich-standalone-no-toc')!;
    await opened(surface, page);
    await expect(page.getByRole('button', { name: 'Open table of contents' })).toHaveCount(0);
    // At rest the row holds only the actions, right-aligned, and no title: the header below names the document.
    await expect(page.getByTestId('document-toolbar-title')).toBeHidden();
    const row = (await toolbar(page).boundingBox())!;
    const first = (await toolbar(page).locator('.document-icon-action').first().boundingBox())!;
    expect(first.x - row.x, 'actions sit at the right, nothing on the left').toBeGreaterThan(row.width / 2);
    // Once the document scrolls, the row becomes a capsule that names it.
    await scrollDocument(page, 1600);
    await expect(toolbar(page)).toHaveClass(/floating/);
    await expect(page.getByTestId('document-toolbar-title')).toBeVisible();
  });
});

test.describe('desktop layout beside a side panel', () => {
  for (const id of ['rich-library', 'rich-library-window', 'rich-chat-fullscreen']) {
    test(`${id}: the toolbar stays in the content column, clear of the side panel`, async ({ page }, testInfo) => {
      test.skip((testInfo.project.use.viewport?.width ?? 1440) < 1024, 'The side panel docks on wide screens');
      const surface = surfaces.find(entry => entry.id === id)!;
      await opened(surface, page);
      const column = page.locator('.rich-full .rich-document, .rich-inline-document').first();
      // Details and Contents open collapsed: open Details by its toggle (in the window's title bar for a window).
      if (id !== 'rich-chat-fullscreen') await page.getByTestId('document-details-toggle').first().click();
      const check = async () => {
        const bar = (await toolbar(page).boundingBox())!;
        const area = (await column.boundingBox())!;
        expect(bar.x, 'toolbar starts inside the content column').toBeGreaterThanOrEqual(area.x - 1);
        expect(bar.x + bar.width, 'toolbar ends inside the content column').toBeLessThanOrEqual(area.x + area.width + 1);
        const panels = await page.locator('aside[aria-label="Document details"], [aria-label="Comments"]:visible').all();
        let checked = 0;
        for (const panel of panels) {
          if (await panel.evaluate(node => !!node.closest('[role="toolbar"]'))) continue;
          const box = await panel.boundingBox();
          if (box && box.width > 0) { checked++; expect(overlaps(bar, box), 'toolbar clear of the side panel').toBe(false); }
        }
        // The chat fixture has no side panel; Library opens with Details beside the document.
        if (id !== 'rich-chat-fullscreen') expect(checked, 'a side panel is open beside the document').toBeGreaterThan(0);
      };
      await check();
      // The Contents panel opens beside the text; the toolbar must keep sticking while the document scrolls.
      const contents = toolbar(page).getByRole('button', { name: 'Open table of contents' });
      if (!await page.locator('aside.rich-toc').count()) await contents.click();
      await scrollDocument(page, 1400);
      await check();
      // Reading down hides it; a short scroll up brings it back, still in the content column.
      await scrollDocument(page, 1300);
      await check();
      expect((await toolbar(page).boundingBox())!.y - await viewportTop(page), 'toolbar returns on screen').toBeGreaterThanOrEqual(0);
      await testInfo.attach(`${id}.png`, { body: await page.screenshot(), contentType: 'image/png' });
    });
  }
});

test.describe('details sidebar', () => {
  test('opens from the toolbar toggle, keeps one width across its tabs and has no collapse button of its own', async ({ page }, testInfo) => {
    test.skip((testInfo.project.use.viewport?.width ?? 1440) < 1024, 'The sidebar docks on wide screens');
    await opened(surfaces.find(entry => entry.id === 'rich-library')!, page);
    const panel = page.locator('aside[aria-label="Document details"]');
    await expect(panel, 'collapsed by default').toHaveCount(0);
    await toolbar(page).getByTestId('document-details-toggle').click();
    await expect(panel).toBeVisible();
    const detailsWidth = (await panel.boundingBox())!.width;
    await panel.getByRole('tab', { name: /^Comments/ }).click();
    await expect(panel.getByRole('tabpanel', { name: 'Comments' })).toBeVisible();
    expect((await panel.boundingBox())!.width, 'width on the Comments tab').toBe(detailsWidth);
    await panel.getByRole('tab', { name: 'Details' }).click();
    expect((await panel.boundingBox())!.width, 'width back on the Details tab').toBe(detailsWidth);
    // The toolbar's toggle is the one control: the panel has no collapse button repeating it.
    await expect(panel.getByRole('button', { name: 'Hide details panel' })).toHaveCount(0);
    await expect(page.getByTestId('document-sidebar-close')).toHaveCount(0);
    // The toolbar's own close still closes the document and keeps the ✕.
    await expect(toolbar(page).getByRole('button', { name: /^Close/ }).locator('svg.lucide-x')).toHaveCount(1);
    await toolbar(page).getByTestId('document-details-toggle').click();
    await expect(panel).toHaveCount(0);
  });

  test('an artifact has no toolbar toggle, so its panel keeps its own collapse button (panel icon, not a close glyph)', async ({ page }, testInfo) => {
    test.skip((testInfo.project.use.viewport?.width ?? 1440) < 1024, 'The sidebar docks on wide screens');
    await opened(surfaces.find(entry => entry.id === 'markdown-library')!, page);
    const panel = page.locator('aside[aria-label="Document details"]');
    await expect(panel, 'collapsed by default').toHaveCount(0);
    await (await menuItem(toolbar(page), 'Show details')).click();
    const hide = panel.getByRole('button', { name: 'Hide details panel' });
    await expect(hide.locator('svg.lucide-panel-right-close')).toHaveCount(1);
    await expect(hide.locator('svg.lucide-x')).toHaveCount(0);
    await hide.click();
    await expect(panel).toHaveCount(0);
  });
});

test.describe('toolbar column with Details and Contents on or off', () => {
  for (const id of ['rich-library', 'rich-library-window', 'rich-chat-fullscreen']) {
    for (const details of [true, false]) {
      for (const contents of [true, false]) {
        test(`${id}: Details ${details ? 'open' : 'collapsed'}, Contents ${contents ? 'open' : 'closed'}`, async ({ page }, testInfo) => {
          test.skip((testInfo.project.use.viewport?.width ?? 1440) < 1024, 'The side columns dock on wide screens');
          test.skip(id === 'rich-chat-fullscreen' && !details, 'The chat fullscreen view has no Details panel');
          const surface = surfaces.find(entry => entry.id === id)!;
          await opened(surface, page);
          await page.waitForTimeout(500);
          const detailsPanel = page.locator('aside[aria-label="Document details"]');
          const aside = page.locator('aside.rich-toc');
          // Set Details first (it narrows the content), then Contents.
          if (id !== 'rich-chat-fullscreen' && (await detailsPanel.count() > 0) !== details) {
            // The Details toggle (an info icon left of close) is always in the toolbar on a wide screen.
            await toolbar(page).getByTestId('document-details-toggle').click();
          }
          if ((await aside.count() > 0) !== contents) {
            if (contents) await toolbar(page).getByRole('button', { name: 'Open table of contents' }).click();
            else await aside.getByRole('button', { name: 'Close table of contents' }).click();
          }
          await page.waitForTimeout(500);
          if (id !== 'rich-chat-fullscreen') expect(await detailsPanel.count() > 0, 'Details state').toBe(details);
          expect(await aside.count() > 0, 'Contents state').toBe(contents);

          const check = async () => {
            const bar = (await toolbar(page).boundingBox())!;
            // At rest the header row spans the document column; scrolled, the capsule sits inside the text body.
            const floating = await toolbar(page).evaluate(node => node.classList.contains('floating'));
            const body = (await page.locator('.rich-full .rich-document, .rich-inline-document').first().boundingBox())!;
            expect(bar.width, 'capsule keeps a sensible width').toBeGreaterThanOrEqual(100);
            expect(bar.x, 'capsule starts inside the content column').toBeGreaterThanOrEqual(body.x - 1);
            expect(bar.x + bar.width, 'capsule ends inside the content column').toBeLessThanOrEqual(body.x + body.width + 1);
            if (await aside.count()) expect(overlaps(bar, (await aside.boundingBox())!), 'capsule clear of the contents column').toBe(false);
            if (await detailsPanel.count()) expect(overlaps(bar, (await detailsPanel.boundingBox())!), 'capsule clear of Details').toBe(false);
            const surfaceColor = await toolbar(page).evaluate(node => getComputedStyle(node, '::before').backgroundColor);
            expect(isOpaque(surfaceColor), 'capsule keeps its translucent surface').toBe(false);
            // One contents toggle in total: the capsule's, or the column's own.
            expect(await page.getByRole('button', { name: /^(Open|Close) table of contents$/ }).count(), 'one contents toggle').toBe(1);
          };
          await check();
          await scrollDocument(page, 1400);
          await scrollDocument(page, 1300);
          await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
          await check();
          await page.screenshot({ path: testInfo.outputPath(`${id}-details-${details ? 'open' : 'collapsed'}-contents-${contents ? 'open' : 'closed'}.png`) });
        });
      }
    }
  }
});
