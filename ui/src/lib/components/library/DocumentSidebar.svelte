<script lang="ts">
  import { onMount, untrack, type Snippet } from 'svelte';
  import PanelRightClose from 'lucide-svelte/icons/panel-right-close';
  import X from 'lucide-svelte/icons/x';
  import { getFeedbackSurface } from '$lib/feedback/context';
  import Button from '$lib/components/ui/Button.svelte';
  import Badge from '$lib/components/ui/Badge.svelte';
  import type { DocumentChatDock } from '$lib/components/rich/document-chat';
  import '$lib/components/rich/document-actions.css';
  /**
   * The document's right sidebar. On wide screens the comment list and the document chat dock
   * here as tabs next to Details instead of floating over the document. On a phone it is a full-screen sheet
   * above the toolbar and capsule, with its own header and close; focus moves into it and returns on close.
   */
  let { open = $bindable(false), details, chat, reveal = 0, hideClose = false, onUserClose }: {
    open?: boolean; details: Snippet; chat?: DocumentChatDock;
    /** Bumped by the host to bring the Details tab forward (a stale badge asking for Live status). */
    reveal?: number;
    /** A hosting workspace window owns the sidebar's toggle; the panel carries none of its own. */
    hideClose?: boolean;
    /** The reader pressed the panel's own close button (not a host or programmatic close). */
    onUserClose?: () => void;
  } = $props();
  const surface = getFeedbackSurface();
  let wide = $state(false);
  let phone = $state(false);
  let aside = $state<HTMLElement>();
  // The Library shows a deliverable full-screen across the whole phone range (< 768px), so the sheet applies there too.
  const sheet = $derived(phone);
  let opener: HTMLElement | null = null;
  let tab = $state<'details' | 'comments' | 'chat'>('details');
  const docked = $derived(wide && !!surface?.registerDock && !!surface.panel);
  const chatDocked = $derived(wide && !!chat?.view.state?.available);
  const tabbed = $derived(docked || chatDocked);
  const count = $derived(surface?.commentCount ?? 0);
  onMount(() => {
    const query = matchMedia('(min-width: 1024px)');
    const update = () => { wide = query.matches; };
    update();
    query.addEventListener('change', update);
    const narrow = matchMedia('(max-width: 767.98px)');
    const updateNarrow = () => { phone = narrow.matches; };
    updateNarrow();
    narrow.addEventListener('change', updateNarrow);
    return () => { query.removeEventListener('change', update); narrow.removeEventListener('change', updateNarrow); };
  });
  // The phone sheet takes focus when it opens and gives it back to what opened it.
  $effect(() => {
    if (!open || !sheet) return;
    opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    queueMicrotask(() => aside?.querySelector<HTMLElement>('[data-testid="document-sidebar-close"]')?.focus({ preventScroll: true }));
    return () => {
      const target = opener;
      opener = null;
      // Opened from a ⋯ row that closed with its menu: the ⋯ trigger is where the reader left off.
      const visible = (node: Element) => node instanceof HTMLElement && node.offsetParent !== null;
      const fallbacks = ['[data-testid="document-toolbar"] [aria-label="More document actions"]', '[data-testid="document-details-toggle"]', '[data-testid="document-toolbar"] button'];
      const back = target?.isConnected && visible(target) ? target
        : fallbacks.flatMap(selector => [...document.querySelectorAll(selector)]).find(visible);
      (back as HTMLElement | undefined)?.focus({ preventScroll: true });
    };
  });
  function sheetKeys(event: KeyboardEvent) {
    if (!sheet) return;
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeSidebar(); return; }
    if (event.key !== 'Tab' || !aside) return;
    const stops = [...aside.querySelectorAll<HTMLElement>('a[href], button:not([disabled]), summary, [tabindex]:not([tabindex="-1"])')].filter(node => node.offsetParent !== null);
    if (!stops.length) return;
    const first = stops[0], last = stops[stops.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  }
  $effect(() => { if (docked) return untrack(() => surface!.registerDock!()); });
  $effect(() => { if (chatDocked && chat) return untrack(() => chat.view.dock()); });
  // The comment button, a marker or a thread link opens the list: show it here.
  // Also reruns when crossing the breakpoint, so a list opened on a narrow screen follows into the dock.
  $effect(() => {
    const listOpen = !!surface?.railOpen;
    void docked;
    untrack(() => {
      if (docked && listOpen) { open = true; tab = 'comments'; }
      else if (!listOpen && tab === 'comments') tab = 'details';
    });
  });
  // The toolbar's Chat button opens the Chat tab; leaving the tab or the sidebar closes the chat.
  $effect(() => {
    const chatOpen = !!chat?.view.open;
    void chatDocked;
    untrack(() => {
      if (chatDocked && chatOpen) { open = true; tab = 'chat'; }
      else if (!chatOpen && tab === 'chat') tab = 'details';
    });
  });
  // The host asked for Details (Live status): a docked Comments or Chat tab gives way.
  let seenReveal = reveal;
  $effect(() => {
    const asked = reveal;
    if (asked === seenReveal) return;
    seenReveal = asked;
    untrack(() => { if (tab !== 'details') choose('details'); });
  });
  function choose(next: 'details' | 'comments' | 'chat') {
    if (next === 'comments' && !surface?.railOpen) surface?.show?.();
    if (next !== 'comments' && surface?.railOpen) surface.close?.();
    if (next === 'chat' && !chat?.view.open) chat?.view.show(true);
    if (next !== 'chat' && chat?.view.open) chat.view.show(false);
    tab = next;
  }
  // Hiding the sidebar from outside (a hosting window's toggle) ends what was docked in it, like its own button.
  let wasOpen = untrack(() => open);
  $effect(() => {
    const isOpen = open;
    untrack(() => {
      if (wasOpen && !isOpen && (docked || chatDocked)) {
        if (surface?.railOpen) surface.close?.();
        if (chat?.view.open) chat.view.show(false);
      }
      wasOpen = isOpen;
    });
  });
  function closeSidebar() {
    onUserClose?.();
    if (surface?.railOpen) surface.close?.();
    if (chat?.view.open) chat.view.show(false);
    open = false;
  }
</script>
{#if open}
  <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
  <aside bind:this={aside} class:sheet class={`document-sidebar absolute inset-y-0 right-0 z-40 flex shrink-0 flex-col overflow-hidden border-l border-separator bg-canvas shadow-xl lg:static lg:shadow-none w-80`}
    aria-label="Document details" data-testid="document-sidebar" role={sheet ? 'dialog' : undefined} aria-modal={sheet ? 'true' : undefined} onkeydown={sheetKeys}>
    <div class="flex shrink-0 items-center gap-1 border-b border-separator px-3 py-2">
      {#if tabbed}
        <div class="flex gap-1" role="tablist" aria-label="Sidebar">
          <Button variant="ghost" size="sm" role="tab" aria-selected={tab === 'details'} class={tab === 'details' ? 'bg-surface-hover text-foreground' : 'text-muted'} onclick={() => choose('details')}>Details</Button>
          {#if docked}<Button variant="ghost" size="sm" role="tab" aria-selected={tab === 'comments'} class={tab === 'comments' ? 'bg-surface-hover text-foreground' : 'text-muted'} onclick={() => choose('comments')}>Comments{#if count}<Badge class="ml-1.5 border-accent/40 bg-accent-subtle px-1.5 py-0 text-accent">{count}</Badge>{/if}</Button>{/if}
          {#if chatDocked}<Button variant="ghost" size="sm" role="tab" aria-selected={tab === 'chat'} class={tab === 'chat' ? 'bg-surface-hover text-foreground' : 'text-muted'} onclick={() => choose('chat')}>Chat</Button>{/if}
        </div>
      {:else}<h3 class="px-2 text-sm font-medium text-foreground">Details</h3>{/if}
      {#if !hideClose || sheet}<Button variant="ghost" size="icon" class="document-icon-action ml-auto" aria-label={sheet ? 'Close details' : 'Hide details panel'} title={sheet ? 'Close details' : 'Hide details panel'} data-testid="document-sidebar-close" onclick={closeSidebar}>{#if sheet}<X />{:else}<PanelRightClose />{/if}</Button>{/if}
    </div>
    {#if docked && tab === 'comments'}
      <div class="docked-comments min-h-0 flex-1 overflow-hidden px-3 py-2" role="tabpanel" aria-label="Comments">{@render surface!.panel!()}</div>
    {:else if chatDocked && chat && tab === 'chat'}
      <div class="flex min-h-0 flex-1 flex-col overflow-hidden" role="tabpanel" aria-label="Chat">{@render chat.panel()}</div>
    {:else}
      <div class="min-h-0 flex-1 space-y-6 overflow-auto p-5" role={tabbed ? 'tabpanel' : undefined}>{@render details()}</div>
    {/if}
  </aside>
{/if}
<style>
  /* One width for every tab: switching Details, Comments and Chat never resizes the panel. */
  .document-sidebar :global(*) { min-width: 0; }
  /* A phone gets a sheet: the whole screen, above the toolbar and capsule, clear of the status bar and home
     indicator, and it keeps its own scroll to itself. */
  /* Class, not a media query: the inline Library layout positions its column with a more specific rule. */
  .document-sidebar.sheet {
    position: fixed; inset: 0; z-index: 60; width: 100%; max-width: none; height: auto; border-left: 0; box-shadow: none;
    padding: var(--app-safe-area-top) env(safe-area-inset-right) var(--app-safe-area-bottom) env(safe-area-inset-left);
    overscroll-behavior: contain;
  }
  .document-sidebar.sheet > :global(div) { overscroll-behavior: contain; }
  /* Panel controls share the document header's icon-action size and frame. */
  .document-sidebar { --rich-action-size: 32px; --rich-action-icon-size: 18px; --rich-action-radius: 6px; }
  @media (pointer: coarse) { .document-sidebar { --rich-action-size: 44px; --rich-action-icon-size: 20px; } }
  /* The tab already names the list and the document; keep only the list's own controls. */
  .docked-comments :global([data-comments-title]) { display: none; }
</style>
