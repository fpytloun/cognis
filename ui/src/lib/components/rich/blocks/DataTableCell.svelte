<script lang="ts">
  import type { ColumnDef } from '../block-helpers';
  import { valueText } from '../block-helpers';
  import { richMediaDisplayUrl } from '$lib/rich-deliverable';
  import { DEFAULT_NUMBER_FORMAT, formatColumnValue, type ResolvedNumberFormat } from '$lib/rich-value-format';
  import Button from '../../ui/Button.svelte';
  import Badge from '../../ui/Badge.svelte';

  export let column: ColumnDef;
  export let value: unknown;
  export let truncate = false;
  export let formats: Record<string, Intl.NumberFormatOptions> | undefined = undefined;
  export let numberFormat: ResolvedNumberFormat = DEFAULT_NUMBER_FORMAT;
  export let openImage: (image: { url: string; alt: string }, event: MouseEvent) => void;
  $: image = column.format === 'image' && typeof value === 'string' && value
    ? column.images?.find(image => image.ref === value && typeof image.url === 'string' && image.url) : null;
  // Column unit/decimals win over the legacy `formats` Intl options.
  $: unitText = formatColumnValue(value, column, numberFormat);
  $: text = unitText ?? (typeof value === 'number' && formats?.[column.key]
    ? new Intl.NumberFormat(numberFormat.locale, formats[column.key]).format(value) : valueText(value));
</script>

{#if column.format === 'image'}
  {#if image}
    <Button class="table-image" variant="ghost" size="inline" aria-label={`Enlarge ${image.alt || column.label}`}
      onclick={event => openImage({ url: String(image.url), alt: String(image.alt || column.label) }, event)}>
      <img class="table-thumbnail" src={richMediaDisplayUrl(String(image.url), 160)}
        alt={String(image.alt || column.label)} loading="lazy" decoding="async" />
    </Button>
  {/if}
{:else if typeof value === 'boolean'}
  {#if column.format === 'flag' && value}
    <Badge><span role="img" aria-label={`${column.label}: yes`}>Review</span></Badge>
  {:else}
    <span role="img" aria-label={`${column.label}: ${value ? 'yes' : 'no'}`}>{value ? '✓' : '—'}</span>
  {/if}
{:else}
  <span class="cell-text" class:truncate title={text}>{text}</span>
{/if}

<style>
  .table-thumbnail { display: block; width: 1.5rem; height: 1.5rem; object-fit: contain; }
  .cell-text { display: block; }
  .cell-text.truncate { width: 0; min-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
