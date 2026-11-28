import { getContext, setContext } from 'svelte';
import type { SideThreadHub } from './hub.svelte';

const key = Symbol('side-threads');
const flatKey = Symbol('side-thread-flat-transcript');

export function provideSideThreads(hub: SideThreadHub): void { setContext(key, hub); }
/** Undefined outside the main chat, where side threads are not offered. */
export function getSideThreads(): SideThreadHub | undefined { return getContext<SideThreadHub | undefined>(key); }

/**
 * Marks a subtree whose chat messages render flat: answers as plain prose and user messages as
 * a one-line "You:" quote, with no bubble, avatar, meta row or action buttons.
 */
export function provideFlatTranscript(): void { setContext(flatKey, true); }
export function isFlatTranscript(): boolean { return getContext<boolean | undefined>(flatKey) === true; }
