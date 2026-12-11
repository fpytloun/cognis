/**
 * Viewer end of the custom block bridge: one connection per mounted frame.
 *
 * The frame is the platform shell; the block runs in the shell's nested frame and
 * reaches the viewer only through the shell's relay. Only messages whose source is
 * the shell's window, whose origin is the sandbox's opaque `null`, and which parse
 * under the protocol are handled.
 * The connection never forwards credentials or URLs; it sends the block's own
 * source, platform library code, declared data and params, declared action
 * metadata, theme tokens and replies.
 */
import { CUSTOM_CHANNEL, parseFrameMessage } from './protocol';

export interface CustomFrameState {
  data: Record<string, unknown>;
  params: Record<string, unknown>;
  status: string;
  error: string | null;
  can_act: boolean;
}
export interface CustomFrameTheme { mode: 'light' | 'dark'; tokens: Record<string, string>; series: string[] }
export interface CustomFrameRun {
  status: 'submitted' | 'running' | 'completed' | 'failed'; run_id: string | null; error: string | null;
  /** Set when a one-click request was answered by an earlier identical run. */
  joined?: 'in_flight' | 'debounced' | 'unchanged';
}
export interface CustomFrameHost {
  source: string;
  libraries: string[];
  /** Declared asset name → data: URL. */
  assets: Record<string, string>;
  actions: Record<string, unknown>;
  state(): CustomFrameState;
  theme(): CustomFrameTheme;
  resize(height: number): void;
  setParams(params: Record<string, unknown>): Promise<void>;
  /** `activated` is the viewer's transient user activation when the request arrived. */
  runAction(name: string, inputs: Record<string, unknown>, activated: boolean,
    progress: (run: CustomFrameRun) => void): Promise<CustomFrameRun>;
  /** Open a declared external link in a new tab; `activated` as for `runAction`. */
  openLink(url: string, activated: boolean): void;
  error(message: string): void;
  /** The block tried to navigate; the shell refused it and removed the block. */
  navigated(): void;
}
export interface CustomFrameConnection { update(): void; theme(): void; dispose(): void }

const MESSAGES_PER_SECOND = 60;

function reason(error: unknown): string {
  return error instanceof Error && error.message ? error.message.slice(0, 300) : 'The request was rejected.';
}

export function connectCustomFrame(frame: HTMLIFrameElement, host: CustomFrameHost): CustomFrameConnection {
  const instance = crypto.randomUUID();
  let started = false, disposed = false, windowStart = 0, received = 0;
  let sentState = '', sentTheme = '';
  const post = (message: Record<string, unknown>) => {
    if (!disposed && started) frame.contentWindow?.postMessage({ channel: CUSTOM_CHANNEL, instance, ...message }, '*');
  };
  const reply = (request: number, ok: boolean, value: unknown) =>
    post({ type: 'reply', request, ok, ...(ok ? { result: value ?? null } : { error: value }) });
  const receive = (event: MessageEvent) => {
    if (disposed || !frame.contentWindow || event.source !== frame.contentWindow || event.origin !== 'null') return;
    const now = performance.now();
    if (now - windowStart > 1000) { windowStart = now; received = 0; }
    if (++received > MESSAGES_PER_SECOND) return;
    const message = parseFrameMessage(event.data, started ? instance : null);
    if (!message) return;
    switch (message.type) {
      case 'ready': {
        started = true;
        const state = host.state(), theme = host.theme();
        sentState = JSON.stringify(state); sentTheme = JSON.stringify(theme);
        post({ type: 'init', source: host.source, libraries: host.libraries, assets: host.assets, actions: host.actions, state, theme });
        return;
      }
      case 'resize': host.resize(message.height); return;
      case 'error': host.error(message.message); return;
      case 'navigated': host.navigated(); return;
      case 'set_params':
        host.setParams(message.params).then(() => reply(message.request, true, null), error => reply(message.request, false, reason(error)));
        return;
      case 'open_link': {
        // As for run_action, and the host consumes it. The shell's own activation proves the
        // gesture happened inside the view, not in the viewer (e.g. a Tab into the frame).
        const activated = message.activated && (navigator.userActivation?.isActive ?? false)
          && document.activeElement === frame;
        try {
          host.openLink(message.url, activated);
          reply(message.request, true, null);
        } catch (error) {
          reply(message.request, false, reason(error));
        }
        return;
      }
      case 'run_action': {
        // Read activation now; it is transient. A click elsewhere in the viewer also
        // activates the page, so the gesture must have moved focus into this frame
        // (a cross-origin frame cannot take focus on its own). The host moves focus
        // out before the next message, so one gesture starts at most one run. As for
        // open_link, the shell's activation proves the gesture was inside the view, not a
        // key press in the viewer that tabbed into the frame.
        const activated = message.activated === true && (navigator.userActivation?.isActive ?? false)
          && document.activeElement === frame;
        host.runAction(message.name, message.inputs, activated, run => post({ type: 'action', run: { request: message.request, ...run } }))
          .then(run => reply(message.request, true, run), error => reply(message.request, false, reason(error)));
      }
    }
  };
  // A cross-origin frame can still reach `top.opener`; sever it so block code has no
  // window outside Cognis to post to. A cross-origin top cannot be severed, but the
  // shell's frame-ancestors 'self' already refuses to load under one.
  try { if (window.top?.opener) window.top.opener = null; } catch { /* cross-origin top */ }
  window.addEventListener('message', receive);
  return {
    update() {
      const state = JSON.stringify(host.state());
      if (state === sentState) return;
      sentState = state;
      post({ type: 'state', state: JSON.parse(state) });
    },
    theme() {
      const theme = JSON.stringify(host.theme());
      if (theme === sentTheme) return;
      sentTheme = theme;
      post({ type: 'theme', theme: JSON.parse(theme) });
    },
    dispose() {
      disposed = true;
      window.removeEventListener('message', receive);
    },
  };
}
