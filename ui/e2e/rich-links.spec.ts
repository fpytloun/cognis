import { expect, test, type Locator } from '@playwright/test';

// Links outside a `markdown` block must be recognisable at rest: link colour and an underline.
const links = [
  { name: 'table cell', selector: '.rich-table-card td a' },
  { name: 'table title', selector: '.rich-table-card h4 a' },
  { name: 'key_value', selector: '.rich-kv dd a' },
  { name: 'card body', selector: '.rich-card-body .rich-markdown a' },
  { name: 'card summary', selector: '.rich-card-summary a' },
];

function style(link: Locator) {
  return link.evaluate(node => {
    const own = getComputedStyle(node);
    const text = getComputedStyle(node.parentElement!);
    return { color: own.color, textColor: text.color, line: own.textDecorationLine, lineColor: own.textDecorationColor };
  });
}

for (const width of [390, 1440]) {
  for (const theme of ['light', 'dark']) {
    test(`links are recognisable without hover at ${width}px in ${theme}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: 900 });
      await page.emulateMedia({ colorScheme: theme as 'light' | 'dark', reducedMotion: 'reduce' });
      await page.goto('/chat-deliverable-fixture?fixture=links&wide');
      for (const { name, selector } of links) {
        const link = page.locator(selector).first();
        await link.scrollIntoViewIfNeeded();
        await expect(link, name).toBeVisible();
        const { color, textColor, line, lineColor } = await style(link);
        expect(color, `${name} colour`).not.toBe(textColor);
        expect(line, `${name} underline`).toContain('underline');
        expect(lineColor, `${name} underline colour`).not.toBe('rgba(0, 0, 0, 0)');
      }
      await page.locator('.rich-table-card').first().scrollIntoViewIfNeeded();
      await page.screenshot({ path: info.outputPath(`links-${theme}-${width}.png`) });
    });
  }
}
