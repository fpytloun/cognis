import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';

// The real standalone viewer with the real frame shell, in an iPhone WebKit profile, for every
// pairing of the reader's theme preference and the device appearance. A transparent custom
// view must show the viewer's own surface, never a white or dark canvas of its own.
const ID = 'dlv_' + 'd'.repeat(32);
const card = '<div style="margin:20px;height:60px;border-radius:30px;background:rgb(0,160,0)"></div>';
const payload = {
  type: 'report', title: 'Planner',
  blocks: [{
    type: 'custom', title: 'Planner', height: 120, fallback: 'A planner.',
    source: `<style>html,body{background:transparent!important}</style>${card}`,
  }],
};

const renderScript = String.raw`
import json, os, sys
from types import SimpleNamespace
from cognis.models.deliverable import normalize_required_rich_payload
from cognis.rendering.custom_frame import CUSTOM_FRAME_CSP, CUSTOM_FRAME_HTML
from cognis.rendering.deliverables import render_standalone_shell
payload, _ = normalize_required_rich_payload(json.loads(os.environ["PAYLOAD"]))
base = "/api/v1/deliverables/" + os.environ["REVISION"]
row = SimpleNamespace(deliverable_id=os.environ["REVISION"], title="Planner", format="rich", rich_payload=payload, content="Planner")
print(json.dumps({
  "shell": render_standalone_shell(row, media_base=base + "/media", standalone_url=base + "/view", pdf_url=base + "/download.pdf"),
  "frame": CUSTOM_FRAME_HTML, "csp": CUSTOM_FRAME_CSP,
}))
`;
const rendered: { shell: string; frame: string; csp: string } = JSON.parse(execFileSync(
  'uv', ['run', '--no-sync', 'python', '-c', renderScript],
  { cwd: '..', encoding: 'utf8', env: { ...process.env, PAYLOAD: JSON.stringify(payload), REVISION: ID } },
));

async function open(page: Page, preference: string, device: 'light' | 'dark', meta: string) {
  await page.emulateMedia({ colorScheme: device });
  await page.addInitScript(value => localStorage.setItem('cognis-rich-viewer-theme', value), preference);
  await page.route('https://publication.test/**', route => {
    const url = new URL(route.request().url());
    const asset = url.pathname.split('/standalone-assets/')[1];
    if (asset) {
      return route.fulfill({
        body: readFileSync(path.join('standalone-build', asset)),
        contentType: asset.endsWith('.css') ? 'text/css' : asset.endsWith('.woff2') ? 'font/woff2' : 'application/javascript',
      });
    }
    if (url.pathname.endsWith('/custom-frame')) {
      return route.fulfill({ body: rendered.frame, contentType: 'text/html', headers: { 'content-security-policy': rendered.csp } });
    }
    if (url.pathname.endsWith('/events')) return route.fulfill({ body: '', contentType: 'text/event-stream' });
    if (url.pathname.endsWith('/definition')) return route.fulfill({ json: { deliverable_id: ID, rich_payload: payload } });
    if (url.pathname.endsWith('/data')) {
      return route.fulfill({ json: {
        deliverable_id: ID, source_vector: {}, params: {}, options: {}, invalid_params: [], blocks: {},
        evaluated_at: '2026-12-10T00:00:00Z', evaluator_version: 'rich-data-1',
      } });
    }
    // The Cognis clients keep `<meta name="color-scheme">` on the page and rewrite it to the resolved theme.
    if (url.pathname.endsWith('/view')) {
      const tag = `<meta name="color-scheme" content="${meta}">`;
      return route.fulfill({ body: rendered.shell.replace('<head>', '<head>' + tag), contentType: 'text/html' });
    }
    return route.fulfill({ status: 404, body: '' });
  });
  await page.goto(`https://publication.test/api/v1/deliverables/${ID}/view`);
  const frame = page.getByTestId('rich-custom-frame');
  await expect(page.frameLocator('[data-testid="rich-custom-frame"]').frameLocator('iframe').locator('div')).toBeVisible({ timeout: 30_000 });
  return frame;
}

/** Colours of a screenshot at the given points, relative to the page. */
async function pixels(page: Page, points: { x: number; y: number }[]): Promise<number[][]> {
  const png = await page.screenshot();
  return page.evaluate(async ({ base64, points: at }) => {
    const image = new Image();
    image.src = `data:image/png;base64,${base64}`;
    await image.decode();
    const canvas = document.createElement('canvas');
    canvas.width = image.width;
    canvas.height = image.height;
    const context = canvas.getContext('2d')!;
    context.drawImage(image, 0, 0);
    const scale = image.width / window.innerWidth;
    return at.map(({ x, y }) => Array.from(context.getImageData(Math.round(x * scale), Math.round(y * scale), 1, 1).data).slice(0, 3));
  }, { base64: png.toString('base64'), points });
}

for (const preference of ['dark', 'light']) {
  for (const device of ['dark', 'light'] as const) {
    for (const meta of ['dark', 'light', 'light dark']) {
    test(`a transparent view shows the viewer surface (reader ${preference}, device ${device}, page meta ${meta})`, async ({ page }) => {
      const frame = await open(page, preference, device, meta);
      await frame.scrollIntoViewIfNeeded();
      const box = (await frame.boundingBox())!;
      // Above the frame is the surface it sits on; inside it, a gap beside the card is the view's own backdrop.
      const [surface, gap] = await pixels(page, [
        { x: box.x + 30, y: box.y - 3 }, { x: box.x + 30, y: box.y + 8 },
      ]);
      expect(gap).toEqual(surface);
    });
    }
  }
}
