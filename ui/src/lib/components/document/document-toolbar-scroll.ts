import {
  initialScrollState, readingProgress, reduceScroll, titleVisible,
  type ScrollState, type TitleHeading,
} from './document-toolbar-state';

export interface ToolbarScrollOptions {
  host: HTMLElement;
  capsule: HTMLElement;
  progress: HTMLElement | null;
  titleAlways: () => boolean;
  /** The Rich viewer's header row: a capsule only once scrolled (every toolbar tucks away while reading down). */
  flat: () => boolean;
  onChange: (view: ToolbarView) => void;
}

export interface ToolbarView {
  /** The capsule is tucked away while reading down, at every width. */
  hidden: boolean;
  titleShown: boolean;
  /** Scrolled away from the top: the header has become the floating capsule. */
  stuck: boolean;
}

/** Scroll distance before the flat header becomes the capsule. */
const STUCK_AT = 4;

interface Box { left: number; top: number; width: number; height: number }

/** The first line of an element's text, or the element's own box when it has none. */
function textBox(element: HTMLElement): Box {
  const range = document.createRange();
  range.selectNodeContents(element);
  const rect = range.getClientRects()[0] ?? element.getBoundingClientRect();
  return { left: rect.left, top: rect.top, width: rect.width, height: rect.height };
}

/** Moves `element` from where the same content was (`from`) to where it now sits, as one element getting smaller. */
function flip(element: HTMLElement | null, from: Box | undefined, to: Box | undefined) {
  if (!element || !from || !to || !to.height || !to.width) return;
  if (from.top + from.height < 0 || from.top > window.innerHeight) return;
  const own = element.getBoundingClientRect();
  const scale = Math.min(6, Math.max(1, from.height / to.height));
  element.style.transformOrigin = `${to.left - own.left}px ${to.top - own.top}px`;
  const animation = element.animate([
    { transform: `translate(${from.left - to.left}px, ${from.top - to.top}px) scale(${scale})` },
    { transform: 'none' },
  ], { duration: 280, easing: 'cubic-bezier(.2, .8, .2, 1)' });
  animation.onfinish = animation.oncancel = () => { element.style.transformOrigin = ''; };
}

const HEADINGS = '[data-document-title], h1, h2, h3';
const OUTSIDE_CONTENT = 'aside, nav, [data-document-toolbar-host], [role="dialog"]';

/** The nearest ancestor that scrolls; the page itself when there is none. */
function findScroller(host: HTMLElement): HTMLElement | null {
  for (let node = host.parentElement; node; node = node.parentElement) {
    if (/(auto|scroll|overlay)/.test(getComputedStyle(node).overflowY)) return node;
  }
  return null;
}

/**
 * Drives the toolbar from the document's scroll position: hide/show, the title that fades in
 * once the document's own title has left the screen, and the reading progress line. It also
 * publishes `--doc-toolbar-offset` (space the toolbar reserves at rest) and `--doc-toolbar-clearance`
 * (where sticky page bars and anchored targets must start) on the content scope.
 */
export function attachToolbarScroll(options: ToolbarScrollOptions) {
  const { host, capsule, progress } = options;
  const scope = host.parentElement;
  if (!scope) return { morphIn() {}, scrollToTop() {}, destroy() {} };
  // Resolved on use: a portaled fullscreen view can become scrollable after this module attaches.
  let scroller = findScroller(host);
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
  let morphFrom: { title?: Box; icon?: Box } | null = null;
  let seen: { title?: Box; icon?: Box } | null = null;
  let state: ScrollState = initialScrollState;
  let heading: HTMLElement | null = null;
  let frame = 0;
  let published: ToolbarView = { hidden: false, titleShown: false, stuck: false };
  let hasPublished = false;
  let keyboard = false;

  const metrics = () => {
    scroller = findScroller(host);
    const root = scroller ?? document.scrollingElement ?? document.documentElement;
    return { top: root.scrollTop, height: root.scrollHeight, client: scroller ? scroller.clientHeight : window.innerHeight };
  };

  function findHeading(): HTMLElement | null {
    if (heading?.isConnected) return heading;
    heading = [...scope!.querySelectorAll<HTMLElement>(HEADINGS)].find(node => {
      // Only chrome inside the scope is skipped; the scope itself may be a dialog.
      const outside = node.closest(OUTSIDE_CONTENT);
      return !outside || !scope!.contains(outside);
    }) ?? null;
    return heading;
  }

  const written = new Map<string, string>();
  function publish(name: string, value: string) {
    if (written.get(name) === value) return;
    written.set(name, value);
    scope!.style.setProperty(name, value);
  }

  function update() {
    frame = 0;
    const { top, height, client } = metrics();
    const hostStyle = getComputedStyle(host);
    const inset = parseFloat(hostStyle.paddingTop) || 0;
    const offset = host.offsetHeight;
    const pinned = (keyboard && capsule.contains(document.activeElement)) || capsule.hasAttribute('data-find-open')
      || capsule.hasAttribute('data-menu-open') || capsule.querySelector('details[open]') !== null;
    // Every toolbar tucks away while reading down and returns on a run upward, at the top, near the end, with focus
    // inside it, and while a menu or the find bar is open.
    state = reduceScroll(state, top, {
      enabled: true, atTop: top <= 0, atEnd: top + client >= height - 2, pinned,
    });
    // Sticky page bars start right under the capsule, or at the top edge while it is hidden.
    const clearance = state.hidden ? inset : capsule.offsetTop + capsule.offsetHeight;
    // Written only when changed: these properties move layout, and this runs from a resize observer.
    publish('--doc-toolbar-offset', `${offset}px`);
    publish('--doc-toolbar-clearance', `${clearance}px`);
    // The capsule is centred over the document's text column: it starts after a side contents column.
    const side = scope!.querySelector<HTMLElement>('aside.rich-toc');
    const start = side ? Math.max(0, side.getBoundingClientRect().right - host.getBoundingClientRect().left + 8) : 0;
    publish('--doc-toolbar-start', `${Math.round(start)}px`);
    scope!.dataset.docScope = '';

    const hostTop = host.getBoundingClientRect().top;
    const scrollerTop = scroller ? scroller.getBoundingClientRect().top : 0;
    const node = options.titleAlways() ? null : findHeading();
    const box: TitleHeading | null = node ? (() => {
      const rect = node.getBoundingClientRect();
      return { documentTop: rect.top - scrollerTop + top, bottom: rect.bottom };
    })() : null;
    // The title and icon as last seen in the header: a fast scroll can carry them offscreen within one frame.
    if (node && !published.titleShown && box!.bottom > 0 && options.flat()) {
      const icon = scope!.querySelector<HTMLElement>('[data-testid="rich-header-icon"]');
      seen = { title: textBox(node), icon: icon?.getBoundingClientRect() };
    }
    const titleShown = titleVisible(options.titleAlways(), box, hostTop + capsule.offsetTop + capsule.offsetHeight);

    if (progress) {
      const percent = readingProgress(top, height, client);
      progress.style.setProperty('--progress', `${percent}%`);
      // Only a document that scrolls has progress to announce.
      if (height > client) {
        progress.setAttribute('role', 'progressbar');
        progress.setAttribute('aria-label', 'Reading progress');
        progress.setAttribute('aria-valuemin', '0');
        progress.setAttribute('aria-valuemax', '100');
        progress.setAttribute('aria-valuenow', String(percent));
      } else progress.removeAttribute('role');
    }
    const stuck = !options.flat() || top > STUCK_AT;
    if (!hasPublished || published.hidden !== state.hidden || published.titleShown !== titleShown
      || published.stuck !== stuck) {
      // The title moves into the capsule: hand over where it was, for the shared-element animation.
      if (titleShown && !published.titleShown && hasPublished && !reduced.matches) morphFrom = seen;
      hasPublished = true;
      published = { hidden: state.hidden, titleShown, stuck };
      options.onChange(published);
    }
  }
  const schedule = () => { if (!frame) frame = requestAnimationFrame(update); };
  // Focus keeps the toolbar visible only when it was moved by keyboard; programmatic focus (a dialog's
  // close button) must not pin it for the whole read.
  const keys = () => { keyboard = true; };
  const pointer = () => { keyboard = false; };
  window.addEventListener('keydown', keys, true);
  window.addEventListener('pointerdown', pointer, true);

  // Scroll events do not bubble; capture sees the document's own scroller whichever element it is.
  const onScroll = (event: Event) => {
    const target = event.target;
    if (target === document || (target instanceof Node && target.contains(host))) schedule();
  };
  window.addEventListener('scroll', onScroll, { capture: true, passive: true });
  window.addEventListener('resize', schedule);
  capsule.addEventListener('focusin', schedule);
  // The capsule's geometry settles after its transition; sticky bars follow the settled clearance.
  capsule.addEventListener('transitionend', schedule);
  const resize = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(schedule);
  resize?.observe(scope);
  const mutations = new MutationObserver(schedule);
  mutations.observe(scope, { childList: true, subtree: true });
  schedule();

  return {
    /** Animates the capsule's title and icon from where the header showed them; no-op without motion. */
    morphIn(title: HTMLElement | null, icon: HTMLElement | null) {
      const from = morphFrom;
      morphFrom = null;
      if (!from || reduced.matches) return;
      flip(title, from.title, title ? textBox(title) : undefined);
      flip(icon, from.icon, icon?.getBoundingClientRect());
    },
    scrollToTop() {
      (findScroller(host) ?? window).scrollTo({ top: 0, behavior: reduced.matches ? 'auto' : 'smooth' });
    },
    destroy() {
      cancelAnimationFrame(frame);
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('resize', schedule);
      window.removeEventListener('keydown', keys, true);
      window.removeEventListener('pointerdown', pointer, true);
      capsule.removeEventListener('focusin', schedule);
      capsule.removeEventListener('transitionend', schedule);
      resize?.disconnect();
      mutations.disconnect();
      scope.style.removeProperty('--doc-toolbar-offset');
      scope.style.removeProperty('--doc-toolbar-clearance');
      scope.style.removeProperty('--doc-toolbar-start');
      delete scope.dataset.docScope;
    },
  };
}
