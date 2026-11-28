import { test, type Page } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { surfaces } from './document-toolbar-surfaces';

/** Captures every surface at rest, scrolled down and scrolled back up: `DOC_TOOLBAR_SHOTS=<dir> playwright test`. */
const directory = process.env.DOC_TOOLBAR_SHOTS;

async function scrollDocument(page: Page, top: number) {
  await page.evaluate(async (target) => {
    const anchor = document.querySelector('[data-document-toolbar-host]') ?? document.querySelector('.viewer-chrome')
      ?? document.querySelector('main[aria-label="Document preview"], .attachment-preview-content');
    let node: HTMLElement | null = anchor instanceof HTMLElement ? anchor.parentElement : null;
    while (node && !/(auto|scroll|overlay)/.test(getComputedStyle(node).overflowY)) node = node.parentElement;
    (node ?? window).scrollTo({ top: target });
    await new Promise(resolve => setTimeout(resolve, 500));
  }, top);
}

for (const surface of surfaces) {
  test(`capture ${surface.id}`, async ({ page }, testInfo) => {
    test.skip(!directory, 'Set DOC_TOOLBAR_SHOTS to capture');
    mkdirSync(directory!, { recursive: true });
    await surface.open(page);
    await page.waitForTimeout(1500);
    const name = `${surface.id}-${testInfo.project.name}`;
    await page.screenshot({ path: `${directory}/${name}-rest.png` });
    await scrollDocument(page, 1400);
    await page.screenshot({ path: `${directory}/${name}-scrolled.png` });
    await scrollDocument(page, 1250);
    await page.screenshot({ path: `${directory}/${name}-up.png` });
  });
}
