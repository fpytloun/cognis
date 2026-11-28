<script lang="ts">
  import Info from 'lucide-svelte/icons/info';
  import Button from '../ui/Button.svelte';

  /**
   * The Details toggle: one control for the document toolbar and for a window's title bar, so both look and
   * sit the same (an info icon immediately left of the close button). A badge marks stale (amber) or failed
   * (red) data; with a badge the control opens Details on Live status.
   */
  let { open = false, onToggle, badge = null }: {
    open?: boolean;
    onToggle: () => void;
    badge?: 'stale' | 'error' | null;
  } = $props();
  const label = $derived(badge === 'error' ? 'Data could not be loaded. Open live status'
    : badge === 'stale' ? 'Data is out of date. Open live status'
    : open ? 'Hide details' : 'Show details');
</script>

<Button variant="ghost" size="icon" class="document-icon-action details-toggle" type="button" aria-label={label} title={label}
  aria-pressed={open} data-testid="document-details-toggle" data-badge={badge ?? undefined} onclick={onToggle}>
  <Info aria-hidden="true" />
  {#if badge}<i class="details-badge" aria-hidden="true"></i>{/if}
</Button>

<style>
  :global(.details-toggle) { position: relative; }
  .details-badge {
    position: absolute; top: 18%; right: 18%; width: .5rem; height: .5rem; border-radius: 9999px;
    background: var(--rich-tone-warning-fg, rgb(var(--color-warning)));
    box-shadow: 0 0 0 2px var(--rich-surface-solid, var(--rich-surface, rgb(var(--color-surface))));
  }
  :global(.details-toggle[data-badge='error']) .details-badge { background: var(--rich-tone-danger-fg, rgb(var(--color-danger))); }
</style>
