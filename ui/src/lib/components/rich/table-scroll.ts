/** What a table's horizontal scroll container shows right now. */
export type TableScrollState = {
  /** Visible width of the container. */
  width: number;
  overflowLeft: boolean;
  overflowRight: boolean;
  /** Width of the first header cell, the column that freezes. */
  firstWidth: number;
  /** Width of the pinned row-actions header cell, 0 without one. */
  pinnedWidth: number;
};

/**
 * Reports a table's scroll state whenever the container or the table resizes or scrolls.
 * Both `data_table` and `table` use it to decide whether to freeze the first column.
 */
export function tableScroll(node: HTMLElement, onChange: (state: TableScrollState) => void) {
  let report = onChange;
  const update = () => report({
    width: node.clientWidth || 1024,
    overflowLeft: node.scrollLeft > 1,
    overflowRight: node.scrollWidth - node.clientWidth - node.scrollLeft > 1,
    firstWidth: node.querySelector<HTMLElement>('thead th')?.offsetWidth ?? 0,
    pinnedWidth: node.querySelector<HTMLElement>('thead th.row-action-cell')?.offsetWidth ?? 0,
  });
  const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(update);
  // Columns can trade width without resizing the table, so watch the measured header cells
  // too, and rebind when a priority or live update replaces them.
  const watched = new Set<Element>();
  const bind = () => {
    if (!observer) return;
    const targets = new Set<Element>([node, ...node.querySelectorAll('table, thead th:first-child, thead th.row-action-cell')]);
    for (const target of watched) if (!targets.has(target)) { observer.unobserve(target); watched.delete(target); }
    for (const target of targets) if (!watched.has(target)) { observer.observe(target); watched.add(target); }
    // A removed header (no row actions any more) resizes nothing that is still watched.
    update();
  };
  const headers = typeof MutationObserver === 'undefined' ? null : new MutationObserver(bind);
  headers?.observe(node, { childList: true, subtree: true });
  bind();
  node.addEventListener('scroll', update, { passive: true });
  update();
  return {
    update(next: (state: TableScrollState) => void) { report = next; },
    destroy() { observer?.disconnect(); headers?.disconnect(); node.removeEventListener('scroll', update); },
  };
}

/**
 * The first column freezes while the table scrolls sideways, unless it is wider than half
 * the room the pinned row actions leave, where pinning it would leave too little room for
 * the other columns or slide under the actions.
 */
export function freezesFirstColumn(enabled: unknown, state: TableScrollState): boolean {
  return enabled !== false && (state.overflowLeft || state.overflowRight)
    && state.firstWidth <= (state.width - state.pinnedWidth) * .5;
}
