import { describe, expect, it } from 'vitest';
import { markAtPoint, type Mark } from './marks';

function setup() {
  document.body.innerHTML = '<p id="p">Alpha beta gamma delta</p>';
  const text = document.getElementById('p')!.firstChild!;
  const range = (start: number, end: number) => { const r = document.createRange(); r.setStart(text, start); r.setEnd(text, end); return r; };
  const rects = { left: 10, top: 10, right: 110, bottom: 30 };
  const marks: Mark[] = [
    { id: 'wide', range: range(0, 16), rects: [rects] },
    { id: 'narrow', range: range(6, 10), rects: [rects] },
  ];
  return { text, marks };
}

describe('markAtPoint', () => {
  it('returns the smallest mark containing the caret', () => {
    const { text, marks } = setup();
    expect(markAtPoint(marks, { node: text, offset: 8 }, 50, 20)).toBe('narrow');
    expect(markAtPoint(marks, { node: text, offset: 2 }, 50, 20)).toBe('wide');
  });

  it('ignores a caret outside every range', () => {
    const { text, marks } = setup();
    expect(markAtPoint(marks, { node: text, offset: 20 }, 50, 20)).toBeNull();
  });

  it('ignores a pointer beside the painted text even when the caret snaps into the range', () => {
    const { text, marks } = setup();
    expect(markAtPoint(marks, { node: text, offset: 8 }, 400, 20)).toBeNull();
  });

  it('has no hit without a caret position', () => {
    const { marks } = setup();
    expect(markAtPoint(marks, null, 50, 20)).toBeNull();
  });
});
