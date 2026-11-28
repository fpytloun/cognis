import { describe, expect, it } from 'vitest';
import { freezesFirstColumn } from './table-scroll';

const scrolling = { width: 360, overflowLeft: false, overflowRight: true, firstWidth: 100, pinnedWidth: 0 };

describe('freezesFirstColumn', () => {
  it('freezes a narrow first column only while the table scrolls sideways', () => {
    expect(freezesFirstColumn(undefined, scrolling)).toBe(true);
    expect(freezesFirstColumn(undefined, { ...scrolling, overflowRight: false })).toBe(false);
    expect(freezesFirstColumn(false, scrolling)).toBe(false);
  });

  it('does not freeze a first column wider than half the room the pinned actions leave', () => {
    expect(freezesFirstColumn(true, { ...scrolling, firstWidth: 190 })).toBe(false);
    // 360 px minus 160 px of actions leaves 200 px: a 100 px label still fits, 110 px does not.
    expect(freezesFirstColumn(true, { ...scrolling, pinnedWidth: 160 })).toBe(true);
    expect(freezesFirstColumn(true, { ...scrolling, pinnedWidth: 160, firstWidth: 110 })).toBe(false);
  });
});
