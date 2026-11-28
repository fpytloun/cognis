import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { expect, test, type Locator, type Page } from '@playwright/test';

// A live standalone page follows newer revisions of its document. Media keys belong to the
// revision whose manifest declares them, so each request must name the revision on screen.
const OPENED = 'dlv_' + 'a'.repeat(32);
const HEAD = 'dlv_' + 'b'.repeat(32);
const OLD_ICON = 'media_' + '1'.repeat(24);
const NEW_ICON = 'media_' + '2'.repeat(24);
const OLD_PHOTO = 'media_' + '3'.repeat(24);
const NEW_PHOTO = 'media_' + '4'.repeat(24);
const SOURCE = { state: { artifact: 'art_' + 'c'.repeat(32) } };
const svg = (fill: string) => `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="${fill}"/></svg>`;
const manifestItem = { mime_type: 'image/svg+xml', size_bytes: 120, sha256: '0'.repeat(64) };

function revision(icon: string, photo: string, alt: string) {
  return {
    type: 'report', title: 'Lumen Coffee Lab', data_sources: SOURCE,
    metadata: { viewer_identity: { label: 'Lumen / Coffee Lab', icon: { key: icon, alt: `${alt} icon` } } },
    blocks: [{ type: 'figure', media: { key: photo, alt: `${alt} photo` } }],
    media_manifest: { [icon]: manifestItem, [photo]: manifestItem },
  };
}
const opened = revision(OLD_ICON, OLD_PHOTO, 'Opened');
const head = revision(NEW_ICON, NEW_PHOTO, 'Head');
// What the media route serves for each revision: only the keys of its own manifest.
const revisionMedia: Record<string, string[]> = { [OPENED]: [OLD_ICON, OLD_PHOTO], [HEAD]: [NEW_ICON, NEW_PHOTO] };

const renderShell = String.raw`
import json, os, sys
from types import SimpleNamespace
from cognis.models.deliverable import normalize_required_rich_payload
from cognis.rendering.deliverables import render_standalone_shell
spec = json.loads(os.environ["SHELL_SPEC"])
payload, _ = normalize_required_rich_payload({key: value for key, value in spec["payload"].items() if key != "media_manifest"})
payload["media_manifest"] = spec["payload"]["media_manifest"]
row = SimpleNamespace(deliverable_id=spec["id"], title="Lumen Coffee Lab", format="rich", rich_payload=payload, content="Brew log")
base = spec["base"]
sys.stdout.write(render_standalone_shell(row, media_base=base + "/media", standalone_url=base + "/view", pdf_url=base + "/download.pdf", media_query=spec["query"]))
`;

interface Publication { base: string; query?: string; followHead: boolean }

/** Serve a standalone page of OPENED and record every media request and its status. */
async function openStandalone(page: Page, { base, query = '', followHead }: Publication) {
  const html = execFileSync('uv', ['run', '--no-sync', 'python', '-c', renderShell], {
    cwd: '..', encoding: 'utf8',
    env: { ...process.env, SHELL_SPEC: JSON.stringify({ id: OPENED, payload: opened, base, query }) },
  });
  const share = base.includes('/share/');
  let shown = OPENED;
  let notified = false;
  const media: { url: string; status: number }[] = [];
  await page.route('https://publication.test/**', async (route) => {
    const url = new URL(route.request().url());
    const asset = url.pathname.split('/standalone-assets/')[1];
    if (asset) {
      return route.fulfill({
        body: readFileSync(path.join('standalone-build', asset)),
        contentType: asset.endsWith('.css') ? 'text/css' : asset.endsWith('.woff2') ? 'font/woff2' : 'application/javascript',
      });
    }
    const mediaPath = url.pathname.match(/\/api\/v1\/deliverables\/(.+)\/media\/([^/]+)$/);
    if (mediaPath) {
      // A share link resolves to the head the page shows; a private path names its revision.
      const owner = mediaPath[1].startsWith('share/') ? shown : mediaPath[1];
      const status = revisionMedia[owner]?.includes(mediaPath[2]) ? 200 : 404;
      media.push({ url: url.pathname + url.search, status });
      return route.fulfill(status === 200
        ? { body: svg(mediaPath[2] === NEW_PHOTO ? '#b07a4f' : '#3b2a20'), contentType: 'image/svg+xml' }
        : { status, body: '' });
    }
    if (url.pathname.endsWith('/events')) {
      const changes = followHead && !notified
        ? `event: document_changed\ndata: ${JSON.stringify({ head_id: HEAD, heads: { state: 'rev_2' } })}\n\n`
        : '';
      notified = true;
      return route.fulfill({ body: changes, contentType: 'text/event-stream' });
    }
    if (url.pathname.endsWith('/definition')) {
      shown = HEAD;
      return route.fulfill({ json: share
        ? { deliverable_id: HEAD, title: 'Lumen Coffee Lab', rich_payload: head }
        : { deliverable_id: HEAD, rich_payload: head } });
    }
    if (url.pathname.endsWith('/data')) {
      return route.fulfill({ json: {
        deliverable_id: shown, source_vector: {}, params: {}, options: {}, invalid_params: [], blocks: {},
        evaluated_at: '2026-11-27T00:00:00Z', evaluator_version: 'rich-data-1',
      } });
    }
    if (url.pathname.endsWith('/view')) return route.fulfill({ body: html, contentType: 'text/html' });
    return route.fulfill({ status: 404, body: '' });
  });
  await page.goto(`https://publication.test${base}/view`);
  return media;
}

async function expectImage(image: Locator, key: string) {
  await expect(image).toBeVisible({ timeout: 30_000 });
  await expect(image).toHaveAttribute('src', new RegExp(key));
  await expect.poll(() => image.evaluate((node: HTMLImageElement) => node.complete && node.naturalWidth)).toBeGreaterThan(0);
}

test('a followed head loads its new photo and changed icon from the head revision', async ({ page }) => {
  const media = await openStandalone(page, {
    base: `/api/v1/deliverables/${OPENED}`, query: 'accessor_conversation_id=conv_reader', followHead: true,
  });
  await expectImage(page.getByRole('img', { name: 'Head photo' }), NEW_PHOTO);
  await expectImage(page.getByTestId('rich-header-icon').getByTestId('deliverable-icon-image'), NEW_ICON);
  await expect(page.getByTestId('rich-header-icon').getByTestId('deliverable-icon')).toHaveAttribute('data-icon-state', 'image');
  expect(media.filter(request => request.status !== 200)).toEqual([]);
  const followed = media.filter(request => request.url.includes(NEW_PHOTO) || request.url.includes(NEW_ICON));
  expect(followed.length).toBeGreaterThan(0);
  for (const request of followed) {
    expect(request.url).toMatch(new RegExp(`^/api/v1/deliverables/${HEAD}/media/`));
    expect(request.url).toContain('accessor_conversation_id=conv_reader');
  }
});

test('an opened older revision loads its own media', async ({ page }) => {
  const media = await openStandalone(page, { base: `/api/v1/deliverables/${OPENED}`, followHead: false });
  await expectImage(page.getByRole('img', { name: 'Opened photo' }), OLD_PHOTO);
  await expectImage(page.getByTestId('rich-header-icon').getByTestId('deliverable-icon-image'), OLD_ICON);
  expect(media.filter(request => request.status !== 200)).toEqual([]);
  expect(media.every(request => request.url.startsWith(`/api/v1/deliverables/${OPENED}/media/`))).toBe(true);
});

test('a share link keeps reading media through its own path after following the head', async ({ page }) => {
  const media = await openStandalone(page, { base: '/api/v1/deliverables/share/tok', followHead: true });
  await expectImage(page.getByRole('img', { name: 'Head photo' }), NEW_PHOTO);
  await expectImage(page.getByTestId('rich-header-icon').getByTestId('deliverable-icon-image'), NEW_ICON);
  expect(media.filter(request => request.status !== 200)).toEqual([]);
  expect(media.every(request => request.url.startsWith('/api/v1/deliverables/share/tok/media/'))).toBe(true);
});
