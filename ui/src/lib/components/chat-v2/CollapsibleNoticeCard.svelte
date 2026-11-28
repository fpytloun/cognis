<script lang="ts">
  import type { Snippet } from 'svelte';
  import Button from '$lib/components/ui/Button.svelte';

  /**
   * Compact timeline card: heading row, one-line summary, optional details.
   * Shared by background hooks and side threads; the owner decides what the
   * heading, summary and details say.
   */
  let { label, expanded, ontoggle, heading, status, summary, actions, details }: {
    label: string;
    expanded: boolean;
    ontoggle: () => void;
    heading: Snippet;
    status?: Snippet;
    summary: Snippet;
    actions?: Snippet;
    details: Snippet;
  } = $props();
  const detailsId = $props.id();
</script>

<section class="notice-card recap-paint border text-foreground" aria-label={label}>
  <div class="heading">
    {@render heading()}
    {#if status}<span role="status" class="inline-flex items-center gap-2">{@render status()}</span>{/if}
  </div>
  <div class="summary-row text-muted">
    <span class="summary">{@render summary()}</span>
    {@render actions?.()}
    <Button variant="link" size="inline" class="legacy-hook-link hover:text-accent-hover hover:no-underline"
      aria-expanded={expanded} aria-controls={detailsId}
      onclick={ontoggle}>{expanded ? 'Collapse' : 'Expand'}</Button>
  </div>
  {#if expanded}
    <div id={detailsId}>{@render details()}</div>
  {/if}
</section>

<style>
  .notice-card { width: 100%; max-width: 40rem; min-width: 0; box-sizing: border-box; border-radius: 0.5rem; padding: 0.5rem 0.75rem; margin-block: 0.5rem; }
  .heading { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, auto) auto; align-items: center; gap: 0.5rem; line-height: 1.25rem; font-size: 0.8rem; }
  .heading :global(strong), .heading :global(.card-meta), .summary { min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
  .heading [role="status"] { text-transform: capitalize; white-space: nowrap; }
  .summary-row { display: flex; align-items: center; gap: 0.5rem; font-size: 0.8rem; line-height: 1.25rem; }
  .summary { flex: 1; }
  .summary-row :global(button) { flex-shrink: 0; }
</style>
