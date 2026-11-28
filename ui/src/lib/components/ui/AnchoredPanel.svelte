<script lang="ts">
  import { tick, type Snippet } from 'svelte';
  import Sheet from './Sheet.svelte';
  import { placeBelowOrAbove } from './anchored-placement';

  /**
   * Content panel anchored to a piece of text: a popover beside the anchor on wide
   * screens, a bottom sheet below 720px. Escape or a press outside closes it and focus
   * returns to where it came from. `Popover` stays a text-only tooltip.
   */
  let { open, label, anchor, onClose, header, children, width = 384 }: {
    open: boolean;
    label: string;
    /** Viewport rects of the anchored text; read on every placement. */
    anchor: () => Array<{ left: number; top: number; width: number; height: number }>;
    onClose: () => void;
    header?: Snippet;
    children: Snippet;
    width?: number;
  } = $props();

  const NARROW = 720, MARGIN = 8;
  let panel = $state<HTMLElement>();
  let narrow = $state(typeof window !== 'undefined' && window.innerWidth < NARROW);
  let position = $state({ left: MARGIN, top: MARGIN, width: 0 });
  let origin: HTMLElement | null = null;

  function place() {
    if (!panel) return;
    const w = Math.min(width, window.innerWidth - 2 * MARGIN);
    const h = Math.min(panel.offsetHeight, window.innerHeight - 2 * MARGIN);
    const placed = placeBelowOrAbove(anchor(), { width: w, height: h }, { width: window.innerWidth, height: window.innerHeight }, MARGIN);
    position = { left: placed.left, top: placed.top, width: w };
  }

  $effect(() => {
    if (!open) return;
    const query = window.matchMedia(`(max-width: ${NARROW - 1}px)`);
    narrow = query.matches;
    const sync = () => { narrow = query.matches; };
    query.addEventListener('change', sync);
    return () => query.removeEventListener('change', sync);
  });

  $effect(() => {
    if (!open || narrow || !panel) return;
    origin = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    place();
    let frame = 0;
    const schedule = () => { if (!frame) frame = requestAnimationFrame(() => { frame = 0; place(); }); };
    const observer = new ResizeObserver(schedule);
    observer.observe(panel);
    window.addEventListener('scroll', schedule, true);
    window.addEventListener('resize', schedule);
    void tick().then(() => panel?.querySelector<HTMLElement>('textarea, button, [tabindex]')?.focus({ preventScroll: true }));
    return () => {
      if (frame) cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener('scroll', schedule, true);
      window.removeEventListener('resize', schedule);
      origin?.focus({ preventScroll: true });
    };
  });

  function pointerdown(event: PointerEvent) {
    if (open && !narrow && panel && event.target instanceof Node && !panel.contains(event.target)) onClose();
  }
  function keydown(event: KeyboardEvent) {
    if (open && !narrow && event.key === 'Escape') { event.preventDefault(); onClose(); }
  }
</script>

<svelte:window onpointerdown={pointerdown} onkeydown={keydown} />

{#if open}
  {#if narrow}
    <Sheet open {label} {onClose} {header}>{@render children()}</Sheet>
  {:else}
    <div bind:this={panel} role="dialog" aria-label={label} data-anchored-panel
      class="fixed z-[2147483103] flex max-h-[calc(100dvh-1rem)] flex-col overflow-hidden rounded-xl border border-separator bg-elevated text-sm text-foreground shadow-overlay"
      style:left={`${position.left}px`} style:top={`${position.top}px`} style:width={`${position.width || width}px`}>
      {#if header}<div class="shrink-0 border-b border-separator px-3 py-2">{@render header()}</div>{/if}
      <div class="min-h-0 flex-1 overflow-y-auto p-3">{@render children()}</div>
    </div>
  {/if}
{/if}
