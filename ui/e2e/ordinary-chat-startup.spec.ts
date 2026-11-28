import { expect, test, type APIResponse, type Page, type Route } from '@playwright/test';
import { installTaskCockpitFixture } from './task-cockpit-fixture';

// Static preview cannot stamp the controller's SPA bootstrap nonce. This opt-in
// is fixture-only, not deployment CSP qualification.
test.use({
  serviceWorkers: 'block',
  bypassCSP: process.env.COGNIS_E2E_STATIC_PREVIEW === '1',
});

test('ordinary messages and composer start without opening optional views', async ({ page }, testInfo) => {
  await installTaskCockpitFixture(page);
  await page.route('**/api/auth/me', route => route.fulfill({
    json: { email: 'owner@cognis.test', role: 'user', name: 'Owner' },
  }));
  await page.routeWebSocket('**/api/ws', ws => {
    ws.send(JSON.stringify({ type: 'authenticated' }));
    ws.onMessage(message => {
      if (JSON.parse(String(message)).type === 'ping') ws.send(JSON.stringify({ type: 'pong' }));
    });
  });
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Network.enable');
  await cdp.send('Network.setCacheDisabled', { cacheDisabled: true });
  await cdp.send('Performance.enable');
  await cdp.send('Emulation.setCPUThrottlingRate', { rate: 4 });
  await page.addInitScript(() => {
    const state = window as typeof window & { ordinaryChatPaint?: number };
    let scheduled = false;
    const observer = new MutationObserver(() => {
      if (scheduled || state.ordinaryChatPaint !== undefined) return;
      const input = document.querySelector<HTMLTextAreaElement>('textarea');
      if (!input || input.disabled || !document.querySelector('[data-message-role="assistant"]')) return;
      scheduled = true;
      requestAnimationFrame(() => {
        const visible = [...document.querySelectorAll<HTMLElement>('[data-message-role="assistant"]')]
          .some(node => {
            const rect = node.getBoundingClientRect();
            return Boolean(node.textContent?.trim()) && rect.height > 0 && rect.bottom > 0 && rect.top < innerHeight;
          });
        if (visible && input.isConnected && !input.disabled) {
          state.ordinaryChatPaint = performance.now();
          observer.disconnect();
        } else scheduled = false;
      });
    });
    observer.observe(document, { childList: true, subtree: true, attributes: true });
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/chat/conv-task-chat');
  const composer = page.locator('textarea').first();
  await expect(composer).toBeEditable();
  await expect(page.getByText(/Release evidence answer 6:/)).toBeVisible();
  await expect.poll(() => page.evaluate(() =>
    (window as typeof window & { ordinaryChatPaint?: number }).ordinaryChatPaint
  )).toBeGreaterThan(0);
  await expect(page.getByTestId('rich-deliverable')).toHaveCount(0);

  const browserMetrics = await cdp.send('Performance.getMetrics');
  const metrics = {
    ...await page.evaluate(() => {
      const resources = performance.getEntriesByType('resource') as PerformanceResourceTiming[];
      return {
        firstOrdinaryFrameMs: (window as typeof window & { ordinaryChatPaint?: number }).ordinaryChatPaint,
        jsEncodedBytes: resources.filter(item => /\.js(?:\?|$)/.test(item.name))
          .reduce((sum, item) => sum + item.encodedBodySize, 0),
        cssEncodedBytes: resources.filter(item => /\.css(?:\?|$)/.test(item.name))
          .reduce((sum, item) => sum + item.encodedBodySize, 0),
      };
    }),
    ...Object.fromEntries(browserMetrics.metrics.filter(item =>
      ['ScriptDuration', 'LayoutDuration', 'RecalcStyleDuration', 'TaskDuration'].includes(item.name)
    ).map(item => [item.name, item.value])),
  };
  console.log(`ordinary-chat-startup ${JSON.stringify(metrics)}`);
  await testInfo.attach('ordinary-chat-startup', {
    body: JSON.stringify(metrics, null, 2), contentType: 'application/json',
  });
  await page.route(/\.js(?:\?|$)/, route => route.abort());
  await composer.fill('Ordinary chat stays responsive');
  await expect(composer).toHaveValue('Ordinary chat stays responsive');
});

/**
 * Route the app chunk that holds the inspector panels to `handle`; every other chunk passes.
 * App chunks carry only a content hash in their name, so the chunk is found by its content.
 */
async function routeInspectorPanelChunk(page: Page, handle: (route: Route, response: APIResponse) => Promise<void>) {
  await page.route(/\/_app\/immutable\/chunks\/[^/]+\.js(?:\?|$)/, async route => {
    const response = await route.fetch();
    if ((await response.text()).includes('Usage requires a verified online sign-in.')) await handle(route, response);
    else await route.fulfill({ response });
  });
}

// Chunk routes still in flight when a test ends must not fail it.
test.afterEach(async ({ page }) => { await page.unrouteAll({ behavior: 'ignoreErrors' }); });

test('a missing chunk reloads once and preserves unsent composer text', async ({ page }) => {
  await installTaskCockpitFixture(page);
  await page.route('**/api/auth/me', route => route.fulfill({
    json: { email: 'owner@cognis.test', role: 'user', name: 'Owner' },
  }));
  await page.routeWebSocket('**/api/ws', ws => ws.send(JSON.stringify({ type: 'authenticated' })));
  const absent = '/_app/immutable/chunks/missing-recovery-test.js';
  await page.route(url => url.pathname === absent, route => route.fulfill({ status: 404 }));
  await page.goto('/chat/conv-task-chat');
  const draft = 'Retain this unsent draft on the new build.';
  const composer = page.locator('textarea').first();
  await composer.fill(draft);

  const reloaded = page.waitForEvent('framenavigated', { predicate: frame => frame === page.mainFrame() });
  const failed = page.waitForResponse(response => new URL(response.url()).pathname === absent);
  await page.evaluate(url => { void import(url); }, absent);
  expect((await failed).status()).toBe(404);
  await reloaded;
  await expect(composer).toHaveValue(draft);
  await expect(page.getByRole('heading', { name: 'Reload Cognis' })).toHaveCount(0);

  // The next failure happens after app startup has succeeded. Startup must
  // not clear the guard or this second event would reload again.
  await page.evaluate(() => {
    Date.now = () => performance.timeOrigin + 120_000;
    const setItem = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (this === localStorage && key.includes('cognis-chat-draft:')) {
        throw new DOMException('Test storage unavailable', 'QuotaExceededError');
      }
      setItem.call(this, key, value);
    };
    window.addEventListener('test-restore-draft-storage', () => {
      Storage.prototype.setItem = setItem;
    }, { once: true });
  });
  const unsaved = `${draft} Storage is temporarily unavailable.`;
  await composer.fill(unsaved);
  await page.evaluate(() => {
    window.dispatchEvent(new Event('vite:preloadError', { cancelable: true }));
  });
  await expect(page.getByRole('heading', { name: 'Reload Cognis' })).toBeVisible();
  await page.getByRole('button', { name: 'Reload app' }).click();
  await expect(page.getByText('Could not save the draft.', { exact: false })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Return to chat' })).toBeEnabled();
  await expect(composer).toHaveValue(unsaved);
  await page.evaluate(() => window.dispatchEvent(new Event('test-restore-draft-storage')));
  await Promise.all([
    page.waitForEvent('framenavigated', { predicate: frame => frame === page.mainFrame() }),
    page.getByRole('button', { name: 'Reload app' }).click(),
  ]);
  await expect(composer).toHaveValue(unsaved);

  // Canceling an explicit reload must return control to the existing page.
  await composer.click();
  await page.evaluate(() => {
    window.addEventListener('beforeunload', (event) => {
      event.preventDefault();
      event.returnValue = true;
    }, { once: true });
    window.dispatchEvent(new Event('vite:preloadError', { cancelable: true }));
  });
  const dialog = page.waitForEvent('dialog');
  const reload = page.getByRole('button', { name: 'Reload app' }).click();
  await (await dialog).dismiss();
  await reload;
  await expect(page.getByText('Reload did not complete.', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: 'Return to chat' }).click();
  await expect(composer).toHaveValue(unsaved);

  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  let requested!: () => void;
  const requestedReload = new Promise<void>(resolve => { requested = resolve; });
  const url = page.url();
  await page.route(url, async route => {
    requested();
    await held;
    await route.continue().catch(() => {});
  }, { times: 1 });
  const stopped = page.waitForEvent('requestfailed', {
    predicate: request => request.isNavigationRequest() && request.url() === url,
  });
  try {
    await page.evaluate(() => window.dispatchEvent(new Event('vite:preloadError', { cancelable: true })));
    await page.getByRole('button', { name: 'Reload app' }).click();
    await requestedReload;
    await stopped;
    await page.getByRole('button', { name: 'Return to chat' }).click();
    await expect(composer).toHaveValue(unsaved);
  } finally {
    release();
  }
});

type RestoreRecord = { pendingPanels: string[]; drawerShown: boolean; drawerLost: boolean };

/** Chat with an inspector saved open on `tab`, recording what each DOM change showed. */
async function openRestoredChat(
  page: Page, tab: 'usage' | 'session', panelChunk?: (route: Route, response: APIResponse) => Promise<void>,
) {
  await installTaskCockpitFixture(page);
  await page.route('**/api/auth/me', route => route.fulfill({
    json: { email: 'owner@cognis.test', role: 'user', name: 'Owner' },
  }));
  await page.routeWebSocket('**/api/ws', ws => {
    ws.send(JSON.stringify({ type: 'authenticated' }));
    ws.onMessage(message => {
      if (JSON.parse(String(message)).type === 'ping') ws.send(JSON.stringify({ type: 'pong' }));
    });
  });
  await page.route('**/api/v1/usage/session-summaries', async route => {
    const body = route.request().postDataJSON() as { inclusion: string; items: Array<{ kind: string; id: string }> };
    await route.fulfill({ json: {
      items: [{ selector: body.items[0], inclusion: body.inclusion, available: false }],
      meta: { availability: { resolution: 'unavailable' } },
    } });
  });
  // A fresh browser context starts with a cold cache.
  // Intercepting chunks slows every one of them, so only the tests that alter the panel chunk do.
  if (panelChunk) await routeInspectorPanelChunk(page, panelChunk);
  await page.addInitScript((restored) => {
    localStorage.setItem('cognis.conversationInfo.v2', JSON.stringify({ open: true, tab: restored }));
    const record: RestoreRecord = { pendingPanels: [], drawerShown: false, drawerLost: false };
    (window as typeof window & { restoreRecord?: RestoreRecord }).restoreRecord = record;
    new MutationObserver(() => {
      for (const node of document.querySelectorAll('[data-testid$="-panel-pending"]')) {
        record.pendingPanels.push(node.getAttribute('data-testid')!);
      }
      const drawer = Boolean(document.getElementById('conversation-info-drawer'));
      if (drawer) record.drawerShown = true;
      else if (record.drawerShown) record.drawerLost = true;
    }).observe(document, { childList: true, subtree: true });
  }, tab);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/chat/conv-task-chat');
  await expect(page.getByRole('tab', { name: tab === 'usage' ? 'Usage' : 'Session', exact: true }))
    .toHaveAttribute('aria-selected', 'true');
}

async function restoreRecord(page: Page): Promise<RestoreRecord> {
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  return page.evaluate(() => (window as typeof window & { restoreRecord?: RestoreRecord }).restoreRecord!);
}

async function expectPanel(page: Page, tab: 'usage' | 'session') {
  if (tab === 'session') await expect(page.getByTestId('session-details-diagnostics')).toBeVisible();
  else await expect(page.getByText('Accounting is unavailable for this selection or its lineage.')).toBeVisible();
}

for (const tab of ['usage', 'session'] as const) {
  test(`an inspector restored open on ${tab} opens with its panel`, async ({ page }) => {
    await openRestoredChat(page, tab);
    await expectPanel(page, tab);
    expect(await restoreRecord(page)).toEqual({ pendingPanels: [], drawerShown: true, drawerLost: false });
  });

  test(`a late ${tab} panel keeps the restored chat layout`, async ({ page }) => {
    let release = () => {};
    const released = new Promise<void>(resolve => { release = resolve; });
    let requested = false;
    await openRestoredChat(page, tab, async (route, response) => {
      requested = true;
      await released;
      await route.fulfill({ response });
    });
    // The conversation and its restored inspector are in place while the chunk is held.
    await expect(page.getByText(/Release evidence answer 6:/)).toBeVisible();
    expect(requested).toBe(true);
    const composer = page.locator('textarea').first();
    const before = await composer.boundingBox();
    release();
    await expectPanel(page, tab);
    expect(await composer.boundingBox()).toEqual(before);
    expect((await restoreRecord(page)).drawerLost).toBe(false);
  });
}

test('a restored inspector whose panels fail to load shows its error, not the reload screen', async ({ page }) => {
  await openRestoredChat(page, 'usage', route => route.abort());
  await expect(page.getByText('Could not load usage. Close and reopen the inspector to try again.')).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Reload Cognis' })).toHaveCount(0);
  expect((await restoreRecord(page)).drawerLost).toBe(false);
});

test('a failed early fetch of the inspector panels leaves the chat usable', async ({ page }) => {
  await installTaskCockpitFixture(page);
  await page.route('**/api/auth/me', route => route.fulfill({
    json: { email: 'owner@cognis.test', role: 'user', name: 'Owner' },
  }));
  await page.routeWebSocket('**/api/ws', ws => {
    ws.send(JSON.stringify({ type: 'authenticated' }));
    ws.onMessage(message => {
      if (JSON.parse(String(message)).type === 'ping') ws.send(JSON.stringify({ type: 'pong' }));
    });
  });
  await page.route('**/api/v1/usage/session-summaries', async route => {
    const body = route.request().postDataJSON() as { inclusion: string; items: Array<{ kind: string; id: string }> };
    await route.fulfill({ json: {
      items: [{ selector: body.items[0], inclusion: body.inclusion, available: false }],
      meta: { availability: { resolution: 'unavailable' } },
    } });
  });
  // The chunk fails until the user acts, like a network blip; the browser may keep the failure.
  let panelChunk = 0;
  let networkDown = true;
  await routeInspectorPanelChunk(page, async (route, response) => {
    panelChunk += 1;
    if (networkDown) await route.abort();
    else await route.fulfill({ response });
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/chat/conv-task-chat');
  const composer = page.locator('textarea').first();
  await expect(composer).toBeVisible();
  // The inspector was never opened; only the idle prefetch asked for the chunk.
  await expect.poll(() => panelChunk, { timeout: 15_000 }).toBeGreaterThan(0);
  await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 500)));
  await expect(page.getByRole('heading', { name: 'Reload Cognis' })).toHaveCount(0);
  await composer.fill('Still here');
  await expect(composer).toHaveValue('Still here');
  // Opening Usage afterwards shows the panel or its own load error, never the reload screen.
  networkDown = false;
  await page.getByTestId('chat-header-info').click();
  await page.getByRole('tab', { name: 'Usage', exact: true }).click();
  await expect(page.getByText(/Accounting is unavailable for this selection|Could not load usage\./)).toBeVisible();
  await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 500)));
  await expect(page.getByRole('heading', { name: 'Reload Cognis' })).toHaveCount(0);
  await expect(composer).toHaveValue('Still here');
});
