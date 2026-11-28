import { readFileSync } from 'node:fs';
import { basename, resolve } from 'node:path';
import { expect, test } from '@playwright/test';

const build = resolve('standalone-build');
const entry = JSON.parse(readFileSync(resolve(build, '.vite/manifest.json'), 'utf8'))['src/standalone.ts'];
const pangram = 'Příliš žluťoučký kůň úpěl ďábelské ódy';
const upper = pangram.toUpperCase();
const payload = {
  title: pangram,
  content: '',
  instanceId: '',
  payload: {
    blocks: [
      { type: 'hero', title: pangram, subtitle: upper },
      { type: 'section', title: pangram, blocks: [
        { type: 'markdown', content: `**${pangram}** ${pangram}\n\n\`${upper}\`` },
        { type: 'table', columns: [upper, pangram], rows: [[pangram, upper]] },
        { type: 'key_value', variant: 'summary', items: [{ label: upper, value: pangram }] },
        { type: 'tabs', items: [
          { type: 'section', title: upper, blocks: [] },
          { type: 'section', title: pangram, blocks: [] },
        ] },
      ] },
    ],
  },
};

test('Czech diacritics render with the bundled Rich fonts in every weight', async ({ page, browserName }) => {
  test.skip(browserName !== 'chromium', 'Platform font inspection uses the Chromium DevTools protocol');
  await page.route('**/standalone-assets/assets/*', route => {
    const filename = basename(new URL(route.request().url()).pathname);
    return route.fulfill({ body: readFileSync(resolve(build, 'assets', filename)), contentType: filename.endsWith('.css') ? 'text/css' : filename.endsWith('.woff2') ? 'font/woff2' : 'text/javascript' });
  });
  await page.route('**/rich-latin-ext-fonts', route => route.fulfill({
    contentType: 'text/html; charset=utf-8',
    body: `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">${entry.css.map((file: string) => `<link rel="stylesheet" href="/standalone-assets/${file}">`).join('')}</head><body><div id="cognis-deliverable-root"></div><template id="cognis-deliverable-payload">${JSON.stringify(payload)}</template><script type="module" src="/standalone-assets/${entry.file}"></script></body></html>`,
  }));
  await page.goto('/rich-latin-ext-fonts');
  await expect(page.locator('.rich-kv-summary')).toContainText(pangram, { timeout: 20_000 });
  await page.evaluate(() => document.fonts.ready);

  const probes = await page.evaluate(() => {
    let index = 0;
    for (const element of document.querySelectorAll('body *')) {
      const ownText = [...element.childNodes].filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join('');
      if (/[ůŮřŘěĚžŽťŤďĎ]/.test(ownText) && element.getClientRects().length) element.setAttribute('data-glyph-probe', String(index++));
    }
    return index;
  });
  // Hero, section heading, bold and regular markdown, code, table header and cell, summary card and tab labels.
  expect(probes).toBeGreaterThanOrEqual(9);

  const cdp = await page.context().newCDPSession(page);
  await cdp.send('DOM.enable');
  await cdp.send('CSS.enable');
  const { root } = await cdp.send('DOM.getDocument', { depth: -1 });
  const { nodeIds } = await cdp.send('DOM.querySelectorAll', { nodeId: root.nodeId, selector: '[data-glyph-probe]' });
  const used = new Map<string, string[]>();
  for (const nodeId of nodeIds) {
    const { fonts } = await cdp.send('CSS.getPlatformFontsForNode', { nodeId });
    const { outerHTML } = await cdp.send('DOM.getOuterHTML', { nodeId });
    for (const font of fonts) used.set(font.familyName, [...(used.get(font.familyName) ?? []), outerHTML.slice(0, 80)]);
  }
  // Chromium reports the variable Archivo face by its default-instance name.
  expect([...used.keys()].filter(family => !/^(Archivo|JetBrains Mono)\b/.test(family)), JSON.stringify(Object.fromEntries(used))).toEqual([]);
});
