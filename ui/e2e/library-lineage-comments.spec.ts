import { devices, expect, test } from '@playwright/test';
import { createHash, randomUUID } from 'node:crypto';
import { deliverable, deliverableId, libraryItem } from './fixtures/resource-revisions/data';
import type { FeedbackSavedAnchor, FeedbackThread, ResolvedFeedbackSource } from '../src/lib/feedback/types';
import { installTaskCockpitFixture } from './task-cockpit-fixture';

// Comments belong to the document: two comments written on revision 1 are listed on revision 2,
// one placed again where its quote still is and one outdated because its quote is gone.
const sha = (text: string) => createHash('sha256').update(text).digest('hex');
const RISKS = 'A 5G uplink was added, but failover is not automatic yet.';
const QUOTE = 'failover is not automatic';
const olderId = 'dlv_revision_older';
const { defaultBrowserType: _browser, ...iphone } = devices['iPhone 13'];

for (const width of [390, 1440]) {
  test.describe(`${width}px`, () => {
    test.use(width === 390 ? iphone : { viewport: { width, height: 900 } });
    test('comments written on revision 1 appear on revision 2, anchored or outdated', async ({ page }, info) => {
      const shell = await installTaskCockpitFixture(page);
      await page.routeWebSocket('**/api/ws', socket => {
        socket.send(JSON.stringify({ type: 'authenticated' }));
        socket.onMessage(message => {
          if (JSON.parse(String(message)).type === 'ping') socket.send(JSON.stringify({ type: 'pong' }));
        });
      });
      const rich = { type: 'report', version: 1, title: 'Testar data path without internet: options', blocks: [
        { id: 'risks', type: 'markdown', content: RISKS },
        { id: 'plan', type: 'markdown', content: 'Order a second uplink.' },
      ] };
      const document = { ...deliverable(), format: 'rich', content: 'Testar data path', rich_payload: rich };
      const digest = sha(JSON.stringify(rich));
      const source: ResolvedFeedbackSource = {
        source: { kind: 'document', content_ref: deliverableId }, context: { kind: 'standalone' },
        subject_id: randomUUID(), source_token: randomUUID(), content_digest: digest,
        availability: 'available', permitted_locator_kinds: ['whole', 'rich', 'text'],
        lineage_id: deliverableId, revision: 2, latest_content_ref: deliverableId,
        title: rich.title, format: 'rich', canonical_text: null,
        capabilities: { read: true, comment: true, dispatch: true, act: true, moderate: true, disclose: true },
      };
      const written = (locator: FeedbackSavedAnchor['locator']): FeedbackSavedAnchor => ({ schema_version: 1, anchor_id: randomUUID(),
        source: { kind: 'document', content_ref: olderId }, content_digest: 'a'.repeat(64), locator });
      const quoteRange = (text: string) => ({ representation: 'feedback-text-v1' as const, text_digest: sha(text),
        start: text.indexOf(QUOTE), end: text.indexOf(QUOTE) + QUOTE.length, exact: QUOTE,
        prefix: text.slice(0, text.indexOf(QUOTE)).slice(-8), suffix: text.slice(text.indexOf(QUOTE) + QUOTE.length).slice(0, 5) });
      function thread(anchor: FeedbackSavedAnchor, placement: FeedbackThread['placement'], body: string): FeedbackThread {
        const id = randomUUID();
        return { thread_id: id, subject_id: randomUUID(), version: 1, state: 'open', hidden: false, audience: 'internal', anchor, placement,
          entries: [{ entry_id: randomUUID(), entry_version_id: randomUUID(), thread_id: id, version: 1, body,
            audience: 'internal', created_at: '2026-11-19T12:00:00Z', author: { kind: 'verified_user', label: 'Filip', is_self: true },
            reply_to_entry_id: null, delivery: [] }] };
      }
      const first = 'The primary link is fiber, but failover is not automatic today.';
      const rich1 = (text: string) => ({ kind: 'rich' as const, block_id: 'risks', identity: 'semantic' as const, item_key: null,
        field_path: ['content'], range: quoteRange(text) });
      const threads = [
        thread(written(rich1(first)), { status: 'anchored', revision: 1, anchor: { schema_version: 1, anchor_id: randomUUID(),
          source: source.source, content_digest: digest, locator: rich1(RISKS) } }, 'Is that acceptable for Testar?'),
        thread(written({ kind: 'rich', block_id: 'old-section', identity: 'semantic', item_key: null, field_path: ['content'],
          range: { ...quoteRange('Manual switch over to LTE.'), exact: 'Manual switch over', start: 0, end: 18, prefix: '', suffix: ' to LT' } }),
        { status: 'outdated', anchor: null, revision: 1 }, 'Who does the manual switch?'),
      ];
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.route(url => url.pathname.startsWith('/api/'), async route => {
        const request = route.request(), path = new URL(request.url()).pathname;
        const json = (value: unknown, status = 200) => route.fulfill({ json: value, status });
        if (path === '/api/auth/me') return json({ email: 'owner@cognis.test', name: 'Filip', role: 'user', is_active: true });
        if (path === '/api/health') return json({ status: 'ok', providers: {} });
        if (path === '/api/v1/inbox') return json({ items: [], unread_count: 0, next_cursor: null });
        if (path === '/api/v1/dashboard/navigation-summary') return json({
          chat_groups: [], dashboard: { total: 0, critical: 0, warning: 0, info: 0, truncated: false }, tasks: 0, schedules: 0,
        });
        if (path.endsWith('/sharing')) return json({ agents: [], project_id: null, owner_agent_id: null });
        if (path.endsWith('/people')) return json({ kind: 'deliverable', lineage_id: deliverableId, items: [] });
        if (path === '/api/v1/library/agents') return json([]);
        if (path === `/api/v1/library/items/deliverable/${deliverableId}`) return json({ ...libraryItem('deliverable'), format: 'rich', title: rich.title, open_comments: 2 });
        if (path.endsWith('/revisions')) return json({ revisions: [] });
        if (path.endsWith('/details')) return json({ data: [], media: [], size_bytes: 512, can_view_source: false, source: null, errors: {} });
        if (path.endsWith('/action-runs')) return json({ can_act: false, can_inspect: false, items: [] });
        if (path.endsWith('/data')) return json({ deliverable_id: deliverableId, source_vector: {}, params: {}, options: {}, invalid_params: [],
          blocks: {}, evaluated_at: '2026-11-19T00:00:00Z', evaluator_version: 'rich-data-1' });
        if (path.endsWith('/content') || path === `/api/v1/deliverables/${deliverableId}`) return json(document);
        if (path.endsWith('/sources/resolve')) return json(source);
        if (path.includes('/drafts/')) return json({ detail: 'No draft' }, 404);
        if (path.endsWith('/threads') && request.method() === 'GET') return json({ items: threads, next_cursor: null });
        if (path.endsWith('/destinations')) return json({ options: [] });
        return route.fallback();
      });
      await page.goto(`/library/deliverable/${deliverableId}`);
      const toggle = page.locator('.comment-toggle').first();
      await expect(toggle).toContainText('2');
      await toggle.click();
      await expect(page.getByRole('button', { name: 'Open 2' })).toBeVisible();

      const outdated = page.getByRole('region', { name: 'Outdated comments' });
      await expect(outdated).toContainText('Outdated 1');
      await expect(outdated).toContainText('Manual switch over');
      await expect(outdated).toContainText('Who does the manual switch?');
      await expect(outdated.getByRole('link', { name: 'On revision 1' })).toHaveAttribute('href', `/library/deliverable/${olderId}`);
      await expect(outdated.getByRole('button', { name: 'Resolve' })).toBeVisible();
      await expect(outdated).not.toContainText('Is that acceptable for Testar?');
      await page.screenshot({ path: info.outputPath(`lineage-comments-${width}.png`) });

      // The anchored comment sits on its quote in revision 2 and scrolls to it.
      await page.getByRole('button', { name: 'Locate comment: Is that acceptable for Testar?' }).click();
      const highlight = page.locator('[data-feedback-target-highlight]').first();
      await expect(highlight).toBeVisible();
      const quote = await page.getByText(RISKS).boundingBox();
      const box = await highlight.boundingBox();
      expect(box && quote && box.y >= quote.y - 2 && box.y + box.height <= quote.y + quote.height + 2).toBe(true);
      await page.screenshot({ path: info.outputPath(`lineage-comment-located-${width}.png`) });

      expect(errors).toEqual([]);
      expect(shell.unmockedRequests()).toEqual([]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    });
  });
}
