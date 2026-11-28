export interface RectLike { left: number; top: number; right: number; bottom: number }
export interface Mark { id: string; range: Range; rects: RectLike[] }
export interface Caret { node: Node; offset: number }

const TOLERANCE = 2;

/**
 * The mark under a pointer. CSS highlights are not hit-testable, so the caret
 * position is compared with the stored ranges; the pointer must also lie on the
 * painted text, because a click in the blank space after a line resolves to its end.
 * Overlapping marks resolve to the smallest range.
 */
export function markAtPoint(marks: Mark[], caret: Caret | null, x: number, y: number): string | null {
  if (!caret) return null;
  let best: { id: string; size: number } | null = null;
  for (const mark of marks) {
    if (!mark.range.isPointInRange(caret.node, caret.offset)) continue;
    const onText = mark.rects.some((rect) => x >= rect.left - TOLERANCE && x <= rect.right + TOLERANCE
      && y >= rect.top - TOLERANCE && y <= rect.bottom + TOLERANCE);
    if (!onText) continue;
    const size = mark.range.toString().length;
    if (!best || size < best.size) best = { id: mark.id, size };
  }
  return best?.id ?? null;
}

export function caretAtPoint(doc: Document, x: number, y: number): Caret | null {
  const withPosition = doc as Document & {
    caretPositionFromPoint?: (x: number, y: number) => { offsetNode: Node; offset: number } | null;
    caretRangeFromPoint?: (x: number, y: number) => Range | null;
  };
  const position = withPosition.caretPositionFromPoint?.(x, y);
  if (position) return { node: position.offsetNode, offset: position.offset };
  const range = withPosition.caretRangeFromPoint?.(x, y);
  return range ? { node: range.startContainer, offset: range.startOffset } : null;
}
