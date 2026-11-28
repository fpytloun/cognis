import { expect, test, type Page } from '@playwright/test';
import { createHash, randomUUID } from 'node:crypto';
import { deliverable, libraryItem } from './fixtures/resource-revisions/data';
import type { ResolvedFeedbackSource } from '../src/lib/feedback/types';
import { installTaskCockpitFixture } from './task-cockpit-fixture';

// Library and chat-fullscreen viewers with intercepted APIs; the real-API conversation
// (scripted agent, live document update) is covered by rich-document-chat.spec.ts.
const id = 'dlv_0123456789abcdef0123456789abcdef';
const greeting = "Hi, I'm the barista. Ask about your beans.";
const suggestion = 'How fresh are my beans?';

const scope = { key: `document-chat:${id}`, kind: 'conversation', conversation_id: 'conv-document-chat' };

/** One Chat v2 timeline message, as the panel's history endpoints return it. */
function v2Message(seq: number, role: 'user' | 'assistant', content: string, clientMessageId?: string) {
  return {
    id: `message:doc-${seq}`, kind: 'message', role, content, message_id: `msg-doc-${seq}`,
    ...(clientMessageId ? { client_message_id: clientMessageId } : {}),
    sort_key: `0000:${String(seq).padStart(15, '0')}:000000:02:000000000`,
    source_refs: [{ store: 'intaris', session_id: 'sess-doc', seq, event_type: `${role}_message` }],
    stable: true, attachments: [], partial: false,
  };
}

async function install(page: Page, declared: boolean, history: ReturnType<typeof v2Message>[] = []) {
  await installTaskCockpitFixture(page);
  const text = 'Coffee inventory contents.';
  const digest = createHash('sha256').update(text).digest('hex');
  const document = {
    ...deliverable(id), lineage_id: id, latest_deliverable_id: id, format: 'rich', content: text,
    rich_payload: { type: 'report', version: 1, title: 'Coffee inventory',
      blocks: [{ type: 'markdown', content: `${text}\n\n${'Beans, roasts and bags on hand. '.repeat(30)}` }],
      actions: { check: { label: 'Check the ledger' } },
      ...(declared ? { chat: { greeting, suggestions: [suggestion, 'Check the ledger'] } } : {}) },
  };
  const source: ResolvedFeedbackSource = {
    source: { kind: 'document', content_ref: id }, context: { kind: 'standalone' },
    subject_id: randomUUID(), source_token: randomUUID(), content_digest: digest,
    availability: 'available', permitted_locator_kinds: ['whole'],
    lineage_id: id, revision: 2, latest_content_ref: id, title: 'Coffee inventory', format: 'rich',
    canonical_text: null,
    capabilities: { read: true, comment: true, dispatch: true, act: true, moderate: false, disclose: false },
  };
  const items: Record<string, unknown>[] = history.map(item => ({ id: item.id, kind: 'message', role: item.role, content: item.content }));
  const timeline = [...history];
  const chatRequests: string[] = [];
  // A long history pages back 20 items at a time; the newest page comes with the snapshot.
  const PAGE = 20;
  const page_ = (end: number) => ({
    items: timeline.slice(Math.max(0, end - PAGE), end),
    has_more_before: end > PAGE, before_cursor: end > PAGE ? `before-${end - PAGE}` : null,
  });
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request(), path = new URL(request.url()).pathname;
    const json = (value: unknown, status = 200) => route.fulfill({ json: value, status });
    if (path === '/api/auth/me') return json({ email: 'owner@cognis.test', name: 'Filip', role: 'user', is_active: true });
    if (path === `/api/v1/library/items/deliverable/${id}`) return json({ ...libraryItem('deliverable', id), format: 'rich' });
    if (path.endsWith('/sharing')) return json({ agents: [], project_id: null, owner_agent_id: null });
    if (path.endsWith('/people')) return json({ kind: 'deliverable', lineage_id: id, items: [] });
    if (path === '/api/v1/library/agents') return json([]);
    if (/\/api\/v1\/(?:library\/)?deliverables\/[^/]+\/content$/.test(path) || path === `/api/v1/deliverables/${id}`) return json(document);
    if (path.endsWith('/revisions')) return json({ revisions: [] });
    if (path.endsWith('/data')) return json({ deliverable_id: id, source_vector: {}, params: {}, options: {},
      invalid_params: [], blocks: {}, evaluated_at: '2026-11-14T00:00:00Z', evaluator_version: 'rich-data-1' });
    if (path.endsWith('/action-runs')) return json({ can_act: true, can_inspect: true, items: [] });
    if (path.endsWith('/sources/resolve')) return json(source);
    if (path.endsWith('/threads') && request.method() === 'GET') return json({ items: [], next_cursor: null });
    if (path.endsWith('/destinations')) return json({ options: [] });
    if (path.includes('/drafts/')) return json({ detail: 'No draft' }, 404);
    if (path === `/api/v1/deliverables/${id}/chat`) {
      chatRequests.push('state');
      return json({ available: true, can_chat: true, agent_name: 'Barista', greeting,
        suggestions: [suggestion, 'Check the ledger'], conversation_id: null, items, pending: false });
    }
    if (path === `/api/v1/deliverables/${id}/chat/snapshot`) {
      chatRequests.push('snapshot');
      return json({ schema_version: 2, projection_version: 'document-chat-e2e', scope,
        timeline: page_(timeline.length), cursor: `cursor-${timeline.length}`, server_time: '2026-11-26T00:00:00Z' });
    }
    if (path === `/api/v1/deliverables/${id}/chat/sync`) {
      const cursor = new URL(request.url()).searchParams.get('cursor');
      // New messages arrive through a snapshot reset, as after compaction.
      const current = `cursor-${timeline.length}`;
      return json({ schema_version: 2, projection_version: 'document-chat-e2e', scope, conversation_id: scope.conversation_id,
        cursor_before: cursor, cursor_after: current, ops: [], runtime: null,
        reset_required: cursor !== current, reset_reason: cursor !== current ? 'history_compacted' : null,
        has_more: false, server_time: '2026-11-26T00:00:00Z' });
    }
    if (path === `/api/v1/deliverables/${id}/chat/timeline`) {
      const before = Number(new URL(request.url()).searchParams.get('before')?.replace('before-', ''));
      chatRequests.push(`backfill:${before}`);
      return json({ schema_version: 2, projection_version: 'document-chat-e2e', scope, ...page_(before),
        server_time: '2026-11-26T00:00:00Z' });
    }
    if (path === `/api/v1/deliverables/${id}/chat/messages`) {
      const body = request.postDataJSON();
      chatRequests.push(`send:${body.content}`);
      const reply = 'Your beans are **fresh**: the newest bag was roasted 9 days ago.';
      items.push({ id: randomUUID(), kind: 'message', role: 'user', content: body.content });
      items.push({ id: randomUUID(), kind: 'message', role: 'assistant', content: reply });
      timeline.push(v2Message(timeline.length + 1, 'user', body.content, body.client_message_id), v2Message(timeline.length + 2, 'assistant', reply));
      return json({ available: true, can_chat: true, agent_name: 'Barista', greeting,
        suggestions: [suggestion], conversation_id: null, items, pending: false });
    }
    return route.fallback();
  });
  return { chatRequests };
}

async function open(page: Page, surface: 'library' | 'chat') {
  // Enter through the authenticated app shell before opening the chat-only fixture.
  await page.goto(`/library/deliverable/${id}`);
  await expect(page.getByTestId('document-toolbar').first()).toBeVisible();
  if (surface === 'chat') {
    // Leaving while the shell still lazy-loads chunks makes WebKit report the cancelled preloads as errors.
    await page.waitForLoadState('networkidle');
    await page.goto(`/chat-deliverable-fixture?api&favorites&ref=${id}`);
    await page.getByRole('button', { name: 'Open fullscreen', exact: true }).click();
    await page.getByTestId('rich-deliverable-full-view').waitFor();
  }
  // A Rich document opens edge to edge from the Library at every width.
  const viewer = page.locator('.rich-full').first();
  await expect(viewer).toContainText('Coffee inventory contents.');
  return viewer;
}

const settle = (page: Page) => page.evaluate(() => new Promise(resolve =>
  requestAnimationFrame(() => requestAnimationFrame(resolve))));

for (const surface of ['library', 'chat'] as const) {
  test(`${surface}: chat opens from the toolbar, sends a suggestion and renders the reply`, async ({ page }, info) => {
    const phone = (page.viewportSize()?.width ?? 1440) < 1024;
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    const { chatRequests } = await install(page, true);
    const viewer = await open(page, surface);
    const toggle = viewer.getByTestId('document-toolbar').getByRole('button', { name: 'Chat about this document' });
    await expect(toggle).toBeVisible();
    await toggle.click();
    const panel = page.getByTestId('document-chat-panel');
    await expect(panel).toContainText(greeting);
    const docked = !phone && surface === 'library';
    // The document sidebar width: 20rem of the app's root font size.
    const sidebarWidth = await page.evaluate(() => 20 * parseFloat(getComputedStyle(document.documentElement).fontSize));
    const sidebar = page.getByTestId('document-sidebar');
    if (docked) {
      // The Chat tab sits next to Details and Comments, and switching never resizes the panel.
      await expect(sidebar.getByRole('tab', { name: 'Chat' })).toHaveAttribute('aria-selected', 'true');
      const widths: number[] = [];
      for (const tab of ['Details', 'Comments', 'Chat']) {
        await sidebar.getByRole('tab', { name: tab }).click();
        await expect(sidebar.getByRole('tab', { name: tab })).toHaveAttribute('aria-selected', 'true');
        await settle(page);
        widths.push((await sidebar.boundingBox())!.width);
      }
      expect(widths).toEqual([sidebarWidth, sidebarWidth, sidebarWidth]);
    } else {
      const float = page.getByTestId('document-chat-float');
      await expect(float).toBeVisible();
      const box = (await float.boundingBox())!;
      const viewport = page.viewportSize()!;
      if (phone) {
        expect(box.width).toBe(viewport.width);
        expect(box.y + box.height).toBeCloseTo(viewport.height, 0);
      } else {
        expect(box.width).toBe(sidebarWidth);
        expect(box.x + box.width).toBeCloseTo(viewport.width, 0);
      }
    }
    await settle(page);
    await page.screenshot({ path: info.outputPath(`chat-${surface}-open.png`) });
    await panel.getByRole('button', { name: suggestion }).click();
    await expect(panel.getByText('fresh', { exact: true })).toHaveJSProperty('tagName', 'STRONG');
    await expect(panel.getByRole('button', { name: suggestion })).toHaveCount(0);
    await panel.getByRole('textbox', { name: 'Message about this document' }).fill('And the darkest roast?');
    await panel.getByRole('button', { name: 'Send message' }).click();
    await expect(panel.getByText('And the darkest roast?')).toBeVisible();
    // The message shows while it is still being sent.
    await expect.poll(() => chatRequests.filter(entry => entry.startsWith('send:'))).toEqual([`send:${suggestion}`, 'send:And the darkest roast?']);
    // The panel renders with the main chat's Chat v2 rows, message component and composer.
    await expect(panel.getByTestId('document-chat-timeline').locator('[data-timeline-row-key]')).toHaveCount(5);
    const own = panel.locator('article[data-message-role="user"]').filter({ hasText: 'And the darkest roast?' });
    await expect(own).toHaveClass(/chat-message-bubble/);
    // The reader's own message is a normal user message, not a participant row.
    await expect(own).not.toHaveAttribute('data-message-origin', 'participant');
    await expect(panel.getByTestId('chat-v2-composer')).toBeVisible();
    await settle(page);
    await page.screenshot({ path: info.outputPath(`chat-${surface}-reply.png`) });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(errors).toEqual([]);
  });

  test(`${surface}: the composer stays put while the document scrolls, and scrollback loads older messages`, async ({ page }, info) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    const history = Array.from({ length: 50 }, (_, index) =>
      v2Message(index + 1, index % 2 ? 'assistant' : 'user', `Bean note ${index + 1}: ${'roast detail '.repeat(index % 5 + 2)}`));
    const { chatRequests } = await install(page, true, history);
    const viewer = await open(page, surface);
    await viewer.getByTestId('document-toolbar').getByRole('button', { name: 'Chat about this document' }).click();
    const panel = page.getByTestId('document-chat-panel');
    await expect(panel.getByText('Bean note 50:', { exact: false })).toBeVisible();
    const composer = panel.getByRole('textbox', { name: 'Message about this document' });
    const inViewport = async () => {
      const box = (await composer.boundingBox())!;
      const viewport = page.viewportSize()!;
      return box.y >= 0 && box.y + box.height <= viewport.height;
    };
    expect(await inViewport()).toBe(true);
    const before = (await composer.boundingBox())!.y;
    // Scroll the document itself: the panel and its composer do not move.
    await page.evaluate(() => {
      for (const element of document.querySelectorAll<HTMLElement>('main, .rich-full, [data-testid="rich-deliverable-full-view"]')) {
        element.scrollTop = element.scrollHeight;
      }
      window.scrollTo(0, document.body.scrollHeight);
    });
    await settle(page);
    expect(await inViewport()).toBe(true);
    expect((await composer.boundingBox())!.y).toBeCloseTo(before, 0);
    // Scrolling the transcript to the top pages back the older history.
    const transcript = panel.getByTestId('document-chat-transcript');
    await expect(panel.getByText('Bean note 30:', { exact: false })).toHaveCount(0);
    await transcript.evaluate(element => { element.scrollTop = 0; element.dispatchEvent(new Event('scroll')); });
    await expect(panel.getByText('Bean note 30:', { exact: false })).toHaveCount(1);
    await transcript.evaluate(element => { element.scrollTop = 0; element.dispatchEvent(new Event('scroll')); });
    await expect(panel.getByText('Bean note 1:', { exact: false })).toHaveCount(1);
    expect(chatRequests.filter(entry => entry.startsWith('backfill:'))).toEqual(['backfill:30', 'backfill:10']);
    expect(await inViewport()).toBe(true);
    await settle(page);
    await page.screenshot({ path: info.outputPath(`chat-${surface}-long.png`) });
    expect(errors).toEqual([]);
  });

  test(`${surface}: no chat entry when the document declares none`, async ({ page }) => {
    const { chatRequests } = await install(page, false);
    const viewer = await open(page, surface);
    await expect(viewer.getByTestId('document-toolbar').getByLabel('More document actions', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Chat about this document' })).toHaveCount(0);
    await expect(page.getByRole('tab', { name: 'Chat' })).toHaveCount(0);
    expect(chatRequests).toEqual([]);
  });
}
