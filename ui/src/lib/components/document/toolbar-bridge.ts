import { getContext, setContext } from 'svelte';
import { writable, type Writable } from 'svelte/store';
import type { TocItem } from '../rich/publication';

/** What a document body that owns a table of contents lends to the toolbar of its host viewer. */
export interface ContentsControl {
  open: boolean;
  toggle: () => void;
  /** The document's sections, listed by the toolbar title. */
  items: TocItem[];
  navigate: (item: TocItem) => void;
}
export type ContentsBridge = Writable<ContentsControl | null>;
const KEY = Symbol('document-toolbar-contents');

/** A viewer that owns the toolbar provides this; the document inside reports its contents here. */
export function provideContentsBridge(): ContentsBridge {
  const bridge = writable<ContentsControl | null>(null);
  setContext(KEY, bridge);
  return bridge;
}

export function getContentsBridge(): ContentsBridge | undefined {
  return getContext<ContentsBridge | undefined>(KEY);
}
