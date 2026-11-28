<script lang="ts">
  import { tick, untrack, type Snippet } from 'svelte';
  import type { TocItem } from '../rich/publication';
  import { portal } from '$lib/actions/portal';
  import DocumentControls from './DocumentControls.svelte';
  import { getHostedWindow } from './hosted-window';
  import '../rich/document-actions.css';

  /**
   * The one toolbar of every full document view: a floating, translucent capsule with the contents toggle on
   * the left, the document actions on the right and the document's name in the middle once its own title has
   * scrolled away; the name opens the contents list. Reading progress runs along its lower edge. It hides while
   * reading down and returns going up. Scroll behaviour loads lazily.
   *
   * A `flat` toolbar (the Rich viewer) is instead the thin control row of the document's own header at rest:
   * full width, with the icon and title below it. Once the document scrolls it becomes the capsule and takes over
   * the icon and title. The document's pages (the header's tabs at rest) are reached through its title menu, at
   * every width, and it tucks away while reading down like every other toolbar.
   *
   * A `hostable` toolbar inside a workspace window renders no strip of its own: its controls move into the
   * window's title bar (see hosted-window.ts), where the window supplies the title and the one close button.
   */
  let {
    title = '',
    titleAlways = false,
    titleReady = true,
    showProgress = true,
    safeTop = false,
    toc = false,
    tocOpen = false,
    onToggleToc,
    contents = [],
    onNavigateContents,
    themeToggle = false,
    hasActions = true,
    flat = false,
    identity,
    hostable = false,
    pages = [],
    selectedPage = '',
    onSelectPage,
    chat,
    children,
  }: {
    title?: string;
    /** Name the file from the start; for documents with no title of their own (images, PDFs, code). */
    titleAlways?: boolean;
    /** False while the content is still loading, so the title does not flash and vanish. */
    titleReady?: boolean;
    showProgress?: boolean;
    /** Sit below the device's top safe-area inset (fullscreen and standalone views). */
    safeTop?: boolean;
    toc?: boolean;
    tocOpen?: boolean;
    onToggleToc?: () => void;
    /** The document's sections; the title opens them as a list. Without any, the title scrolls to the top. */
    contents?: TocItem[];
    onNavigateContents?: (item: TocItem) => void;
    themeToggle?: boolean;
    /** False when the document view has no actions of its own (a static export). */
    hasActions?: boolean;
    /** The Rich viewer's header row at rest instead of a capsule that is always floating. */
    flat?: boolean;
    identity?: Snippet;
    /** Hand the controls to the hosting workspace window, when there is one. */
    hostable?: boolean;
    /** The document's pages: the header's tabs at rest, the title menu's page rows once scrolled (at every width). */
    pages?: { id: string; title: string; icon?: unknown }[];
    selectedPage?: string;
    onSelectPage?: (id: string) => void;
    /** The document chat: while it is open the title menu is closed, so the floating chat never sits over the list. */
    chat?: { open: boolean; show: (open: boolean) => void };
    children?: Snippet;
  } = $props();

  let host = $state<HTMLElement>();
  let capsule = $state<HTMLElement>();
  let track = $state<HTMLElement>();
  let hidden = $state(false);
  let titleShown = $state(false);
  let stuck = $state(false);
  let titleMenuOpen = $state(false);
  let scrollToTop = () => {};
  let morphIn: (title: HTMLElement | null, icon: HTMLElement | null) => void = () => {};
  // The Button primitive loads after startup so the standalone viewer's initial bundle stays in budget.
  let Button = $state<typeof import('../ui/Button.svelte').default | null>(null);
  void import('../ui/Button.svelte').then(module => { Button = module.default; });
  // Whether a toolbar is hosted is fixed for its lifetime.
  const hostedWindow = untrack(() => hostable ? getHostedWindow() : undefined);
  const hostSlot = hostedWindow?.slot;
  const shown = $derived(titleReady && (titleAlways || titleShown));
  // The pages are reached through the title menu once the header has scrolled away, so the menu exists for them
  // even without sections.
  const foldedPages = $derived(pages);
  const hasContents = $derived(contents.length > 0 || foldedPages.length > 0);
  const pageTitle = $derived(foldedPages.find(page => page.id === selectedPage)?.title ?? '');
  // The list hangs from the title: without the title there is nothing to anchor or return focus to.
  $effect(() => { if (!shown || !hasContents) titleMenuOpen = false; });
  // The chat opens from its own control, and a slow first load can finish after the list was opened: the chat wins.
  $effect(() => { if (chat?.open) titleMenuOpen = false; });
  // Nothing useful to hold: no bar at all rather than an empty one.
  const empty = $derived(!toc && !identity && !themeToggle && !hasActions);

  function closeTitleMenu(restoreFocus: boolean) {
    titleMenuOpen = false;
    if (restoreFocus) capsule?.querySelector<HTMLElement>('[data-testid="document-toolbar-title"]')?.focus();
  }
  function titleClick() {
    if (hasContents) {
      // The floating chat and the list never share the screen: opening the list puts the chat away.
      if (!titleMenuOpen && chat?.open) chat.show(false);
      titleMenuOpen = !titleMenuOpen;
    }
    else scrollToTop();
  }

  // An effect, not onMount: the bound elements may arrive after mount (portaled fullscreen views).
  $effect(() => {
    const root = host, bar = capsule, line = track;
    if (typeof window.matchMedia !== 'function' || !root || !bar) return;
    let stop = () => {};
    let disposed = false;
    void import('./document-toolbar-scroll').then(module => {
      if (disposed) return;
      const attached = module.attachToolbarScroll({
        host: root, capsule: bar, progress: line ?? null, titleAlways: () => titleAlways, flat: () => flat,
        onChange: view => {
          const entering = view.titleShown && !titleShown;
          hidden = view.hidden; titleShown = view.titleShown; stuck = view.stuck;
          if (entering) void tick().then(() => morphIn(
            bar.querySelector<HTMLElement>('[data-testid="document-toolbar-title"]'),
            bar.querySelector<HTMLElement>('[data-testid="rich-viewer-identity"]'),
          ));
        },
      });
      scrollToTop = attached.scrollToTop;
      morphIn = attached.morphIn;
      stop = attached.destroy;
    });
    return () => { disposed = true; stop(); };
  });
</script>

{#if hostedWindow}
  <!-- Rendered here so the document's contexts reach the controls; the node itself lives in the window's title bar. -->
  {#if $hostSlot && !empty}
    <div use:portal={$hostSlot} class="document-hosted-controls" role="toolbar" aria-label="Document toolbar" data-testid="document-toolbar" data-find-toolbar data-hosted-controls>
      <DocumentControls {toc} {tocOpen} {onToggleToc}>{@render children?.()}</DocumentControls>
    </div>
  {/if}
{:else if !empty}
<div bind:this={host} class="document-toolbar-host" class:flat class:safe-top={safeTop} data-document-toolbar-host>
  <div bind:this={capsule} class="document-toolbar" class:floating={stuck || !flat} class:concealed={hidden} class:compact={!shown} class:toggle-only={toc && !shown && !themeToggle && !hasActions} role="toolbar"
    aria-label="Document toolbar" data-testid="document-toolbar" data-hidden={hidden} data-find-toolbar data-menu-open={titleMenuOpen || undefined}>
    <div class="document-toolbar-row">
      <DocumentControls {toc} {tocOpen} {onToggleToc} {themeToggle}>
        {#snippet lead()}
          <!-- The header shows the icon at rest; the capsule takes it over together with the title. -->
          {#if identity && (shown || !flat)}<span class="document-toolbar-identity" data-testid="rich-viewer-identity">{@render identity()}</span>{/if}
          {#if Button && shown}
            <Button variant="ghost" size="inline" class="document-toolbar-title" title={pageTitle ? `${title} · ${pageTitle}` : title} data-testid="document-toolbar-title"
              aria-haspopup={hasContents ? 'true' : undefined} aria-expanded={hasContents ? titleMenuOpen : undefined}
              onclick={titleClick}><span>{title}</span>{#if pageTitle}<span class="page-name"> · {pageTitle}</span>{/if}{#if hasContents}<i class="chevron" aria-hidden="true"></i>{/if}</Button>
          {/if}
        {/snippet}
        {@render children?.()}
      </DocumentControls>
    </div>
    {#if showProgress}
      <div class="document-toolbar-progress" bind:this={track}><span></span></div>
    {/if}
    {#if titleMenuOpen && hasContents}
      {#await import('./DocumentTitleContents.svelte') then module}
        <module.default items={contents} scope={host?.parentElement} anchor={capsule} onNavigate={item => onNavigateContents?.(item)}
          pages={foldedPages} {selectedPage} onSelectPage={onSelectPage} onTop={() => scrollToTop()} onClose={closeTitleMenu} />
      {/await}
    {/if}
  </div>
</div>
{/if}

<style>
  /* A sticky anchor: the toolbar is the header's control row at rest (the height reserves its space) and floats
     over the content as a capsule once the document scrolls. RichPageNavigation and anchored targets read the
     published clearance. */
  .document-toolbar-host {
    position: sticky; top: 0; z-index: 30; box-sizing: content-box;
    --doc-toolbar-icon: 32px;
    /* The height, not a margin, reserves the capsule's space: a zero-height margin collapses out of its parent. */
    padding-top: var(--doc-toolbar-inset, 0px); height: calc(var(--doc-toolbar-icon) + 1.5rem + 2px); pointer-events: none;
  }
  .document-toolbar-host.flat { height: calc(var(--doc-toolbar-icon) + 1rem); }
  .document-toolbar-host.safe-top { --doc-toolbar-inset: env(safe-area-inset-top, 0px); }
  .document-toolbar {
    --rich-action-size: var(--doc-toolbar-icon); --rich-action-icon-size: 18px;
    --capsule-radius: calc(var(--doc-toolbar-icon) / 2 + .25rem + 1px);
    position: absolute; top: var(--doc-toolbar-inset, 0px); left: var(--doc-toolbar-start, 0px); right: 0; margin-inline: auto;
    isolation: isolate; box-sizing: border-box; width: calc(100% - var(--doc-toolbar-start, 0px)); min-width: 0; pointer-events: auto;
    border: 1px solid transparent; border-radius: 0;
    color: var(--rich-text-secondary, rgb(var(--color-secondary)));
    transition: transform 220ms ease, opacity 180ms ease, top 240ms ease, width 240ms ease, border-radius 240ms ease,
      border-color 240ms ease, box-shadow 240ms ease;
  }
  .document-toolbar.floating {
    top: calc(var(--doc-toolbar-inset, 0px) + .5rem); width: min(calc(100% - var(--doc-toolbar-start, 0px) - 1rem), 44rem);
    border-color: var(--rich-line, rgb(var(--color-separator))); border-radius: var(--capsule-radius);
    box-shadow: 0 6px 20px color-mix(in srgb, black 22%, transparent);
  }
  /* Translucent like a browser toolbar: the document scrolls visibly underneath. The blur lives on a
     pseudo-element so open menus inside the capsule are never clipped or re-anchored. */
  .document-toolbar::before {
    content: ''; position: absolute; inset: 0; z-index: -1; border-radius: inherit; opacity: 0; transition: opacity 240ms ease;
    background: color-mix(in srgb, var(--rich-surface-raised, rgb(var(--color-surface))) 84%, transparent);
    -webkit-backdrop-filter: blur(20px) saturate(1.5); backdrop-filter: blur(20px) saturate(1.5);
  }
  .document-toolbar.floating::before { opacity: 1; }
  /* Without backdrop blur, text underneath would stay sharp behind the controls: be nearly solid. */
  @supports not ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) {
    .document-toolbar::before { background: color-mix(in srgb, var(--rich-surface-raised, rgb(var(--color-surface))) 97%, transparent); }
  }
  /* A contents column carries its own toggle, so the capsule never shows a second one; a capsule that held only
     that toggle goes away with it (a static export). */
  :global(:is(div, main, section):has(> .document-toolbar-host):has(aside.rich-toc) > .document-toolbar-host .toc-control) { display: none; }
  :global(:is(div, main, section):has(> .document-toolbar-host):has(aside.rich-toc) > .document-toolbar-host:has(.toggle-only)) { display: none; }
  /* Until the title appears the capsule holds only its controls: it fits them instead of spanning the column. */
  .document-toolbar.floating.compact:not([data-find-open]) { width: fit-content; }
  .document-toolbar.concealed {
    transform: translateY(calc(-100% - var(--doc-toolbar-inset, 0px) - 1rem)); opacity: 0; pointer-events: none;
  }
  .document-toolbar-row { display: flex; align-items: center; gap: .25rem; min-width: 0; padding: .25rem; }
  /* The document icon stays at every width (it names the document next to the title); the label needs room. */
  .document-toolbar-identity {
    display: none; flex: 0 1 auto; align-items: center; gap: .375rem; min-width: 0; max-width: 12rem; overflow: hidden; white-space: nowrap;
    padding-inline-start: .25rem;
    color: var(--rich-accent, rgb(var(--color-accent))); font: 500 .6875rem/1 var(--rich-font-mono, ui-monospace, monospace); letter-spacing: .14em;
  }
  /* The title is a Button, so its class arrives from outside this component's scoped styles. */
  .document-toolbar :global(.document-toolbar-title) {
    display: block; flex: 1 1 0; min-width: 0; height: var(--rich-action-size); padding: 0 .5rem;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap; text-align: center;
    color: var(--rich-text, rgb(var(--color-foreground))); font-size: .8125rem;
  }
  /* A tap leaves the title in :hover/:focus on touch screens; the Button's own fill would turn it into a light pill. */
  .document-toolbar :global(.document-toolbar-title:is(:hover, :active, :focus, :focus-visible, [aria-expanded='true'])) {
    background: color-mix(in srgb, var(--rich-text, rgb(var(--color-foreground))) 8%, transparent); color: var(--rich-text, rgb(var(--color-foreground)));
  }
  .document-toolbar :global(.page-name) { color: var(--rich-text-secondary, rgb(var(--color-secondary))); }
  .chevron { display: inline-block; width: .4rem; height: .4rem; margin-left: .4rem; border: solid; border-width: 0 1.5px 1.5px 0; transform: translateY(-.15rem) rotate(45deg); }
  /* In a workspace window's title bar the controls take the window's row: the same 32px icons as its own
     buttons, and an open find bar takes the row's width. */
  .document-hosted-controls {
    --rich-action-size: 2rem; --rich-action-icon-size: 1rem;
    display: flex; align-items: center; gap: .25rem; min-width: 0; flex: none;
    color: var(--rich-text-secondary, rgb(var(--color-secondary)));
  }
  .document-hosted-controls:global([data-find-open]) { flex: 1 1 auto; }
  /* Search replaces the whole strip in the title bar, the contents toggle included: the field needs the room. */
  .document-hosted-controls:global([data-find-open]) :global(.toc-control) { display: none; }
  .document-hosted-controls :global(.chat-document-actions) { --rich-action-size: 2rem; --rich-action-icon-size: 1rem; }
  @media (any-pointer: coarse) {
    .document-hosted-controls, .document-hosted-controls :global(.chat-document-actions) { --rich-action-size: 40px; --rich-action-icon-size: 1.25rem; }
  }
  /* A narrow window (the title bar is the container): the controls tighten so they never run under the
     window's own buttons. */
  @container (max-width: 540px) {
    .document-hosted-controls, .document-hosted-controls :global(.chat-document-actions) { --rich-action-size: 1.75rem; gap: 0; }
  }
  /* Search in a window title bar always shares the row with the window's buttons: compact match buttons, no match
     count and no search icon, so the field keeps readable text at every window and pointer size. */
  .document-hosted-controls :global(.find-bar .find-action) { width: 1.75rem; min-width: 1.75rem; height: 1.75rem; min-height: 1.75rem; }
  /* The count stays the search's live region ("No matches", "Search failed") but leaves the row. A short note under
     the field says what happened, outside the row's width budget, and the field's border marks it. */
  .document-hosted-controls :global(.find-count) {
    width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); padding: 0; white-space: nowrap;
  }
  .document-hosted-controls :global(.find-bar) { position: relative; }
  .document-hosted-controls :global(.find-bar[data-attention] input) { border-color: rgb(var(--color-danger)); }
  .document-hosted-controls :global(.find-bar[data-attention]::after) {
    content: attr(data-attention); position: absolute; top: calc(100% + 2px); left: .25rem; z-index: 5;
    padding: .125rem .5rem; border-radius: .5rem; font-size: .75rem; line-height: 1rem; white-space: nowrap;
    color: rgb(var(--color-danger)); background: rgb(var(--color-surface)); border: 1px solid rgb(var(--color-danger));
    pointer-events: none;
  }
  .document-hosted-controls :global(.find-field input) { padding-left: .5rem; padding-right: .5rem; }
  .document-hosted-controls :global(.find-field > svg) { display: none; }
  /* Find replaces the controls in this row; the title gives way to it. */
  .document-toolbar[data-find-open] :global(.document-toolbar-title) { display: none; }
  .document-toolbar-progress {
    position: absolute; inset: auto 1.25rem 0; height: 2px; border-radius: 2px; overflow: hidden;
    background: var(--rich-line, rgb(var(--color-separator))); pointer-events: none; opacity: 0; transition: opacity 240ms ease;
  }
  .document-toolbar.floating .document-toolbar-progress { opacity: 1; }
  .document-toolbar-progress span { display: block; width: var(--progress, 0%); height: 100%; background: var(--rich-accent, rgb(var(--color-accent))); }
  .document-toolbar-identity:has(:global(.deliverable-icon)) { display: inline-flex; }
  /* Normal tracking: wide tracking spreads accented (Czech) text into single letters. */
  .document-toolbar-identity :global(.identity-label) { min-width: 0; overflow: hidden; text-overflow: ellipsis; letter-spacing: normal; }
  @media (max-width: 767.98px) { .document-toolbar-identity :global(.identity-label) { display: none; } }
  @media (min-width: 768px) { .document-toolbar-identity { display: inline-flex; } }
  /* A phone's capsule has to leave the name room ("Káva · Přehled ▾"): once it carries the title, the title opens the
     contents (the toggle would repeat it, so the title carries a menu arrow), and the Details toggle stays only
     while its badge flags stale or failed data. */
  /* The document chat and the Details panel are ⋯ rows only where the capsule drops their buttons (a phone's
     capsule that carries the title); everywhere else the buttons are in the row. */
  /* A row that has keyboard focus stays until it loses it: a resize or a new badge must not drop the focus. */
  .document-toolbar :global(.chat-menu-item:not(:focus)), .document-toolbar :global(.details-menu-item:not(:focus)) { display: none; }
  @media (max-width: 767.98px) {
    .document-toolbar.floating:not(.compact) :global(.chat-menu-item) { display: flex; }
    /* The Details row is the way in only while its toggle is gone: a badged toggle stays in the capsule. */
    .document-toolbar.floating:not(.compact):not(:has(.details-toggle[data-badge])) :global(.details-menu-item) { display: flex; }
    /* A control that has keyboard focus stays until it loses it: hiding it would drop the focus. */
    .document-toolbar.floating:not(.compact) :global(.chat-toggle:not(:focus)),
    .document-toolbar.floating:not(.compact) :global(.toc-control:not(:focus)),
    .document-toolbar.floating:not(.compact) :global(.details-toggle:not([data-badge]):not(:focus)) { display: none; }
    .document-toolbar :global(.document-toolbar-title) { min-width: 5rem; }
  }
  @media (pointer: coarse) {
    .document-toolbar-host { --doc-toolbar-icon: 44px; }
    .document-toolbar { --rich-action-icon-size: 20px; }
  }
  @media (prefers-reduced-motion: reduce) {
    .document-toolbar, .document-toolbar::before, .document-toolbar-progress { transition: none; }
  }
  @media print { .document-toolbar-host { display: none !important; } }
  /* Anchor links, section links and scrolled-to comments start below the toolbar. */
  :global([data-doc-scope] [id]) { scroll-margin-top: var(--doc-toolbar-offset, 0px); }
</style>
