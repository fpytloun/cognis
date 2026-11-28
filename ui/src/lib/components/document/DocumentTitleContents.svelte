<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { ArrowUp } from 'lucide-svelte';
  import Button from '../ui/Button.svelte';
  import RichIcon from '../rich/RichIcon.svelte';
  import type { TocItem } from '../rich/publication';

  /**
   * The compact menu that drops down from the toolbar title: the document's pages when they are folded
   * into the title (a phone), then a "Top" entry and the same outline the side contents show, with the
   * section being read highlighted.
   *
   * The list is shown in the browser's top layer (`popover="manual"`, as the ⋯ and other toolbar menus are by
   * `anchoredMenu`) and placed with fixed coordinates under the capsule. It hangs far below the capsule's sticky,
   * pointer-transparent host: left inside that box iOS Safari hit-tests the page underneath instead of the rows,
   * and every tap lands outside the list. In the top layer it still inherits the reader's theme from its DOM position.
   */
  let { items, scope, anchor, pages = [], selectedPage = '', onSelectPage, onNavigate, onTop, onClose }: {
    items: TocItem[];
    /** A page's `icon` shows exactly as on the page tabs; a page without one gets no placeholder. */
    pages?: { id: string; title: string; icon?: unknown }[];
    selectedPage?: string;
    onSelectPage?: (id: string) => void;
    /** The content scope whose headings the outline points at. */
    scope: HTMLElement | null | undefined;
    /** The capsule the list hangs from. */
    anchor: HTMLElement | null | undefined;
    onNavigate: (item: TocItem) => void;
    onTop: () => void;
    /** `restoreFocus` is true when the list closes by keyboard, so focus returns to the title. */
    onClose: (restoreFocus: boolean) => void;
  } = $props();

  let panel = $state<HTMLElement>();
  let active = $state('');

  // The section being read: the last heading above the line the toolbar leaves free.
  function locate() {
    const style = scope?.style;
    const line = (parseFloat(style?.getPropertyValue('--doc-toolbar-offset') ?? '') || 0) + 24;
    let current = items[0]?.anchor ?? '';
    for (const item of items) {
      const heading = scope?.querySelector<HTMLElement>(`#${item.anchor}`);
      if (heading && heading.getBoundingClientRect().top <= line) current = item.anchor;
    }
    active = current;
  }
  let frame = 0;
  const MARGIN = 8;
  // Without the Popover API (iOS < 17) the list keeps its old capsule-relative placement (CSS), not fixed coordinates.
  const topLayer = typeof HTMLElement !== 'undefined' && typeof HTMLElement.prototype.showPopover === 'function';

  // Fixed coordinates under the capsule (above it when the visible space below is too small), centred on it and
  // kept inside the visual viewport.
  function place() {
    if (!topLayer || !panel || !anchor) return;
    const viewport = window.visualViewport;
    const left = viewport?.offsetLeft ?? 0;
    const top = viewport?.offsetTop ?? 0;
    const width = viewport?.width ?? document.documentElement.clientWidth;
    const height = viewport?.height ?? window.innerHeight;
    const bar = anchor.getBoundingClientRect();
    // The capsule left the visible area (pinch-zoom and pan): close instead of leaving a detached list.
    if (bar.bottom < top || bar.top > top + height) { onClose(false); return; }
    const panelWidth = Math.min(22 * 16, width - MARGIN * 3);
    const wanted = Math.min(panel.scrollHeight, height * 0.6, 26 * 16);
    const below = top + height - bar.bottom - MARGIN * 2;
    const above = bar.top - top - MARGIN * 2;
    const flip = below < Math.min(wanted, 160) && above > below;
    const space = Math.max(0, flip ? above : below);
    Object.assign(panel.style, {
      position: 'fixed', inset: 'auto', margin: '0', width: `${panelWidth}px`,
      left: `${Math.min(Math.max(left + MARGIN, bar.left + bar.width / 2 - panelWidth / 2), left + width - MARGIN - panelWidth)}px`,
      top: flip ? 'auto' : `${bar.bottom + MARGIN}px`,
      bottom: flip ? `${document.documentElement.clientHeight - (bar.top - MARGIN)}px` : 'auto',
      maxHeight: `${Math.min(height * 0.6, 26 * 16, space)}px`,
    });
  }
  const schedule = () => { if (!frame) frame = requestAnimationFrame(() => { frame = 0; locate(); place(); }); };

  onMount(() => {
    if (topLayer) panel?.showPopover();
    place();
    locate();
    // A different width (rotation, a breakpoint) reshapes the reader around the list: close it rather than keep it over a new layout.
    const openWidth = window.innerWidth;
    const resized = () => { if (window.innerWidth !== openWidth) onClose(false); else schedule(); };
    // Scrolling or resizing with the list open keeps it under the capsule and the highlight on the section in view;
    // the capsule itself slides in and out, so its transitions re-place the list as well.
    document.addEventListener('scroll', schedule, true);
    window.addEventListener('resize', resized);
    window.visualViewport?.addEventListener('resize', schedule);
    window.visualViewport?.addEventListener('scroll', schedule);
    anchor?.addEventListener('transitionrun', schedule);
    anchor?.addEventListener('transitionend', schedule);
    void tick().then(() => (panel?.querySelector<HTMLElement>('button[aria-current="location"]') ?? panel?.querySelector<HTMLElement>('button'))?.focus({ preventScroll: true }));
    return () => {
      document.removeEventListener('scroll', schedule, true);
      window.removeEventListener('resize', resized);
      window.visualViewport?.removeEventListener('resize', schedule);
      window.visualViewport?.removeEventListener('scroll', schedule);
      anchor?.removeEventListener('transitionrun', schedule);
      anchor?.removeEventListener('transitionend', schedule);
      cancelAnimationFrame(frame);
      if (topLayer && panel?.matches(':popover-open')) panel.hidePopover();
    };
  });

  // Leaving the list by keyboard closes it, so Escape afterwards belongs to the surrounding dialog.
  function focusout(event: FocusEvent) {
    const next = event.relatedTarget as Node | null;
    if (next && panel && !panel.contains(next) && !(next as Element).closest?.('[data-testid="document-toolbar-title"]')) onClose(false);
  }

  function choose(item: TocItem) {
    onClose(false);
    onNavigate(item);
  }

  function keydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose(true);
      return;
    }
    const keys = ['ArrowDown', 'ArrowUp', 'Home', 'End'];
    if (!keys.includes(event.key) || !panel) return;
    event.preventDefault();
    const rows = [...panel.querySelectorAll<HTMLElement>('button')];
    const at = rows.indexOf(document.activeElement as HTMLElement);
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? rows.length - 1
      : event.key === 'ArrowDown' ? Math.min(rows.length - 1, at + 1) : Math.max(0, at - 1);
    rows[next]?.focus();
  }

  // A press elsewhere closes the list; the title button toggles it itself.
  function outside(event: PointerEvent) {
    const target = event.target as Element | null;
    if (panel && target && !panel.contains(target) && !target.closest('[data-testid="document-toolbar-title"]')) onClose(false);
  }
</script>

<svelte:window onpointerdown={outside} />

<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<nav bind:this={panel} class="document-title-contents" class:top-layer={topLayer} popover={topLayer ? 'manual' : undefined} aria-label="Document contents" data-testid="document-title-contents" onkeydown={keydown} onfocusout={focusout}>
  {#if pages.length}
    <ol class="document-toc rich-document-toc document-title-pages" aria-label="Pages" data-testid="document-title-pages">
      {#each pages as page (page.id)}
        <li>
          <Button variant="ghost" size="inline" style="--toc-depth: 0" aria-current={page.id === selectedPage ? 'page' : undefined}
            onclick={() => { onClose(false); onSelectPage?.(page.id); }}>{#if page.icon}<RichIcon icon={page.icon} />{/if}<span>{page.title}</span></Button>
        </li>
      {/each}
    </ol>
  {/if}
  <ol class="document-toc rich-document-toc">
    <li><Button variant="ghost" size="inline" style="--toc-depth: 0" onclick={() => { onClose(false); onTop(); }}><span>Top</span><ArrowUp class="top-arrow" size={18} strokeWidth={2} aria-hidden="true" /></Button></li>
    {#each items as item (item.anchor)}
      <li data-level={item.level}>
        <Button variant="ghost" size="inline" style={`--toc-depth: ${item.level - 2}`} aria-current={active === item.anchor ? 'location' : undefined}
          onclick={() => choose(item)}><span>{item.label}</span></Button>
      </li>
    {/each}
  </ol>
</nav>

<style>
  .document-title-contents {
    /* Without the Popover API: hung from the capsule. */
    position: absolute; top: calc(100% + .5rem); left: 50%; z-index: 2; transform: translateX(-50%);
    box-sizing: border-box; width: min(22rem, calc(100vw - 1.5rem)); max-height: min(60vh, 26rem); overflow: auto;
    padding: .35rem; border: 1px solid var(--rich-line, rgb(var(--color-separator))); border-radius: .75rem;
    color: var(--rich-text, rgb(var(--color-foreground)));
    background: color-mix(in srgb, var(--rich-surface-raised, rgb(var(--color-surface))) 98%, transparent);
    -webkit-backdrop-filter: blur(14px) saturate(1.5); backdrop-filter: blur(14px) saturate(1.5);
    box-shadow: 0 12px 30px color-mix(in srgb, black 30%, transparent);
    animation: contents-in 140ms ease-out;
  }
  /* In the top layer (placed by place()): fixed coordinates, no capsule-relative transform. */
  .document-title-contents.top-layer { position: fixed; transform: none; z-index: 2147483002; }
  .document-title-pages { margin-bottom: .35rem; padding-bottom: .35rem; border-bottom: 1px solid var(--rich-line, rgb(var(--color-separator))); }
  .document-title-pages :global(button[aria-current='page']) { color: var(--rich-accent, rgb(var(--color-accent))); font-weight: 600; }
  @keyframes contents-in { from { opacity: 0; } }
  @media (prefers-reduced-motion: reduce) { .document-title-contents { animation: none; } }
  .document-title-contents :global(button) { justify-content: flex-start; text-align: left; width: 100%; }
  /* The same icon, size and gap as the page tabs (RichPageNavigation). */
  .document-title-pages :global(button) { display: flex; align-items: center; gap: .25rem; }
  .document-title-pages :global(.rich-icon) { width: 1.25rem; height: 1.25rem; background: none; }
  /* The arrow follows the text, at the menu's icon size. */
  .document-title-contents :global(.top-arrow) { flex: 0 0 auto; margin-left: .25rem; }
  @media (pointer: coarse) { .document-title-contents :global(button) { min-height: 44px; } }
</style>
