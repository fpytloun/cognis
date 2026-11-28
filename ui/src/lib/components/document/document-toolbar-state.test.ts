import { describe, expect, it } from 'vitest';
import {
  initialScrollState, readingProgress, reduceScroll, titleVisible, SCROLL_THRESHOLD,
  type ScrollContext, type ScrollState,
} from './document-toolbar-state';

const phone: ScrollContext = { enabled: true, atTop: false, atEnd: false, pinned: false };

function scrollThrough(positions: number[], context: ScrollContext = phone, from: ScrollState = initialScrollState) {
  return positions.reduce((state, y) => reduceScroll(state, y, context), from);
}

describe('toolbar hide on scroll', () => {
  it('hides after a downward run beyond the threshold and returns on an upward run', () => {
    const reading = { ...initialScrollState, last: 100, from: 100 };
    expect(scrollThrough([100 + SCROLL_THRESHOLD - 1], phone, reading).hidden).toBe(false);
    expect(scrollThrough([100 + SCROLL_THRESHOLD + 1], phone, reading).hidden).toBe(true);
    const hidden = scrollThrough([100, 140, 200]);
    expect(hidden.hidden).toBe(true);
    expect(scrollThrough([195, 190], phone, hidden).hidden).toBe(true);
    expect(scrollThrough([180, 150], phone, hidden).hidden).toBe(false);
  });

  it('does not flicker on small reversals', () => {
    const hidden = scrollThrough([100, 160]);
    expect(scrollThrough([155, 162, 158], phone, hidden).hidden).toBe(true);
  });

  it('shows at the top and at the end of the document', () => {
    const hidden = scrollThrough([100, 200]);
    expect(reduceScroll(hidden, 0, { ...phone, atTop: true }).hidden).toBe(false);
    expect(reduceScroll(hidden, 900, { ...phone, atEnd: true }).hidden).toBe(false);
  });

  it('stays visible while focus or a menu is inside it', () => {
    expect(scrollThrough([100, 300], { ...phone, pinned: true }).hidden).toBe(false);
  });

  it('never hides outside the phone layout', () => {
    expect(scrollThrough([100, 300, 600], { ...phone, enabled: false }).hidden).toBe(false);
  });
});

describe('toolbar title', () => {
  const heading = (documentTop: number, bottom: number) => ({ documentTop, bottom });

  it('stays hidden while the document title is on screen', () => {
    expect(titleVisible(false, heading(40, 120), 60)).toBe(false);
  });

  it('appears once the title has scrolled under the toolbar', () => {
    expect(titleVisible(false, heading(40, 60), 60)).toBe(true);
    expect(titleVisible(false, heading(40, -200), 60)).toBe(true);
  });

  it('names files without their own title from the start', () => {
    expect(titleVisible(true, null, 60)).toBe(true);
    expect(titleVisible(false, null, 60)).toBe(true);
  });

  it('ignores a heading far down the page as a title', () => {
    expect(titleVisible(false, heading(2400, 2500), 60)).toBe(true);
  });
});

describe('reading progress', () => {
  it('is the scrolled share of the scrollable distance', () => {
    expect(readingProgress(250, 1500, 500)).toBe(25);
    expect(readingProgress(1000, 1500, 500)).toBe(100);
  });

  it('is complete for a document that fits', () => {
    expect(readingProgress(0, 400, 800)).toBe(100);
  });
});
