<script lang="ts">
  import '../rich-controls.css';
  import { fade } from 'svelte/transition';
  import type { RichBlock } from '$lib/rich-deliverable';
  import { blockTitle } from '$lib/rich-deliverable';
  import { columnFit, isLongText, tableRows, tableColumns, type ColumnFit } from '../block-helpers';
  import { freezesFirstColumn, tableScroll, type TableScrollState } from '../table-scroll';
  import Button from '../../ui/Button.svelte';
  import DataTableCell from './DataTableCell.svelte';
  import { ChevronRight, Play } from 'lucide-svelte';
  import LoaderCircle from 'lucide-svelte/icons/loader-circle';
  import { changedCell } from '../data-motion';
  import { ACTIVE_PENDING_PHASES, getActionsContext, type PendingAction, type RowAction, type TableRowAction } from '../actions';
  import { getLiveContext } from '../live-data';
  import { getRichViewerContext } from '../viewer-context';
  import { aggregateNumbers, FOOTER_LABELS, formatFooterAggregate, resolveNumberFormat, type FooterAggregate } from '$lib/rich-value-format';
  import { LIGHTBOX_LOAD_ERROR, lightboxOwner, type LightboxImage } from '../lightbox';
  const openLightbox = lightboxOwner();
  export let block: RichBlock;
  const actionsContext = getActionsContext();
  const actionState = actionsContext?.state;
  const liveContext = getLiveContext();
  const viewer = getRichViewerContext();
  let page = 0, sortKey = '', direction = 1;
  let previewError = '';
  let width = 1024;
  let overflowLeft = false, overflowRight = false;
  // Widths of the first column and the pinned actions column, to keep scroll hints beside them.
  let firstWidth = 0, pinnedWidth = 0;
  let expanded = new Set<string>();
  // Row id -> keys of shown cells whose text is clipped by an ellipsis right now.
  let truncated = new Map<string, string[]>();
  function reportTruncation(rowId: string, key: string, clipped: boolean) {
    const current = truncated.get(rowId) ?? [];
    if (current.includes(key) === clipped) return;
    const keys = clipped ? [...current, key] : current.filter(item => item !== key);
    const next = new Map(truncated);
    if (keys.length) next.set(rowId, keys); else next.delete(rowId);
    truncated = next;
  }
  // A declared max_width clips every longer value; a detected free-text column clips only its long values.
  function clips(fit: ColumnFit | undefined, value: unknown): boolean {
    return fit?.mode === 'long' && (fit.maxWidth !== null || isLongText(value));
  }
  type Probe = { rowId: string; key: string; value: unknown; layout: string };
  function probeTruncation(node: HTMLElement, params: Probe) {
    let current = params;
    let frame = 0;
    const check = () => {
      const text = node.querySelector<HTMLElement>('.cell-text.truncate');
      reportTruncation(current.rowId, current.key, !!text && text.scrollWidth > text.clientWidth + 1);
    };
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(check);
    observer?.observe(node);
    check();
    return {
      // Params are a fresh object on every render. Clearing and re-setting the same cell
      // re-renders the rows, which updates again without end; the same cell only re-measures
      // its new content after the frame, which writes nothing when its clipping is unchanged.
      update(next: Probe) {
        const moved = next.rowId !== current.rowId || next.key !== current.key;
        if (moved) reportTruncation(current.rowId, current.key, false);
        else if (next.value === current.value && next.layout === current.layout) return;
        current = next;
        cancelAnimationFrame(frame);
        frame = requestAnimationFrame(check);
      },
      destroy() { cancelAnimationFrame(frame); observer?.disconnect(); reportTruncation(current.rowId, current.key, false); },
    };
  }
  let scrollState: TableScrollState = { width: 1024, overflowLeft: false, overflowRight: false, firstWidth: 0, pinnedWidth: 0 };
  function onScroll(state: TableScrollState) {
    scrollState = state;
    ({ width, overflowLeft, overflowRight, firstWidth, pinnedWidth } = state);
  }
  // Every rendered image cell of this table, in reading order, so the viewer pages through them.
  function tableImages(): LightboxImage[] {
    const images: LightboxImage[] = [];
    for (const row of visible) {
      for (const column of shownColumns) {
        if (column.format !== 'image') continue;
        const image = column.images?.find(item => item.ref === row[column.key] && typeof item.url === 'string' && item.url);
        if (image && !images.some(item => item.src === image.url)) {
          images.push({ src: String(image.url), alt: String(image.alt || column.label), caption: String(image.alt || column.label) });
        }
      }
    }
    return images;
  }
  async function openImage(image: { url: string; alt: string }, event: MouseEvent) {
    const trigger = event.currentTarget as HTMLElement;
    previewError = '';
    const images = tableImages();
    const index = Math.max(0, images.findIndex(item => item.src === image.url));
    try {
      await openLightbox(images.length ? images : [{ src: image.url, alt: image.alt }], index, { label: image.alt, returnFocus: trigger });
    } catch {
      previewError = LIGHTBOX_LOAD_ERROR;
    }
  }
  $: rows = tableRows(block);
  $: columns = tableColumns(block, rows);
  $: prioritized = columns.some(column => column.priority !== undefined);
  $: shownColumns = columns.filter(column => prioritized
    ? (column.priority ?? 3) <= (width < 640 ? 1 : 2)
    : true);
  $: hiddenColumns = columns.filter(column => !shownColumns.includes(column));
  $: fits = new Map(shownColumns.map(column => [column.key, columnFit(column, rows)]));
  $: stickyHeader = block.sticky_header !== false;
  $: frozen = freezesFirstColumn(block.freeze_first_column, scrollState);
  // An expanded row shows the whole record, the same on every viewport: the declared
  // detail columns in their order, or every column except images.
  $: detailKeys = Array.isArray(block.detail_columns) ? block.detail_columns.filter((key): key is string => typeof key === 'string') : null;
  $: details = detailKeys
    ? detailKeys.flatMap(key => columns.filter(column => column.key === key))
    : columns.filter(column => column.format !== 'image');
  $: canExpand = details.length > 0 && (hiddenColumns.length > 0 || truncated.size > 0 || detailKeys !== null);
  $: formats = block.formats as Record<string, Intl.NumberFormatOptions> | undefined;
  $: numberFormat = resolveNumberFormat(viewer?.numberFormat(), block.number_format);
  // Footers aggregate every filtered row across pages, numeric cells only.
  $: hasFooter = shownColumns.some(column => column.footer);
  $: footerCells = hasFooter
    ? shownColumns.map(column => column.footer ? footerText(rows.map(row => row[column.key]), column.footer, column) : '')
    : [];
  // A column formatted only through the legacy `formats` options formats its footer the same way.
  function footerText(values: unknown[], aggregate: FooterAggregate, column: typeof shownColumns[number]): string {
    const legacy = formats?.[column.key];
    if (!legacy || aggregate === 'count' || column.unit !== undefined || column.decimals !== undefined) {
      return formatFooterAggregate(values, aggregate, column, numberFormat);
    }
    const total = aggregateNumbers(values, aggregate);
    return total === null ? '' : `${FOOTER_LABELS[aggregate]}: ${new Intl.NumberFormat(numberFormat.locale, legacy).format(total)}`;
  }
  $: rowAction = block.row_action as RowAction | undefined;
  // A submitted row action shows its values at once, as pending, until the saved data arrives.
  $: pendingByRow = new Map(rowAction ? ($actionState?.pending ?? [])
    .filter(item => item.action === rowAction!.run && Object.hasOwn(item.fixed, rowAction!.input))
    .map(item => [String(item.fixed[rowAction!.input]), item] as const) : []);
  function overlay(row: Record<string, unknown>, item: PendingAction | undefined) {
    if (!item || !ACTIVE_PENDING_PHASES.includes(item.phase)) return row;
    return { ...row, ...Object.fromEntries(Object.entries(item.inputs).filter(([key]) => columns.some(column => column.key === key))) };
  }
  $: rowActions = (block.row_actions ?? []) as TableRowAction[];
  $: actionColumn = Boolean((rowAction || rowActions.length) && $actionState?.interactive);
  $: sorted = [...rows].sort((a, b) => {
    if (!sortKey) return 0;
    const left = a[sortKey], right = b[sortKey];
    return direction * (typeof left === 'number' && typeof right === 'number'
      ? left - right : String(left ?? '').localeCompare(String(right ?? '')));
  });
  $: pageSize = Math.min(200, Math.max(10, Number(block.page_size) || 50));
  $: page = Math.min(page, Math.max(0, Math.ceil(rows.length / pageSize) - 1));
  $: visible = sorted.slice(page * pageSize, (page + 1) * pageSize);
</script>
<section class="rich-data-table" data-rich-block-type="data_table">
  {#if blockTitle(block)}<h4>{blockTitle(block)}</h4>{/if}
  <div class="scroll-frame" class:overflow-left={overflowLeft} class:overflow-right={overflowRight}
    style:--rich-frozen-width={frozen ? `${firstWidth}px` : null} style:--rich-pinned-width={actionColumn ? `${pinnedWidth}px` : null}>
  <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users must be able to scroll the table.) -->
  <div class="scroll" use:tableScroll={onScroll} tabindex="0" role="region" aria-label={`${blockTitle(block) || 'Data table'} columns`}>
    <table class:prioritized class:static-header={!stickyHeader}>
      <colgroup>
        {#each shownColumns as column (column.key)}<col class:image-column={column.format === 'image'} class:compact-column={fits.get(column.key)?.mode !== 'long'} />{/each}
        {#if actionColumn}<col class="action-column" />{/if}
      </colgroup>
      <thead><tr>
      {#each shownColumns as column, columnIndex (column.key)}
        <th class:leading-header={columnIndex === 0 && canExpand} class:frozen={columnIndex === 0 && frozen} aria-sort={sortKey === column.key ? direction > 0 ? 'ascending' : 'descending' : 'none'}>
          <Button class="table-sort" variant="link" size="inline" onclick={() => {
            direction = sortKey === column.key ? -direction : 1; sortKey = column.key;
          }}>{column.label}</Button>
        </th>
      {/each}{#if actionColumn}<th class="row-action-cell"><span class="sr-only">Actions</span><Play size={16} aria-hidden="true" /></th>{/if}</tr></thead>
      <tbody>{#each visible as row, index (String(row[String(block.row_key)] ?? page * pageSize + index))}
        {@const rowId = String(row[String(block.row_key)] ?? page * pageSize + index)}
        {@const pending = pendingByRow.get(rowId)}
        {@const shown = overlay(row, pending)}
        <tr class:striped={index % 2 === 1} class:row-pending={pending && ACTIVE_PENDING_PHASES.includes(pending.phase)} aria-busy={pending && ACTIVE_PENDING_PHASES.includes(pending.phase) ? 'true' : undefined} in:fade={{ duration: typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 200 }}>
          {#each shownColumns as column, columnIndex (column.key)}
            {@const fit = fits.get(column.key)}
            <td class:long-cell={fit?.mode === 'long'} class:wrap-cell={fit?.mode === 'wrap'} class:frozen={columnIndex === 0 && frozen}
              style:--cell-max={fit?.maxWidth ? `${fit.maxWidth}ch` : null} use:changedCell={shown[column.key]}
              use:probeTruncation={{ rowId, key: column.key, value: shown[column.key], layout: `${fit?.mode}:${fit?.maxWidth}` }}>
            <div class:leading-cell={columnIndex === 0 && canExpand}>
              {#if columnIndex === 0 && canExpand}
              <span class="detail-toggle">
              <Button variant="ghost" size="icon" aria-label={`Details · ${rowId}`} aria-expanded={expanded.has(rowId)}
                onclick={() => { const next = new Set(expanded); if (!next.delete(rowId)) next.add(rowId); expanded = next; }}>
                <ChevronRight size={16} />
              </Button>
              </span>
              {/if}
              <DataTableCell {column} value={shown[column.key]} {formats} {numberFormat} {openImage} truncate={clips(fit, shown[column.key])}
                linkValue={column.link ? shown[column.link.value] : undefined} />
            </div>
            {#if columnIndex === 0 && pending && pending.phase !== 'failed'}
              <span class="row-state" role="status">
                {#if pending.phase === 'saved'}{pending.done}{:else}<LoaderCircle class="animate-spin motion-reduce:animate-none" size={12} aria-hidden="true" />{pending.verb}{/if}
              </span>
            {/if}
            </td>
          {/each}
          {#if actionColumn}
            <td class="row-action-cell">{#await import('../RowActionsCell.svelte') then cell}<cell.default row={shown} rowKey={String(block.row_key)} {rowAction} {rowActions} iconOnly />{/await}</td>
          {/if}
        </tr>
        {#if pending?.phase === 'failed'}
          <tr class="detail-row"><td colspan={shownColumns.length + (actionColumn ? 1 : 0)}>
            <span class="row-state failed" role="alert">
              <span>Not saved · {pending.error}</span>
              {#if liveContext?.refresh}<Button variant="link" size="inline" onclick={() => liveContext?.refresh?.()}>Refresh</Button>{/if}
              <Button variant="link" size="inline" onclick={() => actionsContext?.runtime?.discard(pending.id)}>Dismiss</Button>
            </span>
          </td></tr>
        {/if}
        {#if expanded.has(rowId) && canExpand}
          <tr class="detail-row"><td colspan={shownColumns.length + (actionColumn ? 1 : 0)}>
            <dl aria-label={`Details · ${rowId}`} style:max-width={`${Math.max(0, width - 24)}px`}>
              {#each details as column (column.key)}
                <div><dt>{column.label}</dt><dd><DataTableCell {column} value={shown[column.key]} {formats} {numberFormat} {openImage}
                  linkValue={column.link ? shown[column.link.value] : undefined} /></dd></div>
              {/each}
            </dl>
          </td></tr>
        {/if}
      {/each}</tbody>
      {#if hasFooter}
        <tfoot><tr>
          {#each shownColumns as column, columnIndex (column.key)}
            <td data-footer={column.footer} class:frozen={columnIndex === 0 && frozen}>{footerCells[columnIndex] || (columnIndex === 0 ? 'Total' : '')}</td>
          {/each}{#if actionColumn}<td class="row-action-cell"></td>{/if}
        </tr></tfoot>
      {/if}
    </table>
  </div>
  </div>
  {#if rows.length > pageSize}
  <nav aria-label="Table pages">
    <Button variant="secondary" size="sm" disabled={page === 0} onclick={() => page -= 1}>Previous</Button>
    <span>{page + 1} / {Math.max(1, Math.ceil(rows.length / pageSize))} · {rows.length} rows</span>
    <Button variant="secondary" size="sm" disabled={(page + 1) * pageSize >= rows.length} onclick={() => page += 1}>Next</Button>
  </nav>
  {/if}
</section>
{#if previewError}<p role="status">{previewError}</p>{/if}
<style>
  .rich-data-table { min-width: 0; max-width: 100%; }
  .scroll-frame { position: relative; }
  .scroll-frame::before, .scroll-frame::after { content: ''; position: absolute; top: 0; bottom: 0; width: 1rem; pointer-events: none; z-index: 2; opacity: 0; }
  /* The scroll hint fades the content into the table's own surface. Fading from the muted text colour drew a bright
     vertical bar across the header and every row, beside the pinned actions column. */
  .scroll-frame::before { left: var(--rich-frozen-width, 0px); background: linear-gradient(to right, var(--rich-surface-solid), transparent); }
  .scroll-frame::after { right: var(--rich-pinned-width, 0px); background: linear-gradient(to left, var(--rich-surface-solid), transparent); }
  .overflow-left::before, .overflow-right::after { opacity: .6; }
  .scroll { overflow: auto; min-width: 0; max-width: 100%; max-height: 36rem; }
  table { width: 100%; min-width: 36rem; table-layout: auto; border-collapse: collapse; font-variant-numeric: tabular-nums; }
  table.prioritized { min-width: 0; }
  col.compact-column { width: 1%; }
  col.action-column { width: 1%; min-width: 3.5rem; }
  th { position: sticky; top: 0; z-index: 1; background: var(--rich-surface-solid); text-align: start; }
  .static-header th { top: auto; }
  /* Short values and headers keep one line at full width; the table scrolls instead. */
  th, td { padding: .65rem; border-bottom: 1px solid var(--rich-border); white-space: nowrap; vertical-align: middle; }
  .leading-cell { display: flex; align-items: center; gap: .25rem; min-width: max-content; }
  .leading-cell :global(.table-image) { flex-shrink: 0; }
  .detail-toggle { flex: 0 0 auto; }
  .leading-header :global(.table-sort) { margin-inline-start: 1.75rem; }
  /* Free text may narrow to a readable minimum (clipped, whole in the row details) or wrap. */
  .long-cell, .wrap-cell { --cell-min: min(16ch, var(--cell-max, 16ch)); }
  :is(.long-cell, .wrap-cell) > div:not(.leading-cell) { min-width: var(--cell-min); max-width: var(--cell-max, none); }
  .long-cell .leading-cell :global(.cell-text.truncate) { flex: 1; min-width: var(--cell-min); max-width: var(--cell-max, none); }
  /* Wrapped text is as wide as its longest line, up to the column's maximum. */
  .wrap-cell { white-space: normal; }
  .wrap-cell > div:not(.leading-cell), .wrap-cell .leading-cell :global(.cell-text) {
    width: max-content; min-width: 0; max-width: min(var(--cell-max), 75vw);
  }
  .frozen { position: sticky; left: 0; z-index: 1; background: var(--rich-table-row-bg, var(--rich-surface-solid)); }
  th.frozen { z-index: 3; background: var(--rich-surface-solid); }
  tfoot td.frozen { z-index: 2; }
  .overflow-left .frozen { box-shadow: inset -1px 0 var(--rich-border); }
  .overflow-right :global(.row-action-cell) { box-shadow: inset 1px 0 var(--rich-border); }
  tbody tr:not(.detail-row) { height: 57px; }
  tfoot td { position: sticky; bottom: 0; z-index: 1; background: var(--rich-surface-solid); border-top: 2px solid var(--rich-border); border-bottom: 0; font-weight: 700; }
  .detail-row td { white-space: normal; }
  tr.row-pending td { background: color-mix(in srgb, var(--rich-accent) 8%, transparent); }
  tr.row-pending td.frozen { background: color-mix(in srgb, var(--rich-accent) 8%, var(--rich-table-row-bg, var(--rich-surface-solid))); }
  .row-state { display: flex; align-items: center; gap: .25rem; font-size: .75rem; color: var(--rich-muted); }
  .row-state.failed { position: sticky; left: 0; flex-wrap: wrap; align-items: baseline; gap: .25rem .75rem; max-width: 100%; white-space: normal; color: var(--rich-tone-danger-fg); }
  dl { position: sticky; left: 0; margin: 0; display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr)); gap: 1rem; }
  dl div, dd { min-width: 0; }
  dt { color: var(--rich-muted); font-size: .75rem; }
  dd { margin: .25rem 0 0; overflow-wrap: anywhere; }
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; }
  @media (pointer: coarse) {
    .leading-header :global(.table-sort) { margin-inline-start: 2.5rem; }
  }
  @media (max-width: 639px) {
    th, td { padding: .5rem; }
    tbody tr:not(.detail-row) { height: 69px; }
  }
  nav { display: flex; align-items: center; flex-wrap: wrap; justify-content: space-between; gap: .75rem; padding-top: .75rem; font-size: .8rem; }
</style>
