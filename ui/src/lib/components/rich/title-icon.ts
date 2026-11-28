import { getContext, setContext } from 'svelte';
import { readable, writable, type Readable, type Writable } from 'svelte/store';
import type { DeliverableIcon } from '$lib/types/api';

/**
 * The document icon drawn inside the document's own title, so it sits left of the title's first line and a long
 * title wraps beside it. The viewer fills the slot; the block that owns the title (hero, section header, the
 * plain document title) renders it with `RichTitleLead`.
 */
const KEY = Symbol('rich-title-icon');
export type TitleIcon = { icon: DeliverableIcon; src: string };
export type TitleIconSlot = Writable<TitleIcon | null>;

export function provideTitleIcon(): TitleIconSlot {
  const slot = writable<TitleIcon | null>(null);
  setContext(KEY, slot);
  return slot;
}

export function getTitleIcon(): Readable<TitleIcon | null> {
  return getContext<Readable<TitleIcon | null> | undefined>(KEY) ?? readable(null);
}
