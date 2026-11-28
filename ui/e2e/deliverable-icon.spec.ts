import { execFileSync } from 'node:child_process';
import { mkdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { installLibraryFixture, libraryCatalog } from './library-fixture';

const shots = process.env.DELIVERABLE_ICON_SHOTS ?? '/tmp/deliverable-icon-shots';
mkdirSync(shots, { recursive: true });

// An agent-written icon with active content. The controller's sanitizer runs on
// it below, and the browser additionally renders it only as an image.
const AUTHORED_SVG = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" onload="window.parent.__svgRan=1">
  <script>window.parent.__svgRan = 1; top.__svgRan = 1;</script>
  <rect width="64" height="64" rx="14" fill="#3b2a20"/>
  <path d="M14 26h34v12a13 13 0 0 1-13 13h-8a13 13 0 0 1-13-13z" fill="#f3e7d3"/>
  <path d="M48 30h3a6 6 0 0 1 0 12h-4" fill="none" stroke="#f3e7d3" stroke-width="4"/>
  <ellipse cx="31" cy="28" rx="15" ry="3" fill="#b07a4f"/>
</svg>`;

const sanitized = execFileSync('uv', ['run', '--no-sync', 'python', '-c',
  'import sys; from cognis.core.svg_sanitizer import sanitize_svg; sys.stdout.buffer.write(sanitize_svg(sys.stdin.buffer.read()))'],
{ cwd: '..', input: AUTHORED_SVG });

const box = async (locator: Locator) => (await locator.boundingBox())!;
const ICON_URL = (id: string) => `/api/v1/deliverables/${id}/media/media_c0ffee000000000000000000?w=160`;

/**
 * Serve the sanitized icon once the test calls the returned release function, so the
 * in-flight state can be measured however slow the browser is.
 */
async function serveIcon(page: Page, { held = false } = {}): Promise<() => void> {
  let release!: () => void;
  const released = held ? new Promise<void>((resolve) => { release = resolve; }) : Promise.resolve();
  if (!held) release = () => {};
  await page.route('**/api/v1/deliverables/*/media/media_c0ffee*', async (route) => {
    await released;
    await route.fulfill({
      status: 200, body: sanitized, contentType: 'image/svg+xml',
      headers: { 'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; sandbox" },
    });
  });
  await page.route('**/api/v1/deliverables/*/media/media_broken*', (route) => route.fulfill({ status: 404, body: '' }));
  return release;
}

async function expectLoaded(icon: Locator) {
  await expect(icon).toHaveAttribute('data-icon-state', 'image', { timeout: 10_000 });
  const image = icon.getByTestId('deliverable-icon-image');
  await expect(image).toHaveCSS('opacity', '1');
  expect(await image.evaluate((node: HTMLImageElement) => node.naturalWidth)).toBeGreaterThan(0);
}

test('Library cards show the icon instead of the type icon, fall back when unset or broken, and never move', async ({ page }, info) => {
  const original = libraryCatalog.map((item) => item.icon);
  libraryCatalog[0].icon = { kind: 'image', url: ICON_URL('dlv_release_review'), alt: 'Coffee cup' };
  libraryCatalog[1].icon = { kind: 'image', url: '/api/v1/deliverables/dlv_library_design/media/media_broken00000000000000000?w=160', alt: 'Broken' };
  libraryCatalog[2].icon = { kind: 'name', name: 'activity', alt: 'Review' };
  try {
    await installLibraryFixture(page);
    const releaseIcon = await serveIcon(page, { held: true });
    await page.goto('/library?lib_kind=deliverable&lib_group=none&lib_view=1');
    const card = (title: string) => page.getByTestId('resource-row').filter({ hasText: title });
    const iconCard = card('Release readiness review');
    await expect(iconCard.getByTestId('deliverable-icon')).toHaveAttribute('data-icon-state', 'loading', { timeout: 30_000 });
    const before = { row: await box(iconCard), thumb: await box(iconCard.getByTestId('resource-thumb')) };
    // The type icon holds the square while the image is in flight.
    await expect(iconCard.getByTestId('resource-thumb').locator('svg.lucide-icon')).toBeVisible();
    releaseIcon();
    await expectLoaded(iconCard.getByTestId('deliverable-icon'));
    expect({ row: await box(iconCard), thumb: await box(iconCard.getByTestId('resource-thumb')) }).toEqual(before);
    expect(before.thumb.width).toBe(before.thumb.height);
    expect(before.thumb.width).toBeGreaterThanOrEqual(40);
    expect(before.thumb.width).toBeLessThanOrEqual(48);
    const icon = await box(iconCard.getByTestId('deliverable-icon-image'));
    expect(Math.round(icon.width)).toBe(Math.round(before.thumb.width) - 2);

    const broken = card('Library: a home for finished work');
    await expect(broken.getByTestId('deliverable-icon')).toHaveAttribute('data-icon-state', 'fallback');
    await expect(broken.getByTestId('deliverable-icon-image')).toHaveCount(0);
    await expect(broken.getByTestId('resource-thumb').locator('svg')).toBeVisible();
    await expect(card('Content access').getByTestId('deliverable-icon')).toHaveAttribute('data-icon-state', 'named');
    await expect(card('Exhibit health').getByTestId('deliverable-icon')).toHaveCount(0);
    for (const title of ['Library: a home', 'Content access', 'Exhibit health']) {
      expect(await box(card(title).getByTestId('resource-thumb'))).toMatchObject({ width: before.thumb.width, height: before.thumb.height });
    }
    expect(await page.evaluate(() => (window as { __svgRan?: number }).__svgRan)).toBeUndefined();
    await page.screenshot({ path: `${shots}/${info.project.name}-library.png` });
  } finally {
    libraryCatalog.forEach((item, index) => { item.icon = original[index]; });
  }
});

test('a document opened in the Library uses its image icon as the tab icon until the reader leaves', async ({ page }) => {
  const original = libraryCatalog[0].icon;
  libraryCatalog[0].icon = { kind: 'image', url: ICON_URL('dlv_release_review'), alt: 'Coffee cup' };
  try {
    await installLibraryFixture(page);
    await serveIcon(page);
    await page.goto('/library/deliverable/dlv_release_review');
    const documentIcon = page.locator('head link[rel="icon"][data-testid="document-favicon"]');
    await expect(documentIcon).toHaveAttribute('href', /\/api\/v1\/deliverables\/dlv_release_review\/media\/media_c0ffee0+\?w=160$/, { timeout: 30_000 });
    // Declared after the app icons, so browsers pick it.
    expect(await page.evaluate(() => {
      const icons = document.head.querySelectorAll('link[rel="icon"]');
      return icons[icons.length - 1]?.getAttribute('data-testid');
    })).toBe('document-favicon');
    // A client-side navigation; the phone reader fills the screen over the back link.
    await page.getByRole('link', { name: '← Library' }).dispatchEvent('click');
    await expect(page).toHaveURL(/\/library$/);
    await expect(documentIcon).toHaveCount(0);
    await expect(page.locator('head link[rel="icon"][href$="/favicon.svg"]')).toHaveCount(1);
  } finally {
    libraryCatalog[0].icon = original;
  }
});

test('the chat card and the viewer header show the icon beside the title without shifting', async ({ page }, info) => {
  const releaseIcon = await serveIcon(page, { held: true });
  await page.goto('/chat-deliverable-fixture?inline&icon');
  const preview = page.getByTestId('chat-deliverable-preview');
  const icon = preview.getByTestId('deliverable-icon').first();
  await expect(icon).toHaveAttribute('data-icon-state', 'loading', { timeout: 30_000 });
  const heading = preview.getByRole('heading', { name: 'Release readiness' }).first();
  const before = { icon: await box(icon), heading: await box(heading) };
  releaseIcon();
  await expectLoaded(icon);
  expect({ icon: await box(icon), heading: await box(heading) }).toEqual(before);
  expect(Math.round(before.icon.width)).toBe(21);
  expect(Math.round(before.icon.height)).toBe(21);
  // The icon heads the authored title block, aligned with the title's start.
  expect(before.icon.y + before.icon.height).toBeLessThanOrEqual(before.heading.y);
  expect(Math.abs(before.icon.x - before.heading.x)).toBeLessThanOrEqual(2);
  await page.screenshot({ path: `${shots}/${info.project.name}-chat-card.png` });

  await preview.getByRole('button', { name: 'Open fullscreen' }).first().click();
  // In the full view the icon heads the document's own header, larger than the inline card's, above the title.
  const identity = page.getByTestId('rich-header-icon').last();
  await expect(identity).toBeVisible();
  await expectLoaded(identity.getByTestId('deliverable-icon'));
  const chip = await box(identity.getByTestId('deliverable-icon'));
  expect(Math.round(chip.width)).toBeGreaterThan(30);
  expect(await page.evaluate(() => (window as { __svgRan?: number }).__svgRan)).toBeUndefined();
  await page.screenshot({ path: `${shots}/${info.project.name}-viewer-header.png` });
});

test('the chat card keeps the type icon when the image fails or no icon is set', async ({ page }, info) => {
  await page.route('**/api/v1/deliverables/*/media/media_c0ffee*', (route) => route.fulfill({ status: 404, body: '' }));
  await page.goto('/chat-deliverable-fixture?inline&icon');
  const preview = page.getByTestId('chat-deliverable-preview');
  const icon = preview.getByTestId('deliverable-icon').first();
  await expect(icon).toHaveAttribute('data-icon-state', 'fallback', { timeout: 30_000 });
  await expect(icon.locator('svg')).toBeVisible();
  expect(Math.round((await box(icon)).width)).toBe(21);
  await page.screenshot({ path: `${shots}/${info.project.name}-chat-card-broken.png` });
  await page.goto('/chat-deliverable-fixture?inline');
  await expect(preview.getByRole('heading', { name: 'Release readiness' }).first()).toBeVisible({ timeout: 30_000 });
  await expect(preview.getByTestId('deliverable-icon')).toHaveCount(0);
});

const renderShell = String.raw`
import json, sys
from types import SimpleNamespace
from cognis.models.deliverable import normalize_required_rich_payload
from cognis.rendering.deliverables import render_standalone_shell
payload, _ = normalize_required_rich_payload({
    "type": "report", "title": "Lumen Coffee Lab",
    "metadata": {"viewer_identity": {"label": "Lumen / Coffee Lab", "icon": {"key": "media_c0ffee000000000000000000", "alt": "Coffee cup"}}},
    "blocks": [
        {"type": "metric", "label": "Brews", "value": "42"},
        {"type": "metric", "label": "Beans left", "value": "1.2 kg"},
        {"type": "markdown", "content": "Brew log and stock."},
    ],
})
payload["media_manifest"] = {"media_c0ffee000000000000000000": {"mime_type": "image/svg+xml", "size_bytes": 500, "sha256": "0" * 64}}
row = SimpleNamespace(deliverable_id="dlv_icon_fixture", title="Lumen Coffee Lab", format="rich", rich_payload=payload, content="Brew log")
sys.stdout.write(render_standalone_shell(row, media_base="/api/v1/deliverables/share/tok/media", standalone_url="/api/v1/deliverables/share/tok/view", pdf_url=""))
`;

test('standalone and shared pages use the icon as favicon, link preview and header identity', async ({ page }, info) => {
  const html = execFileSync('uv', ['run', '--no-sync', 'python', '-c', renderShell], { cwd: '..', encoding: 'utf8' });
  await page.route('https://publication.test/**', (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.includes('/media/media_c0ffee')) {
      return route.fulfill({ body: sanitized, contentType: 'image/svg+xml', headers: { 'X-Content-Type-Options': 'nosniff' } });
    }
    const asset = url.pathname.split('/standalone-assets/')[1];
    return route.fulfill(asset ? {
      body: readFileSync(path.join('standalone-build', asset)),
      contentType: asset.endsWith('.css') ? 'text/css' : asset.endsWith('.woff2') ? 'font/woff2' : 'application/javascript',
    } : { body: html, contentType: 'text/html' });
  });
  await page.goto('https://publication.test/api/v1/deliverables/share/tok/view');
  const href = '/api/v1/deliverables/share/tok/media/media_c0ffee000000000000000000?w=160';
  await expect(page.locator('link[rel="icon"]')).toHaveAttribute('href', href);
  await expect(page.locator('link[rel="icon"]')).toHaveAttribute('type', 'image/svg+xml');
  await expect(page.locator('meta[property="og:image"]')).toHaveAttribute('content', href);
  // The favicon target is a loadable image.
  const size = await page.evaluate(async (src) => {
    const image = new Image();
    image.src = src;
    await image.decode();
    return image.naturalWidth;
  }, href);
  expect(size).toBeGreaterThan(0);
  const identity = page.getByTestId('rich-header-icon');
  await expect(identity).toBeVisible({ timeout: 30_000 });
  await expectLoaded(identity.getByTestId('deliverable-icon'));
  expect(await page.evaluate(() => (window as { __svgRan?: number }).__svgRan)).toBeUndefined();
  await page.screenshot({ path: `${shots}/${info.project.name}-standalone.png` });
});
