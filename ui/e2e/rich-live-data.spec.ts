import { expect, test } from '@playwright/test';
import { writeFile } from 'node:fs/promises';

// A disposable controller fixture must expose real Rich routes and source writes.
// The fixture URL must never point at a production controller.
const fixtureUrl = process.env.COGNIS_RICH_LIVE_FIXTURE_URL;
test.skip(!fixtureUrl, 'Requires the disposable coffee controller fixture');

for (const reducedMotion of ['no-preference', 'reduce'] as const) {
  test(`live metric, chart and table motion respects ${reducedMotion}`, async ({ page, request }, testInfo) => {
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.emulateMedia({ reducedMotion });
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await request.post(fixtureUrl!, { data: { operation: 'reset' } });
    const fixture = await (await request.get(fixtureUrl!)).json();
    await page.goto(fixture.view_url);
    const stock = page.locator('.rich-metric').filter({ hasText: 'Recorded stock' });
    await expect(stock).toContainText('375');
    const table = page.locator('.rich-data-table');
    await expect(table.locator('tbody tr')).toHaveCount(3);
    const canvas = page.locator('[data-rich-block-type="chart"] canvas').first();
    await page.evaluate(() => document.fonts.ready);
    await expect.poll(() => canvas.evaluate(element => {
      const node = element as HTMLCanvasElement;
      return node.getContext('2d')!.getImageData(0, 0, node.width, node.height).data.some(value => value !== 0);
    })).toBe(true);
    const settleChart = () => canvas.evaluate(async element => {
      const node = element as HTMLCanvasElement;
      let previous = '', equal = 0;
      for (let frame = 0; frame < 120; frame++) {
        await new Promise(requestAnimationFrame);
        const image = node.toDataURL();
        equal = image === previous ? equal + 1 : 0;
        previous = image;
        if (equal === 3) return image;
      }
      throw new Error('Chart did not visually settle');
    });
    const initialChart = await settleChart();
    await page.evaluate(() => {
      const metric = [...document.querySelectorAll('.rich-metric')]
        .find(node => node.textContent?.includes('Recorded stock'))!.querySelector('.rich-metric-value')!;
      const body = document.querySelector<HTMLTableSectionElement>('.rich-data-table tbody')!;
      const rows = new Set([...body.rows]);
      const price = [...body.rows].find(row => row.cells[0].textContent === '1')!.cells[4];
      const chart = document.querySelector<HTMLCanvasElement>('[data-rich-block-type="chart"] canvas')!;
      const values = new Set<number>(), images = new Set<string>(), backgrounds = new Set<string>();
      let active = true, fadingRow = false;
      const sample = () => {
        values.add(Number(metric.textContent));
        images.add(chart.toDataURL());
        backgrounds.add(getComputedStyle(price).backgroundColor);
        for (const row of body.rows) {
          const opacity = Number(getComputedStyle(row).opacity);
          if (!rows.has(row) && opacity > 0 && opacity < 1) fadingRow = true;
        }
        if (active) requestAnimationFrame(sample);
      };
      sample();
      (window as unknown as { finishCoffeeMotion: () => unknown }).finishCoffeeMotion = () => {
        active = false;
        return { values: [...values], chartFrames: images.size, cellColors: backgrounds.size, fadingRow };
      };
    });
    await request.post(fixtureUrl!, { data: { operation: 'deliver' } });
    await expect(stock).toContainText('625');
    await expect(table.locator('tbody tr')).toHaveCount(4);
    await expect(table.getByRole('cell', { name: '13', exact: true })).toBeVisible();
    await table.evaluate(async node => {
      await Promise.all(node.getAnimations({ subtree: true }).map(animation => animation.finished));
    });
    expect(await settleChart()).not.toBe(initialChart);
    const motion = await page.evaluate(() =>
      (window as unknown as { finishCoffeeMotion: () => {
        values: number[]; chartFrames: number; cellColors: number; fadingRow: boolean;
      } }).finishCoffeeMotion(),
    );
    await writeFile(testInfo.outputPath('motion.json'), JSON.stringify(motion, null, 2));
    if (reducedMotion === 'reduce') {
      expect(motion.values).toEqual([375, 625]);
      expect(motion.chartFrames).toBe(2);
      expect(motion.cellColors).toBe(1);
      expect(motion.fadingRow).toBe(false);
    } else {
      expect(motion.values.some(value => value > 375 && value < 625)).toBe(true);
      expect(motion.chartFrames).toBeGreaterThan(2);
      expect(motion.cellColors).toBeGreaterThan(1);
      expect(motion.fadingRow).toBe(true);
    }
    expect(errors).toEqual([]);
  });
}

for (const viewport of [{ width: 1440, height: 1000 }, { width: 390, height: 844 }]) {
  test(`coffee refresh and filters over real SSE and WebSocket at ${viewport.width}px`, async ({ page, request, context }, testInfo) => {
    await page.setViewportSize(viewport);
    await request.post(fixtureUrl!, { data: { operation: 'reset' } });
    const fixture = await (await request.get(fixtureUrl!)).json();
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture.view_url);
    const stock = page.locator('.rich-metric').filter({ hasText: 'Recorded stock' });
    await expect(stock).toContainText('375');
    await expect(page.getByRole('searchbox', { name: 'Search purchases', exact: true })).toHaveCSS('border-top-width', '1px');
    const table = page.locator('.rich-data-table');
    await expect(table.locator('tbody tr')).toHaveCount(3);
    await table.getByRole('button', { name: 'Grams', exact: true }).click();
    const sort = table.getByRole('columnheader', { name: 'Grams', exact: true });
    await expect(sort).toHaveAttribute('aria-sort', 'ascending');
    const canvas = await page.locator('[data-rich-block-type="chart"] canvas').first().elementHandle();
    expect(canvas).toBeTruthy();

    await page.evaluate(({ access_token, deliverable_id, origin }) => {
      const state = window as unknown as { coffeeSocket: WebSocket; coffeeFrames: Record<string, unknown>[] };
      state.coffeeFrames = [];
      state.coffeeSocket = new WebSocket(origin.replace('http', 'ws') + '/api/v1/ws');
      state.coffeeSocket.onopen = () => state.coffeeSocket.send(JSON.stringify({ type: 'auth', token: access_token }));
      state.coffeeSocket.onmessage = message => {
        const frame = JSON.parse(message.data);
        state.coffeeFrames.push(frame);
        if (frame.type === 'authenticated') state.coffeeSocket.send(JSON.stringify({
          type: 'watch_document', view_id: 'browser-coffee', deliverable_id, mode: 'pinned',
        }));
      };
    }, { ...fixture, origin: new URL(fixtureUrl!).origin });
    await expect.poll(() => page.evaluate(() => (window as unknown as { coffeeFrames: Record<string, unknown>[] }).coffeeFrames.some(frame => frame.type === 'document_changed'))).toBe(true);

    const started = Date.now();
    const mutation = await (await request.post(fixtureUrl!, { data: { operation: 'deliver' } })).json();
    await expect(stock).toContainText('625');
    expect(Date.now() - started).toBeLessThan(3000);
    await expect(table.locator('tbody tr')).toHaveCount(4);
    await expect(sort).toHaveAttribute('aria-sort', 'ascending');
    expect(await canvas!.evaluate(node => node.isConnected)).toBe(true);
    await expect.poll(() => page.evaluate(revision =>
      (window as unknown as { coffeeFrames: Record<string, unknown>[] }).coffeeFrames.some(frame =>
        frame.type === 'document_changed' && Object.values(frame.heads as object ?? {}).includes(revision)),
    mutation.state_revision)).toBe(true);

    const alpha = page.getByRole('button', { name: 'Alpha', exact: true });
    await alpha.click();
    const contrast = await alpha.evaluate(node => {
      const style = getComputedStyle(node);
      return { foreground: style.color, background: style.backgroundColor };
    });
    expect(contrast.foreground).not.toBe(contrast.background);
    await expect(table.locator('tbody tr')).toHaveCount(3);
    expect(JSON.parse(new URL(page.url()).searchParams.get('params')!).coffee).toEqual(['Alpha']);
    const shared = await context.newPage();
    await shared.goto(page.url());
    await expect(shared.locator('.rich-data-table tbody tr')).toHaveCount(3);
    await shared.close();
    await page.screenshot({ path: testInfo.outputPath(`coffee-${viewport.width}.png`), fullPage: true });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);

    await request.post(fixtureUrl!, { data: { operation: 'remove-alpha' } });
    await expect(page.getByRole('button', { name: 'Alpha (unavailable)', exact: true })).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByText('No data for this selection.', { exact: true }).first()).toBeVisible();
    expect(JSON.parse(new URL(page.url()).searchParams.get('params')!).coffee).toEqual(['Alpha']);
    await page.evaluate(() => (window as unknown as { coffeeSocket: WebSocket }).coffeeSocket.close());
    expect(errors).toEqual([]);
  });
}
