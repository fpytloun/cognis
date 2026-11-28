/** Flash only actual changed cells; animation never owns their value. */
export function changedCell(node: HTMLElement, value: unknown) {
  let previous = value;
  return { update(next: unknown) {
    if (next !== previous && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      // Fade to the cell's own background: a frozen cell stays opaque over the cells under it.
      const rest = getComputedStyle(node).backgroundColor || 'transparent';
      node.animate?.([{ backgroundColor: 'var(--rich-accent-soft)' }, { backgroundColor: rest }], { duration: 700 });
    }
    previous = next;
  } };
}
