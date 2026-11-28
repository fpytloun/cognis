import { getContext, setContext } from 'svelte';
import type { Component } from 'svelte';
import { documentCoordination, type DocumentLease } from './document-coordination';

export const DOCUMENT_SHARING_CONTEXT = Symbol('document-sharing');
const PEOPLE_LOADER_CONTEXT = Symbol('document-people-loader');
type PeopleLoader = NonNullable<DocumentSharingContext['loadPeople']>;
export interface DocumentSharingContext {
  readonly contentRef: string | null;
  readonly canManage: boolean;
  capture: () => DocumentLease;
  loadPeople?: () => Promise<{ default: Component<{ contentRef: string; onBusy?: (value: boolean) => void }> }>;
}
/** Human sharing uses document metadata, independently of annotation support. */
export function provideDocumentSharing(value: DocumentSharingContext): void {
  setContext(DOCUMENT_SHARING_CONTEXT, value);
}
export function getDocumentSharing(): DocumentSharingContext | undefined {
  return getContext<DocumentSharingContext | undefined>(DOCUMENT_SHARING_CONTEXT);
}
/** The app injects private UI; portable exports never import the SPA API client. */
export function provideDocumentPeopleLoader(loader: PeopleLoader): void {
  setContext(PEOPLE_LOADER_CONTEXT, loader);
}
export function getDocumentPeopleLoader(): PeopleLoader | undefined {
  return getContext<PeopleLoader | undefined>(PEOPLE_LOADER_CONTEXT);
}
/**
 * The app shell's Chat v2 renderer for the document chat panel, loaded lazily. Hosts
 * without it (the standalone viewer, which cannot load the app's API client) keep
 * the panel's light transcript.
 */
export type DocumentChatV2Loader = () => Promise<typeof import('./components/rich/document-chat-v2.svelte')>;
const CHAT_V2_LOADER_CONTEXT = Symbol('document-chat-v2-loader');
export function provideDocumentChatV2(loader: DocumentChatV2Loader): void {
  setContext(CHAT_V2_LOADER_CONTEXT, loader);
}
export function getDocumentChatV2(): DocumentChatV2Loader | undefined {
  return getContext<DocumentChatV2Loader | undefined>(CHAT_V2_LOADER_CONTEXT);
}
/** Fired after a confirmed people-grant or public-link change so access summaries can reload. */
export const DOCUMENT_ACCESS_CHANGED = 'document-access-changed';
export function notifyDocumentAccessChanged(): void {
  if (typeof window !== 'undefined') window.dispatchEvent(new Event(DOCUMENT_ACCESS_CHANGED));
}
export function captureSharingLease(context: DocumentSharingContext | undefined): DocumentLease {
  return context ? context.capture() : documentCoordination().capture();
}
