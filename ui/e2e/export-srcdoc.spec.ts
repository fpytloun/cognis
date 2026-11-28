import { execFileSync } from 'node:child_process';
import { expect, test, type Page } from '@playwright/test';
import { longReport, testarReport } from './fixtures/rich-pages-fixtures';

// Teams shows a page that raises a window `error` as broken. The single-page HTML export is rendered
// there inside an `about:srcdoc` iframe, so this spec loads the real export the same way.
// It embeds the offline bundle: run `npm run build:standalone` first, or the export fails with `offline_assets_unavailable`.

const renderScript = String.raw`
import json
import sys
from types import SimpleNamespace

from cognis.rendering.offline_deliverables import render_offline_html

payload = json.load(sys.stdin)
row = SimpleNamespace(title=payload["title"], deliverable_id="dlv_export", content="Fallback", rich_payload=payload)
sys.stdout.write(render_offline_html(row, payload=payload, media_resolver=lambda *_args: None))
`;

const sections = Array.from({ length: 8 }, (_, index) => ({
  type: 'section', title: `Section ${index + 1}`,
  children: [
    { type: 'markdown', content: 'Readable paragraph text that wraps across several lines. '.repeat(14) },
    { type: 'section', title: `Detail ${index + 1}`, content: 'Nested content. '.repeat(20) },
  ],
}));
const proposal = {
  type: 'report', title: 'One bot, one front door', metadata: { toc: { enabled: true, depth: 3 } },
  blocks: [
    { type: 'hero', title: 'One bot, one front door', eyebrow: 'Design proposal', subtitle: 'Durable agents behind it.', badges: ['Temporal', 'Read-only first'] },
    { type: 'table', title: 'Results', rows: Array.from({ length: 6 }, () => ({ Surface: 'A'.repeat(40), Text: 'B'.repeat(60), Status: 'Pass' })) },
    ...sections,
  ],
};
const noToc = { ...proposal, metadata: { toc: false } };

const fixtures = { 'section document': proposal, 'paged report with diagrams': testarReport, 'paged report': longReport, 'no contents': noToc };

function exportHtml(payload: object): string {
  return execFileSync('uv', ['run', '--no-sync', 'python', '-c', renderScript], {
    cwd: '..', input: JSON.stringify(payload), encoding: 'utf8', maxBuffer: 64 * 1024 * 1024,
  });
}

const HOST = 'http://localhost:8123/host';

/** Loads the export into an `about:srcdoc` iframe on a secure origin, collecting every error the page raises. */
async function openExport(page: Page, html: string) {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(`pageerror: ${error.message}`));
  page.on('console', message => { if (message.type() === 'error') errors.push(`console: ${message.text()}`); });
  await page.route(HOST, route => route.fulfill({
    contentType: 'text/html',
    // A phone profile lays an unscaled page out at 980px; hosts such as Teams set a device-width viewport.
    body: '<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><body style="margin:0"><iframe id="export" style="border:0;display:block;width:100%;height:100vh"></iframe></body>',
  }));
  await page.goto(HOST, { waitUntil: 'domcontentloaded' });
  await page.evaluate(source => {
    (window as unknown as { __iframeErrors: string[] }).__iframeErrors = [];
    const frame = document.getElementById('export') as HTMLIFrameElement;
    frame.srcdoc = source;
  }, html);
  const frame = page.frameLocator('#export');
  await frame.locator('.rich-deliverable, .rich-full').first().waitFor();
  expect(await page.evaluate(() => (document.getElementById('export') as HTMLIFrameElement).contentWindow!.location.href)).toBe('about:srcdoc');
  return { frame, errors };
}

for (const [name, payload] of Object.entries(fixtures)) {
  test(`${name}: the srcdoc export raises no errors while loading and resizing`, async ({ page }, testInfo) => {
    const html = exportHtml(payload);
    const { frame, errors } = await openExport(page, html);
    const width = page.viewportSize()!.width;
    await page.waitForTimeout(1500);
    // 800 and 1100 cross the 960px contents layout threshold from either side.
    for (const next of [Math.max(320, width - 110), 800, 1100, width + 70, width]) {
      await page.setViewportSize({ width: next, height: page.viewportSize()!.height });
      await page.waitForTimeout(500);
    }
    await frame.locator('body').evaluate(async () => {
      for (const top of [600, 1400, 300, 0]) {
        window.scrollTo({ top });
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      }
    });
    await page.waitForTimeout(500);
    expect(errors).toEqual([]);

    // The export has no actions, so the toolbar holds at most the contents toggle: never an empty bar.
    const toolbar = frame.getByTestId('document-toolbar');
    if (name === 'no contents') await expect(toolbar, 'nothing to hold: no capsule').toHaveCount(0);
    if (await toolbar.isVisible()) {
      // At rest (scrolled back to the top) it is the header's control row and spans the column; only a scrolled
      // capsule fits its content.
      const box = (await toolbar.boundingBox())!;
      const floating = await toolbar.evaluate(node => node.classList.contains('floating'));
      if (floating) expect(box.width, 'capsule fits its content').toBeLessThan(page.viewportSize()!.width * 0.6);
      else expect(box.width, 'the header row spans the column').toBeGreaterThan(page.viewportSize()!.width * 0.5);
      expect(await toolbar.locator('button:visible, summary:visible').count(), 'capsule holds a control').toBeGreaterThan(0);
    }
    const toggles = frame.locator('[aria-label="Open table of contents"]:visible, [aria-label="Close table of contents"]:visible');
    expect(await toggles.count(), 'one contents toggle').toBeLessThanOrEqual(1);
    expect(await frame.locator('body').evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath(`${name.replace(/ /g, '-')}.png`) });
  });
}

test('the contents work at the narrowest width', async ({ page }) => {
  const { frame, errors } = await openExport(page, exportHtml(proposal));
  const toggle = frame.getByRole('button', { name: 'Open table of contents' });
  if (page.viewportSize()!.width < 768) {
    await toggle.click();
    const drawer = frame.getByRole('dialog', { name: 'Table of contents' });
    await expect(drawer).toBeVisible();
    await drawer.getByRole('button', { name: 'Section 3', exact: true }).click();
    await expect(drawer).toHaveCount(0);
    await expect.poll(() => frame.locator('body').evaluate(() => window.scrollY)).toBeGreaterThan(200);
  } else {
    // Contents open collapsed at every width; the toggle opens the side column.
    await expect(frame.locator('aside.rich-toc')).toHaveCount(0);
    await toggle.click();
    await expect(frame.locator('aside.rich-toc')).toBeVisible();
  }
  expect(errors).toEqual([]);
});
