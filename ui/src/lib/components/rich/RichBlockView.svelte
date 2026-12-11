<script lang="ts">
  import { blockType, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import { getRichViewerContext } from './viewer-context';
  import { tableNeedsValueFormat, tableRows } from './block-helpers';
  import CalloutBlock from './blocks/CalloutBlock.svelte';
  import CardBlock from './blocks/CardBlock.svelte';
  import ChartBlock from './blocks/ChartBlock.svelte';
  import CodeBlock from './blocks/CodeBlock.svelte';
  // Passed to the lazy view, which must not import it: that would split its media helpers
  // into an extra chunk on the chat's critical path.
  import CustomFallback from './blocks/CustomFallback.svelte';
  import DashboardBlock from './blocks/DashboardBlock.svelte';
  import DisclosureBlock from './blocks/DisclosureBlock.svelte';
  import DividerBlock from './blocks/DividerBlock.svelte';
  import MapOffline from './map/MapOffline.svelte';
  import CalendarOffline from './calendar/CalendarOffline.svelte';
  import FigureBlock from './blocks/FigureBlock.svelte';
  import RichBlockView from './RichBlockView.svelte';
  import GridBlock from './blocks/GridBlock.svelte';
  import HeroBlock from './blocks/HeroBlock.svelte';
  import KeyValueBlock from './blocks/KeyValueBlock.svelte';
  import LinkBlock from './blocks/LinkBlock.svelte';
  import MarkdownBlock from './blocks/MarkdownBlock.svelte';
  import MermaidBlock from './blocks/MermaidBlock.svelte';
  import ModalBlock from './blocks/ModalBlock.svelte';
  import QuoteBlock from './blocks/QuoteBlock.svelte';
  import RawHtmlBlock from './blocks/RawHtmlBlock.svelte';
  import { isSpecializedBlockType, loadedSpecializedBlock, loadSpecializedBlock } from './specialized-blocks';
  import SectionBlock from './blocks/SectionBlock.svelte';
  import SectionHeaderBlock from './blocks/SectionHeaderBlock.svelte';
  import TableBlock from './blocks/TableBlock.svelte';
  import TimelineBlock from './blocks/TimelineBlock.svelte';
  import UnsupportedBlock from './blocks/UnsupportedBlock.svelte';

  export let block: RichBlock;
  export let sources: Record<string, unknown>[] = [];
  export let mediaUrlFor: RichMediaUrlFor = () => '';

  $: type = blockType(block);
  $: analyticsComponent = type === 'metric' ? import('./blocks/MetricBlock.svelte')
    : type === 'data_table' ? import('./blocks/DataTableBlock.svelte')
    : ['select', 'date_range', 'toggle', 'search', 'segmented'].includes(type) ? import('./blocks/FilterBlock.svelte') : null;
  // Image-heavy blocks load on demand to keep the standalone entry small.
  $: mediaComponent = type === 'product_comparison' ? import('./blocks/ProductComparisonBlock.svelte')
    : type === 'gallery' ? import('./blocks/GalleryBlock.svelte') : null;
  // Genealogy blocks render their own loading and empty states; the profile is an overlay.
  $: genealogyComponent = viewer?.exportMode ? null
    : type === 'family_tree' ? import('./genealogy/FamilyTreeBlock.svelte')
    : type === 'person_profile' ? import('./genealogy/PersonProfileBlock.svelte')
    : type === 'person_grid' ? import('./genealogy/PersonGridBlock.svelte')
    : type === 'photo_grid' ? import('./genealogy/PhotoGridBlock.svelte')
    : type === 'map' ? import('./map/MapBlock.svelte')
    : type === 'calendar' ? import('./calendar/CalendarBlock.svelte') : null;
  // Live-only blocks: their rows never reach exports, which print the block's fallback instead.
  const GENEALOGY_TYPES = ['family_tree', 'person_profile', 'person_grid', 'photo_grid', 'map', 'calendar'];
  // Research, decision, agenda and checklist renderers are bundled with the app viewer. The
  // standalone page loads the ones a document uses before it shows it; only a block whose
  // renderer is not loaded yet waits here.
  $: specialized = isSpecializedBlockType(type) ? loadedSpecializedBlock(type) ?? null : null;
  $: specializedLoad = isSpecializedBlockType(type) && !specialized ? loadSpecializedBlock(type) : null;
  // The unit catalog and value formatter load only for tables that format values. The app
  // cancels vite:preloadError to show its recovery screen, and Vite then resolves the import
  // to undefined: treat that as a failure so the table never renders unformatted.
  $: tableValueFormat = type === 'table' && tableNeedsValueFormat(block)
    ? import('$lib/rich-value-format').then(module => module ?? Promise.reject(new Error('The value formatter did not load')))
    : null;
  const viewer = getRichViewerContext();
</script>

{#if type === 'custom'}
  <!-- The view, its frame and bridge load only for documents that contain a custom block. -->
  {#await import('./blocks/CustomView.svelte')}
    <CustomFallback {block} {mediaUrlFor} notice="Loading the interactive view…" />
  {:then module}
    <svelte:component this={module.default} {block} {mediaUrlFor} {viewer} fallback={CustomFallback} />
  {:catch}
    <CustomFallback {block} {mediaUrlFor} notice="The interactive view could not be loaded." />
  {/await}
{:else if GENEALOGY_TYPES.includes(type)}
  {#if genealogyComponent}
    {#await genealogyComponent}
      {#if type !== 'person_profile'}<div class="rich-data-placeholder" data-loading-type={type} role="status" aria-label="Loading"><span>Loading…</span></div>{/if}
    {:then component}
      <svelte:component this={component.default} {block} {mediaUrlFor} />
    {:catch}
      <p role="status" data-rich-block-error>This block could not be loaded. Reload the page to try again.</p>
    {/await}
  {:else if type === 'map'}
    <MapOffline {block} {mediaUrlFor} />
  {:else if type === 'calendar'}
    <CalendarOffline {block} {mediaUrlFor} />
  {:else if type !== 'person_profile'}
    <CustomFallback {block} {mediaUrlFor} />
  {/if}
{:else}
{#if block.__data_status === 'stale'}
  <p role="status">Data is stale · {String(block.__data_error ?? 'Evaluation failed')} · {String(block.__source_time ?? '')}</p>
{/if}
{#if block.__data_status === 'loading' && !['metric', 'dashboard'].includes(type)}
  <div class="rich-data-placeholder" data-loading-type={type} role="status" aria-label="Loading data"
    style:--rich-loading-rows={Array.isArray(block.items) ? Math.max(1, block.items.length) : 1}>
    <span>Loading data…</span>
  </div>
{:else if block.__data_status === 'empty' && type === 'markdown'}
  <!-- Bound text with nothing to say for this selection renders nothing. -->
{:else if block.__data_status === 'unavailable' || block.__data_status === 'failed' || block.__data_status === 'empty'}
  <p role="status">{block.__data_status === 'empty' ? 'No data for this selection.' : block.__data_status === 'unavailable' ? 'Source unavailable.' : 'Data evaluation failed.'}</p>
{:else if analyticsComponent}
  {#await analyticsComponent}
    {#if type === 'metric'}<p role="status">Loading metric…</p>{/if}
  {:then component}
    <svelte:component this={component.default} {block} />
  {/await}
{:else if mediaComponent}
  {#await mediaComponent}
    <p role="status">Loading images…</p>
  {:then component}
    {#if type === 'gallery'}
      <svelte:component this={component.default} {block} {sources} {mediaUrlFor} blockView={RichBlockView} />
    {:else}
      <svelte:component this={component.default} {block} {mediaUrlFor} />
    {/if}
  {/await}
{:else if specialized}
  <svelte:component this={specialized} {block} {sources} {type} />
{:else if specializedLoad}
  {#await specializedLoad}
    <div class="rich-data-placeholder" data-loading-type={type} role="status" aria-label="Loading block">
      <span>Loading…</span>
    </div>
  {:then component}
    <svelte:component this={component} {block} {sources} {type} />
  {:catch}
    <p role="status" data-rich-block-error>This block could not be loaded. Reload the page to try again.</p>
  {/await}
{:else if type === 'hero'}
  <HeroBlock {block} {sources} {mediaUrlFor} />
{:else if type === 'section' || type === 'stack'}
  <SectionBlock {block} {sources} {type} {mediaUrlFor} />
{:else if type === 'section_header'}
  <SectionHeaderBlock {block} />
{:else if type === 'columns' || type === 'grid' || type === 'card_grid'}
  <GridBlock {block} {sources} {type} {mediaUrlFor} />
{:else if type === 'tabs' || type === 'accordion'}
  <DisclosureBlock {block} {sources} type={type} {mediaUrlFor} />
{:else if type === 'modal'}
  <ModalBlock {block} {sources} {mediaUrlFor} />
{:else if type === 'markdown'}
  <MarkdownBlock {block} />
{:else if type === 'raw_html'}
  <RawHtmlBlock {block} />
{:else if type === 'callout'}
  <CalloutBlock {block} />
{:else if type === 'card'}
  <CardBlock {block} {sources} {mediaUrlFor} />
{:else if type === 'actions'}
  {#await import('./blocks/ActionsBlock.svelte') then module}<svelte:component this={module.default} {block} />{/await}
{:else if type === 'action'}
  <CardBlock
    block={{ ...block, variant: typeof block.variant === 'string' ? block.variant : 'action' }}
    {sources}
    {mediaUrlFor}
    dataBlockType="action"
  />
{:else if type === 'dashboard' || type === 'status' || type === 'status_grid'}
  <DashboardBlock {block} {sources} type={type} {mediaUrlFor} />
{:else if type === 'kv' || type === 'key_value'}
  <KeyValueBlock {block} {type} />
{:else if type === 'timeline' || type === 'steps'}
  <TimelineBlock {block} {type} />
{:else if type === 'quote'}
  <QuoteBlock {block} />
{:else if type === 'divider'}
  <DividerBlock {block} {sources} {mediaUrlFor} />
{:else if type === 'figure'}
  <FigureBlock {block} {mediaUrlFor} />
{:else if type === 'video'}
  {#await import('./blocks/VideoBlock.svelte')}
    <div class="rich-data-placeholder" data-loading-type={type} role="status" aria-label="Loading video"><span>Loading video…</span></div>
  {:then module}
    <svelte:component this={module.default} {block} {mediaUrlFor} {viewer} />
  {:catch}
    <p role="status" data-rich-block-error>This block could not be loaded. Reload the page to try again.</p>
  {/await}
{:else if type === 'table' && tableValueFormat}
  {#await tableValueFormat}
    <div class="rich-data-placeholder" data-loading-type={type} role="status" aria-label="Loading table"
      style:--rich-loading-rows={Math.max(1, tableRows(block).length)}>
      <span>Loading table…</span>
    </div>
  {:then valueFormat}
    <TableBlock {block} {type} {valueFormat} />
  {:catch}
    <p role="status" data-rich-table-error>The table could not be loaded. Reload the page to try again.</p>
  {/await}
{:else if type === 'table'}
  <TableBlock {block} {type} />
{:else if type === 'chart'}
  <ChartBlock {block} {sources} {mediaUrlFor} />
{:else if type === 'mermaid'}
  <MermaidBlock {block} {sources} {mediaUrlFor} />
{:else if type === 'code'}
  <CodeBlock {block} />
{:else if type === 'link' || type === 'link_preview'}
  <LinkBlock {block} {type} />
{:else}
  <UnsupportedBlock {block} {type} />
{/if}
{/if}
