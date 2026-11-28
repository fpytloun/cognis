// @vitest-environment node
import { readFileSync } from 'node:fs';
import postcss from 'postcss';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { chromium, type Browser, type Page } from '@playwright/test';

import { CHART_HUE_TOKENS } from '$lib/rich-chart-colors';

function expandImports(url: URL): string {
  const root = postcss.parse(readFileSync(url, 'utf8'));
  root.walkAtRules('import', (rule) => {
    const path = rule.params.match(/^['"]([^'"]+)['"]$/)![1];
    rule.replaceWith(postcss.parse(expandImports(new URL(path, url))).nodes);
  });
  return root.toString();
}

const css = [
  expandImports(new URL('../../theme/tokens.css', import.meta.url)),
  readFileSync(new URL('./rich-blocks.css', import.meta.url), 'utf8'),
  readFileSync(new URL('./rich-chart-hues.css', import.meta.url), 'utf8'),
].join('\n');

// Every account palette, plus the independent reader palette in both modes.
const PALETTES = [
  ...['classic', 'porcelain', 'gruvbox', 'paper'].flatMap((family) => ['light', 'dark'].map((mode) => `${family}-${mode}`)),
  'reader-dark',
  'reader-light',
];

let browser: Browser;
let page: Page;
beforeAll(async () => {
  browser = await chromium.launch();
  page = await browser.newPage();
  await page.setContent(`<style>${css}</style><div id="host"></div>`);
});
afterAll(async () => { await browser?.close(); });

/** The token renditions a rich root in `palette` resolves, as computed `rgb()` colours. */
async function hues(palette: string): Promise<Record<string, string>> {
  return page.evaluate(({ palette, tokens }) => {
    const [family, mode] = palette.split('-');
    const root = document.createElement('div');
    root.className = 'rich-deliverable';
    root.dataset.viewerTheme = mode;
    if (family !== 'reader') {
      root.classList.add('theme-palette');
      root.dataset.themeFamily = family;
      root.dataset.resolvedTheme = mode;
    }
    const probe = document.createElement('span');
    root.append(probe);
    document.getElementById('host')!.replaceChildren(root);
    return Object.fromEntries(tokens.map((token) => {
      const declared = getComputedStyle(root).getPropertyValue(`--chart-hue-${token}`).trim();
      probe.style.color = declared ? `rgb(var(--chart-hue-${token}))` : '';
      return [token, declared ? getComputedStyle(probe).color : ''];
    }));
  }, { palette, tokens: [...CHART_HUE_TOKENS] });
}

describe('chart hue tokens per theme', () => {
  it.each(PALETTES)('%s renders every token as its own colour', async (palette) => {
    const colors = await hues(palette);
    expect(Object.keys(colors).filter((token) => !colors[token])).toEqual([]);
    expect(new Set(Object.values(colors)).size).toBe(CHART_HUE_TOKENS.length);
  });

  it('interprets the same token in each theme character', async () => {
    const [paper, classicDark, gruvboxDark] = await Promise.all(['paper-light', 'classic-dark', 'gruvbox-dark'].map(hues));
    for (const token of ['cyan', 'red', 'black'] as const) {
      expect(new Set([paper[token], classicDark[token], gruvboxDark[token]]).size).toBe(3);
    }
    // Paper's black is a warm carbon ink, not pure black.
    expect(paper.black).not.toBe('rgb(0, 0, 0)');
    const [r, g, b] = paper.black.match(/\d+/g)!.map(Number);
    expect(r).toBeGreaterThan(b);
    expect(Math.max(r, g, b)).toBeGreaterThan(30);
  });
});
