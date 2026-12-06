import { blockType, type RichBlock } from '$lib/rich-deliverable';
import { richIdentity, tableSource, withTableSource, type RichTableGrid } from '$lib/feedback/annotations/rich';
import { isFooterAggregate, type FooterAggregate } from '$lib/rich-value-footers';

export type ColumnDef = {
  key: string;
  label: string;
  align?: string;
  format?: string;
  priority?: number;
  images?: Record<string, unknown>[];
  /** Unit ID, custom notation or free-text suffix for numeric cells. */
  unit?: string;
  decimals?: number;
  footer?: FooterAggregate;
  /** true wraps text over lines, false never wraps or clips; omitted decides from the content. */
  wrap?: boolean;
  /** Widest the column grows, in characters. */
  max_width?: number;
  /** A click on the cell sets this text param to the row's `value` column (opens a person). */
  link?: { param: string; value: string };
};

export function objectList(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value)
    ? value.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object' && !Array.isArray(item))
    : [];
}

export function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.map((item) => String(item)).filter(Boolean) : [];
}

export function sourceRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

/** Range eligibility consumes the existing normalization and its authored provenance. */
export function tableRangeGrid(block: RichBlock, rows: Record<string, unknown>[], columns: ColumnDef[]): RichTableGrid {
  const grid: RichTableGrid = { identity: richIdentity(block), columns: columns.map(col => col.key), rows: new Map(), error: null };
  const raw = block.rows ?? block.data;
  if (!grid.identity || !['table', 'comparison_matrix', 'decision_matrix'].includes(blockType(block)))
    grid.error = 'This derived table has no exact authored grid. Select its source text instead.';
  else if (!Array.isArray(raw) || !raw.length || raw.length > 1000 || !columns.length || columns.length > 128)
    grid.error = 'Table ranges support up to 1,000 authored rows and 128 columns.';
  else if (new Set(grid.columns).size !== columns.length || Array.isArray(block.columns) && block.columns.some(col => {
    const key = typeof col === 'string' ? col : col && typeof col === 'object' ? (col as Record<string, unknown>).key ?? (col as Record<string, unknown>).id ?? (col as Record<string, unknown>).label : null;
    return typeof key !== 'string' || !key;
  })) grid.error = 'Column identities are ambiguous. Select source text instead.';
  if (!grid.error && Array.isArray(raw)) for (const row of rows) {
    const source = tableSource(row), ordinal = Number(source?.row[1]);
    if (!source || !Number.isInteger(ordinal) || ordinal < 0 || ordinal >= 1000 || grid.rows.has(ordinal)) {
      grid.error = 'Row membership cannot be proven. Select source text instead.'; break;
    }
    const authored = raw[ordinal] as unknown;
    const values = Array.isArray(authored) ? authored : authored && typeof authored === 'object' && 'values' in authored && Array.isArray(authored.values) ? authored.values : null;
    if (values) {
      const keys = values.map((_: unknown, index: number) => columns[index]?.key ?? String(index));
      if (new Set(keys).size !== keys.length) { grid.error = 'Cell membership is ambiguous. Select source text instead.'; break; }
    }
    grid.rows.set(ordinal, source.cells);
  }
  return grid;
}

export function humanize(value: string): string {
  // Unicode-aware: an ASCII word boundary sits inside "Káva" and would capitalise its "v".
  return value.replace(/[_-]/g, ' ').replace(/(?<![\p{L}\p{M}\p{N}_])\p{L}/gu, (char) => char.toUpperCase());
}

export function valueText(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return JSON.stringify(value);
}

export function deltaText(value: unknown): string {
  return typeof value === 'number'
    ? new Intl.NumberFormat(undefined, { signDisplay: 'exceptZero', maximumFractionDigits: 2 }).format(value)
    : valueText(value).replace(/^(\d)/, '+$1');
}

export function tableRows(block: RichBlock): Record<string, unknown>[] {
  const rows = block.rows ?? block.data;
  if (!Array.isArray(rows)) return [];
  const columns = tableColumns(block, []);
  const sourceKey = block.rows !== undefined && block.rows !== null ? 'rows' : 'data';
  return rows.flatMap((row, ordinal): Record<string, unknown>[] => {
    const path = [sourceKey, String(ordinal)];
    if (Array.isArray(row)) {
      return [withTableSource(Object.fromEntries(row.map((cell, index) => [columns[index]?.key ?? String(index), cell])),
        { row: path, cells: Object.fromEntries(row.map((_cell, index) => [columns[index]?.key ?? String(index), [...path, String(index)]])) })];
    }
    if (!row || typeof row !== 'object') return [];
    const record = row as Record<string, unknown>;
    const values = Array.isArray(record.values)
      ? Object.fromEntries(record.values.map((cell, index) => [columns[index]?.key ?? String(index), cell]))
      : {};
    return [withTableSource({ ...values, ...record }, { row: path, cells: {
      ...Object.fromEntries((Array.isArray(record.values) ? record.values : []).map((_, index) => [columns[index]?.key ?? String(index), [...path, 'values', String(index)]])),
      ...Object.fromEntries(Object.keys(record).map(key => [key, [...path, key]])),
    } })];
  });
}

export function tableColumns(block: RichBlock, currentRows: Record<string, unknown>[]): ColumnDef[] {
  const value = block.columns;
  if (Array.isArray(value)) {
    return value
      .map((col): ColumnDef => {
        if (typeof col === 'string') return { key: col, label: humanize(col) };
        const record = sourceRecord(col);
        const key = String(record.key ?? record.id ?? record.label ?? '');
        return {
          key,
          label: String(record.label ?? record.title ?? humanize(key)),
          align: String(record.align ?? ''),
          format: typeof record.format === 'string' ? record.format : undefined,
          priority: typeof record.priority === 'number' ? record.priority : undefined,
          images: objectList(record.images),
          unit: typeof record.unit === 'string' && record.unit.trim() ? record.unit : undefined,
          decimals: typeof record.decimals === 'number' ? record.decimals : undefined,
          footer: isFooterAggregate(record.footer) ? record.footer : undefined,
          wrap: typeof record.wrap === 'boolean' ? record.wrap : undefined,
          max_width: typeof record.max_width === 'number' ? record.max_width : undefined,
          link: record.link && typeof record.link === 'object' && typeof (record.link as Record<string, unknown>).param === 'string'
            && typeof (record.link as Record<string, unknown>).value === 'string'
            ? record.link as { param: string; value: string } : undefined,
        };
      })
      .filter((col) => col.key);
  }
  return currentRows[0] ? Object.keys(currentRows[0]).map((key) => ({ key, label: humanize(key) })) : [];
}

/** Text of this many characters with a space in it reads as free text, not a short value. */
export const LONG_TEXT_LENGTH = 40;
/** Default widest line of a wrapping column, in characters. */
export const WRAP_WIDTH = 40;

/**
 * How a column sizes. `fit` keeps every value on one line at its full width (the table
 * grows and scrolls instead). `long` is free text that the table may narrow; `wrap` is
 * text that wraps over lines. `maxWidth` is the widest the column grows, in characters.
 */
export type ColumnFit = { mode: 'fit' | 'long' | 'wrap'; maxWidth: number | null };

/** Whether a cell value reads as free text that a `long` column may clip or wrap. */
export function isLongText(value: unknown): boolean {
  const cell = asTypedCell(value);
  const text = valueText(cell ? cell.label ?? cell.value : value);
  return text.length >= LONG_TEXT_LENGTH && /\s/.test(text);
}

/**
 * `wrap: false` wins over `max_width`. In a `long` column only the long values narrow;
 * its short values still keep one line at full width.
 */
export function columnFit(column: ColumnDef, rows: Record<string, unknown>[]): ColumnFit {
  const maxWidth = column.max_width ?? null;
  if (column.wrap === true) return { mode: 'wrap', maxWidth: maxWidth ?? WRAP_WIDTH };
  if (column.wrap === false || column.format === 'image') return { mode: 'fit', maxWidth: null };
  if (maxWidth !== null) return { mode: 'long', maxWidth };
  return { mode: rows.some(row => isLongText(row[column.key])) ? 'long' : 'fit', maxWidth: null };
}

/** Whether a table declares column units, decimals or footers, which need the value formatter. */
export function tableNeedsValueFormat(block: RichBlock): boolean {
  return tableColumns(block, []).some((col) => col.unit !== undefined || col.decimals !== undefined || col.footer !== undefined);
}

export function blockTone(block: RichBlock): string {
  return String(block.tone ?? block.variant ?? 'neutral');
}

const SURFACE_VALUES = new Set(['plain', 'subtle', 'outlined', 'raised', 'accent']);

/**
 * Generic block `surface`. Returns `undefined` when the author did not set
 * one so every existing block keeps its current default appearance
 * unchanged -- the CSS only overrides look for an explicitly authored,
 * recognized value (see `[data-rich-surface]` rules in rich-blocks.css).
 */
export function blockSurface(block: RichBlock): string | undefined {
  const value = String(block.surface ?? '');
  return SURFACE_VALUES.has(value) ? value : undefined;
}

/**
 * Generic block `span`, 1..4, for a block placed directly inside a grid
 * (`grid`/`columns`/`card_grid`). Returns `undefined` when unset or
 * out-of-range so the grid falls back to normal auto-placement.
 */
export function blockSpan(block: RichBlock): number | undefined {
  const raw = Number(block.span);
  return Number.isFinite(raw) && raw > 0 ? Math.max(1, Math.min(4, Math.round(raw))) : undefined;
}

/** Percent (0..100) for a value/max progress pair, used by both the metric
 * progress bar and typed `progress` table cells. Missing/non-finite max
 * falls back to 100 (a plain percentage). */
export function progressPercent(value: unknown, max: unknown): number {
  const numericValue = Number(value);
  if (!Number.isFinite(numericValue)) return 0;
  const numericMax = Number(max);
  const denominator = Number.isFinite(numericMax) && numericMax > 0 ? numericMax : 100;
  return Math.max(0, Math.min(100, (numericValue / denominator) * 100));
}

export interface TypedTableCell {
  type: 'text' | 'number' | 'code' | 'badge' | 'progress';
  value: unknown;
  label?: string;
  tone?: string;
  emphasis?: 'normal' | 'strong' | 'muted';
  align?: 'start' | 'center' | 'end';
  max?: number;
}

const TYPED_CELL_TYPES = new Set(['text', 'number', 'code', 'badge', 'progress']);

/** A typed table cell is an object with a recognized `type` and a `value`
 * key -- scalars (string/number/boolean/null) and plain arrays/objects
 * without that shape keep rendering through the existing `valueText` path
 * unchanged. */
export function asTypedCell(value: unknown): TypedTableCell | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  if (!TYPED_CELL_TYPES.has(String(record.type)) || !('value' in record)) return null;
  return {
    type: record.type as TypedTableCell['type'],
    value: record.value,
    label: typeof record.label === 'string' ? record.label : undefined,
    tone: typeof record.tone === 'string' ? record.tone : undefined,
    emphasis: record.emphasis === 'strong' || record.emphasis === 'muted' ? record.emphasis : 'normal',
    align: record.align === 'center' || record.align === 'end' ? record.align : record.align === 'start' ? 'start' : undefined,
    max: Number.isFinite(Number(record.max)) ? Number(record.max) : undefined,
  };
}

export function blockSources(block: RichBlock, fallbackSources: Record<string, unknown>[]): unknown[] {
  return Array.isArray(block.sources) ? block.sources : fallbackSources;
}

export function listBackedItems(block: RichBlock): Record<string, unknown>[] {
  return objectList(block.items ?? block.data ?? block.steps);
}

export function isGroupBlock(block: RichBlock): boolean {
  const type = blockType(block);
  return type === 'columns' || type === 'grid' || type === 'card_grid';
}
