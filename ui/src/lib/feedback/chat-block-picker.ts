import { get, type Readable } from 'svelte/store';

/** Readable leaf elements of a rendered chat message, as in the document block picker. */
const PICKABLE = 'p,li,h1,h2,h3,h4,h5,h6,blockquote,pre,dt,dd,td,th';
const INTERACTIVE = 'a,button,input,select,textarea,summary,[data-copy-exclude]';

interface Options { active: Readable<boolean> | undefined; enabled: boolean }

/**
 * Comment mode for a chat message: hover outlines a readable element and a click or tap selects
 * its text. The selection then goes through the same chat text path as a manual selection, so
 * the comment is anchored to the exact source text (and unmappable content is refused the same way).
 */
export function chatBlockPicker(root: HTMLElement, initial: Options) {
  let options = initial, active = false, hovered: Element | null = null;
  let press: { x: number; y: number; at: number } | null = null;
  let stop: (() => void) | undefined;
  let picked = '';
  function pick(target: EventTarget | null): Element | null {
    const node = target instanceof Element ? target : null;
    if (!node || node.closest(INTERACTIVE)) return null;
    const element = node.closest(PICKABLE);
    return element && root.contains(element) ? element : null;
  }
  function hover(element: Element | null) {
    if (hovered === element) return;
    hovered?.removeAttribute('data-feedback-hover');
    hovered = element;
    hovered?.setAttribute('data-feedback-hover', '');
  }
  function select(element: Element) {
    const range = root.ownerDocument.createRange();
    // A list item with a nested list picks only its own line, not the nested items.
    const nested = element.matches('li') ? element.querySelector(':scope > ul, :scope > ol') : null;
    range.selectNodeContents(element);
    if (nested) range.setEndBefore(nested);
    const selection = root.ownerDocument.getSelection();
    if (!selection || !range.toString().trim()) return;
    selection.removeAllRanges();
    selection.addRange(range);
    picked = selection.toString();
    // The chat text observer listens for the end of a selection gesture.
    element.dispatchEvent(new Event('pointerup', { bubbles: true }));
  }
  /** Text the user selected by hand (a double-click word, say), not a previous pick. */
  const selectedText = () => {
    const selection = root.ownerDocument.getSelection();
    return !!selection && !selection.isCollapsed && !!selection.toString().trim() && root.contains(selection.anchorNode)
      && selection.toString() !== picked;
  };
  function down(event: PointerEvent) {
    if (!active || event.button !== 0) return;
    press = { x: event.clientX, y: event.clientY, at: Date.now() };
  }
  function up(event: PointerEvent) {
    const start = press; press = null;
    if (!active || !start || event.button !== 0) return;
    // A drag selects text as usual; only a short, still click or tap picks the element.
    if (Date.now() - start.at > 600 || Math.hypot(event.clientX - start.x, event.clientY - start.y) > 10) return;
    if (event.pointerType === 'mouse' && selectedText()) return;
    const element = pick(event.target);
    if (!element) return;
    event.preventDefault();
    select(element);
  }
  function move(event: PointerEvent) { if (active && event.pointerType === 'mouse') hover(pick(event.target)); }
  function leave() { hover(null); }
  function setActive(value: boolean) {
    active = value && options.enabled;
    root.classList.toggle('chat-feedback-commenting', active);
    if (!active) { hover(null); press = null; }
  }
  function subscribe() {
    stop?.();
    stop = options.active?.subscribe(value => setActive(value));
    if (!options.active) setActive(false);
  }
  root.addEventListener('pointerdown', down);
  root.addEventListener('pointerup', up);
  root.addEventListener('pointermove', move);
  root.addEventListener('pointerleave', leave);
  subscribe();
  return {
    update(next: Options) {
      const store = next.active !== options.active;
      options = next;
      if (store) subscribe(); else setActive(options.active ? get(options.active) : false);
    },
    destroy() {
      stop?.(); hover(null);
      root.classList.remove('chat-feedback-commenting');
      root.removeEventListener('pointerdown', down);
      root.removeEventListener('pointerup', up);
      root.removeEventListener('pointermove', move);
      root.removeEventListener('pointerleave', leave);
    },
  };
}
