import { afterEach, describe, expect, it, vi } from 'vitest';
import { connectCustomFrame, type CustomFrameHost } from './bridge';
import { CUSTOM_CHANNEL } from './protocol';

function setup(overrides: Partial<CustomFrameHost> = {}) {
  const frame = document.createElement('iframe');
  document.body.append(frame);
  const posted: Record<string, unknown>[] = [];
  const frameWindow = frame.contentWindow!;
  vi.spyOn(frameWindow, 'postMessage').mockImplementation(message => { posted.push(message as Record<string, unknown>); });
  const host: CustomFrameHost = {
    source: '<p>view</p>', libraries: [], assets: {}, actions: {},
    state: () => ({ data: { total: 1 }, params: { process: 'All' }, status: 'fresh', error: null, can_act: true }),
    theme: () => ({ mode: 'dark', tokens: { '--cognis-text': 'rgb(1, 2, 3)' }, series: [] }),
    resize: vi.fn(), setParams: vi.fn(async () => {}), error: vi.fn(), navigated: vi.fn(), openLink: vi.fn(),
    runAction: vi.fn(async () => ({ status: 'running' as const, run_id: 'run_1', error: null })),
    ...overrides,
  };
  const connection = connectCustomFrame(frame, host);
  const send = (data: unknown, source: MessageEventSource | null = frameWindow, origin = 'null') =>
    window.dispatchEvent(new MessageEvent('message', { data, source, origin }));
  return { frame, host, posted, connection, send };
}

async function started() {
  const context = setup();
  context.send({ channel: CUSTOM_CHANNEL, type: 'ready' });
  const init = context.posted[0];
  return { ...context, instance: init.instance as string, init };
}

afterEach(() => { document.body.replaceChildren(); vi.restoreAllMocks(); });

describe('custom frame bridge', () => {
  it('answers ready with the declared source, state and theme only', async () => {
    const { init } = await started();
    expect(init).toMatchObject({
      channel: CUSTOM_CHANNEL, type: 'init', source: '<p>view</p>', libraries: [], actions: {},
      state: { data: { total: 1 }, params: { process: 'All' }, status: 'fresh', error: null, can_act: true },
      theme: { mode: 'dark', tokens: { '--cognis-text': 'rgb(1, 2, 3)' } },
    });
    expect(JSON.stringify(init)).not.toMatch(/bearer|cookie|https?:|\/api\/|art_/i);
  });

  it('ignores messages from other windows, real origins and before ready', async () => {
    const { host, posted, send } = setup();
    send({ channel: CUSTOM_CHANNEL, type: 'ready' }, window);
    send({ channel: CUSTOM_CHANNEL, type: 'ready' }, null);
    send({ channel: CUSTOM_CHANNEL, type: 'ready' }, undefined as never, 'https://evil.example');
    expect(posted).toEqual([]);
    send({ channel: CUSTOM_CHANNEL, instance: 'guess', type: 'resize', height: 500 });
    expect(host.resize).not.toHaveBeenCalled();
  });

  it('routes valid requests and replies with their outcome', async () => {
    const setParams = vi.fn(async () => { throw new Error('Value for process is outside its declared type or bounds.'); });
    const context = setup({ setParams });
    context.send({ channel: CUSTOM_CHANNEL, type: 'ready' });
    const instance = context.posted[0].instance as string;
    context.send({ channel: CUSTOM_CHANNEL, instance, type: 'resize', height: 512 });
    expect(context.host.resize).toHaveBeenCalledWith(512);
    context.send({ channel: CUSTOM_CHANNEL, instance, type: 'set_params', request: 3, params: { process: 'Mars' } });
    await vi.waitFor(() => expect(context.posted.at(-1)).toMatchObject({
      type: 'reply', request: 3, ok: false, error: 'Value for process is outside its declared type or bounds.',
    }));
    context.send({ channel: CUSTOM_CHANNEL, instance, type: 'run_action', request: 4, name: 'log', inputs: { grams: 18 }, activated: true });
    await vi.waitFor(() => expect(context.posted.at(-1)).toMatchObject({
      type: 'reply', request: 4, ok: true, result: { status: 'running', run_id: 'run_1' },
    }));
    // jsdom has no user activation: the viewer must report the request as not activated.
    expect(context.host.runAction).toHaveBeenCalledWith('log', { grams: 18 }, false, expect.any(Function));
  });

  it('drops malformed and oversized messages and floods beyond its rate', async () => {
    const { host, instance, send } = await started();
    send({ channel: CUSTOM_CHANNEL, instance, type: 'resize', height: 1, extra: true });
    send({ channel: CUSTOM_CHANNEL, instance, type: 'set_params', request: 1, params: { notes: 'x'.repeat(70_000) } });
    expect(host.resize).not.toHaveBeenCalled();
    expect(host.setParams).not.toHaveBeenCalled();
    for (let index = 0; index < 100; index++) send({ channel: CUSTOM_CHANNEL, instance, type: 'resize', height: 100 + index });
    expect((host.resize as ReturnType<typeof vi.fn>).mock.calls.length).toBeLessThan(60);
  });

  it('passes link requests with their activation and replies with the outcome', async () => {
    const openLink = vi.fn((url: string, activated: boolean) => {
      if (!activated) throw new Error('Open links from a click or key press inside the view.');
    });
    const context = setup({ openLink });
    context.send({ channel: CUSTOM_CHANNEL, type: 'ready' });
    const instance = context.posted[0].instance as string;
    context.send({ channel: CUSTOM_CHANNEL, instance, type: 'open_link', request: 7, url: 'https://kofio.cz/', activated: true });
    // jsdom has no user activation, so the request arrives without a gesture.
    expect(openLink).toHaveBeenCalledWith('https://kofio.cz/', false);
    expect(context.posted.at(-1)).toMatchObject({
      type: 'reply', request: 7, ok: false, error: 'Open links from a click or key press inside the view.',
    });
  });

  it('pushes only changed state and stops after dispose', async () => {
    let total = 1;
    const context = setup({
      state: () => ({ data: { total }, params: {}, status: 'fresh', error: null, can_act: false }),
    });
    context.send({ channel: CUSTOM_CHANNEL, type: 'ready' });
    context.connection.update();
    expect(context.posted).toHaveLength(1);
    total = 2;
    context.connection.update();
    expect(context.posted.at(-1)).toMatchObject({ type: 'state', state: { data: { total: 2 } } });
    context.connection.dispose();
    total = 3;
    context.connection.update();
    expect(context.posted).toHaveLength(2);
  });
});
