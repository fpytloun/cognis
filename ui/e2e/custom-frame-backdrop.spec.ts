import { execFileSync } from 'node:child_process';
import { expect, test, type Page } from '@playwright/test';

// A custom block runs two documents deep: the viewer's iframe holds the controller's static shell,
// whose own iframe holds the block. A browser paints an opaque Canvas backdrop behind an iframe when
// its `color-scheme` differs from the embedded document's, so a dark block in an iframe left at
// `normal` showed a square rectangle behind its rounded corners. This loads the real shell, served
// with its real CSP, and reads the pixels the user sees.

const exportScript = String.raw`
import json
from cognis.rendering.custom_frame import CUSTOM_FRAME_CHANNEL, CUSTOM_FRAME_CSP, CUSTOM_FRAME_HTML

print(json.dumps({"html": CUSTOM_FRAME_HTML, "csp": CUSTOM_FRAME_CSP, "channel": CUSTOM_FRAME_CHANNEL}))
`;
const frame: { html: string; csp: string; channel: string } = JSON.parse(
  execFileSync('uv', ['run', '--no-sync', 'python', '-c', exportScript], { cwd: '..', encoding: 'utf8' }),
);

const HOST_BACKGROUND = [200, 0, 200];
const SURFACE = [10, 20, 30];
const CARD = [0, 160, 0];
const css = (rgb: number[]) => `rgb(${rgb.join(', ')})`;

// The card sits inside a margin, so the frame's own corner shows whatever is behind its background.
const card = '<div id="card" style="margin:20px;height:60px;border-radius:30px;background:' + css(CARD) + '"></div>';

async function open(page: Page, mode: 'light' | 'dark', source: string) {
  await page.route('http://probe.test/shell', route => route.fulfill({
    contentType: 'text/html', headers: { 'content-security-policy': frame.csp }, body: frame.html,
  }));
  await page.route('http://probe.test/', route => route.fulfill({
    contentType: 'text/html',
    // Like CustomBlock: the iframe is pinned to `light`, like the shell root, whatever scheme the app page uses.
    body: `<!doctype html><html style="color-scheme:dark"><head><meta name="color-scheme" content="dark"></head><body style="margin:0;background:${css(HOST_BACKGROUND)}">
<iframe id="f" sandbox="allow-scripts" src="/shell" style="display:block;border:0;width:200px;height:100px;background:transparent;color-scheme:light"></iframe>
<script>
const frame = document.getElementById('f');
const theme = mode => ({ mode, tokens: { '--cognis-surface': ${JSON.stringify(css(SURFACE))} }, series: [] });
window.setTheme = mode => frame.contentWindow.postMessage(
  { channel: ${JSON.stringify(frame.channel)}, instance: 'probe', type: 'theme', theme: theme(mode) }, '*');
addEventListener('message', event => {
  if (event.source !== frame.contentWindow || !event.data || event.data.type !== 'ready') return;
  frame.contentWindow.postMessage({
    channel: ${JSON.stringify(frame.channel)}, instance: 'probe', type: 'init', source: ${JSON.stringify(source).replace(/</g, '\\u003c')},
    libraries: [], actions: {}, state: { data: null, params: {}, status: 'ready', error: null, can_act: false },
    theme: theme(${JSON.stringify(mode)}),
  }, '*');
});
</script></body>`,
  }));
  await page.goto('http://probe.test/');
  await expect(page.frameLocator('#f').frameLocator('iframe').locator('#card')).toBeVisible();
}

/** The colour the user sees at a point inside the viewer's iframe. */
async function pixel(page: Page, x: number, y: number): Promise<number[]> {
  const box = (await page.locator('#f').boundingBox())!;
  const png = await page.screenshot({ clip: { x: box.x + x, y: box.y + y, width: 1, height: 1 } });
  return page.evaluate(async base64 => {
    const image = new Image();
    image.src = `data:image/png;base64,${base64}`;
    await image.decode();
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 1;
    const context = canvas.getContext('2d')!;
    context.drawImage(image, 0, 0);
    return Array.from(context.getImageData(0, 0, 1, 1).data).slice(0, 3);
  }, png.toString('base64'));
}

test('a transparent frame stays transparent when the theme changes', async ({ page }) => {
  await open(page, 'dark', `<style>html,body{background:transparent!important}</style>${card}`);
  const view = page.frameLocator('#f').frameLocator('iframe').locator('html');
  for (const mode of ['light', 'dark', 'light'] as const) {
    await page.evaluate(next => (window as unknown as { setTheme(mode: string): void }).setTheme(next), mode);
    await expect(view).toHaveAttribute('data-theme', mode);
    expect(await pixel(page, 3, 3)).toEqual(HOST_BACKGROUND);
  }
});

for (const mode of ['light', 'dark'] as const) {
  test(`a frame with a transparent body shows the document behind it in ${mode} mode`, async ({ page }) => {
    await open(page, mode, `<style>html,body{background:transparent!important}</style>${card}`);
    expect(await pixel(page, 3, 3)).toEqual(HOST_BACKGROUND);
    expect(await pixel(page, 100, 50)).toEqual(CARD);
  });

  test(`a frame is transparent by default in ${mode} mode`, async ({ page }) => {
    await open(page, mode, card);
    expect(await pixel(page, 3, 3)).toEqual(HOST_BACKGROUND);
  });

  test(`a view that sets its own background is opaque in ${mode} mode`, async ({ page }) => {
    await open(page, mode, `<style>html{background:var(--cognis-surface)}</style>${card}`);
    expect(await pixel(page, 3, 3)).toEqual(SURFACE);
  });
}
