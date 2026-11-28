<script lang="ts">
  import type { Snippet } from 'svelte';

  import { portal } from '$lib/actions/portal';
  import { cn } from '$lib/utils';
  import { isTopOverlay, registerOverlay } from '$lib/stores/overlays';

  interface Props {
    open?: boolean;
    onClose: () => void;
    label: string;
    titleId?: string;
    class?: string;
    viewportClass?: string;
    panelClass?: string;
    bodyClass?: string;
    viewportStyle?: string;
    dismissible?: boolean;
    backdropDismissible?: boolean;
    onEscape?: (() => boolean) | undefined;
    children: Snippet;
    header?: Snippet;
    footer?: Snippet;
    portalTarget?: HTMLElement;
    returnFocus?: HTMLElement;
  }

  let {
    open = true,
    onClose,
    label,
    titleId,
    class: className = '',
    viewportClass = '',
    panelClass = '',
    bodyClass = '',
    viewportStyle = '',
    dismissible = true,
    backdropDismissible = true,
    onEscape,
    children,
    header,
    footer,
    portalTarget,
    returnFocus
  }: Props = $props();

  let panelEl = $state<HTMLDivElement | null>(null);
  let previousFocus: HTMLElement | null = null;
  let overlayId = $state<string | null>(null);
  let unregisterOverlay: (() => void) | null = null;

  function focusableElements(): HTMLElement[] {
    if (!panelEl) return [];
    return Array.from(
      panelEl.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      )
    );
  }

  function focusPanel(): void {
    const focusable = focusableElements()[0];
    if (focusable) {
      focusable.focus();
      return;
    }
    panelEl?.focus();
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.defaultPrevented) return;
    if (!open || !isTopOverlay(overlayId)) return;
    if (event.key === 'Escape') {
      if (onEscape?.()) {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
      }
      if (dismissible) {
        event.preventDefault();
        onClose();
      }
      return;
    }
    if (event.key !== 'Tab') return;
    const elements = focusableElements();
    if (elements.length === 0) return;
    const first = elements[0];
    const last = elements[elements.length - 1];
    const active = document.activeElement;
    if (event.shiftKey && active === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && active === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function closeFromBackdrop(): void {
    if (!dismissible || !backdropDismissible || !isTopOverlay(overlayId)) return;
    onClose();
  }

  $effect(() => {
    if (!open) {
      unregisterOverlay?.();
      unregisterOverlay = null;
      overlayId = null;
      if (previousFocus) {
        const restoreFocus = previousFocus;
        queueMicrotask(() => { if (restoreFocus.isConnected) restoreFocus.focus(); });
        previousFocus = null;
      }
      return;
    }

    previousFocus = returnFocus
      ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    const handle = registerOverlay({ kind: 'blocking', blocksChrome: true, root: () => panelEl });
    overlayId = handle.id;
    unregisterOverlay = handle.unregister;
    queueMicrotask(() => focusPanel());

    return () => {
      handle.unregister();
      unregisterOverlay = null;
      overlayId = null;
      const restoreFocus = previousFocus;
      queueMicrotask(() => { if (restoreFocus?.isConnected) restoreFocus.focus(); });
      previousFocus = null;
    };
  });
</script>

<svelte:window onkeydown={handleKeydown} />

{#if open}
  <div
    use:portal={portalTarget}
    class={cn('app-viewport-frame fixed inset-x-0 z-[90] isolate', className)}
    role="presentation"
  >
    <button
      aria-label={`Dismiss ${label}`}
      class="absolute inset-0 bg-scrim/80 backdrop-blur"
      onclick={closeFromBackdrop}
      tabindex="-1"
      type="button"
    ></button>

    <div
      class={cn(
        'pointer-events-none relative z-10 flex h-full w-full items-center justify-center px-[max(1rem,env(safe-area-inset-left))] pr-[max(1rem,env(safe-area-inset-right))]',
        viewportClass
      )}
      style={viewportStyle || `padding-top: calc(var(--app-shell-top-offset, 0px) + env(safe-area-inset-top) + 1rem); padding-bottom: calc(var(--app-shell-bottom-offset, 0px) + 1rem);`}
    >
      <div
        bind:this={panelEl}
        aria-label={label}
        aria-labelledby={titleId}
        aria-modal="true"
        data-blocking-overlay
        class={cn(
          'pointer-events-auto relative flex max-h-full w-full max-w-lg flex-col overflow-hidden rounded-3xl border border-separator bg-elevated shadow-overlay',
          panelClass
        )}
        role="dialog"
        tabindex="-1"
      >
        {#if header}
          <div class="shrink-0 border-b border-separator/80 px-5 py-4 sm:px-6">
            {@render header()}
          </div>
        {/if}

        <div
          class={cn('min-h-0 flex-1 touch-pan-y overflow-y-auto overscroll-contain px-5 py-5 sm:px-6', bodyClass)}
          data-blocking-dialog-scroll
        >
          {@render children()}
        </div>

        {#if footer}
          <div class="shrink-0 border-t border-separator/80 px-5 py-4 sm:px-6">
            {@render footer()}
          </div>
        {/if}
      </div>
    </div>
  </div>
{/if}
