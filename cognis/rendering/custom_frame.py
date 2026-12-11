"""The sandboxed documents that host custom block code.

The shell is static and public: it carries no document data, session or URL.
Its response CSP forces an opaque origin even when the URL is opened directly
and denies every fetch, form, worker and plugin. After the viewer answers
`ready` with `init`, the shell creates one nested `srcdoc` frame holding the
runtime (`window.cognis`), the pinned libraries and the block source. That
document inherits the shell's CSP, and because it is the shell's child, the
shell's `frame-src 'none'` also refuses every navigation the block attempts, so
it cannot carry data away in a URL. The shell only relays: the viewer accepts
messages from the shell's window alone and validates each one; the block can
neither reach the viewer directly nor navigate the shell.
"""

from __future__ import annotations

import hashlib

CUSTOM_FRAME_CHANNEL = "cognis-custom/1"
CUSTOM_FRAME_MAX_HEIGHT = 4000
# Match ui/src/lib/rich-custom/protocol.ts MAX_MESSAGE_CHARS and the bridge's rate.
CUSTOM_FRAME_MAX_MESSAGE_CHARS = 65_536
CUSTOM_FRAME_MAX_MESSAGES_PER_SECOND = 60
CUSTOM_FRAME_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; "
    "connect-src 'none'; form-action 'none'; base-uri 'none'; frame-src 'none'; "
    "child-src 'none'; worker-src 'none'; manifest-src 'none'; object-src 'none'; "
    "frame-ancestors 'self'"
)

# Runs first inside the nested document, before the libraries and the block source.
_RUNTIME = r"""function (init, CHANNEL, MAX_HEIGHT) {
  'use strict';
  const MAX_LINK_CHARS = 2048;
  // CSP has no WebRTC directive that Chromium or WebKit enforce, and connect-src does
  // not cover ICE. Remove the API before any library or block code runs; a child frame
  // that could bring it back is refused by frame-src. If it cannot be removed, the rest
  // of the document is turned into inert text, so no library or block script runs.
  try {
    for (const name of Object.getOwnPropertyNames(window)) {
      if (/^(?:webkit|moz)?RTC/.test(name)) delete window[name];
    }
    if (typeof window.RTCPeerConnection !== 'undefined' || typeof window.webkitRTCPeerConnection !== 'undefined') {
      throw new Error('WebRTC is still available');
    }
  } catch (error) {
    document.write('<plaintext hidden>');
    throw error;
  }
  const host = window.parent;
  const events = ['data', 'params', 'status', 'theme', 'action'];
  const listeners = Object.fromEntries(events.map(name => [name, new Set()]));
  let state = init.state, theme = init.theme, nextRequest = 0, autoResize = true, reported = -1;
  const actions = init.actions;
  // Declared assets as data: URLs (rich_custom.CUSTOM_ASSET_MIME_TYPES). Only base64 data
  // URLs of those types and identifier names reach CSS, so neither can break out of it.
  const ASSET_URL = /^data:(image\/(?:png|jpeg|gif|webp|avif|svg\+xml)|font\/woff2);base64,[A-Za-z0-9+\/]*={0,2}$/;
  const assets = Object.freeze(Object.fromEntries(Object.entries(init.assets || {})
    .filter(([name, url]) => /^[A-Za-z][A-Za-z0-9_]{0,47}$/.test(name) && typeof url === 'string' && ASSET_URL.test(url))));
  const assetCss = Object.entries(assets).map(([name, url]) => url.startsWith('data:font/')
    ? '@font-face{font-family:"' + name + '";src:url("' + url + '") format("woff2");font-display:block}'
    : ':root{--cognis-asset-' + name + ':url("' + url + '")}').join('');
  if (assetCss) {
    const style = document.createElement('style');
    style.id = 'cognis-assets';
    style.textContent = assetCss;
    document.head.append(style);
  }
  const requests = new Map();
  const copy = value => value === undefined ? undefined : JSON.parse(JSON.stringify(value));
  const send = (type, body) => host.postMessage(Object.assign({ channel: CHANNEL, type }, body), '*');
  const emit = (name, value) => {
    for (const listener of listeners[name]) {
      try { listener(copy(value)); } catch (error) { setTimeout(() => { throw error; }); }
    }
  };
  const themeCss = () => {
    const tokens = Object.entries(theme.tokens || {})
      .filter(([name, value]) => /^--cognis-[a-z0-9-]+$/.test(name) && typeof value === 'string' && !/[;{}<>]/.test(value))
      .map(([name, value]) => name + ':' + value).join(';');
    return ':root{color-scheme:' + (theme.mode === 'dark' ? 'dark' : 'light') + ';' + tokens + '}'
      + 'html{color:var(--cognis-text,CanvasText);'
      + 'font:16px/1.5 var(--cognis-font-sans,system-ui,sans-serif)}body{margin:0}';
  };
  const applyTheme = () => {
    document.documentElement.dataset.theme = theme.mode === 'dark' ? 'dark' : 'light';
    document.getElementById('cognis-theme').textContent = themeCss();
  };
  const measure = () => Math.min(MAX_HEIGHT, Math.ceil(document.documentElement.getBoundingClientRect().height));
  let pendingFrame = 0;
  const report = () => {
    pendingFrame = 0;
    if (!autoResize) return;
    const height = measure();
    if (height !== reported) { reported = height; send('resize', { height }); }
  };
  const request = (type, body) => new Promise((resolve, reject) => {
    const id = ++nextRequest;
    requests.set(id, { resolve, reject });
    send(type, Object.assign({ request: id }, body));
  });
  const setState = next => {
    const dataChanged = JSON.stringify(next.data) !== JSON.stringify(state.data);
    const paramsChanged = JSON.stringify(next.params) !== JSON.stringify(state.params);
    const statusChanged = next.status !== state.status || next.error !== state.error || next.can_act !== state.can_act;
    state = next;
    if (dataChanged) emit('data', state.data);
    if (paramsChanged) emit('params', state.params);
    if (statusChanged) emit('status', { status: state.status, error: state.error, canAct: state.can_act });
  };
  const api = {
    get data() { return copy(state.data); },
    get params() { return copy(state.params); },
    get status() { return state.status; },
    get error() { return state.error; },
    get canAct() { return state.can_act; },
    get theme() { return copy(theme); },
    get actions() { return copy(actions); },
    get assets() { return assets; },
    on(name, listener) {
      if (!listeners[name] || typeof listener !== 'function') throw new TypeError('cognis.on(event, listener): unknown event ' + name);
      listeners[name].add(listener);
      const current = { data: state.data, params: state.params, theme,
        status: { status: state.status, error: state.error, canAct: state.can_act } }[name];
      if (current !== undefined && !(name === 'data' && state.status === 'loading')) {
        queueMicrotask(() => { if (listeners[name].has(listener)) listener(copy(current)); });
      }
      return () => listeners[name].delete(listener);
    },
    setParams(values) { return request('set_params', { params: copy(values) }); },
    setParam(name, value) { return api.setParams({ [name]: value }); },
    runAction(name, inputs) { return request('run_action', { name, inputs: copy(inputs || {}) }); },
    openLink(url) {
      const href = String(url);
      if (href.length > MAX_LINK_CHARS) return Promise.reject(new Error('The link is too long.'));
      return request('open_link', { url: href });
    },
    resize(height) {
      const value = Math.round(Number(height));
      if (!Number.isFinite(value)) throw new TypeError('cognis.resize(height) needs a number');
      autoResize = false;
      send('resize', { height: Math.max(0, Math.min(MAX_HEIGHT, value)) });
    },
  };
  Object.defineProperty(window, 'cognis', { value: Object.freeze(api), enumerable: true });
  applyTheme();
  window.addEventListener('message', event => {
    const message = event.data;
    if (event.source !== host || !message || typeof message !== 'object' || message.channel !== CHANNEL) return;
    if (message.type === 'state') setState(message.state);
    else if (message.type === 'theme') { theme = message.theme; applyTheme(); emit('theme', theme); }
    else if (message.type === 'action') emit('action', message.run);
    else if (message.type === 'reply') {
      const pending = requests.get(message.request);
      if (!pending) return;
      requests.delete(message.request);
      if (message.ok) pending.resolve(message.result ?? null);
      else pending.reject(new Error(String(message.error || 'The request was rejected.')));
    }
  });
  window.addEventListener('error', event => {
    send('error', { message: String(event.message || 'Script error').slice(0, 300) });
  });
  document.addEventListener('DOMContentLoaded', () => {
    new ResizeObserver(() => { if (!pendingFrame) pendingFrame = requestAnimationFrame(report); })
      .observe(document.documentElement);
    report();
  });
}"""

_SHELL = r"""
(() => {
  'use strict';
  const CHANNEL = '__CHANNEL__';
  const MAX_HEIGHT = __MAX_HEIGHT__;
  const MAX_CHARS = __MAX_CHARS__;
  const MAX_MESSAGES = __MAX_MESSAGES__;
  const runtime = __RUNTIME__;
  const host = window.parent;
  if (host === window) return;
  let instance = null, inner = null, loads = 0;
  // JSON and code inside an inline script must not close it or open a comment.
  const json = value => JSON.stringify(value).replace(/</g, '\\u003c')
    .replace(/\u2028/g, '\\u2028').replace(/\u2029/g, '\\u2029');
  const script = code => '<script>' + code.replace(/<\/script/gi, '<\\/script') + '</scr' + 'ipt>';
  // A browser paints an opaque canvas behind an iframe whose color-scheme differs from its
  // document's. Every iframe in the chain therefore matches its document: the viewer's iframe and
  // this shell are both pinned to `light` (an unset or `normal` scheme resolves from the host page's
  // meta tag and the OS, so the two disagree), and the nested frame follows the block's own
  // theme mode, which the block declares for itself.
  const scheme = theme => theme && theme.mode === 'dark' ? 'dark' : 'light';
  const start = message => {
    instance = message.instance;
    inner = document.createElement('iframe');
    inner.style.colorScheme = scheme(message.theme);
    inner.setAttribute('sandbox', 'allow-scripts');
    inner.setAttribute('title', 'Custom view');
    inner.srcdoc = '<!doctype html><html><head><meta charset="utf-8">'
      + '<meta name="viewport" content="width=device-width, initial-scale=1"><style id="cognis-theme"></style>'
      + script('(' + runtime + ')(' + json({ state: message.state, theme: message.theme, actions: message.actions, assets: message.assets })
        + ',' + json(CHANNEL) + ',' + MAX_HEIGHT + ')')
      + message.libraries.map(script).join('') + '</head><body>' + message.source;
    // The srcdoc loads once; another load is a refused navigation's error page.
    inner.addEventListener('load', () => {
      if (++loads < 2) return;
      inner.remove();
      inner = null;
      host.postMessage({ channel: CHANNEL, instance, type: 'navigated' }, '*');
    });
    document.body.append(inner);
  };
  // Bound what block code can make the viewer clone and queue; the viewer validates again.
  // Only plain JSON passes, unchanged: no Date, Map or other value is coerced into a string.
  let windowStart = 0, relayed = 0;
  const plain = (value, depth, budget) => {
    if (++budget.nodes > 10000 || budget.chars > MAX_CHARS || depth > 16) return false;
    if (value === null || typeof value === 'boolean') return true;
    if (typeof value === 'string') return (budget.chars += value.length) <= MAX_CHARS;
    if (typeof value === 'number') return Number.isFinite(value);
    if (Array.isArray(value)) {
      // every() skips holes and side properties; only dense, index-only arrays pass.
      if (value.length > 10000) return false;
      const keys = Object.keys(value);
      if (keys.length !== value.length || !keys.every((key, index) => key === String(index))) return false;
      return value.every(item => plain(item, depth + 1, budget));
    }
    if (typeof value !== 'object' || Object.getPrototypeOf(value) !== Object.prototype) return false;
    return Object.keys(value).every(key => (budget.chars += key.length) <= MAX_CHARS && plain(value[key], depth + 1, budget));
  };
  const relay = message => {
    const now = performance.now();
    if (now - windowStart > 1000) { windowStart = now; relayed = 0; }
    if (++relayed > MAX_MESSAGES) return;
    if (Object.getPrototypeOf(message) !== Object.prototype || !plain(message, 0, { nodes: 0, chars: 0 })) return;
    // Proven plain JSON: its encoding is exact and bounded, so the envelope limit is too.
    const envelope = Object.assign({}, message, { channel: CHANNEL, instance });
    // A gesture inside the view activates this shell (activation reaches ancestors), one in
    // the viewer does not (it never reaches descendants), so the viewer learns where the
    // gesture happened. The block cannot set this field: it is always overwritten here.
    if (message.type === 'open_link' || message.type === 'run_action') envelope.activated = navigator.userActivation?.isActive === true;
    if (JSON.stringify(envelope).length > MAX_CHARS) return;
    host.postMessage(envelope, '*');
  };
  window.addEventListener('message', event => {
    const message = event.data;
    if (!message || typeof message !== 'object' || message.channel !== CHANNEL) return;
    if (inner && event.source === inner.contentWindow) {
      relay(message);
    } else if (event.source === host && message.type === 'init' && instance === null) {
      start(message);
    } else if (event.source === host && inner && message.instance === instance) {
      const forward = Object.assign({}, message);
      delete forward.instance;
      if (message.type === 'theme') inner.style.colorScheme = scheme(message.theme);
      inner.contentWindow.postMessage(forward, '*');
    }
  });
  host.postMessage({ channel: CHANNEL, type: 'ready' }, '*');
})();
"""

CUSTOM_FRAME_HTML = (
    '<!doctype html><html><head><meta charset="utf-8"><title>Custom view</title><style>'
    "html{color-scheme:light}html,body{margin:0;height:100%;overflow:hidden;background:transparent}"
    "iframe{display:block;width:100%;height:100%;border:0}</style></head><body><script>"
    + _SHELL.replace("__CHANNEL__", CUSTOM_FRAME_CHANNEL)
    .replace("__MAX_HEIGHT__", str(CUSTOM_FRAME_MAX_HEIGHT))
    .replace("__MAX_CHARS__", str(CUSTOM_FRAME_MAX_MESSAGE_CHARS))
    .replace("__MAX_MESSAGES__", str(CUSTOM_FRAME_MAX_MESSAGES_PER_SECOND))
    .replace("__RUNTIME__", _RUNTIME)
    + "</script></body></html>"
)
CUSTOM_FRAME_ETAG = '"' + hashlib.sha256(CUSTOM_FRAME_HTML.encode()).hexdigest()[:32] + '"'
