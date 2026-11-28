import { execFileSync } from 'node:child_process';
import { mkdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { expect, test, type Browser, type BrowserContext, type Page } from '@playwright/test';

// Renders fixtures through the controller's standalone shell and the production
// standalone bundle. Run `npm run build:standalone` first.
type Rendered = { hosted: string; media: Record<string, string> };

const fixtureDir = path.resolve('e2e/fixtures/rich-products');
const captureDir = process.env.RICH_PRODUCTS_CAPTURE_DIR;

function render(payload: unknown): Rendered {
  return JSON.parse(execFileSync('uv', ['run', '--no-sync', 'python', path.join(fixtureDir, 'render_fixture.py')], {
    cwd: '..', encoding: 'utf8', input: JSON.stringify({ payload }), maxBuffer: 80 * 1024 * 1024,
  })) as Rendered;
}

const fixture = (name: string) => JSON.parse(readFileSync(path.join(fixtureDir, name), 'utf8'));
const products = render(fixture('beds-product-comparison.json'));
const original = render(fixture('beds-original.json'));
const galleryKeys = ['a', 'b', 'c', 'd'].map(letter => `media_${letter.repeat(24)}`);
const gallery = render({
  type: 'report',
  title: 'Gallery fixture',
  blocks: [
    { type: 'gallery', title: 'Pokojíček', items: galleryKeys.map((key, index) => ({
      type: 'figure', caption: `Pohled ${index + 1}`, media: { key, alt: `Pohled ${index + 1}`, credit: 'Fixture' },
    })) },
  ],
});

const phone = { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true };
const desktop = { viewport: { width: 1440, height: 900 } };

async function open(browser: Browser, rendered: Rendered, options: object):
  Promise<{ context: BrowserContext; page: Page }> {
  const context = await browser.newContext({ ...options, colorScheme: 'light' });
  const page = await context.newPage();
  await page.route('https://publication.test/**', route => {
    const url = new URL(route.request().url());
    const mediaKey = url.pathname.split('/fixture-media/')[1];
    if (mediaKey) {
      const src = rendered.media[mediaKey];
      return src
        ? route.fulfill({ body: Buffer.from(src.split(',')[1], 'base64'), contentType: 'image/png' })
        : route.fulfill({ status: 404, body: '' });
    }
    const asset = url.pathname.split('/standalone-assets/')[1];
    return route.fulfill(asset ? {
      body: readFileSync(path.join('standalone-build', asset)),
      contentType: asset.endsWith('.css') ? 'text/css' : asset.endsWith('.woff2') ? 'font/woff2' : 'application/javascript',
    } : { body: rendered.hosted, contentType: 'text/html' });
  });
  await page.goto('https://publication.test/view');
  await page.evaluate(() => document.fonts.ready);
  return { context, page };
}

async function loadImages(page: Page) {
  await page.locator('[data-testid="rich-deliverable-body"] img').evaluateAll(images => Promise.all(images.map(image => {
    (image as HTMLImageElement).loading = 'eager';
    return (image as HTMLImageElement).decode();
  })));
}

async function capture(page: Page, name: string) {
  if (!captureDir) return;
  mkdirSync(captureDir, { recursive: true });
  await page.screenshot({ path: path.join(captureDir, `${name}.png`), fullPage: true });
}

async function noDocumentOverflow(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
}

/** Touch swipe through real input events where the engine exposes them (Chromium CDP). */
async function swipe(page: Page, context: BrowserContext, from: { x: number; y: number }, dx: number) {
  const cdp = await context.newCDPSession(page);
  const steps = 8;
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ ...from, id: 1 }] });
  for (let step = 1; step <= steps; step += 1) {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: from.x + dx * step / steps, y: from.y, id: 1 }] });
  }
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
}

for (const [label, options] of [['phone', phone], ['desktop', desktop]] as const) {
  test(`product cards lead with an uncovered image and the table highlights the pick (${label})`, async ({ browser, browserName }) => {
    const { context, page } = await open(browser, products, options);
    const cards = page.locator('.rich-product');
    await expect(cards).toHaveCount(5);
    await loadImages(page);

    const layout = await cards.evaluateAll(nodes => nodes.map(node => {
      const media = node.querySelector('.rich-product-media')!;
      const image = node.querySelector('.rich-product-photo img')!.getBoundingClientRect();
      const body = node.querySelector('.rich-product-body')!.getBoundingClientRect();
      const box = node.getBoundingClientRect();
      const hit = document.elementFromPoint(image.left + image.width / 2, Math.min(innerHeight - 1, image.top + 20));
      return {
        mediaFirst: node.firstElementChild === media,
        imageTop: image.top - box.top,
        imageWidth: image.width,
        cardWidth: box.width,
        cardLeft: box.left,
        textBelowImage: body.top >= image.bottom - 0.5,
        objectFit: getComputedStyle(node.querySelector('.rich-product-photo img')!).objectFit,
        hitIsImage: image.top < 0 || image.top + 20 > innerHeight || hit?.tagName === 'IMG',
      };
    }));
    for (const card of layout) {
      expect(card.mediaFirst).toBe(true);
      expect(card.imageTop).toBeLessThanOrEqual(1.5);
      expect(Math.abs(card.imageWidth - card.cardWidth)).toBeLessThanOrEqual(2);
      expect(card.textBelowImage).toBe(true);
      expect(card.objectFit).toBe('cover');
    }
    const columns = new Set(layout.map(card => Math.round(card.cardLeft))).size;
    if (label === 'phone') expect(columns).toBe(1);
    else expect(columns).toBeGreaterThanOrEqual(2);

    const pick = page.locator('.rich-product.recommended');
    await expect(pick).toHaveCount(1);
    await expect(pick).toHaveAttribute('data-product-id', 'lucky');
    await expect(pick.locator('.rich-product-badge')).toHaveText('Doporučení');
    await expect(pick.locator('.rich-product-price strong')).toHaveText(/8\s491\s*–\s*11\s090\s*Kč/);
    await expect(pick.getByRole('link', { name: /Do obchodu: Benlemi LUCKY/ })).toHaveAttribute('href', /benlemi\.cz/);

    // The first product photo is reachable without reading a wall of prose first.
    const firstImageTop = await page.locator('.rich-product-photo img').first().evaluate(node => node.getBoundingClientRect().top + scrollY);
    expect(firstImageTop).toBeLessThan(label === 'phone' ? 844 * 1.5 : 900);

    const table = page.locator('.rich-product-table');
    await expect(table.locator('thead th.recommended')).toContainText('Benlemi LUCKY');
    await expect(table.locator('tbody td.recommended')).toHaveCount(5);
    await expect(table.locator('tbody tr').first().locator('.rich-product-score[aria-label="5 / 5"]')).toHaveCount(1);
    const tableAfterCards = await page.evaluate(() => {
      const cardsList = document.querySelector('.rich-product-cards')!;
      const tableNode = document.querySelector('.rich-product-table')!;
      return Boolean(cardsList.compareDocumentPosition(tableNode) & Node.DOCUMENT_POSITION_FOLLOWING);
    });
    expect(tableAfterCards).toBe(true);
    await noDocumentOverflow(page);

    if (label === 'phone') {
      const scroller = page.locator('.rich-product-table-scroll');
      const pinned = table.locator('tbody th').first();
      const before = (await pinned.boundingBox())!;
      expect(await scroller.evaluate(node => node.scrollWidth > node.clientWidth)).toBe(true);
      await scroller.evaluate(node => { node.scrollLeft = 300; });
      await expect.poll(() => scroller.evaluate(node => node.scrollLeft)).toBeGreaterThan(200);
      const after = (await pinned.boundingBox())!;
      expect(Math.abs(after.x - before.x)).toBeLessThanOrEqual(1);
      await noDocumentOverflow(page);
      await scroller.evaluate(node => { node.scrollLeft = 0; });
    }
    await capture(page, `after-${label}-${browserName}`);
    await context.close();
  });

  test(`lightbox pages between a product's images and restores focus (${label})`, async ({ browser, browserName }) => {
    const { context, page } = await open(browser, products, options);
    const trigger = page.locator('.rich-product.recommended .rich-product-photo').first();
    await loadImages(page);
    if (label === 'phone') await trigger.tap(); else await trigger.click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();
    await expect(dialog.locator('.image-count')).toHaveText('1 / 3');
    await expect(dialog.locator('.image-credit')).toContainText('Benlemi');
    await expect(dialog.getByRole('link', { name: 'Source ↗' })).toHaveAttribute('href', /benlemi\.cz/);
    const image = dialog.locator('.image-canvas img');
    await expect(dialog.getByRole('button', { name: 'Zoom in' })).toBeEnabled();
    const firstSrc = await image.getAttribute('src');

    if (label === 'phone' && browserName === 'chromium') {
      const box = (await image.boundingBox())!;
      await swipe(page, context, { x: box.x + box.width * 0.8, y: box.y + box.height / 2 }, -220);
    } else if (label === 'phone') {
      await dialog.getByRole('button', { name: 'Next image' }).tap();
    } else {
      await page.keyboard.press('ArrowRight');
    }
    await expect(dialog.locator('.image-count')).toHaveText('2 / 3');
    expect(await image.getAttribute('src')).not.toBe(firstSrc);
    await expect(dialog).toBeVisible();

    if (label === 'phone' && browserName === 'chromium') {
      await expect(dialog.getByRole('button', { name: 'Zoom in' })).toBeEnabled();
      const box = (await image.boundingBox())!;
      await swipe(page, context, { x: box.x + box.width * 0.2, y: box.y + box.height / 2 }, 220);
    } else if (label === 'phone') {
      await dialog.getByRole('button', { name: 'Previous image' }).tap();
    } else {
      await dialog.getByRole('button', { name: 'Previous image' }).click();
    }
    await expect(dialog.locator('.image-count')).toHaveText('1 / 3');
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    await expect(trigger).toBeFocused();
    await context.close();
  });

  test(`gallery is a grid on desktop and a snapping swipe strip on phone (${label})`, async ({ browser, browserName }) => {
    const { context, page } = await open(browser, gallery, options);
    const track = page.locator('.rich-gallery-track');
    const items = track.locator('.rich-gallery-item');
    await expect(items).toHaveCount(4);
    await loadImages(page);
    if (label === 'phone') {
      const style = await track.evaluate(node => ({ overflow: getComputedStyle(node).overflowX, snap: getComputedStyle(node).scrollSnapType }));
      expect(style.overflow).toBe('auto');
      expect(style.snap).toContain('x');
      expect(await track.evaluate(node => node.scrollWidth > node.clientWidth)).toBe(true);
      const tops = await items.evaluateAll(nodes => new Set(nodes.map(node => Math.round(node.getBoundingClientRect().top))).size);
      expect(tops).toBe(1);
      if (browserName === 'chromium') {
        const box = (await track.boundingBox())!;
        await swipe(page, context, { x: box.x + box.width * 0.8, y: box.y + box.height / 2 }, -260);
      } else {
        await track.evaluate(node => node.scrollBy({ left: 260 }));
      }
      await expect.poll(() => track.evaluate(node => node.scrollLeft)).toBeGreaterThan(100);
      // Snap settles on an item boundary.
      await expect.poll(() => track.evaluate(node => {
        const left = node.getBoundingClientRect().left;
        return Math.min(...Array.from(node.children, child => Math.abs(child.getBoundingClientRect().left - left)));
      })).toBeLessThanOrEqual(2);
      await noDocumentOverflow(page);
    } else {
      const columns = await items.evaluateAll(nodes => new Set(nodes.map(node => Math.round(node.getBoundingClientRect().left))).size);
      expect(columns).toBeGreaterThanOrEqual(3);
    }
    const second = items.nth(1).getByRole('link', { name: 'Enlarge image: Pohled 2' });
    await second.scrollIntoViewIfNeeded();
    if (label === 'phone') await second.tap(); else await second.click();
    const dialog = page.getByRole('dialog');
    await expect(dialog.locator('.image-count')).toHaveText('2 / 4');
    await page.keyboard.press('ArrowRight');
    await expect(dialog.locator('.image-count')).toHaveText('3 / 4');
    await expect(dialog.locator('.image-caption-text')).toHaveText('Pohled 3');
    await dialog.getByRole('button', { name: 'Close image preview' }).click();
    await expect(dialog).toHaveCount(0);
    await expect(second).toBeFocused();
    await capture(page, `gallery-${label}-${browserName}`);
    await context.close();
  });

  test(`visual cards place the image above the text (${label})`, async ({ browser, browserName }) => {
    const { context, page } = await open(browser, original, options);
    const cards = page.locator('.rich-card.has-media');
    await expect(cards).toHaveCount(6);
    await loadImages(page);
    const layout = await cards.evaluateAll(nodes => nodes.map(node => {
      const img = node.querySelector('img')!;
      const image = img.getBoundingClientRect();
      const title = node.querySelector('h4')!;
      const titleBox = title.getBoundingClientRect();
      const paragraph = node.querySelector('.rich-card-body p, .rich-card-body .rich-markdown');
      const band = node.querySelector('figure')!.getBoundingClientRect();
      return {
        imageAboveTitle: image.bottom <= titleBox.top + 0.5,
        // The image band spans the card; the image itself is never upscaled.
        imageBandFullWidth: Math.abs(band.width - node.getBoundingClientRect().width) <= 2,
        imageNotUpscaled: image.width <= img.naturalWidth + 0.5,
        titleColorDiffers: getComputedStyle(title).color !== 'rgb(255, 255, 255)',
        titleFont: getComputedStyle(title).fontFamily,
        bodyFont: paragraph ? getComputedStyle(paragraph).fontFamily : getComputedStyle(title).fontFamily,
      };
    }));
    for (const card of layout) {
      expect(card.imageAboveTitle).toBe(true);
      expect(card.imageBandFullWidth).toBe(true);
      expect(card.imageNotUpscaled).toBe(true);
      expect(card.titleColorDiffers).toBe(true);
      expect(card.titleFont).toBe(card.bodyFont);
    }
    const trigger = cards.first().getByRole('link', { name: /Enlarge image/ });
    if (label === 'phone') await trigger.tap(); else await trigger.click();
    await expect(page.getByRole('dialog')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(trigger).toBeFocused();
    await noDocumentOverflow(page);
    await capture(page, `visual-cards-${label}-${browserName}`);
    await context.close();
  });
}
