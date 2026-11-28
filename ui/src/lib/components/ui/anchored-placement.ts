export interface PlacementRect { left: number; top: number; width: number; height: number }

const GAP = 6;

/**
 * Place a panel below the line that ends the anchor, so the rest of that sentence stays
 * readable. It flips above the anchor's first line only when it does not fit below, and
 * clamps to the viewport when it fits neither way.
 */
export function placeBelowOrAbove(
  anchor: PlacementRect[], size: { width: number; height: number },
  viewport: { width: number; height: number }, margin = 8,
): { left: number; top: number } {
  const clampLeft = (left: number) => Math.max(margin, Math.min(left, viewport.width - margin - size.width));
  const last = anchor.at(-1), first = anchor[0];
  if (!last || !first) return { left: clampLeft(viewport.width), top: margin };
  const below = last.top + last.height + GAP;
  const left = clampLeft(last.left);
  if (below + size.height <= viewport.height - margin) return { left, top: below };
  const above = first.top - GAP - size.height;
  if (above >= margin) return { left, top: above };
  return { left, top: Math.max(margin, Math.min(below, viewport.height - margin - size.height)) };
}
