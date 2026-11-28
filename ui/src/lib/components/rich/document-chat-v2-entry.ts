/**
 * One hop before the Chat v2 panel renderer, so the app layout's lazy import lists
 * a single chunk instead of the renderer's whole dependency graph.
 */
export const loadDocumentChatV2 = () => import('./document-chat-v2.svelte');
