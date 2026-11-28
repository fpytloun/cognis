<script lang="ts">
  import { onDestroy, onMount, tick } from 'svelte';
  import { portal } from '$lib/actions/portal';
  import type { TocItem } from './publication';
  import { nestTocItems } from './publication';
  import RichTocList from './RichTocList.svelte';
  import ViewerIcon from './ViewerIcon.svelte';

  export let items: TocItem[] = [];
  export let onNavigate: (item: TocItem) => void;
  export let open = false;
  // A wide embedded document reserves the sidebar track only while this is
  // visible. The component remains mounted while hidden to preserve its
  // navigation state and avoid switching between sidebar/drawer modes.
  export let visible = true;
  export let dismissibleSidebar = false;
  export let side: 'left' | 'right' = 'left';
  export let onClose: ((info?: { navigated?: boolean }) => void) | undefined = undefined;
  export let layout: 'auto' | 'sidebar' | 'drawer' = 'auto';
  export let theme: 'light' | 'dark' | undefined = undefined;
  export let family: string | null = null;
  export let documentRoot: (() => HTMLElement | undefined) | undefined = undefined;

  $: nodes = nestTocItems(items);
  let activeAnchor = '';
  let panel: HTMLElement;
  let closeButton: HTMLButtonElement;
  let restoreFocus: HTMLElement | null = null;
  let observer: IntersectionObserver | null = null;
  export let progress = 0;
  let scrollFrame = 0;

  function updateReadingPosition() {
    scrollFrame = 0;
    const scope = documentRoot?.();
    if (!scope) return;
    const bounds = scope.getBoundingClientRect();
    const viewport = Math.min(window.innerHeight, scope.closest('.rich-full')?.clientHeight || window.innerHeight);
    const distance = Math.max(0, bounds.height - viewport);
    progress = distance ? Math.round(Math.min(1, Math.max(0, -bounds.top / distance)) * 100) : 100;
    let current = items[0]?.anchor ?? '';
    for (const item of items) {
      const heading = scope.querySelector<HTMLElement>(`#${item.anchor}`);
      if (heading && heading.getBoundingClientRect().top <= 120) current = item.anchor;
    }
    activeAnchor = current;
  }

  function schedulePosition() {
    if (!scrollFrame) scrollFrame = requestAnimationFrame(updateReadingPosition);
    if (open && popover) placePopover();
  }

  // The toggle lives in the viewer's floating toolbar, which can sit outside the document root.
  function tocTrigger(): HTMLElement | null {
    const selector = '[aria-label="Open table of contents"]';
    const scope = documentRoot?.();
    return scope?.querySelector<HTMLElement>(selector) ?? scope?.closest('[data-doc-scope]')?.querySelector<HTMLElement>(selector) ?? null;
  }
  // Windows wide enough for a desktop layout open the drawer as a popover
  // anchored at the document's contents button; phones keep the sheet.
  let popoverStyle = '';
  function placePopover() {
    const scope = documentRoot?.();
    const trigger = tocTrigger();
    if (!scope || !trigger) { popoverStyle = ''; return; }
    const bounds = scope.getBoundingClientRect();
    const rect = trigger.getBoundingClientRect();
    const margin = 8;
    const width = Math.min(352, bounds.width - 2 * margin);
    // The panel opens from the left, anchored at the toggle's left edge.
    const left = Math.max(bounds.left + margin, Math.min(side === 'right' ? rect.right - width : rect.left, bounds.right - margin - width));
    const below = window.innerHeight - rect.bottom - 2 * margin;
    const above = rect.top - 2 * margin;
    // Flip above the trigger when the space below cannot hold a usable list.
    const flip = below < 240 && above > below;
    const vertical = flip
      ? `bottom:${window.innerHeight - rect.top + margin}px;top:auto;max-height:${above}px`
      : `top:${rect.bottom + margin}px;max-height:${Math.max(below, 0)}px`;
    popoverStyle = `left:${left}px;width:${width}px;${vertical}`;
  }
  // "Narrow" covers everything up to a very large/wide screen, not just
  // phones -- tablets (including iPad Pro landscape) and typical laptop/
  // desktop windows all get the hamburger-triggered drawer instead of a
  // persistent sidebar, which would otherwise eat too much of the reading
  // column. Kept in sync with the `min-width: 1440px` breakpoint in
  // RichDeliverable.svelte that switches `.rich-document.has-toc` between a
  // block layout (narrow, this component renders the drawer) and a grid
  // layout (wide, this component renders the sticky sidebar).
  let narrowQuery: MediaQueryList | null = null;
  let narrowChangeHandler: ((event: MediaQueryListEvent) => void) | null = null;
  let isNarrow = false;
  let phone = false;
  $: popover = isNarrow && !phone;
  $: if (open && popover) void tick().then(placePopover);
  let wasOpen = false;
  let wasNarrowLayout = false;
  let closeInProgress = false;

  function applyLayout(mediaNarrow: boolean, requestedLayout: typeof layout = layout): void {
    phone = mediaNarrow;
    isNarrow = requestedLayout === 'drawer' || (requestedLayout === 'auto' && mediaNarrow);
  }

  function focusCloseButton() {
    closeButton?.focus({ preventScroll: true });
  }

  async function focusDrawer() {
    await tick();
    if (open && isNarrow) focusCloseButton();
    window.setTimeout(() => {
      if (open && isNarrow && !panel?.contains(document.activeElement)) focusCloseButton();
    }, 200);
  }

  async function closeDrawer(options: { restoreTrigger?: boolean; navigated?: boolean } = {}) {
    if (closeInProgress || !open) return;
    closeInProgress = true;
    open = false;
    onClose?.({ navigated: options.navigated });
    await tick();
    const scope = documentRoot?.();
    const target = tocTrigger()
      ?? (scope ? (scope.contains(restoreFocus) ? restoreFocus : null) : restoreFocus);
    restoreFocus = null;
    if (options.restoreTrigger !== false && target?.isConnected) {
      target.focus({ preventScroll: true });
    }
    closeInProgress = false;
  }

  async function closeSidebar() {
    if (closeInProgress || !open) return;
    closeInProgress = true;
    open = false;
    onClose?.();
    await tick();
    const scope = documentRoot?.();
    const target = tocTrigger()
      ?? (scope?.contains(restoreFocus) ? restoreFocus : null);
    restoreFocus = null;
    if (target?.isConnected) target.focus({ preventScroll: true });
    closeInProgress = false;
  }

  function navigate(item: TocItem) {
    activeAnchor = item.anchor;
    if (isNarrow) void closeDrawer({ restoreTrigger: false, navigated: true });
    onNavigate(item);
  }

  function handleKeydown(event: KeyboardEvent) {
    if (!open || !isNarrow) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      void closeDrawer();
      return;
    }
    if (event.key !== 'Tab') return;
    const focusable = Array.from(panel?.querySelectorAll<HTMLElement>('button:not([disabled])') ?? [])
      .filter((node) => node.offsetParent !== null);
    if (!focusable.length) return;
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

  function keepFocusInDrawer(event: FocusEvent) {
    if (!open || !isNarrow || !panel || panel.contains(event.target as Node)) return;
    focusCloseButton();
  }

  function handleOpenChange(nextOpen: boolean) {
    if (nextOpen === wasOpen) return;
    wasOpen = nextOpen;
    if (nextOpen) {
      restoreFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      void focusDrawer();
    }
  }
  $: handleOpenChange(open);
  $: if (isNarrow !== wasNarrowLayout) {
    const becameNarrow = isNarrow;
    wasNarrowLayout = isNarrow;
    if (becameNarrow && open) void focusDrawer();
  }

  onMount(() => {
    document.addEventListener('focusin', keepFocusInDrawer);
    if (typeof window.matchMedia === 'function') {
      narrowQuery = window.matchMedia('(max-width: 959.98px)');
      applyLayout(narrowQuery.matches);
      if (open && isNarrow) {
        restoreFocus ??= document.activeElement instanceof HTMLElement ? document.activeElement : null;
        void focusDrawer();
      }
      narrowChangeHandler = (event: MediaQueryListEvent) => {
        applyLayout(event.matches);
      };
      narrowQuery.addEventListener('change', narrowChangeHandler);
    }
    document.addEventListener('scroll', schedulePosition, true);
    window.addEventListener('resize', schedulePosition);
    void tick().then(schedulePosition);
    if (!documentRoot && 'IntersectionObserver' in window) {
      observer = new IntersectionObserver(
        (entries) => {
          const visible = entries.filter((entry) => entry.isIntersecting)
            .sort((left, right) => left.boundingClientRect.top - right.boundingClientRect.top);
          if (visible[0]?.target.id) activeAnchor = visible[0].target.id;
        },
        { rootMargin: '-12% 0px -72% 0px', threshold: [0, 1] }
      );
      for (const item of items) {
        const heading = panel?.closest('.rich-document')?.querySelector(`#${item.anchor}`);
        if (heading) observer.observe(heading);
      }
    }
  });
  // Include `layout` as an explicit reactive argument. An embedded document
  // can switch from its initially closed drawer state to a wide sidebar once
  // ResizeObserver resolves the host width.
  $: if (narrowQuery) applyLayout(narrowQuery.matches, layout);

  onDestroy(() => {
    observer?.disconnect();
    document.removeEventListener('scroll', schedulePosition, true);
    window.removeEventListener('resize', schedulePosition);
    cancelAnimationFrame(scrollFrame);
    document.removeEventListener('focusin', keepFocusInDrawer);
    if (narrowQuery && narrowChangeHandler) {
      narrowQuery.removeEventListener('change', narrowChangeHandler);
    }
  });
</script>

{#if !isNarrow && visible}
  <!-- Very large/wide screens (>=1440px): a floating sticky sidebar column,
        scroll-spy highlighted via activeAnchor (see RichTocList). -->
  <aside class="rich-toc" aria-label="Table of contents" data-testid="rich-deliverable-toc">
    {#if dismissibleSidebar}<header>
      <strong>Contents</strong>
      <button type="button" aria-label="Close table of contents" on:click={() => void closeSidebar()}>
        <ViewerIcon name={side === 'right' ? 'expand' : 'collapse'} />
      </button>
    </header>{/if}
    <nav aria-label="Table of contents">
      <RichTocList {nodes} {activeAnchor} onNavigate={navigate} />
    </nav>
  </aside>
{:else}
  <!-- Narrow (<1440px), the default -- phones, tablets (incl. iPad Pro
       landscape), and typical laptop/desktop windows: a hamburger-triggered
       drawer. The closed root stays
       in document flow so the timeline retains one stable TOC identity.
       The open overlay is portaled to document.body -- like the
       full-view modal (.rich-full) -- because .rich-deliverable
       establishes `isolation: isolate`, which traps a `position: fixed`
       overlay's paint order inside that local stacking context no matter
       how large its own z-index is, regardless of the drawer's own
       z-index. Without the portal, the drawer visibly mis-layers behind
       the app's own chrome (verified via rendered screenshots). -->
   {#if visible && open}
    <div class="rich-toc-drawer-root" class:theme-palette={Boolean(family)} data-theme-family={family} data-resolved-theme={family ? theme : undefined} data-viewer-theme={theme} data-testid="rich-deliverable-toc" use:portal>
      <button
        class="rich-toc-backdrop" class:popover
        type="button"
        aria-label="Close table of contents"
        data-testid="rich-toc-backdrop"
        on:click={() => closeDrawer()}
      ></button>
      <!-- svelte-ignore a11y_no_noninteractive_element_to_interactive_role -->
      <nav
        bind:this={panel}
        class="rich-toc-drawer open" class:popover class:right={side === 'right'}
        style={popover ? popoverStyle || undefined : undefined}
        aria-label="Table of contents"
        aria-modal={popover ? undefined : 'true'}
        role="dialog"
        tabindex="-1"
        on:keydown={handleKeydown}
      >
        <header>
          <strong>Contents</strong>
          <button bind:this={closeButton} type="button" aria-label="Close table of contents" on:click={() => closeDrawer()}>
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18" /></svg>
          </button>
        </header>
        <RichTocList {nodes} {activeAnchor} onNavigate={navigate} />
      </nav>
    </div>
   {:else if visible}
    <div class="rich-toc-drawer-root" data-testid="rich-deliverable-toc">
      <nav class="rich-toc-drawer" class:right={side === 'right'} aria-label="Table of contents">
        <header><strong>Contents</strong></header>
        <RichTocList {nodes} {activeAnchor} onNavigate={navigate} />
      </nav>
     </div>
   {:else}
     <div class="rich-toc-drawer-root" data-testid="rich-deliverable-toc"></div>
   {/if}
{/if}

<style>
  .rich-toc { position: sticky; top: calc(var(--doc-toolbar-clearance, 4rem) + 1rem); align-self: start; z-index: 2; min-width: 0; }
  .rich-toc > header { display: flex; align-items: center; justify-content: space-between; color: var(--rich-muted); font-family: var(--rich-font-mono); font-size: .8rem; letter-spacing: .1em; }
  .rich-toc > header button { display: inline-grid; width: 44px; height: 44px; place-items: center; border: 0; border-radius: .45rem; background: transparent; color: var(--rich-muted); }
  progress { display: block; width: 100%; height: 3px; margin: .5rem 0 1rem; accent-color: var(--rich-accent); }
  .rich-toc > header button:hover, .rich-toc > header button:focus-visible { color: var(--rich-text); background: var(--rich-surface-raised); }
  nav { max-height: calc(100vh - 1.7rem); overflow: auto; border-left: 1px solid var(--rich-line); padding: .25rem 0 .25rem .65rem; }
  svg { width: 1.25rem; height: 1.25rem; fill: none; stroke: currentColor; stroke-linecap: round; stroke-width: 1.8; }

  /* The drawer root is a plain pass-through container (no box of its own)
     once portaled to document.body; its fixed-position children below
     establish their own layer. z-index values sit just above .rich-full
     (2147483000, see RichDeliverable.svelte) because the drawer can be
     opened from the full-view modal's own TOC trigger and must still
     layer above that modal's panel, not underneath it. */
  .rich-toc-drawer-root { display: contents; }

  .rich-toc-backdrop {
    position: fixed;
    inset: 0;
    z-index: 2147483010;
    display: block;
    border: 0;
    background: rgb(2 6 23 / .58);
    padding: 0;
  }

  .rich-toc-drawer {
    position: fixed;
    top: 0;
    left: 0;
    bottom: 0;
    z-index: 2147483020;
    display: flex;
    flex-direction: column;
    width: min(22rem, calc(100% - 2.5rem));
    max-height: none;
    overflow: auto;
    visibility: hidden;
    transform: translateX(-102%);
    border: 0;
    border-right: 1px solid var(--rich-line);
    background: var(--rich-surface-solid);
    backdrop-filter: blur(20px);
    padding: .7rem 1rem 1rem;
    box-shadow: 24px 0 60px color-mix(in srgb, black 45%, transparent);
    transition: transform 180ms ease, visibility 180ms;
  }

  /* The chat card keeps its contents rail, and its drawer, on the right. */
  .rich-toc-drawer.right {
    left: auto; right: 0; transform: translateX(102%); border-right: 0;
    border-left: 1px solid var(--rich-line); box-shadow: -24px 0 60px color-mix(in srgb, black 45%, transparent);
  }
  .rich-toc-drawer.open {
    visibility: visible;
    transform: translateX(0);
  }

  .rich-toc-drawer header {
    position: sticky;
    top: -.7rem;
    z-index: 1;
    display: flex;
    flex: none;
    min-height: 3.5rem;
    align-items: center;
    justify-content: space-between;
    background: var(--rich-surface-solid);
    padding: .35rem 0 .55rem;
  }

  .rich-toc-drawer header strong {
    color: var(--rich-text);
    font-size: .9rem;
  }

  .rich-toc-drawer header button {
    display: inline-grid;
    width: 2.75rem;
    height: 2.75rem;
    place-items: center;
    border: 0;
    border-radius: 999px;
    background: color-mix(in srgb, var(--rich-surface-raised) 90%, var(--rich-line));
    color: var(--rich-text-secondary);
  }

  .rich-toc-backdrop.popover { background: transparent; }
  .rich-toc-drawer.popover {
    left: auto; right: auto; bottom: auto; transform: none; transition: none; transform-origin: top left;
    animation: toc-popover-in 160ms ease-out;
    border: 1px solid var(--rich-line); border-radius: .75rem; padding: 0 .75rem .75rem;
    box-shadow: 0 12px 30px color-mix(in srgb, black 35%, transparent);
  }
  .rich-toc-drawer.popover:not([style]) { visibility: hidden; }
  .rich-toc-drawer.popover header { top: 0; min-height: 2.75rem; }
  .rich-toc-drawer.popover header button { width: 2rem; height: 2rem; }

  @keyframes toc-popover-in { from { opacity: 0; transform: translateX(-.75rem); } }
  @media (prefers-reduced-motion: reduce) {
    .rich-toc-drawer {
      transition: none;
      animation: none;
    }
  }
</style>
