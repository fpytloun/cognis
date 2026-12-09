<script lang="ts">
  import DocumentFind from '../DocumentFind.svelte';
  let documentFind: DocumentFind | undefined;
  async function searchDocument() {
    inlineExpanded = true;
    await tick();
    documentFind?.requestOpen();
  }
  import { afterUpdate, getContext, onDestroy, onMount, tick } from 'svelte';
  import type { Snippet } from 'svelte';
  import { renderInlineMarkdown, renderMarkdown } from '$lib/markdown';
  import { portal } from '$lib/actions/portal';
  import { getHostedWindow } from '../document/hosted-window';
  import { isTopOverlay, registerOverlay } from '$lib/stores/overlays';
  import {
    blockTitle,
    blockText,
    normalizeRichDeliverable,
    privateDeliverableMediaUrl,
    resolveRichMedia,
    richCanvas,
    richDensity,
    richPresentation,
    richFilterParams,
    richUsesCustomSourceArtifact,
    richHasBlock,
    type RichMediaUrlFor,
  } from '$lib/rich-deliverable';
  import RichBlockList from './RichBlockList.svelte';
  import { lightboxOwner } from './lightbox';
  import FeedbackWorkspace from '../feedback/FeedbackWorkspace.svelte';
  // Loaded after startup so the standalone viewer's initial bundle stays within budget.
  let FeedbackIndicator: typeof import('../feedback/FeedbackIndicator.svelte').default | null = null;
  void import('../feedback/FeedbackIndicator.svelte').then((module) => { FeedbackIndicator = module.default; });
  import { annotateRichPayload } from '$lib/feedback/annotations/rich';
  import './rich-fonts.css';
  import RichToc from './RichToc.svelte';
  import { getContentsBridge } from '../document/toolbar-bridge';
  import { chosenPanel, rememberPanel } from '../document/panel-preferences';
  import { provideTitleIcon } from './title-icon';
  import { adoptReaderChrome } from './reader-chrome';
  import RichTitleLead from './RichTitleLead.svelte';
  import DeliverableIcon from '../DeliverableIcon.svelte';
  import Newspaper from 'lucide-svelte/icons/newspaper';
  import DownloadMenu from './DownloadMenu.svelte';
  import ViewerIcon from './ViewerIcon.svelte';
  import ShareMenu from './ShareMenuLoader.svelte';
  import DocumentLinkActions from './DocumentLinkActions.svelte';
  import type { ShareLinkOptions } from './share-options';
  import DocumentActions from './DocumentActions.svelte';
  import { loadViewerTheme, observeViewerTheme, resolveViewerTheme, viewerTheme, type ViewerAppearance } from './viewer-theme';
  import {
    buildCitationRegistry,
    buildTocItems,
    decorateBlocks,
    namespaceTocItems,
    publicationOptions,
  } from './publication';
  import { createPublicationContext } from './publication-context';
  import { allocateRichInstanceNamespace } from './instance-namespace';
  import DeferredView from '../DeferredView.svelte';
  import type { DocumentAudioClient } from '$lib/document-audio';
  import { applyEvaluation, createLiveContext, DOCUMENT_DATA_CLIENT, type DocumentDataClient } from './live-data';
  import { createActionsContext, DOCUMENT_ACTION_CLIENT, type DocumentActionClient } from './actions';
  import { DOCUMENT_CHAT_CLIENT, type DocumentChatClient, type DocumentChatDock } from './document-chat';
  import type { DocumentChatView } from './document-chat-view.svelte';
  import DocumentChatOverlay from './DocumentChatOverlay.svelte';
  import { createRichViewerContext } from './viewer-context';
  import { pendingSpecializedBlocks } from './specialized-blocks';

  export let payload: unknown;
  export let content = '';
  export let title = '';
  export let surface: 'embedded' | 'standalone';
  export let exportMode = false;
  export let closePreview: (() => void) | null = null;
  export let expiredLink = false;
  export let compact = false;
  export let collapsedByDefault = false;
  export let inlineDisclosure = false;
  export let standaloneUrl = '';
  export let pdfUrl = '';
  export let htmlUrl = '';
  export let markdownUrl = '';
  export let shareLinkCallback: ((options: ShareLinkOptions) => Promise<string>) | null = null;
  export let instanceId = '';
  /** The owner's conversation the document is read in; a managed child's output needs it. */
  export let accessorConversationId = '';
  export let embeddedDocumentUrl = '';
  export let audioControls: Snippet | undefined = undefined;
  export let audioClient: DocumentAudioClient | undefined = undefined;
  export let audioEnabled = true;
  export let accountAppearance: ViewerAppearance | null = null;
  // Public preview hosts keep embedded geometry but resolve appearance as external readers.
  export let appearanceSurface: 'embedded' | 'standalone' | null = null;
  export let publicationThemeFamily: ViewerAppearance['theme_family'] | null = null;
  export let fullscreenOnly = false;
  let activeFullscreenOnly = fullscreenOnly;
  export let onCloseFullscreen: (() => void) | undefined = undefined;
  export let internalUrl = '';
  export let hosted = false;
  export let showHostedHeader = false;
  // In a workspace window the controls live in the window's title bar, with the window's own close button.
  const hostedWindow = getHostedWindow();
  $: inWindow = !!hostedWindow && hosted && showHostedHeader;
  export let liveMode: 'follow' | 'pinned' = 'follow';
  export let conversational = false;
  export let footer: Snippet | undefined = undefined;
  export let extraActions: Snippet<[boolean?]> | undefined = undefined;
  export let revisionControls: Snippet<[boolean?]> | undefined = undefined;
  export let menuActions: Snippet | undefined = undefined;
  export let onCloseViewer: (() => void) | undefined = undefined;
  export let inLibrary = false;
  export let sidePanel: Snippet<[Snippet<[() => void]>?, DocumentChatDock?]> | undefined = undefined;
  // 'live' opens Details at its Live status section (the Details toggle's badge).
  let detailsOpen: boolean | 'live' = false;
  // A data client without details (a live export) has no controller to ask.
  $: hasDetails = !!normalizedPayload && instanceId.startsWith('dlv_') && (!dataClient || !!dataClient.details);
  $: showDetailsAction = !sidePanel && hasDetails;
  /** A host that owns the Details panel (the Library's sidebar) reports whether it is open and toggles it. */
  export let details: { open: boolean; onToggle: () => void; onLive: () => void } | undefined = undefined;
  /** A host that draws the Details toggle itself (a window's title bar, with DocumentDetailsToggle) sets this. */
  export let detailsInHost = false;
  // A host that owns the Details panel (the Library sidebar) shows the toggle for any document it hosts.
  $: detailsToggleShown = (hasDetails || !!details) && !exportMode && !detailsInHost;
  // The host's panel closed (its own close button): forget a pending Live status request.
  let hostDetailsWasOpen = false;
  $: { const hostOpen = !!details?.open; if (hostDetailsWasOpen && !hostOpen) detailsOpen = false; hostDetailsWasOpen = hostOpen; }
  function toggleDetails() {
    if (details) details.onToggle(); else detailsOpen = detailsOpen ? false : true;
  }
  function showLiveStatus() {
    detailsOpen = 'live';
    details?.onLive();
  }
  export let mediaUrlFor: RichMediaUrlFor = (mediaKey: string, revisionId = instanceId) => revisionId
    ? privateDeliverableMediaUrl(revisionId, mediaKey)
    : '';

  const instanceNamespace = allocateRichInstanceNamespace(instanceId);
  const viewerContext = createRichViewerContext(exportMode, () => selectedPage, () => liveRevisionId || instanceId,
    () => normalizedPayload?.timezone ?? 'UTC', () => normalizedPayload?.actions ?? {}, () => normalizedPayload?.number_format,
    () => ({ evaluated: $liveState.result?.series_colors, definition: livePayload ?? payload }),
    () => normalizedPayload?.language, (mediaKey, revisionId) => mediaUrlFor(mediaKey, revisionId),
    mediaKey => authorizedMediaUrlFor(mediaKey));
  /** Basemap tiles of a live export, which has no tile route of its own. */
  export let mapTileUrl = '';
  $: viewerContext.mapTileUrl = mapTileUrl;
  let pageHash = typeof window === 'undefined' ? '' : window.location.hash.slice(1);
  let selectedPage = '';
  $: pages = normalized.pages ?? [];
  $: {
    const linked = pages.find(page => page.id === pageHash);
    if (linked) selectedPage = linked.id;
    else if (!pageHash || !pages.some(page => page.id === selectedPage)) selectedPage = pages[0]?.id ?? '';
  }
  /**
   * Where the inline card's sticky page bar would sit unstuck, relative to the visible top of its scroller. Only the
   * card keeps a sticky bar; under a document toolbar the tabs scroll away with the header.
   */
  function pagePosition() {
    const tab = document.getElementById(`${instanceNamespace}-pages-tab-${selectedPage}`);
    const sticky = tab?.closest<HTMLElement>('.rich-page-navigation');
    if (!sticky) return null;
    const style = getComputedStyle(sticky);
    const stickyTop = parseFloat(style.top) || parseFloat(style.getPropertyValue('--doc-toolbar-clearance')) || 0;
    const scroller = scrollingAncestor(sticky.parentElement);
    const viewportTop = scroller?.getBoundingClientRect().top ?? 0;
    let before = sticky.previousElementSibling;
    while (before && before.getClientRects().length === 0) before = before.previousElementSibling;
    const parent = sticky.parentElement!;
    const naturalTop = before ? before.getBoundingClientRect().bottom
      : parent.getBoundingClientRect().top + parseFloat(getComputedStyle(parent).paddingTop);
    return { scroller, top: naturalTop - viewportTop - stickyTop };
  }
  /** The nearest ancestor that actually scrolls (null: the window does). */
  function scrollingAncestor(start: HTMLElement | null): HTMLElement | null {
    for (let node = start; node; node = node.parentElement) {
      if (/(auto|scroll|overlay)/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight) return node;
    }
    return null;
  }
  /** The inline card: scroll so the page's content starts right under its sticky bar. */
  function scrollToPageTop(behavior: ScrollBehavior) {
    const position = pagePosition();
    if (!position) return;
    const top = (position.scroller?.scrollTop ?? window.scrollY) + Math.min(position.top, 0);
    (position.scroller ?? window).scrollTo({ top, behavior });
  }
  /** Focus lands on the new page's heading (the page itself when it has none), for keyboard and screen-reader users. */
  function focusPageHeading() {
    const panel = document.getElementById(`${instanceNamespace}-pages-panel-${selectedPage}`);
    // A page whose only block moved into the shared header has no panel: the document's title is its heading.
    const target = panel?.querySelector<HTMLElement>('h1, h2, h3, [data-document-title]') ?? panel
      ?? (fullOpen ? modalPanel : root)?.querySelector<HTMLElement>('[data-document-title], h1, h2');
    if (!target) return;
    if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
    target.focus({ preventScroll: true });
  }
  /**
   * Every way of changing the page (the header's tabs, the toolbar's title menu, a link, Back and Forward) ends here:
   * the reader's own scroller returns to the top of the document, instantly with reduced motion, and focus moves to
   * the new page's heading.
   */
  async function showPage() {
    await tick();
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    const behavior: ScrollBehavior = reduced ? 'auto' : 'smooth';
    if (!headerView) { scrollToPageTop(behavior); return; }
    const panel = document.getElementById(`${instanceNamespace}-pages-panel-${selectedPage}`);
    (scrollingAncestor(panel ?? (fullOpen ? modalPanel : root)) ?? window).scrollTo({ top: 0, behavior });
    focusPageHeading();
  }
  onMount(() => {
    const changed = () => {
      const next = window.location.hash.slice(1);
      // No hash means the first page (Back to where the document opened).
      const target = (pages.find(page => page.id === next) ?? (next ? undefined : pages[0]))?.id;
      const turnsPage = !!target && target !== selectedPage;
      pageHash = next;
      if (turnsPage) void showPage();
    };
    changed();
    window.addEventListener('hashchange', changed);
    window.addEventListener('popstate', changed);
    return () => {
      window.removeEventListener('hashchange', changed);
      window.removeEventListener('popstate', changed);
    };
  });
  function choosePage(id: string) {
    if (id === selectedPage) return;
    selectedPage = id;
    const url = new URL(window.location.href);
    url.hash = id;
    history.pushState(history.state, '', url);
    pageHash = id;
    void showPage();
  }
  viewerContext.openPage = (id) => { if (pages.some(page => page.id === id)) choosePage(id); };
  const live = createLiveContext(normalizeRichDeliverable(payload).params);
  const liveState = live.state;
  let actionOverlayHost: HTMLDivElement | null = null;
  const actions = createActionsContext(() => actionOverlayHost);
  const actionClient = getContext<DocumentActionClient | undefined>(DOCUMENT_ACTION_CLIENT);
  const dataClient = getContext<DocumentDataClient | undefined>(DOCUMENT_DATA_CLIENT);
  // null: the host has no chat (for example a preview); undefined: the signed-in app client.
  const chatClient = getContext<DocumentChatClient | null | undefined>(DOCUMENT_CHAT_CLIENT);
  let chatView: DocumentChatView | null = null;
  let chatLineage = '';
  // Like comments, chat belongs to opened views (standalone, the Library, fullscreen), not inline cards.
  $: chatSurface = surface !== 'embedded' || inLibrary || fullOpen;
  function synchronizeChat(id: string, declared: boolean, mounted: boolean, opened: boolean) {
    if (!mounted || exportMode || !opened || chatClient === null || !declared || !id.startsWith('dlv_')) return;
    if (chatView) { chatView.follow(id); return; }
    if (chatLineage) return;
    chatLineage = id;
    void import('./document-chat-view.svelte').then(({ DocumentChatView, privateDocumentChatClient }) => {
      if (!liveMounted || chatLineage !== id) return;
      chatView = new DocumentChatView(chatClient ?? privateDocumentChatClient, liveRevisionId || id);
      // A source the chat wrote is a new head of that artifact: reload the data.
      chatView.onSourceWritten = () => { void live.refresh?.(); };
      void chatView.refresh();
    });
  }
  onMount(() => () => { chatView?.dispose(); chatLineage = ''; });
  $: synchronizeChat(liveRevisionId || instanceId, Boolean(normalizedPayload?.chat), liveMounted, chatSurface);
  $: chatParams = $liveState.result?.params ?? $liveState.params ?? {};
  const currentChatParams = () => chatParams;
  $: chatDock = chatView ? { view: chatView, panel: chatPanel } satisfies DocumentChatDock : undefined;
  async function shareView(options: ShareLinkOptions): Promise<string> {
    if (!shareLinkCallback) return '';
    const url = new URL(await shareLinkCallback(options), location.origin);
    if (normalizedPayload.data_sources) {
      url.searchParams.set('params', JSON.stringify($liveState.result?.params ?? $liveState.params));
    }
    if (selectedPage) url.hash = selectedPage;
    return url.toString();
  }
  $: viewLinkCallback = shareLinkCallback ? shareView : null;
  let livePayload: unknown = null;
  // Media keys come from the shown payload's manifest, so they resolve against its revision.
  let liveRevisionId = '';
  let liveMounted = false;
  let liveIdentity: unknown = null;
  let liveId = '';
  let activeLiveMode: 'follow' | 'pinned' = 'follow';
  let stopLive = () => {};
  let liveGeneration = 0;
  onMount(() => { liveMounted = true; return () => { liveMounted = false; liveGeneration++; stopLive(); }; });
  function synchronizeLive(id: string, definition: unknown, mounted: boolean, mode: 'follow' | 'pinned') {
    if (!mounted || (liveIdentity === definition && liveId === id && activeLiveMode === mode)) return;
    stopLive();
    const generation = ++liveGeneration;
    liveIdentity = definition;
    liveId = id;
    activeLiveMode = mode;
    livePayload = null;
    liveRevisionId = '';
    const raw = definition as Record<string, unknown> | null;
    if (!exportMode && id && (
      (raw?.data_sources && Object.keys(raw.data_sources).length)
      || (raw?.actions && Object.keys(raw.actions).length)
      || (raw && richUsesCustomSourceArtifact(raw))
      || raw?.chat
    )) {
      void import('./live-data-controller').then(({ startLiveData }) => {
        if (!liveMounted || generation !== liveGeneration) return;
        stopLive = startLiveData({
          id, payload: raw, context: live, mode,
          endpoint: surface === 'standalone' && (standaloneUrl || pdfUrl)
            ? (standaloneUrl || pdfUrl).replace(/\/(?:view|download\.pdf)(?:\?.*)?$/, '')
            : `/api/v1/deliverables/${encodeURIComponent(id)}`,
          embedded: surface === 'embedded',
          definition: (value, revisionId) => { livePayload = value; liveRevisionId = revisionId; },
          // A followed revision shows once the renderers it adds are loaded.
          prepareDefinition: (value) => pendingSpecializedBlocks(value),
          page: () => selectedPage,
          client: dataClient,
          actionsChanged: () => { void actions.runtime?.reload(); },
          accessorConversationId,
        });
      }).catch(() => {
        if (!liveMounted || generation !== liveGeneration) return;
        live.state.update(value => ({ ...value, error: 'Could not load document controls.' }));
      });
    }
  }
  $: synchronizeLive(instanceId, payload, liveMounted, liveMode);
  // Data loads per page: the controller evaluates a newly shown page unless it is current.
  $: showLivePage(selectedPage);
  function showLivePage(_page: string) { live.showPage?.(); }
  const publicationContext = createPublicationContext();
  $: normalizedPayload = normalizeRichDeliverable(annotateRichPayload(applyEvaluation(livePayload ?? payload, $liveState.result, $liveState.error)));
  // A result for another revision than the shown one retires that revision's custom views
  // for good, mounted or not (blocks/CustomBlock.svelte reads it).
  $: if ($liveState.result && $liveState.result.deliverable_id !== (liveRevisionId || instanceId)) {
    viewerContext.superseded.add(liveRevisionId || instanceId);
  }
  $: exportParams = normalizedPayload.data_sources ? $liveState.result?.params ?? $liveState.params : null;
  function exportUrl(url: string, params: Record<string, unknown> | null): string {
    if (!url || !params) return url;
    const target = new URL(url, location.origin);
    target.searchParams.set('params', JSON.stringify(params));
    return target.toString();
  }
  $: downloadPdfUrl = exportUrl(pdfUrl, exportParams);
  $: downloadHtmlUrl = exportUrl(htmlUrl, exportParams);
  $: downloadMarkdownUrl = exportUrl(markdownUrl, exportParams);
  // A live export carries every row of the sources: only readers who may change the document get it.
  // It opens with the document's defaults, like the document itself, and is the revision shown
  // (a followed head), keeping the download's chat scope.
  $: liveAppUrl = $liveState.canExportLive && htmlUrl.includes(`/deliverables/${encodeURIComponent(instanceId)}/download.html`)
    ? htmlUrl.replace(`/deliverables/${encodeURIComponent(instanceId)}/download.html`,
      `/deliverables/${encodeURIComponent(liveRevisionId || instanceId)}/download-live.html`) : '';
  let liveAppOpen = false;
  $: authorizedMediaUrlFor = (mediaKey: string) =>
    normalizedPayload.media_manifest?.[mediaKey] ? mediaUrlFor(mediaKey, liveRevisionId || undefined) : '';
  $: normalized = resolveRichMedia(normalizedPayload, authorizedMediaUrlFor);
  $: pageBlocks = pages.find(page => page.id === selectedPage)?.blocks ?? normalized.blocks;
  $: paged = pages.length > 0;
  // A paged document has one header, shown above the page bar on every page. It is the first
  // block of the first page when that block owns the identity (hero, dashboard section header or
  // leading H1), and that page then renders without it. Otherwise it is the title, lede and badges.
  $: identityFirst = paged ? pages[0].blocks[0] : pageBlocks[0];
  $: hoistedHeader = paged && payloadOwnsIdentity ? identityFirst : null;
  // A leading `# Title` line is the header; the rest of that Markdown block stays on the first page.
  $: titleSplit = hoistedHeader?.type === 'markdown' ? /^\s*(#[ \t]+\S[^\n]*)\n?([\s\S]*)$/.exec(blockText(hoistedHeader)) : null;
  $: firstPageRest = titleSplit?.[2].trim() ? [{ ...hoistedHeader, content: titleSplit[2] }] : [];
  $: viewBlocks = hoistedHeader && selectedPage === pages[0].id ? [...firstPageRest, ...pageBlocks.slice(1)] : pageBlocks;
  $: live.filterParams.set(richFilterParams(viewBlocks));
  $: metadata = normalized.metadata;
  $: presentation = richPresentation(metadata);
  $: density = richDensity(metadata, viewBlocks);
  $: canvas = richCanvas(metadata);
  // Payload-level `title` is only a fallback for payloads authored with the
  // title inline; the host-supplied `title` prop (the deliverable's own
  // stored title/label) always wins when set.
  $: effectiveTitle = title || normalized.title || '';
  $: subtitle = typeof metadata.subtitle === 'string' ? metadata.subtitle : '';
  $: eyebrow = typeof metadata.eyebrow === 'string' ? metadata.eyebrow : '';
  $: badges = Array.isArray(metadata.badges) ? metadata.badges.map(String).filter(Boolean) : [];
  $: options = publicationOptions(metadata, viewBlocks);
  $: localHeadingItems = buildTocItems(viewBlocks, 4);
  $: pageNamespace = selectedPage ? `${instanceNamespace}-${selectedPage}` : instanceNamespace;
  $: headingItems = namespaceTocItems(localHeadingItems, pageNamespace);
  $: internalLinkTargets = headingItems.reduce<Record<string, string>>((targets, item) => {
    targets[item.requestedAnchor] ??= item.anchor;
    return targets;
  }, {});
  $: overviewAnchor = hoistedHeader ? `${instanceNamespace}-overview` : `${pageNamespace}-overview`;
  $: tocItems = [
    ...(heroOwnsIdentity && !headingItems.some(item => item.label === 'Overview') ? [{ anchor: overviewAnchor, requestedAnchor: 'overview', label: 'Overview', level: 2 as const, block: identityFirst }] : []),
    ...headingItems.filter((item) => item.level <= options.tocDepth).map(item => ({
      ...item,
      label: item.block.type === 'section' && typeof item.block.eyebrow === 'string' && /^\d+$/.test(item.block.eyebrow)
        ? `${Number(item.block.eyebrow)}  ${item.label}` : item.label,
    })),
  ];
  $: decoratedBlocks = decorateBlocks(viewBlocks, headingItems, options, pageNamespace);
  $: heroTitle = identityFirst?.type === 'hero' ? blockTitle(identityFirst) : '';
  $: heroOwnsIdentity = Boolean(heroTitle);
  // Dashboard documents use their first section header as the presentation
  // title. Keep the host toolbar for actions, but do not duplicate that title
  // above the authored dashboard canvas.
  $: dashboardSectionOwnsIdentity = presentation === 'dashboard'
    && identityFirst?.type === 'section_header'
    && Boolean(blockTitle(identityFirst));
  $: markdownOwnsIdentity = identityFirst?.type === 'markdown'
    && /^#\s+\S/.test(blockText(identityFirst).trimStart());
  $: payloadOwnsIdentity = heroOwnsIdentity || dashboardSectionOwnsIdentity || markdownOwnsIdentity;
  $: headerBlock = hoistedHeader ? {
    ...hoistedHeader,
    // Link reference definitions render nothing, so the title keeps the ones the body defines.
    ...(titleSplit ? { content: [titleSplit[1], ...(titleSplit[2].match(/^ {0,3}\[[^\]\n]+\]:[ \t]*\S.*$/gm) ?? [])].join('\n\n') } : {}),
    __document_heading_level: documentHeadingLevel,
    ...(heroOwnsIdentity ? { __publication_anchor: overviewAnchor } : {}),
  } : null;
  $: documentBlocks = decoratedBlocks.map((block, index) => index === 0 && !hoistedHeader
    && ((block.type === 'hero' && heroOwnsIdentity) || (block.type === 'section_header' && dashboardSectionOwnsIdentity))
    ? { ...block, __document_heading_level: documentHeadingLevel, ...(heroOwnsIdentity ? { __publication_anchor: `${pageNamespace}-overview` } : {}) }
    : block);
  $: publicationContext.set(buildCitationRegistry(viewBlocks, normalized.sources, pageNamespace));
  $: showToc = options.showToc;
  $: documentHeadingLevel = surface === 'embedded' && !fullOpen ? 2 : 1;
  $: chatFlow = conversational && surface === 'embedded' && !exportMode;
  // Only the inline chat card keeps its contents rail on the right; every full view has the left toggle.
  $: chatCardFlow = chatFlow && !hosted;
  // Plain embedded cards show the title in their own toolbar, above the page bar.
  $: toolbarShowsTitle = !fullscreenOnly && !hosted && !chatFlow && surface !== 'standalone';
  export let fullOpen = false;
  let inlineExpanded = !collapsedByDefault;
  let tocOpen = false;
  let tocChosen = false;
  let readingProgress = 0;
  let copied = false;
  let copyError = '';
  let copyResetTimer: ReturnType<typeof setTimeout> | null = null;
  let systemDark = true;
  let appTheme: string | null = null;
  let appFamily: string | null = null;
  $: appearanceContext = appearanceSurface ?? surface;
  $: viewerFamily = appearanceContext === 'embedded' ? appFamily
    : (exportMode ? null : accountAppearance?.theme_family) ?? publicationThemeFamily;
  $: resolvedViewerTheme = resolveViewerTheme($viewerTheme, appearanceContext, appTheme, systemDark, exportMode ? null : accountAppearance);
  let root: HTMLDivElement;
  let modalPanel: HTMLDivElement;
  export let lastFocusedElement: HTMLElement | null = null;
  let overlayId: string | null = null;
  let unregisterOverlay: (() => void) | null = null;
  const openLightbox = lightboxOwner();
  let mermaidRenderQueued = false;
  let mermaidRenderRunning = false;
  let mermaidRenderPending = false;
  let mermaidGeneration = 0;
  let mermaidDisposed = false;
  let inlineTocWide = false;
  let rootResizeObserver: ResizeObserver | null = null;
  let rootResizeFrame = 0;
  let collapseIdentity = '';

  $: { documentBlocks; resolvedViewerTheme; fullOpen; inlineExpanded; invalidateMermaidRender(); }

  function invalidateMermaidRender() {
    mermaidGeneration += 1;
  }

  $: {
    const nextCollapseIdentity = `${instanceId}\u0000${title}`;
    if (nextCollapseIdentity !== collapseIdentity) {
      collapseIdentity = nextCollapseIdentity;
      inlineExpanded = !collapsedByDefault;
      tocOpen = false;
      tocChosen = false;
    }
  }

  function replaceFragment(fragment: string) {
    // An export shown in a host's `about:srcdoc` iframe (or a sandboxed frame) has no address of its own:
    // replaceState throws there, and there is no address bar to keep in sync.
    if (location.protocol === 'about:' || window.origin === 'null') return;
    history.replaceState(history.state, '', selectedPage ? `#${selectedPage}` : fragment);
  }

  function navigateToc(item: (typeof tocItems)[number]) {
    const visibleRoot = fullOpen ? modalPanel : root;
    const target = visibleRoot?.querySelector<HTMLElement>(`#${item.anchor}`);
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    target?.scrollIntoView?.({ behavior: reduced ? 'auto' : 'smooth', block: 'start' });
    target?.focus?.({ preventScroll: true });
    requestAnimationFrame(() => target?.focus?.({ preventScroll: true }));
    replaceFragment(`#${item.anchor}`);
  }

  async function openContextualToc() {
    if (showToc) { tocChosen = true; tocOpen = true; rememberContents(true); }
    await tick();
    const visibleRoot = fullOpen ? modalPanel : root;
    visibleRoot?.querySelector<HTMLButtonElement>('aside.rich-toc button[aria-label="Close table of contents"]')?.focus({ preventScroll: true });
  }

  // Following a section link closes a narrow drawer, which is not the reader choosing to keep Contents closed.
  function closeToc(info?: { navigated?: boolean }) { tocChosen = true; tocOpen = false; if (!info?.navigated) rememberContents(false); }
  // Contents open collapsed at every width; only the reader's explicit toggle is remembered (the inline chat card
  // keeps its own layout rule).
  function contentsOpenByDefault() { return chatCardFlow ? true : chosenPanel('contents') === true; }
  function rememberContents(open: boolean) { if (!chatCardFlow) rememberPanel('contents', open); }
  function toggleToc() { if (tocOpen) closeToc(); else void openContextualToc(); }
  // A viewer that owns the toolbar around this document (Library artifacts) shows the contents toggle.
  const contentsBridge = getContentsBridge();
  $: contentsBridge?.set(showToc && !fullscreenOnly
    ? { open: tocOpen, toggle: toggleToc, items: tocItems, navigate: navigateToc } : null);
  onDestroy(() => contentsBridge?.set(null));
  $: ownsToolbar = !fullscreenOnly && !fullOpen && (surface === 'standalone' || (hosted && showHostedHeader));
  $: identityAuthored = metadata.viewer_identity && typeof metadata.viewer_identity === 'object'
    ? metadata.viewer_identity as Record<string, unknown> : {};
  $: identityLabel = typeof identityAuthored.label === 'string' ? identityAuthored.label.trim() : '';
  const identityIcons = new Set(['activity', 'alert', 'calendar', 'check', 'clock', 'external', 'info', 'trend_down', 'trend_up', 'arrow_up_right']);
  $: identityIconSpec = identityAuthored.icon && typeof identityAuthored.icon === 'object' ? identityAuthored.icon as Record<string, unknown> : {};
  $: identityIcon = typeof identityIconSpec.name === 'string' && identityIcons.has(identityIconSpec.name) ? identityIconSpec.name : '';
  $: identityIconAlt = typeof identityIconSpec.alt === 'string' ? identityIconSpec.alt.trim() : '';
  // An image icon is a manifest key: it loads through this surface's authorized media route.
  $: identityIconSrc = typeof identityIconSpec.key === 'string' ? authorizedMediaUrlFor(identityIconSpec.key) : '';
  $: identityIconValue = identityIcon
    ? { kind: 'name' as const, name: identityIcon, alt: identityLabel ? '' : identityIconAlt }
    : identityIconSrc ? { kind: 'image' as const, alt: identityLabel ? '' : identityIconAlt } : null;
  // The document accent: authored, or the hue derived from an image icon when the payload was written.
  // Resolved and applied by a lazy module, loaded only by documents that can have one (an authored accent or an image icon).
  let applyAccent: typeof import('./rich-accent-styles').applyAccent | undefined;
  $: if (identityAuthored.accent || identityIconSpec.key) void import('./rich-accent-styles').then(module => { applyAccent = module.applyAccent; });
  $: applyAccent?.([root, fullOpen && modalPanel?.parentElement], identityAuthored, normalized.media_manifest);
  // The icon sits above the title in every full view; the inline chat card keeps its own treatment.
  $: headerView = fullOpen || (!chatCardFlow && (surface === 'standalone' || hosted));
  // The icon rides inside the document's own title (a block title or the plain document title), left of its
  // first line; a title written as Markdown cannot carry it, so that header keeps the icon on its own line above.
  const titleIconSlot = provideTitleIcon();
  // A reader that fills the screen (fullscreen view, standalone page) gives the browser's status bar and bottom
  // toolbar area its own colours, so no band of the app's chrome colour shows around it.
  let releaseChrome = () => {};
  function syncReaderChrome(target: HTMLElement | null | undefined) {
    releaseChrome();
    releaseChrome = target ? adoptReaderChrome(target) : () => {};
  }
  $: syncReaderChrome(exportMode ? null : fullOpen ? modalPanel?.parentElement : surface === 'standalone' ? root : null);
  onDestroy(() => releaseChrome());
  $: titleCarriesIcon = headerView && !!identityIconValue && !markdownOwnsIdentity;
  $: titleIconSlot.set(titleCarriesIcon && identityIconValue ? { icon: identityIconValue, src: identityIconSrc } : null);
  $: plainTitleLead = !payloadOwnsIdentity && titleCarriesIcon && identityIconValue ? { icon: identityIconValue, src: identityIconSrc } : null;
  // The name the capsule shows: the hero title of an unpaged payload that owns its identity, else the document title.
  $: capsuleTitle = payloadOwnsIdentity && !pages.length ? blockTitle(viewBlocks[0]) || effectiveTitle : effectiveTitle;

  function toggleInlineDocument() {
    inlineExpanded = !inlineExpanded;
    if (!inlineExpanded) tocOpen = false;
  }

  /**
   * The full-view modal is portaled to `document.body` (see `use:portal`
   * below) so it can escape the `isolation: isolate` stacking context on
   * `.rich-deliverable`. That means it is no longer a DOM descendant of
   * `root` once open, so any logic that used to find its content via
   * `root.querySelectorAll(...)` needs to also scan `modalPanel`.
   */
  function scopedRoots(): HTMLDivElement[] {
    return [root, modalPanel].filter((el): el is HTMLDivElement => Boolean(el));
  }

  function rewriteInternalLinks() {
    for (const scope of scopedRoots()) {
      for (const link of scope.querySelectorAll<HTMLAnchorElement>('a[href^="#"]')) {
        const fragment = link.getAttribute('href')?.slice(1) ?? '';
        const target = internalLinkTargets[fragment];
        if (target) link.setAttribute('href', `#${target}`);
      }
    }
  }

  function handleRootClick(event: MouseEvent) {
    const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>('a[href^="#"]') : null;
    if (!link) return;
    const scope = scopedRoots().find((candidate) => candidate.contains(link));
    if (!scope) return;
    const target = scope.querySelector<HTMLElement>(link.getAttribute('href') ?? '');
    if (!target) return;
    event.preventDefault();
    target.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    target.focus({ preventScroll: true });
    replaceFragment(link.getAttribute('href') ?? '');
  }

  /** Mirrors `root`'s click-to-navigate handling for the portaled modal
   * panel, since it is no longer a descendant of `root` once open. */
  function bindPanelInteractions(node: HTMLDivElement): { destroy(): void } {
    node.addEventListener('click', handleRootClick, true);
    const stopThemeObservation = observeViewerTheme(node, refreshMermaidTheme);
    return {
      destroy(): void {
        node.removeEventListener('click', handleRootClick, true);
        stopThemeObservation();
      },
    };
  }

  async function copyFallback() {
    copied = false;
    copyError = '';
    try {
      if (!navigator.clipboard) throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(content || JSON.stringify(normalized, null, 2));
      copied = true;
      if (copyResetTimer) clearTimeout(copyResetTimer);
      copyResetTimer = setTimeout(() => copied = false, 1500);
    } catch {
      copyError = 'Could not copy document. Check clipboard permissions and try again.';
    }
  }

  async function renderMermaidFallbacks() {
    const generation = mermaidGeneration;
    await tick();
    if (mermaidDisposed || generation !== mermaidGeneration) return;
    const scopes = scopedRoots();
    const nodes = scopes.flatMap((scope) => Array.from(scope.querySelectorAll<HTMLElement>('pre[data-mermaid-source]')));
    if (nodes.length === 0) return;
    const sources = new Map(nodes.map((node) => [node, node.textContent]));
    const isCurrent = (node: HTMLElement) => !mermaidDisposed && generation === mermaidGeneration
      && node.isConnected && sources.get(node) === node.textContent
      && scopes.some((scope) => scopedRoots().includes(scope) && scope.contains(node));
    try {
      const { renderMermaidPresentation, diagramLightboxImage } = await import('./mermaid-presentation');
      if (!nodes.some(isCurrent)) return;
      await renderMermaidPresentation(nodes, fullOpen ? modalPanel : root, instanceNamespace, isCurrent, (node, presentation) => {
        if (isCurrent(node)) node.replaceWith(presentation);
      }, (wrapper) => {
        const image = diagramLightboxImage(wrapper);
        if (image) void openLightbox([image], 0, { label: image.alt, returnFocus: wrapper }).catch(() => {});
      });
    } catch {
      // Mermaid is optional at runtime; source fallback remains usable.
    }
  }

  function scheduleMermaidRender() {
    if (mermaidDisposed) return;
    if (mermaidRenderRunning) {
      mermaidRenderPending = true;
      return;
    }
    if (mermaidRenderQueued) return;
    mermaidRenderQueued = true;
    queueMicrotask(async () => {
      mermaidRenderQueued = false;
      if (mermaidDisposed) return;
      mermaidRenderRunning = true;
      try {
        await renderMermaidFallbacks();
      } finally {
        mermaidRenderRunning = false;
        if (mermaidRenderPending) {
          mermaidRenderPending = false;
          scheduleMermaidRender();
        }
      }
    });
  }

  function refreshMermaidTheme() {
    if (mermaidDisposed) return;
    invalidateMermaidRender();
    for (const scope of scopedRoots()) {
      for (const wrapper of scope.querySelectorAll<HTMLElement>('.rich-mermaid[data-mermaid-source]')) {
        const source = document.createElement('pre');
        source.dataset.mermaidSource = wrapper.dataset.mermaidSource;
        source.dataset.mermaidId = wrapper.dataset.mermaidId;
        source.textContent = wrapper.dataset.mermaidSource ?? '';
        wrapper.replaceWith(source);
      }
    }
    scheduleMermaidRender();
  }

  onMount(() => {
    loadViewerTheme();
    if (fullscreenOnly || fullOpen) void openFullView();
    const query = window.matchMedia?.('(prefers-color-scheme: dark)');
    systemDark = query?.matches ?? true;
    const change = (event: MediaQueryListEvent) => systemDark = event.matches;
    query?.addEventListener('change', change);
    const updateAppTheme = () => {
      appTheme = document.documentElement.getAttribute('data-resolved-theme');
      appFamily = document.documentElement.getAttribute('data-theme-family');
    };
    updateAppTheme();
    const stopThemeObservation = observeViewerTheme(root, () => {
      updateAppTheme();
      refreshMermaidTheme();
    });
    root.addEventListener('click', handleRootClick, true);
    root.addEventListener('rich-toc-request', openContextualToc);
    rewriteInternalLinks();
    scheduleMermaidRender();
    if (typeof ResizeObserver !== 'undefined') {
      // The contents layout follows the width, and switching it moves the very elements being observed.
      // Applied in a later frame, and only when the width class changed, so the observer never feeds itself
      // (otherwise the browser raises "ResizeObserver loop completed with undelivered notifications").
      let measured = false;
      rootResizeObserver = new ResizeObserver(([entry]) => {
        const wide = (entry?.contentRect.width ?? 0) >= 960;
        cancelAnimationFrame(rootResizeFrame);
        rootResizeFrame = requestAnimationFrame(() => {
          if (measured && wide === inlineTocWide) return;
          measured = true;
          const wasWide = inlineTocWide;
          inlineTocWide = wide;
          if (chatFlow && wasWide && !inlineTocWide) {
            tocOpen = false;
            tocChosen = false;
          } else if (!tocChosen) tocOpen = inlineTocWide && contentsOpenByDefault();
        });
      });
      rootResizeObserver.observe(root);
    }
    return () => {
      query?.removeEventListener('change', change);
      stopThemeObservation();
    };
  });
  afterUpdate(() => {
    rewriteInternalLinks();
    scheduleMermaidRender();
  });
  onDestroy(() => {
    mermaidDisposed = true;
    invalidateMermaidRender();
    mermaidRenderPending = false;
    root?.removeEventListener('click', handleRootClick, true);
    root?.removeEventListener('rich-toc-request', openContextualToc);
    unregisterOverlay?.();
    rootResizeObserver?.disconnect();
    cancelAnimationFrame(rootResizeFrame);
    if (copyResetTimer) clearTimeout(copyResetTimer);
  });
  $: if (fullOpen) scheduleMermaidRender();
  $: if (liveMounted && fullscreenOnly !== activeFullscreenOnly) {
    activeFullscreenOnly = fullscreenOnly;
    if (fullscreenOnly) void openFullView();
    else {
      // The host widened past the phone range: the inline reader replaces the fullscreen one, taking its toolbar
      // (and any focus in it) with it. Keyboard focus moves to the new toolbar's ⋯ trigger once it has mounted.
      const hadFocus = !!modalPanel?.contains(document.activeElement);
      fullOpen = false;
      if (hadFocus) {
        let tries = 0;
        const focusToolbar = () => {
          const trigger = root?.querySelector<HTMLElement>('[data-testid="document-toolbar"] [aria-label="More document actions"]');
          if (trigger) trigger.focus({ preventScroll: true });
          else if (tries++ < 30) requestAnimationFrame(focusToolbar);
        };
        requestAnimationFrame(focusToolbar);
      }
    }
  }

  $: if (fullOpen && !unregisterOverlay) {
    const handle = registerOverlay({ kind: 'fullscreen', blocksChrome: true, root: () => modalPanel });
    overlayId = handle.id;
    unregisterOverlay = handle.unregister;
  }

  $: if (!fullOpen && unregisterOverlay) {
    unregisterOverlay();
    unregisterOverlay = null;
    overlayId = null;
  }

  async function openFullView() {
    // A keyed revision replacement reopens an existing fullscreen view.
    if (!fullOpen) {
      lastFocusedElement = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    }
    tocOpen = window.innerWidth >= 960 && contentsOpenByDefault();
    fullOpen = true;
    await tick();
    (modalPanel?.querySelector<HTMLButtonElement>('[aria-label="Close"]') ?? modalPanel)?.focus();
  }

  async function closeFullView() {
    // A host-owned fullscreen reader (Library, link, window) is dismissed by its host, which may refuse while it saves.
    if (fullscreenOnly && onCloseFullscreen) { onCloseFullscreen(); return; }
    fullOpen = false;
    const restoreTarget = lastFocusedElement;
    lastFocusedElement = null;
    await tick();
    const target = restoreTarget?.isConnected ? restoreTarget : root?.querySelector<HTMLElement>('[aria-label="Open fullscreen"]');
    target?.focus({ preventScroll: true });
    onCloseFullscreen?.();
  }

  function focusableModalElements(): HTMLElement[] {
    const nodes = modalPanel?.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    ) ?? [];
    const visible = Array.from(nodes).filter((node) => node.offsetParent !== null);
    // Keep the dialog panel in the focus cycle for single-action modals.
    return modalPanel && modalPanel.tabIndex >= 0 ? [modalPanel, ...visible] : visible;
  }

  function handleKeydown(event: KeyboardEvent) {
    if (!fullOpen || !isTopOverlay(overlayId)) return;
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'f') return;
    // The toolbar's contents list handles its own keys (arrows, Escape closes only the list).
    if (event.target instanceof Element && event.target.closest('.document-title-contents, [data-testid="document-sidebar"][role="dialog"]')) return;
    if (event.key === 'Escape' && event.target instanceof Element && event.target.closest('[data-find-bar]')) return;
    if (event.key === 'Escape' && event.target instanceof Element && event.target.closest('.download-menu[open], .chat-document-more[open], .revision-switcher[open], .row-action-menu[open]')) return;
    event.stopPropagation();
    if (event.key === 'Escape') {
      closeFullView();
      return;
    }
    if (event.key !== 'Tab') return;
    const focusable = focusableModalElements();
    if (focusable.length === 0) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }
</script>

{#snippet chatPanel()}
  {#if chatView}
    {#await import('./DocumentChatPanel.svelte') then module}
      <svelte:component this={module.default} view={chatView} params={currentChatParams} heading={false} />
    {/await}
  {/if}
{/snippet}

{#snippet insight(onOpenRun: () => void, sheet = false)}
  {#if hasDetails}
  {#await import('./RichDetailsPanel.svelte') then module}
    <svelte:component this={module.default} {sheet} openLive={detailsOpen === 'live'} onClose={() => { detailsOpen = false; }} id={$liveState.result?.deliverable_id ?? instanceId}
      viewUrl={surface === 'standalone' ? standaloneUrl || pdfUrl : ''} payload={livePayload ?? payload} {accessorConversationId}
      onOpenRun={() => { detailsOpen = false; onOpenRun(); }} />
  {/await}
  {/if}
{/snippet}

<div
  bind:this={root}
  inert={fullOpen}
  aria-hidden={fullOpen ? 'true' : undefined}
  class:compact
  class:embedded={surface === 'embedded'}
  class:hosted
  class:hostedHeader={hosted && showHostedHeader}
  class:conversational={chatFlow}
  class="rich-deliverable"
  class:theme-palette={Boolean(viewerFamily)}
  data-theme-family={viewerFamily}
  data-resolved-theme={viewerFamily ? resolvedViewerTheme : undefined}
  class:pulse={presentation === 'pulse'}
  class:dashboard={presentation === 'dashboard'}
  data-presentation={presentation}
  data-rich-density={density}
  data-rich-canvas={canvas}
  data-rich-instance={instanceNamespace}
  data-has-contextual-toc={showToc ? 'true' : undefined}
  data-inline-toc-layout={inlineTocWide ? 'sidebar' : 'drawer'}
  data-testid="rich-deliverable"
  data-find-container={hosted ? undefined : ''}
  data-viewer-theme={resolvedViewerTheme}
>
  {#if !fullscreenOnly && !fullOpen && (surface === 'standalone' || (hosted && showHostedHeader))}
    {@render viewerHeader(false)}
  {/if}

  {#if !fullscreenOnly && !hosted && !chatFlow}
  <header data-find-toolbar={surface === 'standalone' ? undefined : ''} class="rich-toolbar" class:actions-only={(payloadOwnsIdentity && inlineExpanded) || surface === 'standalone'} data-testid="rich-deliverable-toolbar">
    {#if surface !== 'standalone' && (!payloadOwnsIdentity || !inlineExpanded)}
    <div>
      {#if eyebrow}<span class="rich-eyebrow">{@html renderInlineMarkdown(eyebrow)}</span>{/if}
      <!-- Documents inside an app page sit below the page title. -->
      {#if identityIconValue}
        <div class="rich-toolbar-heading" data-testid="rich-card-heading">
          {@render titleIcon()}
          <svelte:element this={documentHeadingLevel === 1 ? 'h1' : 'h2'} class="document-toolbar-title">{@html renderInlineMarkdown(effectiveTitle || 'Deliverable')}</svelte:element>
        </div>
      {:else}
      <svelte:element this={documentHeadingLevel === 1 ? 'h1' : 'h2'} class="document-toolbar-title">{@html renderInlineMarkdown(effectiveTitle || 'Deliverable')}</svelte:element>
      {/if}
      {#if subtitle}<p>{@html renderInlineMarkdown(subtitle)}</p>{/if}
      {#if badges.length > 0}
        <div class="rich-badges">{#each badges as badge}<span>{@html renderInlineMarkdown(badge)}</span>{/each}</div>
      {/if}
    </div>
    {/if}
    {#if surface === 'embedded'}{@render documentActions()}{/if}
  </header>
  {/if}
  {#snippet documentAudio()}
    {#if !exportMode && audioEnabled}
      {#if audioControls}{@render audioControls()}
      {:else if /^(dlv|art|att|doc|img)_[0-9a-f]{32}$/.test(instanceId)}
        <DeferredView load={() => import('../DeliverableAudio.svelte')} label="Loading audio controls…">
          {#snippet children(loaded)}
            <loaded.default sourceRef={instanceId} client={audioClient} rich />
          {/snippet}
        </DeferredView>
      {/if}
    {/if}
  {/snippet}
  {#snippet chatToggle()}
    <!-- Loaded with the chat view: the toolbar entry exists only for documents that declare a chat. -->
    {#if chatView && chatSurface}{#await import('./DocumentChatToggle.svelte') then module}<module.default view={chatView} />{/await}{/if}
  {/snippet}
  {#snippet chatMenuItem()}
    {#if chatView && chatSurface}{#await import('./DocumentChatToggle.svelte') then module}<module.default view={chatView} menu />{/await}{/if}
  {/snippet}
  {#snippet documentControls()}
    <!-- Inline chat/Work documents share the conversation's commenting; only opened views get comment mode. -->
    {#if !exportMode && surface !== 'embedded' && FeedbackIndicator}<FeedbackIndicator />{/if}
    {@render chatToggle()}
    {@render documentAudio()}
  {/snippet}
  {#snippet fullViewControls()}
    {#if !exportMode && FeedbackIndicator}<FeedbackIndicator />{/if}
    {@render chatToggle()}
    {@render documentAudio()}
  {/snippet}

  {#snippet documentBody()}
    <div class="rich-body" data-testid="rich-deliverable-body">
      {#if exportMode || (surface === 'standalone' && embeddedDocumentUrl)}
        {@render documentContents()}
      {:else}
        <DocumentFind bind:this={documentFind} primary={hosted || fullOpen || surface === 'standalone'} identity={normalized}>
          {@render documentContents()}
        </DocumentFind>
      {/if}
    </div>
  {/snippet}
  {#snippet documentContents()}
      {#if expiredLink}<p class="preview-notice" role="status"><strong>Shared link expired</strong> — viewing through your authenticated owner access.</p>{/if}
       {#if chatCardFlow && !fullOpen && identityIconValue && (paged || payloadOwnsIdentity)}
         <!-- The authored title (hero, dashboard header, leading H1 or page header) follows. -->
         <div class="rich-title-icon">{@render titleIcon()}</div>
       {:else if headerView && identityIconValue && !titleCarriesIcon}
         <div class="rich-title-icon rich-header-icon" data-testid="rich-header-icon">{@render titleIcon()}</div>
       {/if}
       {@render pagedTop()}
       {#if !paged && (surface === 'standalone' || chatFlow || fullOpen) && !payloadOwnsIdentity}
        {#if eyebrow}<span class="rich-eyebrow">{@html renderInlineMarkdown(eyebrow)}</span>{/if}
        {#if chatFlow && !headerView && identityIconValue}
          <div class="rich-title-row">{@render titleIcon()}<svelte:element this={documentHeadingLevel === 1 ? 'h1' : 'h2'} class="document-title">{@html renderInlineMarkdown(effectiveTitle || 'Deliverable')}</svelte:element></div>
        {:else}
        <svelte:element this={documentHeadingLevel === 1 ? 'h1' : 'h2'} class="document-title" class:has-title-icon={!!plainTitleLead}>{#if plainTitleLead}<RichTitleLead lead={plainTitleLead} /><span class="rich-title-text">{@html renderInlineMarkdown(effectiveTitle || 'Deliverable')}</span>{:else}{@html renderInlineMarkdown(effectiveTitle || 'Deliverable')}{/if}</svelte:element>
        {/if}
        {#if subtitle}<p class="document-lede">{@html renderInlineMarkdown(subtitle)}</p>{/if}
        {#if badges.length > 0}
          <div class="rich-badges">{#each badges as badge}<span>{@html renderInlineMarkdown(badge)}</span>{/each}</div>
        {/if}
      {/if}
      {#if surface === 'standalone' && embeddedDocumentUrl}
        <iframe src={embeddedDocumentUrl} title="Artifact preview" sandbox="allow-scripts" referrerpolicy="no-referrer" class="artifact-document-frame"></iframe>
       {:else if viewBlocks.length > 0 || (exportMode && paged)}
        <div role={paged ? 'tabpanel' : undefined}
          id={`${instanceNamespace}-pages-panel-${selectedPage}`}
          aria-labelledby={paged ? `${instanceNamespace}-pages-tab-${selectedPage}` : undefined}>
        {#key selectedPage}
          <FeedbackWorkspace><RichBlockList blocks={documentBlocks} sources={normalized.sources} mediaUrlFor={authorizedMediaUrlFor} /></FeedbackWorkspace>
        {/key}
        </div>
      {:else}
        <div class="rich-fallback">{@html renderMarkdown(content)}</div>
      {/if}
  {/snippet}
  {#snippet titleIcon()}
    <!-- Decorative next to the title, which already names the document. -->
    <DeliverableIcon icon={identityIconValue ? { ...identityIconValue, alt: '' } : null} src={identityIconSrc}>
      {#snippet fallback()}<Newspaper size={15} aria-hidden="true" />{/snippet}
    </DeliverableIcon>
  {/snippet}
  {#snippet identityChip()}
    {#if identityIconValue}
      <DeliverableIcon icon={identityIconValue} src={identityIconSrc}>
        {#snippet fallback()}<Newspaper size={15} aria-hidden="true" />{/snippet}
      </DeliverableIcon>
    {/if}{#if identityLabel && identityLabel !== capsuleTitle}<span class="identity-label">{identityLabel}</span>{/if}
  {/snippet}
  {#snippet detailsToggleControl()}
    {#await import('./RichDetailsToggle.svelte') then module}
      <module.default open={details ? details.open : !!detailsOpen} onToggle={toggleDetails} onLive={showLiveStatus} />
    {/await}
  {/snippet}
  {#snippet viewerHeader(fullscreen: boolean)}
    <!-- Loaded after the first paint: the chat's critical path only carries the inline card. -->
    {#await import('../document/DocumentToolbar.svelte') then toolbar}
    <svelte:component this={toolbar.default} title={capsuleTitle}
      safeTop={fullscreen || surface === 'standalone'} toc={showToc} flat {tocOpen} hostable={inWindow && !fullscreen}
      onToggleToc={toggleToc} contents={showToc ? tocItems : []} onNavigateContents={navigateToc} hasActions={!exportMode}
      themeToggle={surface === 'standalone' && !exportMode} identity={identityLabel || identityIconValue ? identityChip : undefined}
      pages={paged ? pages : []} {selectedPage} onSelectPage={choosePage} chat={chatView ?? undefined}>
      {#if !exportMode}{@render documentActions(true, fullscreen)}{/if}
    </svelte:component>
    {/await}
    {#if inWindow && !fullscreen}
      {#await import('./RichHostedLiveBadge.svelte') then badge}<badge.default onLive={showLiveStatus} />{/await}
    {/if}
  {/snippet}
  <!-- The document header, then the page bar. Both sit in the searchable body, above the page content. -->
  {#snippet pagedTop()}
    {#if paged}
      {#if hoistedHeader || (!payloadOwnsIdentity && (fullOpen || !toolbarShowsTitle))}
        <div class="rich-paged-header" data-testid="rich-document-header">
          {#if headerBlock}
            <RichBlockList blocks={[headerBlock]} sources={normalized.sources} mediaUrlFor={authorizedMediaUrlFor} />
          {:else}
            {#if eyebrow}<span class="rich-eyebrow">{@html renderInlineMarkdown(eyebrow)}</span>{/if}
            <svelte:element this={documentHeadingLevel === 1 ? 'h1' : 'h2'} class="document-title" class:has-title-icon={!!plainTitleLead}>{#if plainTitleLead}<RichTitleLead lead={plainTitleLead} /><span class="rich-title-text">{@html renderInlineMarkdown(effectiveTitle || 'Deliverable')}</span>{:else}{@html renderInlineMarkdown(effectiveTitle || 'Deliverable')}{/if}</svelte:element>
            {#if subtitle}<p class="document-lede">{@html renderInlineMarkdown(subtitle)}</p>{/if}
            {#if badges.length > 0}
              <div class="rich-badges">{#each badges as badge}<span>{@html renderInlineMarkdown(badge)}</span>{/each}</div>
            {/if}
          {/if}
        </div>
      {/if}
      {@render pageNavigation()}
    {/if}
  {/snippet}
  {#snippet pageNavigation()}
    {#if paged}
      {#await import('./RichPageNavigation.svelte') then module}
        <svelte:component this={module.default} {pages} selected={selectedPage}
          prefix={`${instanceNamespace}-pages`} onChange={choosePage} onReselect={() => void showPage()} sticky={!headerView || (inWindow && !fullOpen)} />
      {/await}
    {/if}
  {/snippet}
  {#snippet documentActions(opened = false, fullscreen = false)}
    <DocumentActions toolbar={opened} onSearch={embeddedDocumentUrl ? undefined : searchDocument} openFullView={!opened && surface === 'embedded' ? openFullView : undefined} copyDocument={copyFallback} {copied}
      pdfUrl={downloadPdfUrl} htmlUrl={downloadHtmlUrl} markdownUrl={downloadMarkdownUrl} {internalUrl}
      onLiveApp={liveAppUrl ? () => { liveAppOpen = true; } : undefined} standaloneUrl={surface === 'embedded' ? standaloneUrl : ''} createLink={viewLinkCallback}
      collapsible={!opened && collapsedByDefault} {inlineDisclosure} expanded={inlineExpanded} controlsId={`${instanceNamespace}-inline-document`} toggleExpanded={toggleInlineDocument}
      {extraActions} {revisionControls} {menuActions} chatItem={opened && !(inWindow && !fullscreen) ? chatMenuItem : undefined} detailsToggle={opened && detailsToggleShown && !(inWindow && !fullscreen) ? detailsToggleControl : undefined} onShowDetails={showDetailsAction ? () => { detailsOpen = true; } : undefined} {inLibrary}
      onClose={fullscreen ? closeFullView : inWindow ? undefined : onCloseViewer ?? closePreview ?? undefined}
      audioControls={opened ? fullViewControls : documentControls} />
  {/snippet}
  {#if !fullscreenOnly && !chatFlow && showToc && !ownsToolbar && !contentsBridge && (!inlineTocWide || !tocOpen)}
    <div class="rich-hosted-navigation">
      <button class="document-icon-action" type="button" aria-label="Open table of contents" title="Open table of contents" aria-expanded={tocOpen} on:click={openContextualToc}><ViewerIcon name="collapse" /></button>
    </div>
  {/if}
  {#if copyError}<p class="rich-action-error" role="alert">{copyError}</p>{/if}

  {#if !fullscreenOnly && !fullOpen && inlineExpanded}
  <div
    id={`${instanceNamespace}-inline-document`}
    class:has-toc={showToc && tocOpen}
    class:inline-toc-sidebar={showToc && inlineTocWide && tocOpen}
    class:chat-toc-enabled={chatCardFlow && showToc}
    class="rich-document rich-inline-document"
    data-testid="rich-deliverable-inline-document"
  >
    {#if showToc}
      <RichToc
        items={tocItems}
        onNavigate={navigateToc}
        bind:open={tocOpen}
        onClose={closeToc}
        bind:progress={readingProgress}
        layout={inlineTocWide ? 'sidebar' : 'drawer'}
        visible={inlineTocWide ? tocOpen : true}
        dismissibleSidebar={true}
        side={chatCardFlow ? 'right' : 'left'}
        theme={resolvedViewerTheme}
        family={viewerFamily}
        documentRoot={() => root}
      />
    {/if}

    {@render documentBody()}
    {#if chatCardFlow && showToc && (!inlineTocWide || !tocOpen)}
      <div class="chat-toc-rail">
        <button class="copy-icon-button" type="button" aria-label="Open table of contents" title="Contents"
          aria-expanded={tocOpen} on:click={openContextualToc}><ViewerIcon name="collapse" /></button>
      </div>
    {/if}
  </div>
  {#if hosted}{@render sidePanel?.(insight, chatDock)}{/if}
  {/if}

  {#if !fullscreenOnly && chatFlow && !hosted}
    {#if !inlineExpanded}
      {#if identityIconValue}
        <div class="rich-title-row chat-summary-row">{@render titleIcon()}<svelte:element this={documentHeadingLevel === 1 ? 'h1' : 'h2'} class="chat-document-summary">{effectiveTitle || 'Deliverable'}</svelte:element></div>
      {:else}
        <svelte:element this={documentHeadingLevel === 1 ? 'h1' : 'h2'} class="chat-document-summary">{effectiveTitle || 'Deliverable'}</svelte:element>
      {/if}
    {/if}
    <footer class="chat-document-footer" data-find-toolbar data-testid="chat-document-footer">
      {@render footer?.()}
      {@render documentActions()}
    </footer>
  {/if}

  {#if fullOpen}
    <div
      class="rich-full"
      class:pulse={presentation === 'pulse'}
      class:dashboard={presentation === 'dashboard'}
      use:portal
      role="dialog"
      aria-modal="true"
      tabindex="-1"
      aria-label={effectiveTitle || 'Document full view'}
      data-testid="rich-deliverable-full-view"
      data-find-container
      data-presentation={presentation}
      data-rich-density={density}
      data-rich-canvas={canvas}
      data-viewer-theme={resolvedViewerTheme}
      class:theme-palette={Boolean(viewerFamily)}
      data-theme-family={viewerFamily}
      data-resolved-theme={viewerFamily ? resolvedViewerTheme : undefined}
      on:keydown|capture={handleKeydown}
    >
      <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
      <div class="rich-full-panel" bind:this={modalPanel} tabindex="0" use:bindPanelInteractions>
         {#if copyError}<p class="rich-action-error" role="alert">{copyError}</p>{/if}
        <div class="rich-full-body">
              <div class:has-toc={showToc && tocOpen} class="rich-document">
                <!-- Inside the document column, so the toolbar never spans the details or comments panel beside it. -->
                {@render viewerHeader(true)}
                {#if showToc}
                    <RichToc items={tocItems} onNavigate={navigateToc} bind:open={tocOpen} bind:progress={readingProgress} onClose={closeToc} layout="auto" visible={tocOpen} side="left" dismissibleSidebar={true} theme={resolvedViewerTheme} family={viewerFamily} documentRoot={() => modalPanel} />
                {/if}

            {@render documentBody()}
          </div>
          {@render sidePanel?.(insight, chatDock)}
        </div>
      </div>
    </div>
  {/if}
</div>

{#if detailsOpen && hasDetails && !exportMode && !details}
  <div use:portal class="rich-action-overlay">{@render insight(() => {}, true)}</div>
{/if}

{#if chatView}
  <div use:portal class="rich-action-overlay"><DocumentChatOverlay view={chatView} params={currentChatParams} /></div>
{/if}

{#if liveAppOpen && liveAppUrl}
  {#await import('./live-export/LiveAppExportDialog.svelte') then dialog}
    <dialog.default url={liveAppUrl} sources={Object.keys(normalizedPayload.data_sources ?? {})}
      hasMap={richHasBlock(normalizedPayload, 'map')} onClose={() => { liveAppOpen = false; }} />
  {/await}
{/if}
{#if !exportMode && instanceId && actionClient !== null}
  <!-- Keep the shared action sheet outside clipped hosts and above fullscreen. -->
  <div use:portal bind:this={actionOverlayHost} class="rich-action-overlay">
  {#await import('./ActionRunsPanel.svelte') then module}
    <svelte:component this={module.default}
      id={liveRevisionId || instanceId}
      definitions={normalizedPayload.actions ?? {}} client={actionClient} />
  {:catch}
    <p role="alert">Could not load action controls.</p>
  {/await}
  </div>
{/if}

<style>
  .rich-action-overlay { position: relative; z-index: 2147483001; }
  .artifact-document-frame { display: block; width: 100%; min-height: 75dvh; border: 0; background: white; }
  .rich-deliverable.hosted {
    border: 0; border-radius: 0; box-shadow: none; background: transparent;
  }
  .rich-deliverable.hostedHeader {
    display: grid; grid-template-columns: minmax(0, 1fr) auto;
  }
  /* The toolbar and document share the first column, whether or not the details panel is open beside them
     (placed explicitly: auto-placement would push the document into the panel's column when it is closed);
     the details panel spans both rows. */
  .rich-deliverable.hostedHeader > :global(.document-toolbar-host) { grid-column: 1; grid-row: 1; }
  .rich-deliverable.hostedHeader > .rich-inline-document { min-width: 0; grid-column: 1; grid-row: 2; }
  /* The panel stays in view while the document scrolls: it sticks to the top of the host's scroll area and
     takes that area's height (the host declares itself a size container), so the chat scrolls on its own. */
  .rich-deliverable.hostedHeader > :global(aside) {
    grid-column: 2; grid-row: 1 / span 2;
    position: sticky; top: 0; align-self: start; height: 100cqh;
  }
  .rich-paged-header { padding-bottom: .75rem; }
  .rich-full-body:has(> :global([aria-label="Document details"])) { position: relative; display: flex; width: 100%; }
  .rich-full-body > .rich-document { min-width: 0; flex: 1; }
  /* The docked Details, Comments and Chat column stays in view while the document scrolls beside it. */
  @media (min-width: 1024px) {
    .rich-full-body > :global(aside[aria-label="Document details"]:not(.sheet)) { position: sticky; top: 0; align-self: flex-start; height: 100dvh; }
  }
  .rich-hosted-navigation { display: flex; justify-content: flex-end; padding: .5rem 1rem; }
  .rich-deliverable {
    position: relative;
    isolation: isolate;
    container: rich-inline / inline-size;
    width: 100%;
    min-width: 0;
    max-width: 100%;
    overflow: clip;
    border: 1px solid var(--rich-line);
    border-radius: .35rem;
    background: var(--rich-surface);
  }

  /* The card clips its content; open action menus must escape the clip. */
  .rich-deliverable:has(:global(.download-menu[open])),
  .rich-deliverable:has(:global(.chat-document-more[open])),
  .rich-deliverable:has(:global(.share-menu .share-panel)) {
    overflow: visible;
    z-index: 5;
  }


  /* Action size for child-component triggers (download, share), which
     cannot be reached by this component's scoped button rules. Mirrors the
     button sizes below for each surface. */
  .rich-deliverable {
    --rich-action-size: 2.75rem;
    --rich-action-radius: 7px;
  }

  .rich-deliverable.pulse {
    --rich-action-size: 2.25rem;
    --rich-action-radius: 999px;
  }

  .rich-deliverable.compact {
    border-radius: 1.25rem;
  }

  .rich-deliverable.embedded {
    border-radius: .35rem;
  }

  .rich-deliverable.pulse {
    border-color: rgb(148 163 184 / 0.18);
    border-radius: .35rem;
    background: var(--rich-surface);
    box-shadow: 0 18px 55px rgb(2 6 23 / .2);
  }

  .rich-deliverable.pulse .rich-toolbar {
    min-height: 2.9rem;
    padding: .35rem .65rem;
    border-bottom-color: rgb(148 163 184 / .2);
    background: transparent;
  }

  .rich-deliverable.pulse .rich-toolbar.actions-only {
    padding-block: .25rem;
  }


  /* .rich-full is portaled to document.body (see use:portal) to escape the
     isolated stacking context above, so it carries its own .pulse class
     (set alongside .rich-deliverable.pulse) instead of relying on
     .rich-deliverable as an ancestor -- every pulse rule above that visually
     matters for full-view needs an explicit `.rich-full.pulse` companion,
     since `.rich-deliverable.pulse ...` selectors never match inside the
     portaled `.rich-full` tree. `.rich-orb`/`.rich-toolbar`/`.rich-actions`
     don't need one: those elements only exist in the non-full-view
     document, not inside `.rich-full`'s own header/body markup. `.rich-body`
     does: the same `.rich-body` class is reused inside full-view's
     `.rich-full-body`, and previously fell back to the generic full-width
     layout there instead of pulse's narrower editorial column, which was
     the most visible source of full-view looking different from the
     standalone page for Pulse presentations. */
  .rich-full.pulse .rich-full-panel {
    background: transparent;
  }


  /* Dashboard presentation: flat, editorial, and dense -- restrained
     shadows/gradients (no ambient orbs, a plain surface instead of the
     default's layered gradient shell), strong section dividers (inherited
     from `--rich-line` borders already used throughout), and tabular
     numeric treatment (see `.rich-deliverable.dashboard :is(strong, .rich-metric strong)`
     rules in rich-blocks.css). Kept minimal here: only the outer shell and
     orb suppression are dashboard-specific chrome; everything else reuses
     the same generic primitives every other presentation shares. */
   .rich-deliverable.dashboard {
     border-color: transparent;
     border-radius: 0;
      background: var(--rich-surface);
     box-shadow: none;
   }

   .rich-full.dashboard .rich-full-panel {
      background: transparent;
     box-shadow: none;
   }


   .rich-deliverable.dashboard .rich-toolbar {
     min-height: 2.25rem;
     padding: .3rem .55rem;
     border-bottom-color: color-mix(in srgb, var(--rich-line) 72%, transparent);
     background: transparent;
     backdrop-filter: none;
   }

   .rich-deliverable.dashboard .rich-toolbar.actions-only {
     padding-block: .2rem;
   }


  /* Constrain reading content, never the full-view canvas. Embedded width
     remains owned by the chat host. */
  .rich-deliverable[data-rich-canvas='wide']:not(.embedded) .rich-body {
    width: min(100%, 104rem);
    margin: 0 auto;
  }

  /* Deliverables default to dark regardless of OS preference until Cognis
     ships app-wide theming (no per-deliverable toggle exists). This used to
     hardcode a light pulse background/color purely from
     `prefers-color-scheme: light`, with no `data-resolved-theme` check at
     all -- so pulse rendered light on any light-OS machine with no way
     back to dark. Removed; a future explicit `data-resolved-theme="light"`
     variant can be added here when app-wide theming lands. */

  .rich-toolbar {
    display: flex;
    gap: 1rem;
    align-items: flex-start;
    justify-content: space-between;
    padding: clamp(1.1rem, 2.5vw, 1.7rem);
    border-bottom: 1px solid var(--rich-line);
    background: var(--rich-surface);
  }

  .rich-toolbar.actions-only {
    justify-content: flex-end;
    padding-block: 0.65rem;
  }

  .rich-toolbar > div {
    min-width: 0;
  }

  .rich-deliverable.embedded .rich-toolbar {
    padding: clamp(0.85rem, 1.8vw, 1.15rem);
  }

  .rich-toolbar .document-toolbar-title {
    display: block;
    margin: 0.15rem 0 0;
    color: var(--rich-text);
    font-size: clamp(2rem, 4vw, 3.6rem);
    letter-spacing: -0.045em;
    line-height: 1.05;
  }

  .rich-deliverable.embedded .rich-toolbar .document-toolbar-title {
    font-size: clamp(1.08rem, 2.1vw, 1.48rem);
    line-height: 1.14;
  }

  /* The document icon sits on the title's first line; the title keeps its own wrapping. */
  .rich-toolbar-heading {
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
    margin-top: 0.15rem;
  }
  .rich-toolbar-heading :global(.deliverable-icon) { margin-top: 0.1em; }
  .rich-toolbar-heading .document-toolbar-title { margin: 0; min-width: 0; }
  .rich-title-row { display: flex; align-items: center; gap: 0.5rem; min-width: 0; }
  /* Above an authored title block, aligned with its start. */
  .rich-title-icon { display: flex; margin-bottom: 0.5rem; }
  /* A title that carries the icon is a row: a rounded tile one title line tall, centred on the first line (`1lh`),
     and the text beside it, wrapping there rather than under the tile. Without an icon none of this applies. */
  :global(.rich-body :is(h1, h2).has-title-icon) { display: flex; align-items: flex-start; gap: .4em; }
  :global(.rich-body .has-title-icon > .rich-title-text) { min-width: 0; overflow-wrap: anywhere; }
  /* A Markdown title cannot carry the icon: it stays on a line of its own above the title. */
  .rich-header-icon { margin-top: .25rem; }
  .rich-header-icon :global(.deliverable-icon) { width: 3rem; height: 3rem; border-radius: .5rem; }
  .rich-title-row > :global(:not(.deliverable-icon)) { min-width: 0; }
  /* The row takes the title's bottom spacing so the block below does not move. */
  .rich-title-row:has(> .document-title) { margin-bottom: 24px; }
  .rich-title-row > .document-title { margin: 0; }

  .rich-toolbar p {
    max-width: 54rem;
    margin: 0.55rem 0 0;
    color: var(--rich-text-secondary);
    line-height: 1.6;
  }

  .rich-deliverable.embedded .rich-toolbar p {
    margin-top: 0.42rem;
    line-height: 1.5;
  }

  .rich-eyebrow {
    color: var(--rich-accent-soft);
    font-size: 0.72rem;
    font-weight: 850;
    letter-spacing: 0.18em;
    text-transform: uppercase;
  }

  .rich-badges {
    display: flex;
    flex-wrap: wrap;
    gap: 0.45rem;
    margin-top: 0.85rem;
  }

  .rich-deliverable.embedded .rich-badges {
    margin-top: 0.6rem;
  }

  .rich-badges span {
    border: 1px solid color-mix(in srgb, var(--rich-accent) 22%, transparent);
    border-radius: 999px;
    background: color-mix(in srgb, var(--rich-accent) 10%, var(--rich-surface-wash));
    color: var(--rich-accent-soft);
    padding: 0.28rem 0.58rem;
    font-size: 0.74rem;
    font-weight: 750;
  }

  .rich-full button,
  .rich-deliverable:not(.embedded) button {
    width: 2.75rem;
    min-width: 2.75rem;
    height: 2.75rem;
    justify-content: center;
    padding: 0;
  }

  button {
    display: inline-flex;
    align-items: center;
    border: 1px solid var(--rich-line);
    border-radius: 0.85rem;
    background: color-mix(in srgb, var(--rich-surface-raised) 88%, transparent);
    color: var(--rich-text-secondary);
    padding: 0.48rem 0.72rem;
    font-size: 0.82rem;
    font-weight: 700;
    text-decoration: none;
    transition: border-color 150ms ease, background 150ms ease, transform 150ms ease;
  }

  button:hover {
    border-color: color-mix(in srgb, var(--rich-accent) 45%, transparent);
    background: color-mix(in srgb, var(--rich-accent) 14%, var(--rich-surface-raised));
    color: var(--rich-text);
    transform: translateY(-1px);
  }

  .rich-action-error {
    margin: 0;
    border-bottom: 1px solid var(--rich-line);
    color: var(--rich-tone-danger-fg);
    padding: 0.65rem 1rem;
    font-size: 0.82rem;
  }

  .rich-document {
    display: block;
    min-width: 0;
    max-width: 100%;
  }

  /* Inline TOC layout follows this component's measured container, not the
     viewport. Narrow embeddings use the drawer and one readable body column. */
  .rich-inline-document.inline-toc-sidebar {
    display: grid;
    grid-template-columns: minmax(11rem, 14rem) minmax(0, 1fr);
    gap: clamp(0.85rem, 2vw, 1.25rem);
    align-items: start;
    padding: clamp(0.85rem, 2vw, 1.2rem);
  }

  .rich-inline-document.inline-toc-sidebar .rich-body {
    min-width: 0;
    padding: 0;
  }

  .rich-body {
    min-width: 0;
    max-width: 100%;
    padding: clamp(1rem, 2.5vw, 1.7rem);
  }

  .rich-deliverable.embedded .rich-body {
    padding: clamp(0.85rem, 1.9vw, 1.2rem);
  }

  .rich-fallback {
    color: var(--rich-text-secondary);
    line-height: 1.7;
  }

  .rich-full {
    position: fixed;
    inset: 0;
    z-index: 2147483000;
    display: grid;
    place-items: start center;
    overflow: auto;
    padding: 0;
    background: var(--rich-surface);
  }

  .rich-full-panel {
    width: 100%;
    min-width: 0;
    min-height: 100vh;
    min-height: 100dvh;
    padding-bottom: var(--app-safe-area-bottom);
    /* The reader paints its surface (and the header wash) on .rich-full itself, edge to edge behind the safe areas. */
    background: transparent;
  }

  .rich-full-body {
    padding: clamp(1rem, 3vw, 2rem);
  }

  .rich-full-body .rich-document.has-toc {
    padding: 0;
  }

  /* Fullscreen keeps the established viewport-driven TOC contract because
     its portal is no longer inside the inline container. Keep this threshold
     aligned with RichToc's automatic sidebar mode. */
  @media (min-width: 1024px) {
    .rich-full-body .rich-document.has-toc {
      display: grid;
      grid-template-columns: minmax(11rem, 14rem) minmax(0, 1fr);
      gap: clamp(0.85rem, 2vw, 1.25rem);
      align-items: start;
    }

    .rich-full-body .rich-document.has-toc > :global(.document-toolbar-host) { grid-column: 1 / -1; }
    .rich-full-body .rich-document.has-toc .rich-body {
      grid-column: 2;
      grid-row: 2;
      min-width: 0;
      padding: 0;
    }
    .rich-full-body .rich-document.has-toc :global(aside.rich-toc) { grid-column: 1; grid-row: 2; }
  }

  @media (max-width: 760px) {
    .rich-deliverable {
      border-radius: 1rem;
    }

    .rich-toolbar {
      flex-direction: column;
      gap: 0.8rem;
      padding: 0.9rem;
    }

    .rich-toolbar.actions-only {
      flex-direction: row;
      padding-block: .45rem;
    }

    .rich-toolbar .document-toolbar-title {
      font-size: clamp(1.2rem, 6.5vw, 1.65rem);
      line-height: 1.16;
      overflow-wrap: anywhere;
    }

    .rich-toolbar p {
      font-size: 0.9rem;
      line-height: 1.5;
    }

    .rich-eyebrow {
      font-size: 0.68rem;
    }

    button {
      border-radius: 0.8rem;
      padding: 0.45rem 0.62rem;
      font-size: 0.74rem;
      white-space: normal;
    }

    .rich-body,
    .rich-full-body {
      padding: 0.75rem;
    }

    .rich-full {
      padding: 0;
    }

    .rich-full-panel {
      border-radius: 0;
    }
  }
  .rich-deliverable:not(.embedded) .rich-toolbar.actions-only { display: none; }
  .rich-deliverable:not(.embedded) .rich-document,
  .rich-full-body { max-width: 100rem; margin-inline: auto; padding: 0 clamp(1rem, 3vw, 3rem) clamp(1rem, 3vw, 3rem); }
  .rich-body { width: 100%; margin-inline: auto; }
  /* With the docked Details, Comments and Chat column the surface is edge to edge: the column sits flush at the
     right edge and the document keeps its own padding beside it. */
  @media (min-width: 1024px) {
    .rich-full-body:has(> :global(aside[aria-label="Document details"]:not(.sheet))) { max-width: none; padding: 0; }
    .rich-full-body:has(> :global(aside[aria-label="Document details"]:not(.sheet))) > .rich-document {
      padding: 0 clamp(1rem, 3vw, 3rem) clamp(1rem, 3vw, 3rem);
    }
  }
  .document-title { color: var(--rich-text); font-size: clamp(1.875rem, 3vw, 2.75rem); line-height: 1.14; letter-spacing: -.035em; overflow-wrap: anywhere; margin: 0 0 24px; }
  .document-lede { color: var(--rich-text-secondary); max-width: 68ch; font-size: 1.2rem; line-height: 1.7; }
</style>
