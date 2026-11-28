<script lang="ts">
  import { fade } from 'svelte/transition';
  import { changedCell } from '../data-motion';
  import { renderInlineMarkdown, renderInlineMarkdownNoLinks, stripMarkdown } from '$lib/markdown';
  import { blockText, blockTitle, type RichBlock } from '$lib/rich-deliverable';
  import { asTypedCell, blockSpan, blockSurface, columnFit, isLongText, tableColumns, tableRows, tableRangeGrid, valueText, WRAP_WIDTH, type TypedTableCell } from '../block-helpers';
  import { freezesFirstColumn, tableScroll, type TableScrollState } from '../table-scroll';
  import { sortMatrixRows, type MatrixSort, type SortDirection } from '../evidence-helpers';
  import RichProgressBar from '../RichProgressBar.svelte';
  import { richRenderedField, richRenderedTable, tableSource } from '$lib/feedback/annotations/rich';
  import { getFeedbackSurface } from '$lib/feedback/context';
  import { getActionsContext, type RowAction, type TableRowAction } from '../actions';
  import { getRichViewerContext } from '../viewer-context';
  import type * as RichValueFormat from '$lib/rich-value-format';

  // The value formatter and its unit catalog stay off the chat's critical path: the viewer
  // loads them and passes them in only for tables whose columns declare a unit, decimals or
  // a footer (tableNeedsValueFormat). Without them no cell is formatted and no footer shown.
  let { block, type = 'table', valueFormat }: { block: RichBlock; type?: string; valueFormat?: typeof RichValueFormat } = $props();
  const feedbackSurface = getFeedbackSurface();
  const actionState = getActionsContext()?.state;
  const viewer = getRichViewerContext();
  const elementMode = $derived(feedbackSurface?.binding?.mode === 'comment' && feedbackSurface.binding.tool === 'element');

  let sort = $state<MatrixSort | null>(null);

  const rows = $derived(tableRows(block));
  const columns = $derived(tableColumns(block, rows));
  const rowAction = $derived(block.row_action as RowAction | undefined);
  const rowActions = $derived((block.row_actions ?? []) as TableRowAction[]);
  const actionColumn = $derived(Boolean((rowAction || rowActions.length) && $actionState?.interactive));
  const rangeGrid = $derived(tableRangeGrid(block, rows, columns));
  const sortedRows = $derived(sortMatrixRows(rows, sort));
  const surface = $derived(blockSurface(block));
  const span = $derived(blockSpan(block));
  const numberFormat = $derived(valueFormat?.resolveNumberFormat(viewer?.numberFormat(), block.number_format));
  const hasFooter = $derived(Boolean(valueFormat) && columns.some(col => col.footer));
  const footerCells = $derived(valueFormat && hasFooter
    ? columns.map(col => col.footer ? valueFormat.formatFooterAggregate(rows.map(row => row[col.key]), col.footer, col, numberFormat) : '')
    : []);

  // Short values keep one line at full width and the table scrolls sideways; free text wraps
  // within a readable width (a plain table has no row details to hold clipped text).
  const fits = $derived(new Map(columns.map(col => [col.key, columnFit(col, rows)])));
  let scrollState = $state<TableScrollState>({ width: 1024, overflowLeft: false, overflowRight: false, firstWidth: 0, pinnedWidth: 0 });
  const frozen = $derived(freezesFirstColumn(block.freeze_first_column, scrollState));
  // A document table grows with its content; a sticky header needs its own vertical scroll.
  const stickyHeader = $derived(block.sticky_header === true);

  // Width a wrapping cell may take, or null for a value that keeps one line at full width.
  // A declared max_width or `wrap: true` wraps every text value; a detected free-text column
  // only its long ones. Numbers never wrap, so they keep their full width.
  function cellMax(key: string, value: unknown): string | null {
    const fit = fits.get(key);
    if (!fit || fit.mode === 'fit') return null;
    if (typeof value === 'number' || asTypedCell(value)?.type === 'number') return null;
    if (fit.mode === 'long' && fit.maxWidth === null && !isLongText(value)) return null;
    return `${fit.maxWidth ?? WRAP_WIDTH}ch`;
  }

  function formattedCell(value: unknown, col: (typeof columns)[number]): string | null {
    return valueFormat?.formatColumnValue(value, col, numberFormat) ?? null;
  }
  const numberedRows = $derived(columns.length === 3 && rows.length > 0
    && rows.every(row => /^\d+$/.test(String(row[columns[0].key] ?? ''))));

  function sortBy(key: string) {
    const direction: SortDirection = sort?.key === key && sort.direction === 'asc' ? 'desc' : 'asc';
    sort = { key, direction };
  }

  function ariaSort(key: string): 'ascending' | 'descending' | 'none' {
    if (sort?.key !== key) return 'none';
    return sort.direction === 'asc' ? 'ascending' : 'descending';
  }

  function cellAlign(colAlign: string | undefined, cell: TypedTableCell | null): 'start' | 'center' | 'end' | '' {
    if (cell?.align) return cell.align;
    if (colAlign === 'right') return 'end';
    if (colAlign === 'left') return 'start';
    if (colAlign === 'center') return 'center';
    return '';
  }

  function progressLabel(cell: TypedTableCell): string {
    if (cell.label) return cell.label;
    const max = Number.isFinite(cell.max) ? cell.max : 100;
    return `${valueText(cell.value)} / ${max}`;
  }
  function provenance(row: Record<string, unknown>, key: string) {
    const source = tableSource(row), path = source?.cells[key] ?? [];
    const value = row[key], cell = asTypedCell(value);
    const text = typeof value === 'string' ? path : cell && typeof cell.label === 'string' ? [...path, 'label']
      : cell && typeof cell.value === 'string' ? [...path, 'value'] : null;
    return { cell: path, row: source?.row ?? [], text };
  }
</script>

<section class="rich-table-card" data-rich-block-type={type} data-rich-surface={surface} style:grid-column={span ? `span ${span}` : undefined}>
  {#if blockTitle(block)}<h4>{@html renderInlineMarkdown(blockTitle(block))}</h4>{/if}
  {#if blockText(block, 'description')}<p>{@html renderInlineMarkdown(blockText(block, 'description'))}</p>{/if}
  <div class="rich-table-wrap" class:rich-table-scroll={stickyHeader} class:overflow-left={scrollState.overflowLeft}
    class:overflow-right={scrollState.overflowRight} use:tableScroll={state => { scrollState = state; }}>
    <table use:richRenderedTable={rangeGrid} class:rich-table-numbered={numberedRows} role={elementMode ? 'grid' : undefined}>
      {#if blockText(block, 'caption') || block.__table_number}
        <caption>{#if block.__table_number}<strong>Table {String(block.__table_number)}. </strong>{/if}{@html renderInlineMarkdown(blockText(block, 'caption'))}</caption>
      {/if}
      <thead>
        <tr>
          {#each columns as col}
            <th class="rich-fit" class:align-right={col.align === 'right'}
              class:rich-frozen={frozen && col === columns[0]} aria-sort={ariaSort(col.key)}>
              <button type="button" class="rich-table-sort-button" onclick={() => sortBy(col.key)} aria-label={`Sort by ${stripMarkdown(col.label)}`}>
                <span>{@html renderInlineMarkdownNoLinks(col.label)}</span>
                {#if sort?.key === col.key}<span aria-hidden="true">{sort.direction === 'asc' ? '↑' : '↓'}</span>{/if}
              </button>
            </th>
          {/each}
          {#if actionColumn}<th class="row-action-cell">Actions</th>{/if}
        </tr>
      </thead>
      <tbody>
        {#each sortedRows as row, index (String(row[String(block.row_key)] ?? index))}
          <tr in:fade={{ duration: typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 200 }}>
            {#each columns as col, columnIndex}
              {@const cell = asTypedCell(row[col.key])}
              {@const align = cellAlign(col.align, cell)}
              <td
                use:changedCell={row[col.key]}
                role={elementMode ? 'gridcell' : undefined} tabindex={elementMode ? 0 : undefined}
                use:richRenderedField={{ ...provenance(row, col.key), column: columnIndex }}
                data-label={stripMarkdown(col.label)}
                data-cell-type={cell?.type}
                class:align-right={col.align === 'right'}
                class:align-start={align === 'start'}
                class:align-center={align === 'center'}
                class:align-end={align === 'end'}
                class:rich-fit={!cellMax(col.key, row[col.key])}
                class:rich-frozen={frozen && columnIndex === 0}
              >
                {#if cellMax(col.key, row[col.key])}
                  <div class="rich-table-long" style:--cell-max={cellMax(col.key, row[col.key])}>{@render cellContent(row, col, cell)}</div>
                {:else}
                  {@render cellContent(row, col, cell)}
                {/if}
              </td>
            {/each}
            {#if actionColumn}
              <td class="row-action-cell">{#await import('../RowActionsCell.svelte') then cell}<cell.default {row} rowKey={String(block.row_key)} {rowAction} {rowActions} />{/await}</td>
            {/if}
          </tr>
        {/each}
      </tbody>
      {#if hasFooter}
        <tfoot>
          <tr>
            {#each columns as col, columnIndex}
              <td class="rich-fit" class:align-right={col.align === 'right'} class:rich-frozen={frozen && columnIndex === 0}
                data-label={stripMarkdown(col.label)} data-footer={col.footer}>{footerCells[columnIndex] || (columnIndex === 0 ? 'Total' : '')}</td>
            {/each}
            {#if actionColumn}<td class="row-action-cell"></td>{/if}
          </tr>
        </tfoot>
      {/if}
    </table>
  </div>
</section>

{#snippet cellContent(row: Record<string, unknown>, col: (typeof columns)[number], cell: TypedTableCell | null)}
                {#if !cell && formattedCell(row[col.key], col) !== null}
                  <span class="rich-table-number">{formattedCell(row[col.key], col)}</span>
                {:else if !cell}
                  {@html renderInlineMarkdown(valueText(row[col.key]))}
                {:else if cell.type === 'badge'}
                  <span class="rich-table-badge tone-{cell.tone ?? 'neutral'}">{@html renderInlineMarkdownNoLinks(cell.label ?? valueText(cell.value))}</span>
                {:else if cell.type === 'progress'}
                  <RichProgressBar value={cell.value} max={cell.max} label={progressLabel(cell)} tone={cell.tone ?? 'neutral'} />
                {:else if cell.type === 'code'}
                  <code class="rich-table-code">{valueText(cell.value)}</code>
                {:else}
                  <span class="rich-table-cell-text emphasis-{cell.emphasis ?? 'normal'}">{@html renderInlineMarkdown(cell.label ?? valueText(cell.value))}</span>
                {/if}
{/snippet}
