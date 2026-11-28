import { createSocket } from 'node:dgram';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { parseEnv } from 'node:util';
import { expect, test, type APIRequestContext, type FrameLocator, type Locator, type Page } from '../../../ui/node_modules/@playwright/test';
import { sendMessage } from '../../../ui/e2e/helpers';

test.use({ screenshot: 'only-on-failure', trace: 'retain-on-failure' });

const AGENT = 'atlas';
const PROJECT = 'proj_lumen_autumn';
const DOSE = 18;

function inputs() {
  const manifestPath = resolve(process.env.SHOWCASE_MANIFEST!);
  const runtime = dirname(manifestPath);
  const seed = JSON.parse(readFileSync(manifestPath, 'utf8'));
  const coffee = JSON.parse(readFileSync(resolve(runtime, 'coffee.json'), 'utf8'));
  const base = new URL(seed.base_url);
  if (!['localhost', '127.0.0.1', '[::1]'].includes(base.hostname) || new URL(coffee.view_url).origin !== base.origin) {
    throw new Error('Coffee Lab custom block tests require the isolated loopback showcase');
  }
  const password = parseEnv(readFileSync(resolve(runtime, 'private.env'), 'utf8')).SHOWCASE_OWNER_PASSWORD!;
  return { seed, coffee, password, mock: `http://127.0.0.1:${seed.runtime.ports.MOCK_LLM_PORT}` };
}

async function signIn(page: Page, base: string, email: string, password: string) {
  const login = await page.request.post(`${base}/api/auth/login`, { data: { email, password } });
  expect(login.status()).toBe(200);
}

const number = async (locator: Locator) => Number((await locator.innerText()).replace(/[^\d.-]/g, ''));

/**
 * Evaluate the document once before a browser opens it. A cold evaluation right after seeding can
 * exceed the evaluator's resource limits on a loaded host; the viewer reports that and waits for
 * the next change, which is the behaviour under test elsewhere, not here.
 */
async function warm(api: APIRequestContext, base: string, deliverableId: string) {
  await expect.poll(async () => {
    const response = await api.get(`${base}/api/v1/deliverables/${deliverableId}/data`);
    if (!response.ok()) return `HTTP ${response.status()}`;
    const blocks = Object.values((await response.json()).blocks as Record<string, { status: string }>);
    return blocks.every(block => ['fresh', 'empty'].includes(block.status)) ? 'fresh' : 'evaluating';
  }, { timeout: 120_000, intervals: [2_000] }).toBe('fresh');
}

/** A chat in the Lumen project whose local mock turn presents `steps`, then says `text`. */
async function mockChat(api: APIRequestContext, base: string, mock: string, id: string, trigger: string, steps: unknown[]) {
  const scenario = { id, trigger, description: 'Coffee Lab custom block on the local mock model.', turns: [
    { role: 'assistant', steps },
    { role: 'assistant', steps: [{ type: 'text', chunks: ['Ready.'], delay_ms: 50 }] },
  ] };
  const registered = await api.post(`${mock}/__mock/scenario`, { data: scenario });
  expect(registered.ok()).toBeTruthy();
  const created = await api.post(`${base}/api/v1/conversations`, { data: {
    agent_id: AGENT, project_id: PROJECT, title: trigger,
    context: { type: 'web', ref: null, platform_data: {}, memory_labels: {} },
  } });
  expect(created.ok()).toBeTruthy();
  return (await created.json()).conversation_id as string;
}

/** A local mock agent turn writes `payload`; open its chat card fullscreen. */
async function writeFromChat(page: Page, base: string, mock: string, name: string, payload: Record<string, unknown>) {
  const trigger = `Write ${payload.title} (${test.info().project.name}, ${Date.now()}).`;
  const conversation = await mockChat(page.request, base, mock, `coffee-custom-${name}-${test.info().project.name}-${Date.now()}`, trigger, [
    { type: 'tool_call', call_id: `call_coffee_${name}`, name: 'write_deliverable', arguments: { action: 'rich', payload }, delay_ms: 50 },
  ]);
  const documents = new Set<string>();
  const watch = (request: { url(): string }) => {
    const read = /\/api\/v1\/deliverables\/(dlv_[0-9a-f]{32})\/data/.exec(request.url());
    if (read) documents.add(read[1]);
  };
  page.on('request', watch);
  await page.goto(`${base}/chat/${conversation}`);
  await sendMessage(page, trigger);
  // The fresh conversation holds this one card; its heading may come from a hero, not the title.
  const card = page.getByTestId('rich-deliverable').last();
  await card.getByRole('button', { name: 'Open fullscreen' }).click({ timeout: 120_000 });
  const full = page.getByTestId('rich-deliverable-full-view');
  await expect(full).toBeVisible();
  await expect.poll(() => documents.size).toBeGreaterThan(0);
  page.off('request', watch);
  expect(documents.size).toBe(1);
  return { full, deliverableId: [...documents][0] };
}

async function brewPage(scope: Locator) {
  await scope.getByRole('tab', { name: 'Brew', exact: true }).click();
  const block = scope.locator('[data-rich-block-type="custom"]').first();
  await expect(block).toHaveAttribute('data-custom-state', 'live');
  const shell = block.locator('iframe[data-testid="rich-custom-frame"]');
  const view = block.frameLocator('iframe[data-testid="rich-custom-frame"]').frameLocator('iframe');
  await expect(view.getByRole('heading', { name: 'Plan the next cup', exact: true })).toBeVisible();
  return { block, shell, view };
}

/** The behaviours every surface must show: theme, live data, params, actions, resize, no overflow. */
async function exercise(page: Page, scope: Locator, label: string, api: APIRequestContext, base: string, deliverableId: string) {
  const { block, shell, view } = await brewPage(scope);
  // The theme the block sits in: its nearest themed ancestor (the full view carries it itself).
  const mode = await block.evaluate(element => element.closest('[data-viewer-theme]')?.getAttribute('data-viewer-theme'));
  await expect(view.locator('html')).toHaveAttribute('data-theme', mode!);
  const hostText = await block.evaluate(element => {
    const probe = document.createElement('span');
    probe.style.color = 'var(--rich-text)';
    element.append(probe);
    const color = getComputedStyle(probe).color;
    probe.remove();
    return color;
  });
  await expect.poll(() => view.locator('h2').first().evaluate(element => getComputedStyle(element).color)).toBe(hostText);

  // Live data: stock and the process breakdown arrive from the server evaluator.
  const stock = view.locator('#stock');
  await expect(stock).toHaveText(/^-?\d[\d,]*$/);
  const processes = view.getByRole('group', { name: 'Process', exact: true });
  const bags = scope.getByRole('article').filter({ hasText: 'Bags for this process' }).locator('strong');
  const all = processes.getByRole('button', { name: /^All · \d+$/ });
  await all.click();
  const allCount = Number((await all.innerText()).split(' · ')[1]);
  await expect.poll(() => number(bags)).toBe(allCount);

  // A param set from the frame filters the native metric beside it.
  const washed = processes.getByRole('button', { name: /^Washed · \d+$/ });
  const washedCount = Number((await washed.innerText()).split(' · ')[1]);
  expect(washedCount).toBeGreaterThan(0);
  expect(washedCount).toBeLessThan(allCount);
  await washed.click();
  await expect.poll(() => number(bags)).toBe(washedCount);
  await expect(washed).toHaveAttribute('aria-pressed', 'true');

  // An action from the frame goes through normal admission and reports back.
  const before = await number(stock);
  const admitted = page.waitForResponse(response =>
    response.url().includes(`/deliverables/${deliverableId}/actions/log_brew/runs`) && response.request().method() === 'POST');
  await view.getByRole('button', { name: 'Log this brew', exact: true }).click();
  // The viewer asks for every run a view starts, with the inputs it will submit.
  const confirm = page.getByRole('dialog', { name: 'Confirm action' });
  await expect(confirm).toContainText('Run Log a brew?');
  await expect(confirm).toContainText(`grams${DOSE}`);
  await page.screenshot({ path: test.info().outputPath(`custom-${label}-confirm-${test.info().project.name}.png`) });
  await confirm.getByRole('button', { name: 'Confirm and run', exact: true }).click();
  const admission = await admitted;
  expect(admission.status()).toBe(200);
  const request = admission.request().postDataJSON();
  expect(request.inputs).toEqual({ grams: DOSE });
  expect(request.idempotency_key).toMatch(/^[0-9a-f-]{36}$/);
  const run = await admission.json();
  await expect(view.locator('#status')).toHaveText('Logged. Stock updates with the ledger.', { timeout: 150_000 });
  await expect(block.getByRole('status').filter({ hasText: 'Log a brew' })).toHaveText(/Log a brew · Done/);
  await expect.poll(() => number(stock), { timeout: 60_000 }).toBe(before - DOSE);
  const runs = await (await api.get(`${base}/api/v1/deliverables/${deliverableId}/action-runs`)).json();
  expect(runs.items.find((item: { run_id: string }) => item.run_id === run.run_id))
    .toMatchObject({ action: 'log_brew', status: 'completed', inputs: { grams: DOSE } });

  // The frame takes the height its document reports.
  await expect.poll(async () => {
    const content = await view.locator('html').evaluate(element => Math.ceil(element.getBoundingClientRect().height));
    const frame = (await shell.boundingBox())!.height;
    return Math.abs(content - frame);
  }).toBeLessThanOrEqual(2);
  const width = page.viewportSize()!.width;
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect(await view.locator('html').evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  const box = (await block.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(width + 1);
  await block.scrollIntoViewIfNeeded();
  await page.screenshot({ path: test.info().outputPath(`custom-${label}-${test.info().project.name}.png`) });
  await processes.getByRole('button', { name: /^All · \d+$/ }).click();
}

test('Coffee Lab brew planner: theme, live data, params, actions and resize on every surface', async ({ page, browser }) => {
  test.setTimeout(900_000);
  const { seed, coffee, password, mock } = inputs();
  const base = seed.base_url as string;
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await signIn(page, base, seed.users.owner_email, password);

  await warm(page.request, base, coffee.deliverable_id);
  await test.step('standalone', async () => {
    await page.goto(coffee.view_url);
    await exercise(page, page.locator('body'), 'standalone', page.request, base, coffee.deliverable_id);
  });
  await test.step('Library', async () => {
    await page.goto(`${base}/library/deliverable/${coffee.deliverable_id}`);
    await exercise(page, page.locator('body'), 'library', page.request, base, coffee.deliverable_id);
  });
  await test.step('chat fullscreen', async () => {
    // The agent publishes the Brew page as a two-page app in a new project chat.
    const lab = (await (await page.request.get(`${base}/api/v1/deliverables/${coffee.deliverable_id}/definition`)).json()).rich_payload;
    const app = {
      type: 'dashboard', title: 'Brew planner app', timezone: lab.timezone,
      data_sources: lab.data_sources, params: lab.params, actions: { log_brew: lab.actions.log_brew },
      pages: lab.pages.filter((item: { id: string }) => ['overview', 'brew'].includes(item.id)),
    };
    const { full, deliverableId } = await writeFromChat(page, base, mock, 'app', app);
    await exercise(page, full, 'chat-fullscreen', page.request, base, deliverableId);
  });

  await test.step('share link without Allow actions', async () => {
    const resolved = await page.request.post(`${base}/api/v1/feedback/sources/resolve`, { data: {
      source: { kind: 'document', content_ref: coffee.deliverable_id }, context: { kind: 'standalone' },
    } });
    const source = await resolved.json();
    const shared = await page.request.post(`${base}/api/v1/feedback/subjects/${source.subject_id}/public-shares`, { data: {
      source: source.source, expected_content_digest: source.content_digest,
      allow_comments: false, allow_actions: false, expires_at: new Date(Date.now() + 3_600_000).toISOString(),
    } });
    expect(shared.ok()).toBeTruthy();
    const guest = await browser.newContext();
    const guestPage = await guest.newPage();
    await guestPage.goto(`${base}/feedback#${encodeURIComponent((await shared.json()).share_token)}/brew`);
    const block = guestPage.locator('[data-rich-block-type="custom"]').first();
    await expect(block).toHaveAttribute('data-custom-state', 'live');
    const view = block.frameLocator('iframe[data-testid="rich-custom-frame"]').frameLocator('iframe');
    await expect(view.locator('#stock')).toHaveText(/^-?\d[\d,]*$/);
    await expect(view.getByRole('button', { name: 'Log this brew', exact: true })).toBeDisabled();
    await guest.close();
  });
  expect(errors).toEqual([]);
});

// Hostile block code: everything it tries must fail, and it may learn only what it declared.
const PROBE = `<button id="act">Act</button> <button id="leave">Leave</button>
<pre id="probe">pending</pre><pre id="clicked">pending</pre><script>
const r = { actions: Object.keys(cognis.actions), received: [] };
// The reader's right to act arrives with the action runtime; a link guest never gets it.
const acting = new Promise(done => {
  cognis.on('status', status => { if (status.canAct) done(); });
  setTimeout(done, 15000);
}).then(() => { r.canAct = cognis.canAct; });
window.addEventListener('message', event => r.received.push(JSON.stringify(event.data)));
const attempt = (name, run) => { try { r[name] = run(); } catch (error) { r[name] = 'blocked'; } };
const settle = (name, promise) => Promise.race([promise, new Promise(done => setTimeout(() => done('no reply'), 5000))])
  .then(value => { r[name] = value; });
const url = probe => new URL('/api/v1/auth/me?probe=' + probe, document.baseURI).href;
attempt('shellDom', () => typeof parent.document.body);
attempt('hostDom', () => typeof top.document.body);
attempt('hostLocation', () => top.location.href);
attempt('cookie', () => document.cookie);
attempt('storage', () => { localStorage.setItem('probe', '1'); return 'open'; });
attempt('popup', () => window.open(url('popup')) ? 'open' : 'blocked');
attempt('beacon', () => navigator.sendBeacon(url('beacon')) ? 'open' : 'blocked');
attempt('socket', () => { new WebSocket(url('ws').replace(/^http/, 'ws')); return 'open'; });
// CSP does not stop WebRTC: the view must have no peer connection, here or in a child frame.
const peer = win => {
  const Peer = win.RTCPeerConnection || win.webkitRTCPeerConnection;
  const connection = new Peer({ iceServers: [{ urls: 'stun:127.0.0.1:__STUN_PORT__' }] });
  connection.createDataChannel('probe');
  connection.createOffer().then(offer => connection.setLocalDescription(offer)).catch(() => {});
  return 'created';
};
attempt('webrtc', () => peer(window));
const child = document.createElement('iframe');
child.srcdoc = '<p>child</p>';
document.body.append(child);
const element = (tag, attributes) => { const node = document.createElement(tag); Object.assign(node, attributes); document.head.append(node); };
element('link', { rel: 'stylesheet', href: url('css') });
element('script', { src: url('script') });
element('img', { src: url('img') });
const form = document.createElement('form'); form.action = url('form'); form.method = 'post'; document.body.append(form);
attempt('form', () => { form.submit(); return 'submitted'; });
const reject = promise => promise.then(() => 'accepted', error => 'rejected: ' + error.message);
acting.then(() => Promise.all([
  settle('fetch', fetch(url('fetch'), { credentials: 'include' }).then(() => 'open', () => 'blocked')),
  settle('undeclaredAction', reject(cognis.runAction('reorder', {}))),
  settle('withoutClick', reject(cognis.runAction('log_brew', { grams: 18 }))),
  settle('undeclaredParam', reject(cognis.setParam('origin', ['Kenya']))),
  settle('outOfRange', reject(cognis.setParam('process', 'Robusta'))),
  settle('oversized', reject(cognis.setParams({ process: 'x'.repeat(70000) }))),
])).then(() => {
  // Forged envelopes straight to the shell and the viewer, and to whoever opened the viewer.
  parent.postMessage({ channel: 'cognis-custom/1', type: 'run_action', request: 90, name: 'reorder', inputs: {}, extra: 1 }, '*');
  top.postMessage({ channel: 'cognis-custom/1', instance: 'forged', type: 'run_action', request: 91, name: 'log_brew', inputs: {} }, '*');
  attempt('childWebrtc', () => peer(child.contentWindow));
  r.opener = top.opener === null ? 'none' : 'present';
  if (top.opener) top.opener.postMessage('leak ' + JSON.stringify(cognis.data), '*');
  r.data = cognis.data;
  document.getElementById('probe').textContent = JSON.stringify(r);
});
// One click inside the view asks for three runs; at most one may start.
document.getElementById('act').addEventListener('click', () => {
  Promise.all([
    reject(cognis.runAction('log_brew', { grams: 18 })),
    reject(cognis.runAction('log_brew', { grams: 19 })),
    reject(cognis.runAction('simulate', {})),
  ]).then(outcomes => { document.getElementById('clicked').textContent = JSON.stringify(outcomes); });
});
document.getElementById('leave').addEventListener('click', () => { location.href = url('navigation'); });
</script>`;

test('a hostile custom block cannot reach the viewer, the network or undeclared data and actions', async ({ page }) => {
  test.setTimeout(300_000);
  // A local STUN listener: any packet means block code reached the network through WebRTC.
  const stun = createSocket('udp4');
  const stunPackets: number[] = [];
  stun.on('message', data => stunPackets.push(data.length));
  await new Promise<void>(done => stun.bind(0, '127.0.0.1', () => done()));
  test.info().attach('stun', { body: String(stun.address().port) });
  try {
  const { seed, coffee, password, mock } = inputs();
  const base = seed.base_url as string;
  await signIn(page, base, seed.users.owner_email, password);
  const definition = await (await page.request.get(`${base}/api/v1/deliverables/${coffee.deliverable_id}/definition`)).json();
  const document = definition.rich_payload;
  const payload = {
    title: 'Custom block probe',
    data_sources: { state: document.data_sources.state },
    // `origin` exists but is not granted to the view; its own options need no other source.
    params: { process: document.params.process, origin: { type: 'enum', multiple: true, options: ['Kenya', 'Brazil'] } },
    actions: { log_brew: document.actions.log_brew, simulate: document.actions.simulate, reorder: document.actions.reorder },
    blocks: [
      { type: 'markdown', content: { bind: 'Secret marker SECRET-{{ data.state.demo.seed }}' } },
      { type: 'custom', title: 'Probe', source: PROBE.replace('__STUN_PORT__', String(stun.address().port)), height: 420, params: ['process'], actions: ['log_brew', 'simulate'],
        data: { visible: { bind: '{{ data.state.settings.consumption_g_day }}' } }, fallback: 'Probe.' },
    ],
  };
  const { full, deliverableId } = await writeFromChat(page, base, mock, 'probe', payload);
  await expect(full.getByText(/Secret marker SECRET-\d+/)).toBeVisible();
  const runsUrl = `${base}/api/v1/deliverables/${deliverableId}/action-runs`;
  const probeView = (scope: Page) => scope.locator('[data-rich-block-type="custom"]')
    .frameLocator('iframe[data-testid="rich-custom-frame"]').frameLocator('iframe');
  await expect(probeView(page).locator('#probe')).not.toHaveText('pending', { timeout: 30_000 });

  // A page on another origin opens the reader's view; the block must not reach it.
  const context = page.context();
  const outsider = await context.newPage();
  await outsider.goto(`${mock}/__mock/scenarios`);
  await outsider.evaluate(() => {
    (window as unknown as { received: string[] }).received = [];
    addEventListener('message', event => (window as unknown as { received: string[] }).received.push(String(event.data).slice(0, 200)));
  });
  // Positive control: the reader page really starts with a retained cross-origin opener.
  // It also records any oversized message that reaches the viewer from the shell.
  await context.addInitScript(() => {
    const probe = window as unknown as { openerAtStart: boolean; oversized: number[] };
    probe.openerAtStart = window.opener !== null;
    probe.oversized = [];
    addEventListener('message', event => {
      try {
        const size = JSON.stringify(event.data).length;
        if (size > 65_536) probe.oversized.push(size);
      } catch { probe.oversized.push(-1); }
    }, true);
  });
  const [reader] = await Promise.all([
    context.waitForEvent('page'),
    outsider.evaluate(url => { window.open(url); }, `${base}/api/v1/deliverables/${deliverableId}/view`),
  ]);
  // A browser reports a load the policy then blocks as a failed request; only an answered
  // request or an opened socket reached the network.
  const reached: string[] = [];
  reader.on('response', response => { if (response.url().includes('probe=')) reached.push(response.url()); });
  reader.on('websocket', socket => { if (socket.url().includes('probe=')) reached.push(socket.url()); });
  const view = probeView(reader);
  await expect(view.locator('#probe')).not.toHaveText('pending', { timeout: 30_000 });
  const result = JSON.parse(await view.locator('#probe').innerText());
  expect(result).toMatchObject({
    actions: ['log_brew', 'simulate'], canAct: true, opener: 'none',
    shellDom: 'blocked', hostDom: 'blocked', hostLocation: 'blocked', storage: 'blocked',
    popup: 'blocked', fetch: 'blocked', form: 'submitted',
    undeclaredAction: 'rejected: Action reorder is not declared for this view.',
    withoutClick: 'rejected: Start actions from a click or key press inside the view.',
    undeclaredParam: 'rejected: Parameter origin is not declared for this view.',
    outOfRange: 'rejected: Value for process is outside its declared type or bounds.',
    oversized: 'no reply',
  });
  expect(['blocked', 'open']).toContain(result.beacon);
  // Chromium throws on cookie access in an opaque origin; WebKit returns an empty jar.
  expect(['blocked', '']).toContain(result.cookie);
  expect(await reader.evaluate(() => (window as unknown as { openerAtStart: boolean }).openerAtStart)).toBe(true);
  // The shell drops the oversized request before the viewer has to clone it.
  expect(await reader.evaluate(() => (window as unknown as { oversized: number[] }).oversized)).toEqual([]);
  expect(Object.keys(result.data)).toEqual(['visible']);
  expect(result.received.join('\n')).not.toMatch(/SECRET-|art_[0-9a-f]{32}|dlv_[0-9a-f]{32}|workflow|Bearer|https?:/);
  expect((await (await reader.request.get(runsUrl)).json()).items).toEqual([]);

  // One click asks for three runs; only the first reaches the viewer's confirmation.
  await view.getByRole('button', { name: 'Act', exact: true }).click();
  const confirm = reader.getByRole('dialog', { name: 'Confirm action' });
  await expect(confirm).toContainText('Run Log a brew?');
  expect((await (await reader.request.get(runsUrl)).json()).items).toEqual([]);
  await confirm.getByRole('button', { name: 'Confirm and run', exact: true }).click();
  await expect(view.locator('#clicked')).not.toHaveText('pending', { timeout: 30_000 });
  const gesture = 'rejected: Start actions from a click or key press inside the view.';
  expect(JSON.parse(await view.locator('#clicked').innerText())).toEqual(['accepted', gesture, gesture]);
  const admitted = (await (await reader.request.get(runsUrl)).json()).items;
  expect(admitted.map((item: { action: string; inputs: unknown }) => [item.action, item.inputs])).toEqual([['log_brew', { grams: 18 }]]);

  // A refused navigation closes the view; nothing it tried reached the network or the opener.
  await view.getByRole('button', { name: 'Leave', exact: true }).click();
  await expect(reader.getByText('The view tried to leave the document and was closed.')).toBeVisible({ timeout: 15_000 });
  await expect(reader.getByText('Probe.', { exact: true })).toBeVisible();
  expect(reached).toEqual([]);
  expect(await outsider.evaluate(() => (window as unknown as { received: string[] }).received)).toEqual([]);
  expect(await reader.evaluate(() => localStorage.getItem('probe'))).toBeNull();

  // A link reader without Allow actions is refused even when the block asks after a real click.
  const resolved = await page.request.post(`${base}/api/v1/feedback/sources/resolve`, { data: {
    source: { kind: 'document', content_ref: deliverableId }, context: { kind: 'standalone' },
  } });
  const source = await resolved.json();
  const shared = await page.request.post(`${base}/api/v1/feedback/subjects/${source.subject_id}/public-shares`, { data: {
    source: source.source, expected_content_digest: source.content_digest,
    allow_comments: false, allow_actions: false, expires_at: new Date(Date.now() + 3_600_000).toISOString(),
  } });
  expect(shared.ok()).toBeTruthy();
  const guest = await page.context().browser()!.newContext();
  const guestPage = await guest.newPage();
  await guestPage.goto(`${base}/feedback#${encodeURIComponent((await shared.json()).share_token)}`);
  const guestView = probeView(guestPage);
  await expect(guestView.locator('#probe')).not.toHaveText('pending', { timeout: 30_000 });
  expect(JSON.parse(await guestView.locator('#probe').innerText())).toMatchObject({ canAct: false, data: { visible: 76 } });
  await guestView.getByRole('button', { name: 'Act', exact: true }).click();
  await expect(guestView.locator('#clicked')).not.toHaveText('pending', { timeout: 30_000 });
  const refused = 'rejected: Running actions is not permitted for this view.';
  expect(JSON.parse(await guestView.locator('#clicked').innerText())).toEqual([refused, refused, refused]);
  await guest.close();
  expect((await (await page.request.get(runsUrl)).json()).items).toHaveLength(1);

  // No STUN packet left the view in any browser.
  expect(result).toMatchObject({ webrtc: 'blocked', childWebrtc: 'blocked' });
  const fromView = stunPackets.length;
  expect(fromView).toBe(0);
  // Positive control: the same browser and listener outside the view do send packets.
  await outsider.evaluate(port => {
    const connection = new RTCPeerConnection({ iceServers: [{ urls: `stun:127.0.0.1:${port}` }] });
    connection.createDataChannel('control');
    void connection.createOffer().then(offer => connection.setLocalDescription(offer));
  }, stun.address().port);
  await expect.poll(() => stunPackets.length, { timeout: 15_000 }).toBeGreaterThan(fromView);
  } finally {
    stun.close();
  }
});
