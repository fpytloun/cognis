import { mount } from 'svelte';
import StandaloneViewer from './StandaloneViewer.svelte';
import './standalone.css';
import { standaloneCloseHandler } from '$lib/standalone-navigation';
import { normalizeThemeFamily } from '$lib/theme/catalog';
import { pendingSpecializedBlocks } from '$lib/components/rich/specialized-blocks';

interface StandalonePayload {
  content: string;
  instanceId: string;
  embeddedDocumentUrl?: string;
  payload: unknown;
  title: string;
  media?: Record<string, string>;
  themeFamily?: unknown;
}

function requiredElement<T extends Element>(selector: string, type: { new (): T }): T {
  const element = document.querySelector(selector);
  if (!(element instanceof type)) throw new Error(`Missing standalone mount element: ${selector}`);
  return element;
}

function parsePayload(template: HTMLTemplateElement): StandalonePayload {
  const raw = template.content.textContent ?? '';
  const parsed: unknown = JSON.parse(raw);
  if (!parsed || typeof parsed !== 'object') throw new Error('Invalid standalone payload');
  const candidate = parsed as Partial<StandalonePayload>;
  if (
    typeof candidate.content !== 'string'
    || typeof candidate.instanceId !== 'string'
    || typeof candidate.title !== 'string'
  ) {
    throw new Error('Invalid standalone payload fields');
  }
  return {
    content: candidate.content,
    instanceId: candidate.instanceId,
    embeddedDocumentUrl: typeof candidate.embeddedDocumentUrl === 'string' ? candidate.embeddedDocumentUrl : '',
    payload: candidate.payload,
    title: candidate.title,
    media: candidate.media,
    themeFamily: candidate.themeFamily,
  };
}

const template = requiredElement('#cognis-deliverable-payload', HTMLTemplateElement);
const target = requiredElement('#cognis-deliverable-root', HTMLDivElement);
const data = parsePayload(template);
const mediaBase = template.dataset.mediaBase ?? '';
// The chat scope a reader opened the page through, applied to every media request.
const mediaQuery = template.dataset.mediaQuery ?? '';
const offline = template.dataset.offline === 'true';
// A signed-in reader's media path names the opened revision; media of a followed head is
// read from that head, which the route authorizes on its own. A share link's media path
// already resolves to the head the page shows.
const revisionMediaBase = `/api/v1/deliverables/${encodeURIComponent(data.instanceId)}/media`;
const mediaBaseFor = (revisionId: string): string => mediaBase === revisionMediaBase && revisionId
  ? `/api/v1/deliverables/${encodeURIComponent(revisionId)}/media`
  : mediaBase;
const mediaUrlFor = (mediaKey: string, revisionId = data.instanceId): string => offline
  ? data.media?.[mediaKey] ?? ''
  : mediaBase
  ? `${mediaBaseFor(revisionId)}/${encodeURIComponent(mediaKey)}${mediaQuery ? `?${mediaQuery}` : ''}`
  : '';

document.addEventListener('click', (event) => {
  const link = event.target instanceof Element
    ? event.target.closest<HTMLAnchorElement>('a[target="_blank"]')
    : null;
  if (link) link.target = '_self';
}, true);

// Renderers that load as their own chunks (preloaded by the page shell) are ready before the
// document mounts, so it never shows a loading state in their place.
const mountViewer = () => mount(StandaloneViewer, {
  target,
  props: { feedbackShareToken: offline ? '' : template.dataset.feedbackShareToken ?? '', viewerProps: {
    content: data.content,
    instanceId: data.instanceId,
    // Live data, sources and updates follow the same chat scope as the media.
    accessorConversationId: new URLSearchParams(mediaQuery).get('accessor_conversation_id') ?? '',
    embeddedDocumentUrl: data.embeddedDocumentUrl,
    mediaUrlFor,
    payload: data.payload,
    pdfUrl: template.dataset.pdfUrl ?? '',
    htmlUrl: template.dataset.htmlUrl ?? '',
    markdownUrl: template.dataset.markdownUrl ?? '',
    // No standaloneUrl: "Open standalone page" would just reopen this same
    // page. RichDeliverable also gates that button to surface="embedded"
    // as belt-and-suspenders, but there is no reason to even resolve/pass
    // the URL from here.
    surface: 'standalone',
    exportMode: offline,
    publicationThemeFamily: data.themeFamily == null ? null : normalizeThemeFamily(data.themeFamily),
    closePreview: offline ? null : standaloneCloseHandler(window, document.referrer),
    expiredLink: template.dataset.shareExpired === 'true',
    title: data.title,
  } },
});
// Mount once every renderer the document uses is loaded; the shell preloads them beside this entry.
const pending = pendingSpecializedBlocks(data.payload);
if (pending) void pending.then(mountViewer);
else mountViewer();
