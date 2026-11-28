/** Scroll travel in px before the toolbar changes state; keeps it from flickering. */
export const SCROLL_THRESHOLD = 12;
/** A heading counts as the document title only when it starts within this many px of the top. */
export const TITLE_REGION = 480;

export interface ScrollState { hidden: boolean; last: number; from: number; direction: -1 | 0 | 1 }
export const initialScrollState: ScrollState = { hidden: false, last: 0, from: 0, direction: 0 };

export interface ScrollContext {
  /** Hiding can be switched off for a view that must always show its toolbar. */
  enabled: boolean;
  atTop: boolean;
  atEnd: boolean;
  /** An open menu or keyboard focus inside the toolbar keeps it on screen. */
  pinned: boolean;
}

/** Hides on a run of downward scrolling and returns on a run of upward scrolling. */
export function reduceScroll(state: ScrollState, y: number, context: ScrollContext): ScrollState {
  if (!context.enabled || context.atTop || context.atEnd || context.pinned) {
    return { hidden: false, last: y, from: y, direction: 0 };
  }
  const delta = y - state.last;
  if (delta === 0) return state;
  const direction = delta > 0 ? 1 : -1;
  const from = direction === state.direction ? state.from : state.last;
  const travelled = y - from;
  const hidden = travelled > SCROLL_THRESHOLD ? true : travelled < -SCROLL_THRESHOLD ? false : state.hidden;
  return { hidden, last: y, from, direction };
}

export interface TitleHeading {
  /** Distance of the heading from the top of the document content. */
  documentTop: number;
  /** Bottom edge in viewport coordinates. */
  bottom: number;
}

export function isTitleHeading(heading: Pick<TitleHeading, 'documentTop'>): boolean {
  return heading.documentTop < TITLE_REGION;
}

/**
 * The toolbar names the document once its own title has scrolled out of view, or from the start when
 * the document has no title of its own (images, PDFs, code).
 */
export function titleVisible(always: boolean, heading: TitleHeading | null, clearance: number): boolean {
  if (always || !heading || !isTitleHeading(heading)) return true;
  return heading.bottom <= clearance;
}

/** Reading progress in whole percent; a document that fits its viewport reads as complete. */
export function readingProgress(scrollTop: number, scrollHeight: number, clientHeight: number): number {
  const distance = scrollHeight - clientHeight;
  if (distance <= 0) return 100;
  return Math.round(Math.min(1, Math.max(0, scrollTop / distance)) * 100);
}
