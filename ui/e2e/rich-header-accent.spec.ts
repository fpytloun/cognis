import { mkdirSync } from 'node:fs';
import { inflateSync } from 'node:zlib';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { surfaces } from './document-toolbar-surfaces';

// The Rich viewer's header: a full-width control row, icon and title at rest that become one floating capsule
// on scroll, and the document accent. `RICH_HEADER_SHOTS=<dir>` also writes screenshots.
const shots = process.env.RICH_HEADER_SHOTS;

const toolbar = (page: Page) => page.getByTestId('document-toolbar').first();
const isPhone = (page: Page) => (page.viewportSize()?.width ?? 1440) < 768;

/** The accent's styles load with the document, after the first paint: wait until a hue token resolves. */
async function accentStylesLoaded(page: Page) {
  await page.waitForFunction(() => {
    const root = document.querySelector('[data-doc-accent]');
    return !!root && getComputedStyle(root).getPropertyValue('--chart-hue-amber').trim() !== '';
  }, undefined, { timeout: 30_000 });
}

async function openKava(page: Page, query = '', theme = 'dark', fixture = 'kava', surface = 'standalone') {
  await page.goto(`/rich-deliverable-fixture?fixture=${fixture}&surface=${surface}&capture=viewer&theme=${theme}${query}`);
  // The first load of a dev server compiles the viewer.
  await expect(toolbar(page)).toBeVisible({ timeout: 45_000 });
  await page.locator('[data-doc-scope]').first().waitFor({ state: 'attached' });
  await page.waitForTimeout(500);
}

/** Scrolls whatever scrolls the document under the toolbar and lets the motion settle. */
async function scrollDocument(page: Page, top: number) {
  await page.evaluate(async (target) => {
    const host = document.querySelector('[data-document-toolbar-host]')!;
    let node: HTMLElement | null = host.parentElement;
    while (node && !/(auto|scroll|overlay)/.test(getComputedStyle(node).overflowY)) node = node.parentElement;
    (node ?? window).scrollTo({ top: target });
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }, top);
  await page.waitForTimeout(600);
}

async function shot(page: Page, name: string, testInfo: { project: { name: string } }) {
  if (!shots) return;
  mkdirSync(shots, { recursive: true });
  await page.screenshot({ path: `${shots}/${name}-${testInfo.project.name}.png` });
}


test.describe('header at rest', () => {
  test('is a full-width control row; the icon sits beside the title, the tabs under it, with no status dot', async ({ page }, testInfo) => {
    await openKava(page, '&live=fresh');
    const viewport = page.viewportSize()!;
    const bar = (await toolbar(page).boundingBox())!;
    // The row spans the document column (beside a side contents column, when one is open), not a 44rem capsule.
    const column = (await page.locator('.rich-deliverable').first().boundingBox())!;
    expect(bar.width, 'a full-width row, not a capsule').toBeGreaterThanOrEqual(isPhone(page) ? column.width - 2 : column.width - 400);
    expect(bar.x + bar.width).toBeGreaterThanOrEqual(column.x + column.width - 2);
    await expect(toolbar(page)).not.toHaveClass(/floating/);
    expect(await toolbar(page).evaluate(node => getComputedStyle(node).borderRadius)).toBe('0px');
    await expect(page.getByTestId('rich-freshness')).toHaveCount(0);
    await expect(page.getByText(/Updated just now|Source yesterday/)).toHaveCount(0);
    // The icon belongs to the header at rest, not to the control row.
    await expect(page.getByTestId('rich-viewer-identity')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
    await shot(page, 'kava-rest', testInfo);
  });

  // The icon is a rounded tile as tall as the title's first line, centred on it; a long title wraps beside it.
  for (const fixture of ['kava', 'kavaUnpaged', 'kavaHero', 'kavaLong']) {
    test(`the icon sits left of the title, centred on its first line (${fixture})`, async ({ page }, testInfo) => {
      await openKava(page, '', 'dark', fixture);
      const icon = page.getByTestId('rich-header-icon');
      const title = page.getByRole('heading', { level: 1 }).first();
      await expect(icon).toBeVisible();
      const measured = await title.evaluate(node => {
        const style = getComputedStyle(node);
        const fontSize = parseFloat(style.fontSize);
        const lineHeight = style.lineHeight === 'normal' ? fontSize * 1.2 : parseFloat(style.lineHeight);
        const box = node.getBoundingClientRect();
        const range = document.createRange();
        // The text beside the tile (the tile is the first child of the title).
        range.selectNodeContents(node.querySelector('.rich-title-text') ?? node);
        const lines = new Set([...range.getClientRects()].map(rect => Math.round(rect.top))).size;
        const first = range.getClientRects()[0];
        const tile = document.querySelector('[data-testid="rich-header-icon"]')!.getBoundingClientRect();
        return { left: box.left, lineHeight, lines, firstLeft: first.left, firstCentre: first.top + first.height / 2, tileRight: tile.right,
          tileCentre: tile.top + tile.height / 2, tileHeight: tile.height, tileWidth: tile.width };
      });
      expect(measured.firstLeft, 'every line of the title starts right of the tile').toBeGreaterThanOrEqual(measured.tileRight - 1);
      expect(Math.abs(measured.tileCentre - measured.firstCentre), 'tile centred on the first line').toBeLessThan(6);
      expect(measured.tileHeight, 'tile as tall as the first line').toBeGreaterThan(measured.lineHeight * 0.8);
      expect(measured.tileHeight).toBeLessThan(measured.lineHeight * 1.4);
      expect(measured.tileWidth).toBeCloseTo(measured.tileHeight, 0);
      if (fixture === 'kavaLong') expect(measured.lines, 'a long title wraps').toBeGreaterThan(1);
      // Lede and tabs stay below the title.
      const titleBottom = await title.evaluate(node => node.getBoundingClientRect().bottom);
      if (fixture !== 'kavaUnpaged') {
        const tabs = (await page.getByRole('tablist', { name: 'Document pages' }).boundingBox())!;
        expect(tabs.y, 'tabs under the title').toBeGreaterThan(titleBottom - 1);
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
      await shot(page, `icon-beside-title-${fixture}`, testInfo);
    });
  }

  test('a document without an icon leaves no gap beside its title', async ({ page }) => {
    await openKava(page, '', 'dark', 'long');
    await expect(page.getByTestId('rich-header-icon')).toHaveCount(0);
    const title = page.getByRole('heading', { level: 1 }).first();
    const body = (await page.locator('.rich-body').first().boundingBox())!;
    expect(Math.abs((await title.boundingBox())!.x - body.x), 'the title starts at the content edge').toBeLessThan(2);
  });
});

/** The row is what is at its own centre: the page underneath does not take the tap (the failure real iOS Safari showed). */
async function expectRowHit(page: Page, row: Locator) {
  const hit = await row.evaluate(node => {
    const box = node.getBoundingClientRect();
    const at = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    const menu = node.closest('[data-testid="document-title-contents"]')!;
    // The menu's own host: its centre lies below that box, where an iOS hit-test through the sticky host was lost.
    const host = (menu.closest('[data-document-toolbar-host]') ?? document.querySelector('[data-document-toolbar-host]'))!.getBoundingClientRect();
    return {
      inside: !!at && !!at.closest('[data-testid="document-title-contents"]'),
      sameRow: !!at && (node === at || node.contains(at)),
      topLayer: menu.matches(':popover-open'),
      fixed: getComputedStyle(menu).position === 'fixed',
      overflowsHost: box.top + box.height / 2 > host.bottom,
      inHost: !!menu.closest('[data-document-toolbar-host]'),
    };
  });
  expect(hit.topLayer, 'the menu is in the top layer, outside any sticky host').toBe(true);
  expect(hit.fixed).toBe(true);
  expect(hit.overflowsHost, 'the row centre lies below the host box, where hit-testing was lost').toBe(true);
  expect(hit.inside, 'what is at the row centre is inside the menu').toBe(true);
  expect(hit.sameRow, 'and it is that row').toBe(true);
}

/** The colour of one CSS pixel of the page (a 1x1 screenshot, decoded from its single IDAT row). */
async function pixel(page: Page, x: number, y: number): Promise<[number, number, number]> {
  const png = await page.screenshot({ clip: { x, y, width: 1, height: 1 }, scale: 'css' });
  let at = 8;
  const data: Buffer[] = [];
  while (at < png.length) {
    const length = png.readUInt32BE(at);
    if (png.toString('ascii', at + 4, at + 8) === 'IDAT') data.push(png.subarray(at + 8, at + 8 + length));
    at += 12 + length;
  }
  // One row: a filter byte (0 for a single pixel), then R, G, B[, A].
  const raw = inflateSync(Buffer.concat(data));
  return [raw[1], raw[2], raw[3]];
}
const distance = (a: number[], b: number[]) => Math.max(...a.map((value, index) => Math.abs(value - b[index])));

test.describe('the header tint on a phone', () => {
  for (const theme of ['dark', 'light']) {
    for (const [fixture, hue] of [['kava', 'explicit amber'], ['kavaImage', 'derived teal']] as const) {
      for (const surface of ['standalone', 'library'] as const) {
        test(`is a soft, visible, full-bleed wash (${theme}, ${hue}, ${surface})`, async ({ page }, testInfo) => {
          test.skip(!isPhone(page), 'checked at phone width');
          await openKava(page, '', theme, fixture, surface);
          await accentStylesLoaded(page);
          await page.waitForTimeout(500);
          const width = page.viewportSize()!.width;
          const left = await pixel(page, 1, 3);
          const middle = await pixel(page, Math.round(width / 2), 3);
          // Inside the harness page's own scrollbar track (a phone's scrollbars overlay).
          const right = await pixel(page, width - 24, 3);
          const page_ = await pixel(page, Math.round(width / 2), 760);
          // Visible: clearly off the page colour at the very top edge, and not a hard band: calm.
          expect(distance(middle, page_), 'the wash is visible at the very top').toBeGreaterThan(14);
          expect(distance(middle, page_), 'and calm').toBeLessThan(110);
          // Full-bleed: the same wash at both screen edges, not inset by the content padding.
          expect(distance(left, middle), 'edge to edge on the left').toBeLessThan(10);
          expect(distance(right, middle), 'edge to edge on the right').toBeLessThan(10);
          // It fades into the page below the header: no box edge between the title area and the content.
          const below = await pixel(page, Math.round(width / 2), 520);
          expect(distance(below, page_), 'faded out well before the content').toBeLessThan(10);
          // The wash is in the accent\'s direction.
          const lean = (colour: number[]) => (hue.includes('amber') ? colour[0] - colour[2] : colour[2] - colour[0]);
          expect(lean(middle), `tinted towards ${hue}`).toBeGreaterThan(lean(page_));
        });
      }
    }
  }

  test('never recolours the page or the cards: the accent only drives the header wash, tab, eyebrows, links and focus', async ({ page }) => {
    test.skip(!isPhone(page), 'checked at phone width');
    const surfaces = async (fixture: string) => {
      await openKava(page, '', 'dark', fixture, 'library');
      if (fixture === 'kava') await accentStylesLoaded(page);
      await page.waitForTimeout(600);
      return page.evaluate(() => {
        const reader = document.querySelector('[data-testid="rich-deliverable-full-view"]')!;
        const style = getComputedStyle(reader);
        const card = document.querySelector('.rich-table-card, .rich-table-wrap, [data-rich-block-type="table"]');
        return {
          surface: style.getPropertyValue('--rich-surface').trim(), raised: style.getPropertyValue('--rich-surface-raised').trim(),
          solid: style.getPropertyValue('--rich-surface-solid').trim(), page: style.backgroundColor,
          card: card ? getComputedStyle(card).backgroundColor : null,
        };
      });
    };
    const accented = await surfaces('kava');
    const plain = await surfaces('kavaPlain');
    expect(accented).toEqual(plain);
  });
});

test.describe('full-screen reader on a phone', () => {
  test('covers the viewport and gives the browser its colours: no band above, no other background below', async ({ page }, testInfo) => {
    test.skip(!isPhone(page), 'a phone reader fills the screen');
    await page.goto('/rich-deliverable-fixture?fixture=kava&surface=embedded&capture=viewer&theme=dark');
    await expect(page.getByTestId('rich-deliverable-fixture-page')).toBeVisible({ timeout: 45_000 });
    const before = await page.evaluate(() => document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')?.content ?? '');
    await openKava(page, '', 'dark', 'kava', 'library');
    const viewport = page.viewportSize()!;
    const full = page.getByTestId('rich-deliverable-full-view');
    expect(await full.boundingBox(), 'the reader is the whole viewport').toEqual({ x: 0, y: 0, width: viewport.width, height: viewport.height });
    await accentStylesLoaded(page);
    await page.waitForTimeout(400);
    const chrome = await page.evaluate(() => {
      const reader = document.querySelector('[data-testid="rich-deliverable-full-view"]')!;
      const html = document.documentElement;
      return {
        surface: getComputedStyle(reader).backgroundColor,
        top: document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')!.content,
        bottom: html.style.getPropertyValue('--app-bottom-chrome-bg'),
        page: getComputedStyle(html).backgroundColor,
        panelOverflow: getComputedStyle(reader.querySelector('.rich-full-panel')!).overflowY,
        scrolls: reader.scrollHeight > reader.clientHeight,
        wash: getComputedStyle(reader).backgroundImage,
        washBox: getComputedStyle(reader).backgroundSize,
      };
    });
    const rgb = (value: string) => value.startsWith('#') ? `rgb(${[1, 3, 5].map(at => parseInt(value.slice(at, at + 2), 16)).join(', ')})` : value;
    expect(rgb(chrome.bottom), 'the area under the bottom toolbar is the reader surface').toBe(chrome.surface);
    expect(chrome.page, 'and so is the page behind it').toBe(chrome.surface);
    expect(chrome.top, 'the status bar takes the wash colour, not the app one').not.toBe(before);
    expect(chrome.top, 'an accented reader tints it').not.toBe(chrome.surface);
    expect(chrome.panelOverflow, 'one scroller, no inner one').toBe('visible');
    expect(chrome.scrolls).toBe(true);
    // The wash is the reader own background: edge to edge from the very top.
    expect(chrome.wash).toContain('linear-gradient');
    expect(chrome.washBox).toMatch(/^100% /);
    await shot(page, 'reader-full-screen', testInfo);

    await full.getByRole('button', { name: 'Close', exact: true }).click();
    await expect(full).toHaveCount(0);
    const after = await page.evaluate(() => ({
      top: document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')!.content,
      bottom: document.documentElement.style.getPropertyValue('--app-bottom-chrome-bg'),
    }));
    expect(after.top, 'the app colour is back').toBe(before);
    expect(after.bottom).toBe('');
  });

  test('keeps its content clear of the safe areas', async ({ page, browserName }) => {
    test.skip(!isPhone(page) || browserName !== 'chromium', 'safe-area insets are simulated through Chromium');
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: 47, bottom: 34, left: 20, right: 20 } });
    await openKava(page, '&live=fresh', 'dark', 'kava', 'library');
    const measured = await page.evaluate(() => {
      const panel = document.querySelector('.rich-full-panel')!;
      const style = getComputedStyle(panel);
      const bar = document.querySelector('[data-testid="document-toolbar"]')!.getBoundingClientRect();
      const body = getComputedStyle(document.querySelector('.rich-full-body')!);
      const text = document.querySelector('.rich-full-body h1')!.getBoundingClientRect();
      return { bottom: parseFloat(style.paddingBottom), left: parseFloat(body.paddingLeft), right: parseFloat(body.paddingRight), textLeft: text.left, panelSides: parseFloat(style.paddingLeft) + parseFloat(style.paddingRight), barTop: bar.top };
    });
    expect(measured.bottom, 'clear of the home indicator').toBeGreaterThanOrEqual(34);
    expect(measured.left, 'clear of the left inset').toBeGreaterThanOrEqual(20);
    expect(measured.right).toBeGreaterThanOrEqual(20);
    expect(measured.panelSides, 'the side insets are applied once, by the body').toBe(0);
    expect(measured.textLeft, 'the title starts at the inset, not twice it').toBeLessThan(30);
    expect(measured.barTop, 'the controls start below the status bar, once').toBeGreaterThanOrEqual(47);
    expect(measured.barTop, 'the status bar inset is not applied twice').toBeLessThan(47 + 60);
  });
});

test.describe('Details toggle', () => {
  const closeAndToggle = async (page: Page) => {
    const toggle = page.getByTestId('document-details-toggle');
    const close = toolbar(page).getByRole('button', { name: 'Close', exact: true });
    return { toggle, close };
  };

  test('sits immediately left of Close, with no badge when the data is fresh', async ({ page }) => {
    await openKava(page, '&live=fresh', 'dark', 'kava', 'library');
    const { toggle, close } = await closeAndToggle(page);
    await expect(toggle).toBeVisible();
    await expect(toggle).not.toHaveAttribute('data-badge', /.+/);
    await expect(toggle).toHaveAccessibleName('Show details');
    const [t, c] = await Promise.all([toggle.boundingBox(), close.boundingBox()]);
    expect(t!.x + t!.width, 'left of Close').toBeLessThanOrEqual(c!.x + 1);
    expect(c!.x - (t!.x + t!.width), 'immediately left of Close').toBeLessThan(12);
    expect(Math.abs(t!.y + t!.height / 2 - (c!.y + c!.height / 2)), 'on the same row').toBeLessThan(3);
    await toggle.click();
    const sheet = page.getByRole('dialog', { name: 'Details' });
    await expect(sheet).toBeVisible();
  });

  test('on a phone the Details sidebar is a full-screen sheet above the toolbar, with its own close', async ({ page }, testInfo) => {
    test.skip(!isPhone(page), 'the sidebar is a column on a wider screen');
    await openKava(page, '&live=fresh&sidebar', 'dark', 'kava', 'library');
    const toggle = page.getByTestId('document-details-toggle');
    await toggle.click();
    const sheet = page.getByTestId('document-sidebar');
    await expect(sheet).toBeVisible();
    const viewport = page.viewportSize()!;
    expect(await sheet.boundingBox(), 'the whole screen, not 70% of it').toEqual({ x: 0, y: 0, width: viewport.width, height: viewport.height });
    await expect(sheet).toHaveAttribute('role', 'dialog');
    // Nothing of the toolbar paints over the sheet: every toolbar control is under it, and its own close is on top.
    const hits = await page.evaluate(() => {
      const inside = (node: Element | null) => !!node?.closest('[data-testid="document-sidebar"]');
      const controls = [...document.querySelectorAll('[data-testid="document-toolbar"] button')];
      const covered = controls.map(control => {
        const box = control.getBoundingClientRect();
        return inside(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2));
      });
      const close = document.querySelector('[data-testid="document-sidebar-close"]')!.getBoundingClientRect();
      return { covered, closeOnTop: (document.elementFromPoint(close.left + close.width / 2, close.top + close.height / 2) as Element).closest('[data-testid="document-sidebar-close"]') !== null };
    });
    expect(hits.covered.length).toBeGreaterThan(2);
    expect(hits.covered.every(Boolean), 'no toolbar element overlaps the sheet').toBe(true);
    expect(hits.closeOnTop).toBe(true);
    await expect(page.getByTestId('document-sidebar-close')).toBeFocused();
    await shot(page, 'details-sheet', testInfo);

    // Nothing scrolls behind it.
    const behind = () => page.evaluate(() => document.querySelector('[data-testid="rich-deliverable-full-view"]')!.scrollTop);
    const before = await behind();
    const scroller = sheet.locator('div.overflow-auto');
    expect(await scroller.evaluate(node => getComputedStyle(node).overscrollBehaviorY), 'scroll chaining stops at the sheet').toBe('contain');
    if (testInfo.project.name.startsWith('chromium')) {
      await page.mouse.move(viewport.width / 2, viewport.height / 2);
      for (let step = 0; step < 6; step++) await page.mouse.wheel(0, 1500);
      await page.waitForTimeout(300);
      expect(await behind(), 'the document stays where it was').toBe(before);
      expect(await scroller.evaluate(node => node.scrollTop), 'the sheet scrolled itself').toBeGreaterThan(0);
    }

    await page.getByTestId('document-sidebar-close').click();
    await expect(sheet).toHaveCount(0);
    await expect(toggle, 'focus returns to what opened it').toBeFocused();
    await toggle.click();
    await expect(sheet).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(sheet).toHaveCount(0);
  });

  test('in the Library a stale badge opens exactly one Details surface: the host sidebar, not a second sheet', async ({ page }) => {
    await openKava(page, '&live=stale&sidebar', 'dark', 'kava', 'library');
    const toggle = page.getByTestId('document-details-toggle');
    await expect(toggle).toHaveAttribute('data-badge', 'stale');
    await toggle.click();
    const sidebar = page.getByTestId('document-sidebar');
    await expect(sidebar).toBeVisible();
    await expect(sidebar.locator('details', { hasText: 'Live status' })).toHaveAttribute('open', '');
    await expect(page.getByRole('dialog', { name: 'Details', exact: true }), 'no second Details sheet').toHaveCount(0);
    await page.getByTestId('document-sidebar-close').click();
    await expect(sidebar).toHaveCount(0);
    await expect(page.getByRole('dialog', { name: 'Details', exact: true }), 'and nothing is left open').toHaveCount(0);
  });

  test('a stale or failed document badges the toggle amber or red, and a press opens Live status', async ({ page }) => {
    await openKava(page, '&live=stale', 'dark', 'kava', 'library');
    const toggle = page.getByTestId('document-details-toggle');
    await expect(toggle).toHaveAttribute('data-badge', 'stale');
    const stale = await toggle.locator('.details-badge').evaluate(node => getComputedStyle(node).backgroundColor);
    await toggle.click();
    const sheet = page.getByRole('dialog', { name: 'Details' });
    await expect(sheet).toBeVisible();
    await expect(sheet.locator('details', { hasText: 'Live status' })).toHaveAttribute('open', '');
    await page.keyboard.press('Escape');

    await openKava(page, '&live=failed', 'dark', 'kava', 'library');
    await expect(page.getByTestId('document-details-toggle')).toHaveAttribute('data-badge', 'error');
    const failed = await page.getByTestId('document-details-toggle').locator('.details-badge').evaluate(node => getComputedStyle(node).backgroundColor);
    expect(failed).not.toBe(stale);
  });

  // A phone's capsule gives its room to the title: no Details toggle unless data is stale or failed. A desktop keeps it.
  for (const live of ['fresh', 'stale']) {
    test(`in the scrolled capsule (${live} data)`, async ({ page }) => {
      await openKava(page, `&live=${live}`, 'dark', 'kava', 'library');
      await scrollDocument(page, 1500);
      await scrollDocument(page, 1380);
      await expect(toolbar(page)).toHaveClass(/floating/);
      await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
      const toggle = page.getByTestId('document-details-toggle');
      if (isPhone(page) && live === 'fresh') {
        await expect(toggle).toBeHidden();
        // Reachable through the more menu, as one plain entry.
        await toolbar(page).getByLabel('More document actions').click();
        await expect(page.getByRole('button', { name: 'Show details' })).toBeVisible();
      } else {
        await expect(toggle).toBeVisible();
        const { close } = await closeAndToggle(page);
        const [t, c] = await Promise.all([toggle.boundingBox(), close.boundingBox()]);
        expect(t!.x + t!.width).toBeLessThanOrEqual(c!.x + 1);
      }
    });
  }
});

test.describe('on scroll', () => {
  test('the header becomes one capsule that takes over the icon and title; pages never float apart', async ({ page }, testInfo) => {
    // Live data adds the Details toggle: the worst case for the room the capsule leaves its title.
    await openKava(page, '&live=fresh');
    const phone = isPhone(page);
    await scrollDocument(page, 1500);
    await scrollDocument(page, 1380);
    await expect(toolbar(page)).toHaveClass(/floating/);
    await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
    const title = page.getByTestId('document-toolbar-title');
    await expect(title).toBeVisible();
    await expect(page.getByTestId('rich-viewer-identity').locator('[data-testid="deliverable-icon"]')).toBeVisible();
    const radius = await toolbar(page).evaluate(node => parseFloat(getComputedStyle(node).borderTopLeftRadius));
    expect(radius).toBeGreaterThan(10);
    const bar = page.locator('.rich-page-navigation');
    // At every width the tabs scroll away with the header: nothing but the capsule floats, and no second row docks.
    expect(await bar.evaluate(node => getComputedStyle(node).position)).toBe('relative');
    await expect(toolbar(page)).not.toHaveClass(/docked/);
    await expect(page.locator('[data-doc-scope][data-pages-docked]')).toHaveCount(0);
    if (phone) {
      await expect(title).toContainText('Káva');
      await expect(title).toContainText('Přehled');
      // The name is readable, not squeezed to "K.." between the controls: nothing in the button is cut off.
      expect(await title.evaluate(node => node.scrollWidth > node.clientWidth + 1), 'title is not ellipsised').toBe(false);
      await expect(page.getByTestId('document-details-toggle'), 'fresh data gives the Details toggle\'s slot to the title').toBeHidden();
      await expect(page.getByRole('button', { name: 'Open table of contents' }), 'the title opens the contents').toBeHidden();
    }
    // Pages are reached through the title menu at every width.
    await title.click();
    const menu = page.getByTestId('document-title-contents');
    await expect(menu).toBeVisible();
    const pages = page.getByTestId('document-title-pages').getByRole('button');
    await expect(pages).toHaveText(['Přehled', 'Nákupy', 'Pití']);
    await expect(page.getByTestId('document-title-pages').locator('[aria-current="page"]')).toHaveText('Přehled');
    await expect(menu.getByRole('button', { name: 'Top', exact: true })).toBeVisible();
    expect(await menu.getByRole('button').count()).toBeGreaterThan(4);
    await shot(page, 'kava-menu', testInfo);
    await pages.nth(1).click();
    await expect(menu).toHaveCount(0);
    await expect(page.getByRole('tab', { name: 'Nákupy' })).toHaveAttribute('aria-selected', 'true');
    await shot(page, 'kava-scrolled', testInfo);
  });

  test('a phone keeps a focused contents toggle until it loses focus, even after the capsule took the title', async ({ page }) => {
    test.skip(!isPhone(page), 'only a phone drops the toggle from the capsule');
    await openKava(page);
    await scrollDocument(page, 60);
    const toggle = page.getByRole('button', { name: 'Open table of contents' });
    await expect(toggle).toBeVisible();
    await toggle.focus();
    await scrollDocument(page, 1500);
    await expect(page.getByTestId('document-toolbar-title')).toBeVisible();
    await expect(toggle).toBeFocused();
    await expect(toggle).toBeVisible();
    await toggle.blur();
    await expect(toggle).toBeHidden();
  });

  for (const surface of ['standalone', 'library'] as const) {
    test(`the capsule menu switches pages and sections, shows the page icons of the tabs and ends Top with an arrow (${surface})`, async ({ page }) => {
      await openKava(page, '', 'dark', 'kava', surface);
      const tabIcon = await page.locator('.rich-page-navigation .rich-icon').first().evaluate(node => {
        const box = node.getBoundingClientRect();
        return { width: box.width, height: box.height };
      });
      await scrollDocument(page, 1500);
      await scrollDocument(page, 1380);
      await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
      const title = page.getByTestId('document-toolbar-title');
      await expect(title).toBeVisible();
      await title.click();
      const pages = page.getByTestId('document-title-pages').getByRole('button');
      await expect(pages).toHaveCount(3);

      // Pages with an icon show the tabs' icon at the tabs' size; a page without one gets no placeholder.
      const rows = await pages.evaluateAll(buttons => buttons.map(button => {
        const icon = button.querySelector('.rich-icon');
        const label = button.querySelector('span:not(.rich-icon)')!.getBoundingClientRect();
        const row = button.getBoundingClientRect();
        const box = icon?.getBoundingClientRect();
        return {
          text: label && button.textContent!.trim(), icon: !!icon,
          iconSize: box ? [box.width, box.height] : null,
          iconCentre: box ? box.top + box.height / 2 : null, labelCentre: label.top + label.height / 2,
          iconToLabel: box ? label.left - box.right : null, labelFromEdge: label.left - row.left,
        };
      }));
      expect(rows.map(row => row.icon)).toEqual([true, false, true]);
      for (const row of rows.filter(entry => entry.icon)) {
        expect(row.iconSize, 'the tabs\' icon size').toEqual([tabIcon.width, tabIcon.height]);
        expect(Math.abs(row.iconCentre! - row.labelCentre), 'icon and label share a centre line').toBeLessThan(2);
        expect(Math.abs(row.iconToLabel! - 4), 'the tabs\' .25rem gap').toBeLessThan(1);
      }
      expect(rows[1].labelFromEdge, 'no empty slot where an icon would be').toBeLessThan(rows[0].labelFromEdge! - tabIcon.width);

      // Top: its arrow follows the text, at the menu's icon size.
      const top = page.getByTestId('document-title-contents').getByRole('button', { name: 'Top' });
      const arrow = await top.evaluate(button => {
        const svg = button.querySelector('svg.top-arrow, svg.lucide-arrow-up')!;
        const label = button.querySelector('span')!.getBoundingClientRect();
        const box = svg.getBoundingClientRect();
        return { right: box.left >= label.right - 0.5, size: [box.width, box.height] };
      });
      expect(arrow.right, 'the arrow sits right of the text').toBe(true);
      expect(arrow.size).toEqual([18, 18]);

      // Picking a page switches to it and brings its top into view. The menu eases in: tap once it has settled.
      await page.waitForTimeout(400);
      const pick = (await pages.nth(1).boundingBox())!;
      // Real iOS hit-tests the page under a menu that overflows its sticky host: the row must be what is at its centre.
      await expectRowHit(page, pages.nth(1));
      if (isPhone(page)) await page.touchscreen.tap(pick.x + pick.width / 2, pick.y + pick.height / 2);
      else await page.mouse.click(pick.x + pick.width / 2, pick.y + pick.height / 2);
      await expect(page.locator('.rich-page-navigation [aria-selected="true"]')).toContainText('Nákupy');
      await expect(page).toHaveURL(/#nakupy$/);
      await expect(page.getByTestId('document-title-contents')).toBeHidden();
      const heading = page.locator('[role="tabpanel"]:visible h2').first();
      await expect(heading).toBeInViewport();

      // Picking a section scrolls to it (after the page switch's own scroll to the top has settled).
      await page.waitForTimeout(1200);
      await scrollDocument(page, 1500);
      await scrollDocument(page, 1380);
      await (isPhone(page) ? title.tap() : title.click());
      const sections = page.locator('[data-testid="document-title-contents"] li[data-level] button');
      await expect(page.getByTestId('document-title-contents')).toBeVisible();
      await expect(sections.first()).toBeVisible();
      const count = await sections.count();
      expect(count).toBeGreaterThan(2);
      await page.waitForTimeout(400);
      const target = sections.nth(2);
      const label = ((await target.textContent()) ?? '').trim();
      const section = (await target.boundingBox())!;
      await expectRowHit(page, target);
      if (isPhone(page)) await page.touchscreen.tap(section.x + section.width / 2, section.y + section.height / 2);
      else await page.mouse.click(section.x + section.width / 2, section.y + section.height / 2);
      await page.waitForTimeout(900);
      const landed = await page.locator('[role="tabpanel"]:visible h2', { hasText: label }).first().evaluate(node => node.getBoundingClientRect().top);
      expect(landed, 'the section lands below the capsule, in view').toBeGreaterThan(40);
      expect(landed).toBeLessThan((page.viewportSize()?.height ?? 844) * 0.4);
    });
  }

  // The fixture has no chat conversation, so the toolbar's own Chat button and menu row (DocumentChatToggle, covered by its
  // unit test) are stood in for with the classes the CSS keys on: this checks the capsule's show/hide rule, not the wiring.
  test('CSS: a phone swaps the Chat button for its more-menu row once the capsule carries the title', async ({ page }) => {
    test.skip(!isPhone(page), 'only a phone folds the Chat button');
    await openKava(page);
    // The document chat is declared by a conversation this fixture has none of: add the two entries it renders.
    await page.evaluate(() => {
      const actions = document.querySelector('.document-toolbar-actions')!;
      const button = document.createElement('button');
      button.className = 'document-icon-action chat-toggle';
      button.setAttribute('aria-label', 'Chat about this document');
      actions.prepend(button);
      const row = document.createElement('button');
      row.className = 'chat-menu-item';
      row.textContent = 'Chat about this document';
      row.setAttribute('data-testid', 'document-chat-menu-item');
      actions.append(row);
    });
    const toggle = page.locator('.chat-toggle');
    const row = page.getByTestId('document-chat-menu-item');
    await expect(toggle, 'at rest the button is in the row').toBeVisible();
    await expect(row, 'at rest the menu row is not shown').toBeHidden();
    await scrollDocument(page, 1500);
    await expect(page.getByTestId('document-toolbar-title')).toBeVisible();
    await expect(toggle, 'the capsule gives its room to the title').toBeHidden();
    await expect(row, 'and offers the chat in the menu').toBeVisible();
  });

  test('the capsule hides going down and shows going up, at every width', async ({ page }) => {
    await openKava(page);
    await scrollDocument(page, 600);
    await scrollDocument(page, 1100);
    await expect(toolbar(page)).toHaveAttribute('data-hidden', 'true');
    await scrollDocument(page, 900);
    await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
    await scrollDocument(page, 0);
    await expect(toolbar(page)).not.toHaveClass(/floating/);
  });

  test('the capsule keeps the document title in the same element it showed at rest', async ({ page }) => {
    await openKava(page);
    await scrollDocument(page, 120);
    // The morph is a Web Animation on the capsule's title and icon; it ends with them in place.
    await scrollDocument(page, 1500);
    await expect.poll(() => page.evaluate(() => document.getAnimations().filter(animation => animation.playState === 'running'
      && animation.effect instanceof KeyframeEffect && (animation.effect.target as HTMLElement | null)?.dataset.testid?.startsWith('document-toolbar-title')).length)).toBe(0);
  });

  test('a fast scroll that carries the title offscreen in one step still morphs it into the capsule', async ({ page }) => {
    await openKava(page);
    await page.evaluate(() => { (window as unknown as { __animated: string[] }).__animated = []; const original = Element.prototype.animate; Element.prototype.animate = function (...args) { (window as unknown as { __animated: string[] }).__animated.push((this as HTMLElement).dataset.testid ?? ''); return original.apply(this, args); }; });
    // One frame: the document's own heading is far above the viewport by the time the capsule takes over.
    await scrollDocument(page, 40);
    await scrollDocument(page, 1500);
    expect(await page.evaluate(() => (window as unknown as { __animated: string[] }).__animated)).toContain('document-toolbar-title');
  });

  test.describe('reduced motion', () => {
    test.use({ reducedMotion: 'reduce' });
    test('swaps without a morph', async ({ page }) => {
      await openKava(page);
      await expect(toolbar(page)).toHaveCSS('transition-duration', '0s');
      await page.evaluate(() => { (window as unknown as { __animated: number }).__animated = 0; const original = Element.prototype.animate; Element.prototype.animate = function (...args) { (window as unknown as { __animated: number }).__animated++; return original.apply(this, args); }; });
      await scrollDocument(page, 1500);
      await expect(toolbar(page)).toHaveClass(/floating/);
      await expect(page.getByTestId('document-toolbar-title')).toBeVisible();
      expect(await page.evaluate(() => (window as unknown as { __animated: number }).__animated)).toBe(0);
    });
  });
});

test.describe('accent', () => {
  const palettes = [
    { name: 'paper-light', family: 'paper', theme: 'light' },
    { name: 'classic-dark', family: 'classic', theme: 'dark' },
    { name: 'gruvbox-dark', family: 'gruvbox', theme: 'dark' },
  ] as const;

  async function accentIn(page: Page, family: string, theme: string) {
    await page.goto(`/rich-deliverable-fixture?fixture=kava&surface=embedded&capture=viewer&theme=${theme}`);
    await expect(page.getByTestId('rich-deliverable')).toHaveAttribute('data-theme-family', /./);
    await page.evaluate(({ family, theme }) => {
      document.documentElement.dataset.themeFamily = family;
      document.documentElement.dataset.resolvedTheme = theme;
    }, { family, theme });
    await expect(page.getByTestId('rich-deliverable')).toHaveAttribute('data-theme-family', family);
    await expect(page.getByTestId('rich-deliverable')).toHaveAttribute('data-resolved-theme', theme);
    await accentStylesLoaded(page);
    return page.getByTestId('rich-deliverable').evaluate(root => {
      // A colour that is invalid when computed (a bare channel list) falls back to the inherited text colour.
      const text = getComputedStyle(root).color;
      const probe = document.createElement('span');
      const read = (value: string) => { probe.style.cssText = `color: ${value}`; root.append(probe); const color = getComputedStyle(probe).color; probe.remove(); return color; };
      return { text, accent: read('var(--rich-accent)'), amber: read('rgb(var(--chart-hue-amber))') };
    });
  }

  test('an authored hue token resolves to each theme\'s own rendition', async ({ page }, testInfo) => {
    const seen: Record<string, string> = {};
    for (const palette of palettes) {
      const colors = await accentIn(page, palette.family, palette.theme);
      expect(colors.amber, `${palette.name}: the theme defines the hue token`).not.toBe(colors.text);
      expect(colors.accent, palette.name).toBe(colors.amber);
      seen[palette.name] = colors.accent;
      await shot(page, `kava-accent-${palette.name}`, testInfo);
    }
    expect(new Set(Object.values(seen)).size, JSON.stringify(seen)).toBe(3);
  });

  test('the header tint wash uses the accent; "none" and a plain header remove it', async ({ page }) => {
    await openKava(page);
    await accentStylesLoaded(page);
    const wash = () => page.evaluate(() => {
      const scope = document.querySelector('[data-document-toolbar-host]')!.parentElement!;
      return getComputedStyle(scope, '::before').backgroundImage;
    });
    // An invalid colour would drop the whole declaration to `none`.
    expect(await wash()).toContain('linear-gradient');
    expect(await wash()).not.toContain('251 191 36');
    await page.goto('/rich-deliverable-fixture?fixture=kavaPlain&surface=standalone&capture=viewer&theme=dark');
    await expect(toolbar(page)).toBeVisible();
    await expect(page.locator('[data-doc-accent]')).toHaveCount(0);
    expect(await page.evaluate(() => getComputedStyle(document.querySelector('[data-document-toolbar-host]')!.parentElement!, '::before').backgroundImage)).toBe('none');
  });

  test('without an accent, an image icon\'s derived hue token applies', async ({ page }) => {
    await page.route('**/api/v1/deliverables/*/media/**', route => route.fulfill({
      contentType: 'image/png',
      body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==', 'base64'),
    }));
    await page.goto('/rich-deliverable-fixture?fixture=kavaImage&surface=standalone&capture=viewer&theme=dark');
    await expect(toolbar(page)).toBeVisible();
    const root = page.locator('.rich-deliverable[data-doc-accent]');
    await expect(root).toHaveAttribute('style', /--doc-accent:\s*rgb\(var\(--chart-hue-teal\)\)/);
    await accentStylesLoaded(page);
    const [accent, teal, text] = await root.evaluate(node => {
      const probe = document.createElement('span');
      const read = (value: string) => { probe.style.cssText = `color: ${value}`; node.append(probe); const color = getComputedStyle(probe).color; probe.remove(); return color; };
      return [read('var(--rich-accent)'), read('rgb(var(--chart-hue-teal))'), getComputedStyle(node).color];
    });
    expect(teal).not.toBe(text);
    expect(accent).toBe(teal);
  });
});

test.describe('tables', () => {
  test('headers keep normal tracking and never clip', async ({ page }) => {
    await openKava(page);
    const headers = page.locator('.rich-table-card th');
    await expect(headers).toHaveCount(4);
    const measured = await headers.evaluateAll(cells => cells.map(cell => {
      const style = getComputedStyle(cell);
      const label = cell.querySelector('button') ?? cell;
      return { text: cell.textContent?.trim(), tracking: style.letterSpacing, clipped: label.scrollWidth > (cell as HTMLElement).clientWidth + 1 };
    }));
    for (const header of measured) {
      expect(header.tracking, header.text ?? '').toBe('normal');
      expect(header.clipped, header.text ?? '').toBe(false);
    }
    expect(measured.map(header => header.text)).toEqual(expect.arrayContaining(['Káva', 'Zbývá G', 'Hod', 'Zbývá Dní']));
  });

  test('a pinned actions column leaves no vertical bar', async ({ page }) => {
    await openKava(page);
    const shadow = await page.evaluate(() => {
      const wrap = document.querySelector('.rich-table-wrap')!;
      wrap.classList.add('overflow-right');
      const cell = document.createElement('td');
      cell.className = 'row-action-cell';
      document.querySelector('.rich-table-card tbody tr')!.append(cell);
      return getComputedStyle(cell).boxShadow;
    });
    expect(shadow).toBe('none');
  });
});

test.describe('every full view of a Rich document', () => {
  for (const surface of surfaces.filter(entry => entry.id.startsWith('rich-'))) {
    test(`${surface.id}: header at rest, capsule after scroll, no Updated line, no overflow`, async ({ page }, testInfo) => {
      await surface.open(page);
      await expect(toolbar(page)).toBeVisible();
      await page.locator('[data-doc-scope]').first().waitFor({ state: 'attached' });
      await page.waitForTimeout(500);
      const viewport = page.viewportSize()!;
      await expect(toolbar(page)).not.toHaveClass(/floating/);
      await expect(page.getByText(/Updated just now/)).toHaveCount(0);
      await shot(page, `${surface.id}-rest`, testInfo);
      await scrollDocument(page, 1600);
      await scrollDocument(page, 1450);
      await expect(toolbar(page)).toHaveClass(/floating/);
      await expect(page.getByTestId('document-toolbar-title')).toBeVisible();
      // One floating layer: the page bar scrolls with the page at every width.
      const bar = page.locator('.rich-page-navigation').first();
      if (surface.pages && await bar.count()) expect(await bar.evaluate(node => getComputedStyle(node).position)).toBe('relative');
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
      await shot(page, `${surface.id}-scrolled`, testInfo);
    });
  }
});

// The real Library route (intercepted API): the reader fills the screen across the whole phone range, and Details
// is a sheet there, reached by keyboard through the ⋯ menu as well as by the toggle.
async function openLibraryDocument(page: Page) {
  const surface = surfaces.find(entry => entry.id === 'rich-library')!;
  await surface.open(page);
  await expect(toolbar(page)).toBeVisible({ timeout: 45_000 });
  await page.locator('[data-doc-scope]').first().waitFor({ state: 'attached' });
  await page.waitForTimeout(400);
}

test.describe('Library Details sheet through the keyboard', () => {
  test('⋯ → Show details opens the sheet, Tab stays inside it, Escape closes only the sheet and returns to ⋯', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium-390', 'keyboard traversal is checked in Chromium');
    await surfaces.find(entry => entry.id === 'markdown-deliverable-library')!.open(page);
    await expect(toolbar(page)).toBeVisible({ timeout: 45_000 });
    await page.locator('[data-doc-scope]').first().waitFor({ state: 'attached' });
    await page.waitForTimeout(400);
    await expect(page.getByTestId('rich-deliverable-full-view')).toBeVisible();
    // In the capsule the Details toggle makes way for its ⋯ row.
    await scrollDocument(page, 1500);
    await scrollDocument(page, 1380);
    await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
    await expect(toolbar(page)).toHaveClass(/floating/);
    await expect(page.getByTestId('document-details-toggle')).toBeHidden();

    const more = toolbar(page).getByLabel('More document actions');
    await more.focus();
    await page.keyboard.press('Enter');
    let reached = false;
    for (let step = 0; step < 30 && !reached; step++) {
      await page.keyboard.press('Tab');
      reached = await page.evaluate(() => /^(Show|Hide) details$/.test((document.activeElement?.textContent ?? '').trim()));
    }
    expect(reached, 'Tab reaches the Show details row').toBe(true);
    await page.keyboard.press('Enter');

    const sheet = page.getByTestId('document-sidebar');
    await expect(sheet).toBeVisible();
    await expect(sheet).toHaveAttribute('role', 'dialog');
    await expect(page.getByTestId('document-sidebar-close')).toBeFocused();
    // The sheet owns the keyboard: Tab and Shift+Tab never reach the covered reader, summaries included.
    const inside = () => page.evaluate(() => !!document.activeElement?.closest('[data-testid="document-sidebar"]'));
    for (let step = 0; step < 16; step++) {
      await page.keyboard.press('Tab');
      expect(await inside(), `Tab ${step + 1} stays in the sheet`).toBe(true);
    }
    for (let step = 0; step < 4; step++) {
      await page.keyboard.press('Shift+Tab');
      expect(await inside(), `Shift+Tab ${step + 1} stays in the sheet`).toBe(true);
    }
    await page.keyboard.press('Escape');
    await expect(sheet).toHaveCount(0);
    await expect(page.getByTestId('rich-deliverable-full-view'), 'Escape closed only the sheet').toBeVisible();
    // The row closed with its menu: focus returns to the ⋯ trigger.
    await expect(more).toBeFocused();
  });
});

test.describe('Library at 700 px', () => {
  test.use({ viewport: { width: 700, height: 900 } });

  test('is a full-screen reader whose Details is a sheet with its own keyboard handling', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium-390', 'one profile; the viewport is set here');
    await openLibraryDocument(page);
    const full = page.getByTestId('rich-deliverable-full-view');
    await expect(full, 'a 640-767 px Library no longer shows the inline reader').toBeVisible();
    expect(await full.boundingBox()).toEqual({ x: 0, y: 0, width: 700, height: 900 });
    await page.getByTestId('document-details-toggle').click();
    const sheet = page.getByTestId('document-sidebar');
    await expect(sheet).toBeVisible();
    await expect(sheet).toHaveAttribute('role', 'dialog');
    expect(await sheet.boundingBox(), 'the sheet covers the screen').toEqual({ x: 0, y: 0, width: 700, height: 900 });
    await expect(page.getByTestId('document-sidebar-close')).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(sheet).toHaveCount(0);
    await expect(full).toBeVisible();
    await expect(page.getByTestId('document-details-toggle'), 'focus returns to the toggle').toBeFocused();
  });

  test('keeps its content clear of a landscape phone\'s side insets', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium-390', 'safe-area insets are simulated through Chromium');
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: 0, bottom: 21, left: 44, right: 44 } });
    await openLibraryDocument(page);
    const sides = await page.evaluate(() => {
      const body = getComputedStyle(document.querySelector('.rich-full-body')!);
      const panel = getComputedStyle(document.querySelector('.rich-full-panel')!);
      return { left: parseFloat(body.paddingLeft), right: parseFloat(body.paddingRight), panel: parseFloat(panel.paddingLeft) + parseFloat(panel.paddingRight) };
    });
    expect(sides.left, 'clear of the left inset between 601 and 767 px').toBeGreaterThanOrEqual(44);
    expect(sides.right).toBeGreaterThanOrEqual(44);
    expect(sides.panel, 'applied once, by the body').toBe(0);
  });

  test('widening the window past the phone range keeps keyboard focus in the reader\'s toolbar', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium-390', 'one profile; the viewport is set here');
    // A Markdown deliverable (a Rich one stays fullscreen at every width).
    await surfaces.find(entry => entry.id === 'markdown-deliverable-library')!.open(page);
    await expect(toolbar(page)).toBeVisible({ timeout: 45_000 });
    await page.locator('[data-doc-scope]').first().waitFor({ state: 'attached' });
    await page.waitForTimeout(400);
    await scrollDocument(page, 1500);
    await scrollDocument(page, 1380);
    await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
    await toolbar(page).getByLabel('More document actions').click();
    const row = page.locator('.details-menu-item');
    await expect(row).toBeVisible();
    await row.focus();
    await expect(row).toBeFocused();
    // The Library swaps the fullscreen reader for the inline one (and its toolbar) at 768 px.
    await page.setViewportSize({ width: 820, height: 900 });
    await expect(page.getByTestId('rich-deliverable-full-view')).toHaveCount(0);
    await expect.poll(() => page.evaluate(() => !!document.activeElement?.closest('[data-testid="document-toolbar"]')),
      { message: 'focus did not fall to the page' }).toBe(true);
  });
});

test.describe('the title menu placement', () => {
  test('flips above the capsule when too little is visible below it, and closes when the width changes', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium-390', 'one profile; the viewport is set here');
    // A large top inset puts the capsule low in a short window: little room below it, plenty above.
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: 300, bottom: 0, left: 0, right: 0 } });
    await page.setViewportSize({ width: 390, height: 420 });
    await openKava(page, '&live=fresh');
    await scrollDocument(page, 1500);
    await scrollDocument(page, 1380);
    await page.getByTestId('document-toolbar-title').tap();
    const menu = page.getByTestId('document-title-contents');
    await expect(menu).toBeVisible();
    await page.waitForTimeout(400);
    const placed = await menu.evaluate(node => {
      const bar = document.querySelector('[data-testid="document-toolbar"]')!.getBoundingClientRect();
      const box = node.getBoundingClientRect();
      return { barTop: bar.top, barBottom: bar.bottom, top: box.top, bottom: box.bottom, vh: window.innerHeight };
    });
    expect(placed.barBottom, 'the capsule sits low enough that the list cannot fit below it').toBeGreaterThan(placed.vh - 120);
    expect(placed.bottom, 'the list flipped above the capsule').toBeLessThanOrEqual(placed.barTop);
    expect(placed.top, 'and stays inside the visible window').toBeGreaterThanOrEqual(0);
    // A new width reshapes the reader around the list: it closes rather than stay over the new layout.
    await page.setViewportSize({ width: 820, height: 900 });
    await expect(menu).toHaveCount(0);
  });
});

test.describe('the ⋯ menu in the capsule', () => {
  test('is in the top layer and its rows are what a tap hits, like the title menu', async ({ page }, testInfo) => {
    test.skip(!isPhone(page), 'a phone capsule');
    await openKava(page, '&live=fresh');
    await scrollDocument(page, 1500);
    await scrollDocument(page, 1380);
    await toolbar(page).getByLabel('More document actions').click();
    const rows = page.locator('.chat-document-menu button:visible, .chat-document-menu a:visible');
    await expect(rows.first()).toBeVisible();
    // The menu eases in: look once it has settled.
    await page.waitForTimeout(500);
    const state = await rows.first().evaluate(node => {
      const box = node.getBoundingClientRect();
      const at = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
      const menu = node.closest('.chat-document-menu')!;
      return { topLayer: menu.matches(':popover-open'), hit: !!at && (node === at || node.contains(at)), dbg: `${at?.tagName}.${String(at?.className).slice(0,40)} row=${node.tagName}:${(node.textContent||'').trim().slice(0,20)} y=${Math.round(box.top)} h=${Math.round(box.height)} vh=${innerHeight}` };
    });
    expect(state.topLayer, 'the ⋯ menu is in the top layer').toBe(true);
    expect(state.hit, 'and its first row is at its own centre ' + state.dbg).toBe(true);
  });
});

test.describe('fallback ⋯ rows keep keyboard focus', () => {
  test('a focused Show details row stays when a resize hands its button back to the toolbar', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium-390', 'resized from the phone profile');
    await openKava(page, '&live=fresh');
    await scrollDocument(page, 1500);
    await scrollDocument(page, 1380);
    await expect(toolbar(page)).toHaveAttribute('data-hidden', 'false');
    await expect(page.getByTestId('document-details-toggle')).toBeHidden();
    await toolbar(page).getByLabel('More document actions').click();
    const row = page.locator('.details-menu-item');
    await expect(row).toBeVisible();
    await row.focus();
    await expect(row).toBeFocused();
    await page.setViewportSize({ width: 820, height: 900 });
    await page.waitForTimeout(600);
    await expect(row, 'the row that has focus is not hidden under the keyboard user').toBeFocused();
  });
});

test.describe('browser chrome after a reader closes', () => {
  test('an appearance change under the open reader leaves the app\'s current chrome, not the saved one', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium-390', 'one profile');
    await openKava(page, '', 'dark', 'kava', 'library');
    await page.waitForTimeout(500);
    await page.evaluate(() => { document.documentElement.dataset.themeFamily = 'paper'; });
    await page.waitForTimeout(500);
    await page.getByTestId('rich-deliverable-full-view').getByRole('button', { name: 'Close', exact: true }).click();
    await expect(page.getByTestId('rich-deliverable-full-view')).toHaveCount(0);
    const state = await page.evaluate(() => ({
      meta: document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')?.getAttribute('content'),
      chrome: getComputedStyle(document.documentElement).getPropertyValue('--app-chrome-bg').trim(),
      inline: document.documentElement.style.getPropertyValue('--app-chrome-bg'),
    }));
    expect(state.meta, 'the status bar follows the appearance the app has now').toBe(state.chrome);
    expect(state.inline, 'no leftover reader override').toBe('');
  });
});

// Panels open collapsed, only an explicit toggle is remembered, and a Rich document opens as an app.
const PANELS_KEY = 'cognis.document.panels.v2';
const panelsStored = (page: Page) => page.evaluate(key => localStorage.getItem(key), PANELS_KEY);
const richSurface = () => surfaces.find(entry => entry.id === 'rich-library')!;

test.describe('document panels and presentation', () => {
  for (const width of [390, 820, 1024, 1440]) {
    test(`Contents and Details open collapsed and the default is never stored (${width} px)`, async ({ page }, testInfo) => {
      test.skip(testInfo.project.name !== 'chromium-1440', 'the width is set by the test');
      await page.setViewportSize({ width, height: 900 });
      await richSurface().open(page);
      await expect(toolbar(page)).toBeVisible({ timeout: 45_000 });
      await page.waitForTimeout(600);
      await expect(page.locator('aside[aria-label="Document details"]')).toHaveCount(0);
      await expect(page.locator('aside.rich-toc')).toHaveCount(0);
      expect(await panelsStored(page), 'a default is not a choice').toBeNull();
    });
  }

  test('an explicit open is remembered, an explicit close too, and the next document starts as the reader left it', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'chromium-1440', 'wide screens dock the panels');
    await richSurface().open(page);
    await expect(toolbar(page)).toBeVisible({ timeout: 45_000 });
    await toolbar(page).getByTestId('document-details-toggle').click();
    await expect(page.locator('aside[aria-label="Document details"]')).toBeVisible();
    expect(JSON.parse((await panelsStored(page))!)).toEqual({ details: true });
    await page.reload();
    await expect(toolbar(page)).toBeVisible({ timeout: 45_000 });
    await expect(page.locator('aside[aria-label="Document details"]')).toBeVisible();
    await toolbar(page).getByTestId('document-details-toggle').click();
    await expect(page.locator('aside[aria-label="Document details"]')).toHaveCount(0);
    expect(JSON.parse((await panelsStored(page))!)).toEqual({ details: false });
    await toolbar(page).getByRole('button', { name: 'Open table of contents' }).click();
    await expect(page.locator('aside.rich-toc')).toBeVisible();
    expect(JSON.parse((await panelsStored(page))!)).toEqual({ details: false, contents: true });
  });

  test('a stale or failed badge only marks the toggle; Details stays closed', async ({ page }) => {
    await openKava(page, '&live=stale&sidebar', 'dark', 'kava', 'library');
    await expect(page.getByTestId('document-details-toggle')).toHaveAttribute('data-badge', /.+/);
    await expect(page.getByTestId('document-sidebar')).toHaveCount(0);
  });

  test('a page switch returns the reader\'s own scroller to the top and focuses the new page\'s heading', async ({ page }) => {
    await openKava(page, '', 'dark', 'kava', 'standalone');
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await scrollDocument(page, 1500);
    await scrollDocument(page, 1380);
    await page.getByTestId('document-toolbar-title').click();
    await page.getByTestId('document-title-pages').getByRole('button', { name: 'Nákupy' }).click();
    const scrollTop = () => page.evaluate(() => {
      const host = document.querySelector('[data-document-toolbar-host]')!;
      let node: HTMLElement | null = host.parentElement;
      while (node && !/(auto|scroll|overlay)/.test(getComputedStyle(node).overflowY)) node = node.parentElement;
      return node ? node.scrollTop : window.scrollY;
    });
    await expect.poll(scrollTop).toBeLessThan(2);
    const focused = await page.evaluate(() => {
      const active = document.activeElement;
      return { inPanel: !!active?.closest('[role="tabpanel"]'), heading: /^H[1-3]$/.test(active?.tagName ?? '') || active?.hasAttribute('data-document-title') };
    });
    expect(focused).toEqual({ inPanel: true, heading: true });
    // Back returns to the first page, again from the top.
    await scrollDocument(page, 900);
    await page.goBack();
    await expect(page.getByRole('tab', { name: 'Přehled' })).toHaveAttribute('aria-selected', 'true');
    await expect.poll(scrollTop).toBeLessThan(2);
  });

  for (const width of [390, 1024, 1440]) {
    test(`a Rich document covers the whole viewport; Escape and Back close it (${width} px)`, async ({ page }, testInfo) => {
      test.skip(testInfo.project.name !== 'chromium-1440', 'the width is set by the test');
      await page.setViewportSize({ width, height: 900 });
      await richSurface().open(page);
      const surface = page.getByTestId('rich-deliverable-full-view');
      await expect(surface).toBeVisible({ timeout: 45_000 });
      expect(await surface.evaluate(node => { const box = node.getBoundingClientRect(); return [box.x, box.y, box.width, box.height]; })).toEqual([0, 0, width, 900]);
      expect(await surface.evaluate(node => getComputedStyle(node).borderRadius)).toBe('0px');
      await page.keyboard.press('Escape');
      await expect(surface).toHaveCount(0);
      await expect(page).not.toHaveURL(/lib_item=/);
      // Opened again from the list, the browser's Back closes it.
      await page.getByText('Rodinné finance').first().click();
      await expect(surface).toBeVisible({ timeout: 15_000 });
      await expect(page).toHaveURL(/lib_item=/);
      await page.goBack();
      await expect(surface).toHaveCount(0);
      await expect(page).not.toHaveURL(/lib_item=/);
    });
  }

  for (const [id, label, widths] of [
    ['image-library', 'an image artifact', [390, 1024, 1440]],
    ['markdown-deliverable-library', 'a Markdown deliverable', [1024, 1440]],
  ] as const) {
    for (const width of widths) {
      test(`${label} opens in a modal smaller than the viewport; Escape closes it (${width} px)`, async ({ page }, testInfo) => {
        test.skip(testInfo.project.name !== 'chromium-1440', 'the width is set by the test');
        await page.setViewportSize({ width, height: 900 });
        await surfaces.find(entry => entry.id === id)!.open(page);
        const dialog = page.locator('[data-blocking-overlay]').first();
        await expect(dialog).toBeVisible({ timeout: 45_000 });
        await page.waitForTimeout(500);
        const box = (await dialog.boundingBox())!;
        if (width >= 768) {
          expect(box.width, 'narrower than the screen').toBeLessThan(width - 20);
          expect(box.height, 'shorter than the screen').toBeLessThan(900 - 20);
          if (id === 'markdown-deliverable-library') expect(box.width, 'a comfortable reading width').toBeLessThanOrEqual(61 * 16);
        }
        await page.keyboard.press('Escape');
        await expect(dialog).toHaveCount(0);
        await expect(page).not.toHaveURL(/lib_item=/);
      });
    }
  }
});
