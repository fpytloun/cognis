type InspectorPanels = typeof import('./inspector-panels');
let panels: InspectorPanels | null = null;
let pending: Promise<InspectorPanels> | null = null;

type ChunkRecoveryState = typeof window & {
  __cognisContainedLoads?: number;
  __cognisClaimedChunkErrors?: WeakSet<object>;
};

/** The inspector panels when already loaded, so a reopened inspector renders at once. */
export function peekInspectorPanels(): InspectorPanels | null {
  return panels;
}

/**
 * Load the panels. Their failure stays inside the inspector, which shows its own load error:
 * it must not put the app's chunk recovery screen (app.html) over a working chat, whether the
 * load was a prefetch or an open (a browser can keep a failed module, so an open after a
 * failed prefetch fails the same way).
 * - the modulepreload links Vite adds for this import are marked contained, and their failure
 *   is not taken for a stale app;
 * - while a contained load runs, a preload error lets the import reject, and the app recovers
 *   only when no contained load claims that error in the same task. WebKit's messages name no
 *   URL, so the claim goes by the error object.
 * Any other failing import still reaches the recovery screen.
 */
export function loadInspectorPanels(): Promise<InspectorPanels> {
  if (panels) return Promise.resolve(panels);
  if (pending) return pending;
  const state = window as ChunkRecoveryState;
  state.__cognisContainedLoads = (state.__cognisContainedLoads ?? 0) + 1;
  const before = new Set<Element>(document.head.querySelectorAll('link'));
  const load = import('./inspector-panels');
  // Vite appends the import's preload links synchronously, before the import starts.
  for (const link of document.head.querySelectorAll('link[rel="modulepreload"]')) {
    if (!before.has(link)) link.setAttribute('data-cognis-contained', '');
  }
  pending = load.then(module => {
    panels = module;
    return module;
  }, (error: unknown) => {
    if (error && typeof error === 'object') (state.__cognisClaimedChunkErrors ??= new WeakSet()).add(error);
    pending = null;
    throw error;
  }).finally(() => {
    state.__cognisContainedLoads! -= 1;
  });
  return pending;
}

/** Fetch the panels before anything shows them; settles once they loaded or failed. */
export function prefetchInspectorPanels(): Promise<void> {
  return loadInspectorPanels().then(() => {}, () => {});
}
