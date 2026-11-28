import { expect, test, type Page } from '@playwright/test';
import { deliverable, deliverableId, libraryItem } from './fixtures/resource-revisions/data';

// Serve the fixture first: see e2e/fixtures/resource-revisions/README.md.
test.use({ serviceWorkers: 'block', timezoneId: 'Europe/Prague', hasTouch: true });

const titles = [
  'Orientální kočičky do 20 000 Kč — 19. 11. 2026 s kontakty na chovatele a odkazy na inzeráty',
  'Orientální kočky: první nálezy – 18. 11. 2026, přehled nabídek do dvaceti tisíc korun',
  'Orientální kočky: první průzkum trhu – 17. 11. 2026',
];

async function installRoutes(page: Page) {
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname;
    const parts = path.split('/');
    const json = (value: unknown) => route.fulfill({ json: value });
    const current = (id: string) => ({ ...deliverable(id), revision: 3, revision_count: 3, latest_revision: 3 });
    if (path === '/api/auth/me') return json({ email: 'revision-reader@cognis.test', name: 'Revision reader', role: 'user', is_active: true });
    if (path === '/api/v1/feedback/sources/resolve') {
      const request = route.request().postDataJSON();
      return json({
        subject_id: 'subject_revision_menu', source: request.source, source_token: 'revision-menu', context: request.context,
        content_digest: 'a'.repeat(64), format: 'markdown', availability: 'available', permitted_locator_kinds: ['whole'],
        capabilities: { read: true, comment: true, moderate: true, dispatch: true, disclose: true }, canonical_text: null,
      });
    }
    if (path.includes('/feedback/subjects/')) return json({ items: [], next_cursor: null });
    if (path.endsWith('/sharing')) return json({ agents: [], project_id: null, owner_agent_id: null });
    if (path.endsWith('/revisions')) {
      return json({
        lineage_id: deliverableId, latest_deliverable_id: deliverableId, latest_revision: 3,
        revisions: titles.map((title, index) => ({
          deliverable_id: index === 0 ? deliverableId : `dlv_revision_old${index}`, artifact_id: null, revision: 3 - index, is_latest: index === 0,
          title, format: 'markdown', filename: null, mime_type: 'text/markdown', size_bytes: 120,
          step_run_id: null, task_id: index === 2 ? null : 'task_1', created_at: `2026-11-${19 - index}T21:49:00Z`,
          author_agent_id: 'liza',
        })),
      });
    }
    if (path.includes('/library/items/')) return json({ ...libraryItem('deliverable', parts[parts.length - 1]), revision: 3 });
    if (path.includes('/deliverables/') && path.endsWith('/content')) return json(current(parts[parts.length - 2]));
    if (/\/deliverables\/[^/]+$/.test(path)) return json(current(parts[parts.length - 1]));
    if (path.endsWith('/versions')) return json([]);
    return route.fulfill({ status: 404, json: { detail: 'Not provided by fixture' } });
  });
}

const overlaps = (a: { x: number; y: number; width: number; height: number }, b: typeof a) =>
  a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;

for (const width of [390, 1440]) {
  for (const theme of ['light', 'dark']) {
    test(`revision list is readable at ${width}px ${theme}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await installRoutes(page);
      await page.goto(`/e2e/fixtures/resource-revisions/index.html?surface=library-deliverable&theme=${theme}`);
      // The floating document toolbar keeps revisions in its ⋯ menu at every width.
      const inMenu = true;
      if (inMenu) await page.getByTitle('More document actions').click();
      const trigger = page.getByTestId('deliverable-revision-toggle');
      await expect(trigger).toContainText('Revision 3 of 3');
      if (inMenu) {
        const heights = await page.locator('.chat-document-menu > button, .chat-document-menu > a')
          .evaluateAll(nodes => nodes.filter(n => (n as HTMLElement).offsetParent).map(n => Math.round(n.getBoundingClientRect().height)));
        expect(heights.length).toBeGreaterThan(1);
        for (const height of heights) expect(height).toBe(Math.round((await trigger.boundingBox())!.height));
      }
      await trigger.click();
      const options = page.getByTestId('deliverable-revision-option');
      await expect(options).toHaveCount(3);
      await page.screenshot({ path: info.outputPath(`revision-menu-${width}-${theme}.png`) });
      if (inMenu) {
        await expect(trigger).toHaveAttribute('aria-expanded', 'true');
        await expect(trigger).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
      }
      await expect(options.first()).toContainText('Latest');
      await expect(options.first()).toContainText('liza · task output');
      await expect(options.last()).toContainText('liza');
      await expect(options.last()).not.toContainText('·');
      await expect(page.locator('[data-testid="deliverable-revision-option"][aria-selected="true"]')).toHaveCount(1);
      await expect(options.first()).toHaveAttribute('aria-selected', 'true');
      for (let index = 0; index < 3; index++) {
        const option = options.nth(index);
        const box = (await option.boundingBox())!;
        const time = (await option.locator('time').boundingBox())!;
        const title = (await option.locator('.revision-title').boundingBox())!;
        const name = (await option.locator('.revision-name').boundingBox())!;
        expect(overlaps(time, title)).toBe(false);
        expect(overlaps(time, name)).toBe(false);
        expect(time.x + time.width).toBeLessThanOrEqual(box.x + box.width);
        expect(time.height).toBeLessThan(24);
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await trigger.click();
      await expect(options.first()).toBeHidden();
    });
  }
}
