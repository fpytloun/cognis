import { describe, expect, it } from 'vitest';
import { placeBelowOrAbove } from './anchored-placement';

const viewport = { width: 1000, height: 800 };
const size = { width: 300, height: 200 };

describe('placeBelowOrAbove', () => {
  it('goes below the line that ends the anchor', () => {
    const anchor = [{ left: 100, top: 100, width: 400, height: 20 }, { left: 60, top: 124, width: 120, height: 20 }];
    expect(placeBelowOrAbove(anchor, size, viewport)).toEqual({ left: 60, top: 150 });
  });

  it('flips above the first line when it does not fit below', () => {
    const anchor = [{ left: 100, top: 600, width: 200, height: 20 }, { left: 100, top: 624, width: 80, height: 20 }];
    expect(placeBelowOrAbove(anchor, size, viewport)).toEqual({ left: 100, top: 394 });
  });

  it('stays inside the viewport when it fits neither side, and clamps horizontally', () => {
    const anchor = [{ left: 900, top: 100, width: 80, height: 20 }];
    const tall = { width: 300, height: 760 };
    expect(placeBelowOrAbove(anchor, tall, viewport)).toEqual({ left: 692, top: 32 });
  });
});
