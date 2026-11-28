/**
 * Which document side panels the reader opened on purpose. Documents open with Contents and Details collapsed at
 * every width; only an explicit toggle is stored here, never a default. The version in the key starts everyone
 * collapsed once (the earlier behaviour opened the panels by default on wide screens).
 */
const KEY = 'cognis.document.panels.v2';

export type Panel = 'contents' | 'details';

function read(): Partial<Record<Panel, boolean>> {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(KEY) ?? '{}');
    return parsed && typeof parsed === 'object' ? parsed as Partial<Record<Panel, boolean>> : {};
  } catch { return {}; }
}

/** What the reader chose last, or `undefined` when they never toggled the panel. */
export function chosenPanel(panel: Panel): boolean | undefined {
  const value = read()[panel];
  return typeof value === 'boolean' ? value : undefined;
}

/** Call from an explicit user toggle only. */
export function rememberPanel(panel: Panel, open: boolean): void {
  try { localStorage.setItem(KEY, JSON.stringify({ ...read(), [panel]: open })); } catch { /* The choice still applies for this view. */ }
}
