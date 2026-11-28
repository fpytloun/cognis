import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';

// Research, decision, agenda and checklist renderers are separate chunks of the standalone
// bundle. A page must still show them on its first render, never a loading state, both for
// the document it opened and for a followed head that adds another such block.
const OPENED = 'dlv_' + 'a'.repeat(32);
const HEAD = 'dlv_' + 'b'.repeat(32);
const SOURCE = { state: { artifact: 'art_' + 'c'.repeat(32) } };

const opened = {
  type: 'report', title: 'Grinder review', data_sources: SOURCE,
  blocks: [
    { type: 'markdown', content: 'Three grinders were tested over two weeks.' },
    { type: 'research_answer', answer: 'The Comandante is the strongest fit.' },
    { type: 'checklist', items: [{ text: 'Calibrate burrs' }, { text: 'Log grind size', done: true }] },
  ],
};
const head = {
  ...opened,
  blocks: [
    ...opened.blocks,
    { type: 'decision_matrix', title: 'Grinder scores', columns: ['name', 'score'], rows: [{ name: 'Kinu M47', score: 8 }] },
  ],
};

const renderShell = String.raw`
import json, os, sys
from types import SimpleNamespace
from cognis.models.deliverable import normalize_required_rich_payload
from cognis.rendering.deliverables import render_standalone_shell
payload, _ = normalize_required_rich_payload(json.loads(os.environ["PAYLOAD"]))
base = "/api/v1/deliverables/" + os.environ["REVISION"]
row = SimpleNamespace(deliverable_id=os.environ["REVISION"], title="Grinder review", format="rich", rich_payload=payload, content="Grinders")
sys.stdout.write(render_standalone_shell(row, media_base=base + "/media", standalone_url=base + "/view", pdf_url=base + "/download.pdf"))
`;

/** Serve the opened page; record every loading placeholder that ever reaches the document. */
async function openStandalone(page: Page, followHead: boolean, shown: object = opened) {
  const html = execFileSync('uv', ['run', '--no-sync', 'python', '-c', renderShell], {
    cwd: '..', encoding: 'utf8', env: { ...process.env, PAYLOAD: JSON.stringify(shown), REVISION: OPENED },
  });
  let notified = false;
  const scripts: string[] = [];
  await page.addInitScript(() => {
    const seen: string[] = [];
    (window as typeof window & { loadingBlocks?: string[] }).loadingBlocks = seen;
    new MutationObserver(() => {
      for (const node of document.querySelectorAll('[aria-label="Loading block"]')) seen.push(node.getAttribute('data-loading-type') ?? '');
    }).observe(document, { childList: true, subtree: true });
  });
  await page.route('https://publication.test/**', async (route) => {
    const url = new URL(route.request().url());
    const asset = url.pathname.split('/standalone-assets/')[1];
    if (asset) {
      scripts.push(asset);
      return route.fulfill({
        body: readFileSync(path.join('standalone-build', asset)),
        contentType: asset.endsWith('.css') ? 'text/css' : asset.endsWith('.woff2') ? 'font/woff2' : 'application/javascript',
      });
    }
    if (url.pathname.endsWith('/events')) {
      const changes = followHead && !notified
        ? `event: document_changed\ndata: ${JSON.stringify({ head_id: HEAD, heads: { state: 'rev_2' } })}\n\n`
        : '';
      notified = true;
      return route.fulfill({ body: changes, contentType: 'text/event-stream' });
    }
    if (url.pathname.endsWith('/definition')) return route.fulfill({ json: { deliverable_id: HEAD, rich_payload: head } });
    if (url.pathname.endsWith('/data')) {
      return route.fulfill({ json: {
        deliverable_id: followHead ? HEAD : OPENED, source_vector: {}, params: {}, options: {}, invalid_params: [], blocks: {},
        evaluated_at: '2026-11-27T00:00:00Z', evaluator_version: 'rich-data-1',
      } });
    }
    if (url.pathname.endsWith('/view')) return route.fulfill({ body: html, contentType: 'text/html' });
    return route.fulfill({ status: 404, body: '' });
  });
  await page.goto(`https://publication.test/api/v1/deliverables/${OPENED}/view`);
  return { html, scripts };
}

const loadingBlocks = (page: Page) => page.evaluate(() => (window as typeof window & { loadingBlocks?: string[] }).loadingBlocks ?? []);

test('an opened document shows its research answer and checklist without a loading state', async ({ page }) => {
  const { html } = await openStandalone(page, false);
  await expect(page.getByText('The Comandante is the strongest fit.')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText('Calibrate burrs')).toBeVisible();
  expect(await loadingBlocks(page)).toEqual([]);
  // The shell names both renderer chunks, so they load beside the entry script.
  expect(html).toMatch(/rel="modulepreload" href="[^"]*ResearchAnswerBlock-[^"]+\.js"/);
  expect(html).toMatch(/rel="modulepreload" href="[^"]*IncidentBlock-[^"]+\.js"/);
});

test('another page shows its renderer at once when the reader switches to it', async ({ page }) => {
  const twoPages = {
    type: 'report', title: 'Grinder review', data_sources: SOURCE,
    pages: [
      { id: 'summary', title: 'Summary', blocks: opened.blocks.slice(0, 2) },
      { id: 'tasks', title: 'Tasks', blocks: [opened.blocks[2]] },
    ],
  };
  const { html } = await openStandalone(page, false, twoPages);
  // The checklist renderer's script and stylesheet are fetched beside the entry; only the
  // entry's own styles block rendering.
  expect(html).toMatch(/rel="modulepreload" href="[^"]*IncidentBlock-[^"]+\.js"/);
  expect(html).toMatch(/rel="preload" as="style" href="[^"]*IncidentBlock-[^"]+\.css"/);
  expect(html).not.toMatch(/rel="stylesheet" href="[^"]*IncidentBlock-/);
  await expect(page.getByText('The Comandante is the strongest fit.')).toBeVisible({ timeout: 30_000 });
  // Switch on the first frame the page is usable, without waiting for anything else.
  await page.getByRole('tablist', { name: 'Document pages' }).getByRole('tab', { name: 'Tasks', exact: true }).click();
  await expect(page.getByText('Calibrate burrs')).toBeVisible();
  expect(await loadingBlocks(page)).toEqual([]);
});

test('a followed head that adds a decision matrix shows it without a loading state', async ({ page }) => {
  const { scripts } = await openStandalone(page, true);
  await expect(page.getByText('Kinu M47')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText('The Comandante is the strongest fit.')).toBeVisible();
  expect(scripts.some(asset => /DecisionMatrixBlock-/.test(asset))).toBe(true);
  expect(await loadingBlocks(page)).toEqual([]);
});
