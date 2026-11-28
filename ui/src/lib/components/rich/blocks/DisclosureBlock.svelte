<script lang="ts">
  import { renderInlineMarkdown, renderInlineMarkdownNoLinks } from '$lib/markdown';
  import {
    blockChildren,
    blockMedia,
    blockText,
    blockTitle,
    safeUrl,
    type RichBlock,
    type RichMediaUrlFor,
  } from '$lib/rich-deliverable';
  import RichBlockList from '../RichBlockList.svelte';
  import RichMedia from '../RichMedia.svelte';
  import { allocateRichInstanceNamespace } from '../instance-namespace';
  import { getRichViewerContext } from '../viewer-context';
  import { richIdentity } from '$lib/feedback/annotations/rich';

  export let block: RichBlock;
  export let sources: Record<string, unknown>[] = [];
  export let type = 'accordion';
  export let mediaUrlFor: RichMediaUrlFor = () => '';

  const viewer = getRichViewerContext();
  const prefix = allocateRichInstanceNamespace('');
  $: identity = richIdentity(block)?.block_id ?? String(block.id ?? prefix);
  let selected = '';
  $: children = blockChildren(block);
  $: tabs = children.map((child, index) => ({ id: String(index), label: blockTitle(child) || 'Details' }));
  $: if (!tabs.some(tab => tab.id === selected)) selected = viewer?.tabs.get(identity) ?? tabs[0]?.id ?? '';
  function select(id: string) {
    selected = id;
    viewer?.tabs.set(identity, id);
  }
</script>

<div class="rich-disclosure-group" data-rich-block-type={type}>
  {#if type === 'tabs'}
    {#if !viewer?.exportMode}
      {#await import('../../ui/AccessibleTabs.svelte') then module}
        <svelte:component this={module.default} {tabs} activeId={selected} idPrefix={prefix} ariaLabel={blockTitle(block) || 'Section alternatives'} onChange={select} edgeFade={false} />
      {/await}
    {/if}
    {#each children as child, index}
      <div class="rich-tab-panel rich-panel" hidden={!viewer?.exportMode && selected !== String(index)}
        id={`${prefix}-panel-${index}`} role="tabpanel" aria-labelledby={viewer?.exportMode ? undefined : `${prefix}-tab-${index}`}
        tabindex="0">
        <h3 class="print-tab-title">{blockTitle(child) || 'Details'}</h3>
        {@render panel(child)}
      </div>
    {/each}
  {:else}
  {#each children as child}
    <details class="rich-panel">
      <!-- Everything in <summary> uses the "no links" renderer: it is
           itself an interactive disclosure trigger, so a nested <a> here
           would be invalid nested interactive content. -->
      <summary>
        <svg class="disclosure-chevron" viewBox="0 0 20 20" width="20" height="20" aria-hidden="true"><path d="m7 4 6 6-6 6" fill="none" stroke="currentColor" stroke-width="2" /></svg>
        <span class="disclosure-label">{@html renderInlineMarkdownNoLinks(blockTitle(child) || 'Details')}</span>
        <span class="disclosure-state" aria-hidden="true"><span class="when-closed">Collapsed</span><span class="when-open">Expanded</span></span>
        {#if blockText(child, 'summary') || blockText(child, 'dek')}<small>{@html renderInlineMarkdownNoLinks(blockText(child, 'summary') || blockText(child, 'dek'))}</small>{/if}
      </summary>
      {@render panel(child)}
    </details>
  {/each}
  {/if}
</div>

{#snippet panel(child: RichBlock)}
      <div class="rich-panel-context">
        <RichMedia
          media={blockMedia(child)}
          fallbackAlt={blockTitle(child)}
          {mediaUrlFor}
          loading="lazy"
          decoding="async"
        />
        {#if blockText(child)}<p class="rich-disclosure-body">{@html renderInlineMarkdown(blockText(child))}</p>{/if}
        {#if safeUrl(child.url ?? child.href)}
          <a
            class="rich-disclosure-source"
            href={safeUrl(child.url ?? child.href)}
            target="_blank"
            rel="noopener noreferrer"
          >Open source</a>
        {/if}
        <RichBlockList blocks={blockChildren(child)} {sources} {mediaUrlFor} />
      </div>
{/snippet}

<style>
  .rich-tab-panel { min-width: 0; }
  .rich-tab-panel[hidden] { display: none; }
  .print-tab-title { display: none; }
  @media print {
    .rich-tab-panel[hidden] { display: block !important; }
    .print-tab-title { display: block; }
    .rich-disclosure-group :global([role="tablist"]) { display: none; }
  }
  summary { grid-template-columns: auto minmax(0, 1fr) auto; column-gap: .5rem; }
  summary::-webkit-details-marker { display: none; }
  summary small { grid-column: 2 / -1; }
  summary:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 4px; }
  .disclosure-state { color: var(--rich-muted); font-size: var(--rich-fs-xs); font-weight: normal; }
  .when-open { display: none; }
  details[open] > summary > .disclosure-state > .when-open { display: inline; }
  details[open] > summary > .disclosure-state > .when-closed { display: none; }
  details[open] > summary > .disclosure-chevron { transform: rotate(90deg); }
</style>
