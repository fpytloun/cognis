import { getContext, setContext } from 'svelte';
import { writable, type Writable } from 'svelte/store';

/**
 * A workspace window that hosts a document lends the document a slot in its title bar and carries the
 * document's sidebar toggle. A document that finds this context renders its control strip in the slot instead
 * of its own toolbar, so the window has one set of controls and one close button, and it reports its live-data
 * state so the window's single sidebar toggle can carry the stale/error badge.
 */
export interface HostedWindow {
  /** The title-bar element the document controls move into; null until the window has mounted it. */
  slot: Writable<HTMLElement | null>;
  /** The document's live-data state: amber when stale, red on an error, none when fresh. */
  badge: Writable<'stale' | 'error' | null>;
  /** Opens the sidebar on Live status; set by the document while it has live data to show. */
  openLive: Writable<(() => void) | null>;
}
const KEY = Symbol('hosted-document-window');

export function provideHostedWindow(): HostedWindow {
  const hosted: HostedWindow = { slot: writable(null), badge: writable(null), openLive: writable(null) };
  setContext<HostedWindow>(KEY, hosted);
  return hosted;
}

export function getHostedWindow(): HostedWindow | undefined {
  return getContext<HostedWindow | undefined>(KEY);
}
