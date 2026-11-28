/**
 * While a Rich reader fills the phone's screen, the browser paints the status bar and the area under its bottom
 * toolbar from the page, not from the reader: `theme-color` for the top, the app's html background for the rest.
 * Left alone they show the app's chrome colour as a darker band above the reader and a different background below
 * it. The reader adopts its own colours there for as long as it is open (the top takes the header wash's colour,
 * so the wash seems to start behind the status bar) and gives the app's back on release.
 *
 * Readers can overlap (a fullscreen view over a standalone page, a revision swap that mounts the new reader before
 * the old one is gone), so they share one stack: only the newest reader paints, and the app's own values are
 * captured once, when the first reader adopts, and restored exactly when the last one releases.
 */
type Reader = { surface: HTMLElement; paint: () => void };
type Saved = {
  chrome: [string, string]; bottom: [string, string]; scheme: [string, string];
  meta: HTMLMetaElement; created: boolean; content: string | null; appearance: string;
};

const readers: Reader[] = [];
let saved: Saved | null = null;

/** Any computed CSS colour as `rgb(r, g, b)`: browsers differ in what they accept for theme-color (a `color-mix` computes to `color(srgb ...)`). */
function toRgb(color: string): string {
  const context = document.createElement('canvas').getContext('2d');
  if (!context) return color;
  context.clearRect(0, 0, 1, 1);
  context.fillStyle = color;
  context.fillRect(0, 0, 1, 1);
  const [r, g, b] = context.getImageData(0, 0, 1, 1).data;
  return `rgb(${r}, ${g}, ${b})`;
}

/** What the app's appearance is: its resolved light/dark mode and its theme family (both change the chrome colours). */
const appearanceOf = (html: HTMLElement) => `${html.dataset.resolvedTheme ?? ''}|${html.dataset.themeFamily ?? ''}`;

function remember(): Saved {
  const html = document.documentElement;
  const existing = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  const meta = existing ?? Object.assign(document.createElement('meta'), { name: 'theme-color' });
  if (!existing) document.head.append(meta);
  const pair = (name: string): [string, string] => [html.style.getPropertyValue(name), html.style.getPropertyPriority(name)];
  return {
    chrome: pair('--app-chrome-bg'), bottom: pair('--app-bottom-chrome-bg'), scheme: pair('color-scheme'),
    meta, created: !existing, content: existing ? existing.getAttribute('content') : null, appearance: appearanceOf(html),
  };
}

function restore(state: Saved) {
  const html = document.documentElement;
  for (const [name, [value, priority]] of [['--app-chrome-bg', state.chrome], ['--app-bottom-chrome-bg', state.bottom]] as const) {
    if (value) html.style.setProperty(name, value, priority); else html.style.removeProperty(name);
  }
  if (appearanceOf(html) !== state.appearance) {
    // The app's appearance changed while the reader was open (the OS switched light/dark, or the theme family
    // did): what the app projected meanwhile was painted over, so the saved values are stale; derive them again
    // from the app's own tokens.
    if (html.dataset.resolvedTheme) html.style.colorScheme = html.dataset.resolvedTheme;
    const chrome = getComputedStyle(html).getPropertyValue('--app-chrome-bg').trim();
    if (chrome) state.meta.setAttribute('content', chrome);
    return;
  }
  if (state.scheme[0]) html.style.setProperty('color-scheme', state.scheme[0], state.scheme[1]);
  else html.style.removeProperty('color-scheme');
  if (state.created) state.meta.remove();
  else if (state.content === null) state.meta.removeAttribute('content');
  else state.meta.setAttribute('content', state.content);
}

function paintOf(surface: HTMLElement): () => void {
  return () => {
    const probe = document.createElement('div');
    probe.style.cssText = 'position:absolute;width:0;height:0;visibility:hidden;pointer-events:none';
    surface.append(probe);
    probe.style.background = 'var(--rich-surface)';
    const page = getComputedStyle(probe).backgroundColor;
    let top = page;
    if (surface.getAttribute('data-doc-accent') === 'tint') {
      // The colour of the header wash at the very top edge.
      probe.style.background = 'color-mix(in srgb, var(--doc-accent) 24%, var(--rich-surface))';
      top = getComputedStyle(probe).backgroundColor;
    }
    probe.remove();
    const html = document.documentElement;
    html.style.setProperty('--app-chrome-bg', toRgb(page));
    html.style.setProperty('--app-bottom-chrome-bg', toRgb(page));
    const scheme = getComputedStyle(surface).colorScheme;
    if (scheme === 'light' || scheme === 'dark') html.style.colorScheme = scheme;
    saved?.meta.setAttribute('content', toRgb(top));
  };
}

export function adoptReaderChrome(surface: HTMLElement): () => void {
  saved ??= remember();
  const reader: Reader = { surface, paint: paintOf(surface) };
  readers.push(reader);
  reader.paint();

  let frame = 0;
  const schedule = () => {
    if (frame) return;
    frame = requestAnimationFrame(() => { frame = 0; if (readers.at(-1) === reader) reader.paint(); });
  };
  // The accent and the theme arrive after the first paint and can change while the reader is open.
  const observer = new MutationObserver(schedule);
  observer.observe(surface, { attributes: true, attributeFilter: ['data-doc-accent', 'data-viewer-theme', 'data-resolved-theme', 'style'] });
  const root = new MutationObserver(schedule);
  root.observe(document.documentElement, { attributes: true, attributeFilter: ['data-resolved-theme', 'data-theme-family'] });

  let released = false;
  return () => {
    if (released) return;
    released = true;
    cancelAnimationFrame(frame);
    observer.disconnect();
    root.disconnect();
    const at = readers.indexOf(reader);
    if (at >= 0) readers.splice(at, 1);
    const next = readers.at(-1);
    if (next) next.paint();
    else if (saved) { restore(saved); saved = null; }
  };
}
