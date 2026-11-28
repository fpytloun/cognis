import { paintTextRanges } from '$lib/feedback/text-paint';
import { caretAtPoint, markAtPoint, type Mark } from './marks';
import type { SideThreadStore } from './store.svelte';
import type { SideThread } from './types';

export interface ExplainMarksOptions {
  store: SideThreadStore | undefined;
  /** Rendered message HTML; a change means the DOM under the ranges was replaced. */
  key: unknown;
  text: string;
  threads: SideThread[];
  enabled: boolean;
}

/** Paint this message's Explain marks and open a mark's panel on click. */
export function explainMarks(root: HTMLElement, initial: ExplainMarksOptions) {
  let options = initial, generation = 0, marks: Mark[] = [];
  let unpaint: (() => void) | null = null;
  let releases: Array<() => void> = [];
  let hovering = false;

  function clear() {
    unpaint?.(); unpaint = null;
    for (const release of releases) release();
    releases = []; marks = [];
    if (hovering) { root.style.cursor = ''; hovering = false; }
  }

  async function refresh() {
    const version = ++generation;
    const { store, threads, enabled, text } = options;
    if (!store || !enabled || !threads.length) { clear(); return; }
    const resolved: Mark[] = [];
    // Markdown mapping stays out of the chat startup path until a message has marks.
    const { resolveAnchorRange } = await import('./range');
    if (version !== generation) return;
    for (const thread of threads) {
      if (!thread.anchor) continue;
      const range = await resolveAnchorRange(root, text, thread.anchor);
      if (version !== generation) return;
      if (range) resolved.push({ id: thread.thread_id, range, rects: [] });
    }
    clear();
    marks = resolved;
    unpaint = paintTextRanges(root, marks.map((mark) => mark.range), 'explain');
    for (const mark of marks) {
      store.setQuote(mark.id, mark.range.toString());
      releases.push(store.registerGeometry(mark.id, () => Array.from(mark.range.getClientRects())));
    }
  }

  function hit(event: MouseEvent): string | null {
    if (!marks.length) return null;
    const live = marks.map((mark) => ({ ...mark, rects: Array.from(mark.range.getClientRects()) }));
    return markAtPoint(live, caretAtPoint(root.ownerDocument, event.clientX, event.clientY), event.clientX, event.clientY);
  }

  function click(event: MouseEvent) {
    // A drag that ends inside a mark is a new selection, not a click on the mark.
    if (!root.ownerDocument.getSelection()?.isCollapsed) return;
    const id = hit(event);
    if (id) options.store?.openPanel(id);
  }

  let frame = 0;
  function move(event: MouseEvent) {
    if (!marks.length || frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      const over = hit(event) !== null;
      if (over !== hovering) { hovering = over; root.style.cursor = over ? 'pointer' : ''; }
    });
  }

  root.addEventListener('click', click);
  root.addEventListener('pointermove', move);
  void refresh();
  return {
    update(next: ExplainMarksOptions) {
      options = next;
      void refresh();
    },
    destroy() {
      generation++;
      if (frame) cancelAnimationFrame(frame);
      root.removeEventListener('click', click);
      root.removeEventListener('pointermove', move);
      clear();
    },
  };
}
