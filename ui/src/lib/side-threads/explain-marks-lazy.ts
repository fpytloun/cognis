import type { ExplainMarksOptions } from './explain-marks';

/**
 * Svelte action that paints Explain marks. The painting code loads on the first message that
 * has marks, so messages without any cost nothing on the chat critical path.
 */
export function explainMarks(root: HTMLElement, initial: ExplainMarksOptions) {
  let latest = initial;
  let inner: { update(options: ExplainMarksOptions): void; destroy(): void } | undefined;
  let loading = false;
  let destroyed = false;

  function sync() {
    if (inner) { inner.update(latest); return; }
    if (loading || !latest.store || !latest.enabled || !latest.threads.length) return;
    loading = true;
    void import('./explain-marks').then((module) => {
      if (destroyed) return;
      inner = module.explainMarks(root, latest);
    });
  }

  sync();
  return {
    update(next: ExplainMarksOptions) { latest = next; sync(); },
    destroy() { destroyed = true; inner?.destroy(); },
  };
}
