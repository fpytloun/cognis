<script lang="ts">
  import AccessibleTabs from '../ui/AccessibleTabs.svelte';
  import RichIcon from './RichIcon.svelte';
  import type { RichPage } from '$lib/rich-deliverable';

  export let pages: RichPage[];
  export let selected: string;
  export let prefix: string;
  export let onChange: (id: string) => void;
  export let onReselect: (id: string) => void;
  /** The inline card keeps its tabs stuck under its own toolbar; every full view lets them scroll away with the header. */
  export let sticky = false;
</script>

<div class="rich-page-navigation" class:sticky>
  <AccessibleTabs tabs={pages.map(page => ({ id: page.id, label: page.title }))}
    activeId={selected} idPrefix={prefix} ariaLabel="Document pages"
    {onChange} {onReselect} edgeFade={false}>
    {#snippet tabLabel(tab)}
      {#if pages.find(page => page.id === tab.id)?.icon}
        <RichIcon icon={pages.find(page => page.id === tab.id)?.icon} />
      {/if}
      {tab.label}
    {/snippet}
  </AccessibleTabs>
</div>

<style>
  /* The tabs are part of a full view's header, directly under its title, and scroll away with it at every width;
     the toolbar's title menu then carries the pages. Only the inline card sticks them under its own toolbar. */
  .rich-page-navigation {
    position: relative;
    z-index: 5;
    min-width: 0;
    max-width: 100%;
    border: 1px solid transparent; border-top: 0;
  }
  .rich-page-navigation.sticky {
    position: sticky;
    top: 0;
    border: 0;
    background: color-mix(in srgb, var(--rich-page-bar-surface, var(--rich-surface)) 84%, transparent);
    -webkit-backdrop-filter: blur(20px) saturate(1.5); backdrop-filter: blur(20px) saturate(1.5);
  }
  @supports not ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) {
    .rich-page-navigation.sticky { background: color-mix(in srgb, var(--rich-page-bar-surface, var(--rich-surface)) 97%, transparent); }
  }
  .rich-page-navigation :global(.tabs-track) { gap: .25rem; }
  .rich-page-navigation :global(button) { display: flex; align-items: center; gap: .25rem; }
  .rich-page-navigation :global(.rich-icon) { width: 1.25rem; height: 1.25rem; background: none; }
  @media print { .rich-page-navigation { display: none; } }
</style>
