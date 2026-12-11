/**
 * Evaluation of a live-exported document in the browser, against its embedded catalog.
 *
 * The port of `cognis/core/rich_evaluation.py` (parameters and query blocks) and of the
 * media steps of `cognis/core/deliverable_media.py resolve_table_images`. The server
 * precomputes what only it can run: bindings (which must not read parameters), each
 * query's parameter names and dependencies, and the media the data may reference.
 * `tests/fixtures/rich_live_parity` keeps both sides equal.
 */
import { DataType, type Field, type Table } from 'apache-arrow';
import type { RichDataResponse, RichDataWire } from '$lib/rich-deliverable';
import { evaluatedSeriesColors } from '$lib/rich-data';

export interface LiveBlockPlan {
  /** Query field → its named parameters. */
  queries: Record<string, string[]>;
  /** Fields bound by the server, constant for every parameter value. */
  binds: string[];
  /** Parameters any field of the block reads. */
  depends: string[];
}

type MediaItem = Record<string, unknown> & { artifact_ref: string; mime_type?: string };

export interface LiveManifest {
  /** The instant the export was made; queries and date presets read it when the clock is frozen. */
  exported_at: string;
  frozen: boolean;
  /** The evaluation session's DuckDB time zone. */
  timezone: string;
  viewer_param: string;
  blocks: Record<string, LiveBlockPlan>;
  /** Block addresses each page evaluates; null for a document without pages. */
  pages: Record<string, string[]> | null;
  /** The server's evaluation at export time: bound fields, enum options and bound defaults. */
  snapshot: RichDataWire;
  /** Media the purpose grants (photos), granted documents and granted action uploads, by media key. */
  media: { purpose: Record<string, MediaItem>; documents: Record<string, MediaItem>; uploads: Record<string, MediaItem> };
  /** Basemap tile URL template, when the exporter opted in. */
  tiles: string | null;
}

export interface LiveQueryEngine {
  query(sql: string): Promise<Table>;
}

type Definition = Record<string, unknown> & { type: string };
type Block = Record<string, unknown>;
type BlockResult = RichDataResponse['blocks'][string] & { diagnostic?: string };

const LIVE_BLOCKS: Record<string, Record<string, string>> = {
  map: { points: 'photo' },
  calendar: {},
  family_tree: { people: 'photo', person: 'photo', relatives: 'photo', photos: 'photo' },
  person_profile: { people: 'photo', person: 'photo', relatives: 'photo', photos: 'photo' },
  person_grid: { people: 'photo', person: 'photo', relatives: 'photo', photos: 'photo' },
  photo_grid: { people: 'photo', person: 'photo', relatives: 'photo', photos: 'photo' },
};
const MAX_ROWS = 20_000;
const LAST_DAYS = /^last_([1-9][0-9]{0,3})_days$/;

export class InvalidParameters extends Error {
  readonly status = 422;
  constructor() { super('Invalid filter values.'); }
}

// --- Time zones -------------------------------------------------------------------------

interface Wall { year: number; month: number; day: number; hour: number; minute: number; second: number; micro: number }

const formatters = new Map<string, Intl.DateTimeFormat>();
function wallAt(instant: number, zone: string): Wall {
  let format = formatters.get(zone);
  if (!format) {
    format = new Intl.DateTimeFormat('en-US', {
      timeZone: zone, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric',
      hour: 'numeric', minute: 'numeric', second: 'numeric',
    });
    formatters.set(zone, format);
  }
  const parts = Object.fromEntries(format.formatToParts(new Date(Math.floor(instant))).map(part => [part.type, part.value]));
  return {
    year: Number(parts.year), month: Number(parts.month), day: Number(parts.day),
    hour: Number(parts.hour), minute: Number(parts.minute), second: Number(parts.second), micro: 0,
  };
}

/** Offset of `zone` from UTC at `instant`, in milliseconds. */
function offsetAt(instant: number, zone: string): number {
  const whole = Math.floor(instant / 1000) * 1000;
  const wall = wallAt(whole, zone);
  return Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour, wall.minute, wall.second) - whole;
}

/**
 * An aware datetime as Python keeps one: its wall-clock time in the zone and the UTC offset
 * (milliseconds) the zone gives it. Two datetimes in the same zone compare by wall time.
 */
interface Aware extends Wall { offset: number }

const localMs = (wall: Wall) => Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour, wall.minute, wall.second);

/**
 * The offset `ZoneInfo` gives a wall time with `fold=0`: the earlier occurrence of a repeated
 * time, and the offset before the transition for a time that does not exist.
 */
function wallOffset(wall: Wall, zone: string): number {
  const local = localMs(wall);
  const before = offsetAt(local - 86_400_000, zone);
  const after = offsetAt(local + 86_400_000, zone);
  if (offsetAt(local - before, zone) === before) return before;
  return offsetAt(local - after, zone) === after ? after : before;
}

/** `replace(tzinfo=zone)` of a naive wall time. */
function inZone(wall: Wall, zone: string): Aware {
  return { ...wall, offset: wallOffset(wall, zone) };
}

/** `astimezone(zone)` of an instant (milliseconds; `micro` is the sub-second part). */
function atInstant(instant: number, zone: string, micro = 0): Aware {
  const whole = Math.floor(instant / 1000) * 1000;
  return { ...wallAt(whole, zone), micro, offset: offsetAt(whole, zone) };
}

const pad = (value: number, width = 2) => String(Math.abs(value)).padStart(width, '0');

/** Python `datetime.isoformat()`. */
function isoformat(value: Aware): string {
  const minutes = Math.round(value.offset / 60000);
  return `${value.year}-${pad(value.month)}-${pad(value.day)}T${pad(value.hour)}:${pad(value.minute)}:${pad(value.second)}`
    + (value.micro ? `.${pad(value.micro, 6)}` : '')
    + `${minutes < 0 ? '-' : '+'}${pad(Math.floor(Math.abs(minutes) / 60))}:${pad(Math.abs(minutes) % 60)}`;
}

/** Python `isoformat()` of an instant in `zone`, as a TIMESTAMPTZ value is returned. */
export function isoInZone(instant: number, zone: string, micro = 0): string {
  return isoformat(atInstant(instant, zone, micro));
}

const ISO = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?)?(Z|[+-]\d{2}:?\d{2})?$/;

/** Python `datetime.fromisoformat`, then `replace(tzinfo=zone)` when naive or `astimezone(zone)`. */
function parseInZone(value: string, zone: string): Aware {
  const match = ISO.exec(value);
  if (!match) throw new InvalidParameters();
  const [, y, mo, d, h = '0', mi = '0', s = '0', fraction = '', offset] = match;
  const wall: Wall = { year: +y, month: +mo, day: +d, hour: +h, minute: +mi, second: +s, micro: Number(fraction.padEnd(6, '0') || 0) };
  // Python rejects impossible dates and times instead of normalizing them.
  const date = new Date(Date.UTC(wall.year, wall.month - 1, wall.day));
  if (date.getUTCMonth() !== wall.month - 1 || date.getUTCDate() !== wall.day || wall.year < 1
    || wall.hour > 23 || wall.minute > 59 || wall.second > 59) throw new InvalidParameters();
  if (!offset) return inZone(wall, zone);
  const sign = offset === 'Z' || offset[0] === '+' ? 1 : -1;
  const digits = offset === 'Z' ? '0000' : offset.slice(1).replace(':', '');
  if (Number(digits.slice(0, 2)) > 23 || Number(digits.slice(2)) > 59) throw new InvalidParameters();
  const minutes = sign * (Number(digits.slice(0, 2)) * 60 + Number(digits.slice(2)));
  return atInstant(localMs(wall) - minutes * 60000, zone, wall.micro);
}

/** Local midnight of a calendar day; the day and month may overflow, like date arithmetic. */
function midnight(year: number, month: number, day: number, zone: string): Aware {
  const date = new Date(Date.UTC(year, month - 1, day));
  return inZone({ year: date.getUTCFullYear(), month: date.getUTCMonth() + 1, day: date.getUTCDate(), hour: 0, minute: 0, second: 0, micro: 0 }, zone);
}

/** `resolve_date_preset`: a half-open local-midnight range around `now`. */
export function resolveDatePreset(value: string, now: number, zone: string): [Aware, Aware] {
  const { year, month, day } = wallAt(now, zone);
  const weekday = (new Date(Date.UTC(year, month - 1, day)).getUTCDay() + 6) % 7;
  const tomorrow = midnight(year, month, day + 1, zone);
  const last = LAST_DAYS.exec(value);
  if (last) return [midnight(year, month, day + 1 - Number(last[1]), zone), tomorrow];
  const week = (offset: number) => midnight(year, month, day - weekday + offset, zone);
  switch (value) {
    case 'today': return [midnight(year, month, day, zone), tomorrow];
    case 'this_week': return [week(0), tomorrow];
    case 'last_week': return [week(-7), week(0)];
    case 'this_month': return [midnight(year, month, 1, zone), tomorrow];
    case 'last_month': return [midnight(year, month - 1, 1, zone), midnight(year, month, 1, zone)];
    case 'this_year': return [midnight(year, 1, 1, zone), tomorrow];
    case 'last_year': return [midnight(year - 1, 1, 1, zone), midnight(year, 1, 1, zone)];
    default: throw new InvalidParameters();
  }
}

const dayNumber = (value: Wall) => Date.UTC(value.year, value.month - 1, value.day) / 86_400_000;
const wallOrder = (value: Wall) => localMs(value) * 1000 + value.micro;

// --- Parameters -------------------------------------------------------------------------

const isScalar = (value: unknown) => typeof value === 'string' || (typeof value === 'number' && Number.isFinite(value));

/** `_parameters` for document params: canonical values, enum options and invalid selections. */
export function canonicalParameters(
  definitions: Record<string, Definition>, supplied: Record<string, unknown>, snapshot: RichDataWire, now: number, timezone: string,
): { params: Record<string, unknown>; invalid: string[] } {
  if (Object.keys(supplied).some(name => !Object.hasOwn(definitions, name))) throw new InvalidParameters();
  const params: Record<string, unknown> = {};
  const invalid: string[] = [];
  for (const [name, definition] of Object.entries(definitions)) {
    const bound = definition.default !== null && typeof definition.default === 'object' && !Array.isArray(definition.default);
    let value: unknown = Object.hasOwn(supplied, name) ? supplied[name]
      : bound ? snapshot.default_params?.[name] ?? null : definition.default ?? null;
    switch (definition.type) {
      case 'enum': {
        const choices = snapshot.options[name] ?? [];
        if (value === null) value = definition.multiple ? [] : choices[0] ?? null;
        const selected = definition.multiple ? value : [value];
        if (!Array.isArray(selected) || selected.length > 2000 || !selected.every(isScalar)) throw new InvalidParameters();
        if (selected.some(item => !choices.includes(item))) invalid.push(name);
        break;
      }
      case 'date_range': {
        let start: Aware;
        let end: Aware;
        if (typeof value === 'string') [start, end] = resolveDatePreset(value, now, timezone);
        else if (Array.isArray(value) && value.length === 2 && value.every(item => typeof item === 'string')) {
          start = parseInZone(value[0], timezone); end = parseInZone(value[1], timezone);
        } else throw new InvalidParameters();
        // Python compares datetimes of one zone by wall time.
        if (wallOrder(end) <= wallOrder(start) || dayNumber(end) - dayNumber(start) > Number(definition.max_span_days)) {
          throw new InvalidParameters();
        }
        value = [isoformat(start), isoformat(end)];
        break;
      }
      case 'number': {
        if (value === null && definition.required === false) break;
        if (typeof value !== 'number' || !Number.isFinite(value) || value < Number(definition.min) || value > Number(definition.max)) {
          throw new InvalidParameters();
        }
        if ((definition.integer || definition.display === 'stars') && !Number.isInteger(value)) throw new InvalidParameters();
        break;
      }
      case 'boolean':
        value = value ?? false;
        if (typeof value !== 'boolean') throw new InvalidParameters();
        break;
      case 'text':
        value = value ?? '';
        // Python counts code points.
        if (typeof value !== 'string' || [...value].length > Number(definition.max_length)) throw new InvalidParameters();
        if (definition.required === true && !value.trim()) throw new InvalidParameters();
        break;
      default:
        throw new InvalidParameters();
    }
    params[name] = value;
  }
  return { params, invalid };
}

// --- Queries ----------------------------------------------------------------------------

/** A DuckDB literal binding a value like the Python client binds it. */
function literal(value: unknown): string {
  if (value === null || value === undefined) return 'NULL';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) throw new Error('unsupported parameter value');
    return Number.isInteger(value) ? String(value) : `${value}::DOUBLE`;
  }
  if (typeof value === 'string') return `'${value.replaceAll("'", "''")}'`;
  if (Array.isArray(value)) return `[${value.map(literal).join(', ')}]`;
  throw new Error('unsupported parameter value');
}

/** `_json_value` of one Arrow value. */
function jsonValue(value: unknown, type: DataType, timezone: string): unknown {
  if (value === null || value === undefined) return null;
  if (DataType.isDate(type)) {
    const date = new Date(Number(value));
    return `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())}`;
  }
  if (DataType.isTimestamp(type)) {
    const ms = Number(value);
    const whole = Math.floor(ms / 1000) * 1000;
    const micro = Math.round((ms - whole) * 1000);
    if (type.timezone) return isoInZone(whole, timezone, micro);
    const date = new Date(whole);
    return `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())}T`
      + `${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())}:${pad(date.getUTCSeconds())}${micro ? `.${pad(micro, 6)}` : ''}`;
  }
  if (DataType.isDecimal(type)) {
    // Python's float(Decimal): the nearest double to the decimal, not unscaled / 10^scale.
    const digits = String(value);
    const negative = digits.startsWith('-');
    const unscaled = (negative ? digits.slice(1) : digits).padStart(type.scale + 1, '0');
    const point = unscaled.length - type.scale;
    return Number(`${negative ? '-' : ''}${unscaled.slice(0, point)}.${unscaled.slice(point) || '0'}`);
  }
  if (typeof value === 'bigint') return Number(value);
  if (DataType.isList(type) || DataType.isFixedSizeList(type)) {
    const child = type.children[0].type;
    return Array.from(value as Iterable<unknown>, item => jsonValue(item, child, timezone));
  }
  if (DataType.isStruct(type)) {
    const record = value as Record<string, unknown>;
    return Object.fromEntries(type.children.map((field: Field) => [field.name, jsonValue(record[field.name], field.type, timezone)]));
  }
  if (DataType.isMap(type)) {
    const valueType = type.children[0].type.children[1].type;
    return Object.fromEntries(Array.from(value as Iterable<[unknown, unknown]>, ([key, item]) => [String(key), jsonValue(item, valueType, timezone)]));
  }
  return value;
}

let statements = 0;

/** `execute_query`: bind the named parameters, then bounded JSON rows. */
async function executeQuery(
  engine: LiveQueryEngine, sql: string, names: string[], params: Record<string, unknown>, timezone: string,
): Promise<Record<string, unknown>[]> {
  if (names.some(name => !Object.hasOwn(params, name))) throw new Error('sql_invalid_parameters');
  // A name per call: evaluations of two pages may interleave on the one connection.
  const statement = `cognis_query_${++statements}`;
  await engine.query(`PREPARE ${statement} AS ${sql}`);
  try {
    const args = names.map(name => `${name} := ${literal(params[name])}`).join(', ');
    const table = await engine.query(`EXECUTE ${statement}${names.length ? `(${args})` : ''}`);
    const fields = table.schema.fields;
    if (new Set(fields.map(field => field.name)).size !== fields.length) throw new Error('duplicate result column');
    if (table.numRows > MAX_ROWS) throw new Error('query row limit exceeded');
    return table.toArray().map(row => Object.fromEntries(fields.map(field => [field.name, jsonValue(row[field.name], field.type, timezone)])));
  } finally {
    await engine.query(`DEALLOCATE ${statement}`);
  }
}

function mapped(rows: Record<string, unknown>[], kind: string, key: string): unknown {
  if (kind === 'metric' && key === 'sparkline') {
    if (rows.some(row => !('x' in row) || !('y' in row))) throw new Error('metric sparkline query requires x and y columns');
    return rows.filter(row => row.y !== null).map(row => ({ x: row.x, y: row.y }));
  }
  if (kind === 'metric') {
    if (!rows.length) return null;
    if (rows.length !== 1 || !(key in rows[0])) throw new Error('metric query requires one row with value or delta');
    return rows[0][key];
  }
  if (kind === 'chart') {
    const series = new Map<string, { label: string; points: { x: unknown; y: unknown }[] }>();
    for (const row of rows) {
      const name = row.series === undefined || row.series === null ? (row.series === null ? 'None' : '') : String(row.series);
      if (!series.has(name)) series.set(name, { label: name, points: [] });
      series.get(name)!.points.push({ x: row.x, y: row.y });
    }
    return [...series.values()];
  }
  return rows;
}

// --- Blocks -----------------------------------------------------------------------------

/** The block an evaluation address names, e.g. `$.pages[0].blocks[2].children[1]`. */
function blockAt(payload: Record<string, unknown>, address: string): Block {
  let value: unknown = payload;
  for (const [, name, index] of address.slice(1).matchAll(/\.([A-Za-z_]+)|\[(\d+)\]/g)) {
    value = (value as Record<string, unknown>)[name ?? Number(index)];
  }
  return value as Block;
}

async function evaluateBlock(
  block: Block, plan: LiveBlockPlan, snapshot: BlockResult | undefined, params: Record<string, unknown>,
  engine: LiveQueryEngine, manifest: LiveManifest,
): Promise<BlockResult> {
  const type = String(block.type ?? '');
  const fields: Record<string, unknown> = {};
  const bound = (key: string) => {
    if (!snapshot || !Object.hasOwn(snapshot.fields, key)) throw new Error('bound field unavailable');
    return structuredClone(snapshot.fields[key]);
  };
  if (type in LIVE_BLOCKS) {
    for (const key of Object.keys(block)) {
      if (plan.binds.includes(key)) fields[key] = bound(key);
      else if (plan.queries[key]) {
        const values = key === 'home' ? { ...params, [manifest.viewer_param]: '' } : params;
        fields[key] = await executeQuery(engine, String((block[key] as Block).query), plan.queries[key], values, manifest.timezone);
      }
    }
    return { status: 'fresh', fields, error: null, source_time: null };
  }
  for (const key of Object.keys(block)) {
    if (plan.binds.includes(key)) {
      fields[key] = bound(key);
      continue;
    }
    if (!plan.queries[key]) continue;
    const rows = await executeQuery(engine, String((block[key] as Block).query), plan.queries[key], params, manifest.timezone);
    fields[key] = mapped(rows, type, key);
    if (type === 'metric' && key === 'value' && rows.length === 1) {
      for (const companion of ['delta', 'tone']) {
        if (companion in rows[0] && !(companion in block)) fields[companion] = rows[0][companion];
      }
      const detail = rows[0].delta_detail;
      if ((typeof detail === 'number' || typeof detail === 'string') && !('delta_detail' in block)) fields.delta_detail = detail;
    }
  }
  if (type === 'data_table' && Array.isArray(fields.rows)) fields.rows = projectRows(block, fields.rows);
  if (typeof block.row_key === 'string' && Array.isArray(fields.rows)) {
    const keys = (fields.rows as Record<string, unknown>[]).map(row => row[block.row_key as string]);
    if (new Set(keys).size !== keys.length || keys.some(key => typeof key !== 'string' && !(typeof key === 'number' && Number.isInteger(key)))) {
      throw new Error('row keys must be unique strings or integers');
    }
  }
  const companions = new Set(['delta', 'tone', 'delta_detail', 'sparkline']);
  const emptyKeys = new Set(Object.entries(fields).filter(([key, value]) => !(type === 'metric' && companions.has(key))
    && (value === null || value === '' || (Array.isArray(value) && value.length === 0))).map(([key]) => key));
  if (type === 'metric' && Object.entries(fields).some(([key, value]) => key !== 'sparkline' && !emptyKeys.has(key) && value !== null && !isScalar(value))) {
    throw new Error('metric fields must be scalar');
  }
  const empty = emptyKeys.size > 0;
  return { status: empty ? 'empty' : 'fresh', fields, error: null, source_time: null };
}

/** `_project_rows`: keep the row fields a data_table declares or references. */
function projectRows(block: Block, rows: unknown[]): unknown[] {
  if (!Array.isArray(block.columns)) return rows;
  // Column keys as the viewers resolve them (`tableColumns`: key, id or label as
  // text); the viewer drops a column whose key is empty.
  const keep = new Set<unknown>([block.row_key]);
  for (const column of block.columns as unknown[]) {
    if (typeof column === 'string' && column) keep.add(column);
    if (!column || typeof column !== 'object') continue;
    const { key, id, label, link } = column as Block;
    const resolved = String(key ?? id ?? label ?? '');
    if (!resolved) continue;
    keep.add(resolved);
    if (link && typeof link === 'object') keep.add((link as Block).value);
  }
  for (const rowAction of Array.isArray(block.row_actions) ? block.row_actions as unknown[] : []) {
    if (!rowAction || typeof rowAction !== 'object') continue;
    const { inputs, when } = rowAction as Block;
    if (inputs && typeof inputs === 'object') {
      for (const column of Object.values(inputs)) keep.add(column).add(`${String(column)}_crop`);
    }
    if (when && typeof when === 'object') keep.add((when as Block).column);
  }
  return rows.map(row => row && typeof row === 'object' && !Array.isArray(row)
    // A `values` array holds the row's positional cells.
    ? Object.fromEntries(Object.entries(row).filter(([key, value]) => keep.has(key) || (key === 'values' && Array.isArray(value))))
    : row);
}

/** `resolve_table_images` for the evaluated blocks, with the media granted at export. */
export function applyMedia(payload: Record<string, unknown>, blocks: Record<string, BlockResult>, manifest: LiveManifest): Record<string, MediaItem> {
  // Media the export's evaluation authorized (a literal table row may name an image no source
  // holds), then everything granted for the sources' references.
  const media = {
    ...manifest.snapshot.media_manifest as Record<string, MediaItem> | undefined,
    ...manifest.media.documents, ...manifest.media.purpose, ...manifest.media.uploads,
  };
  const purpose = new Set(Object.values(manifest.media.purpose).map(item => item.artifact_ref));
  const documents = new Map(Object.values(manifest.media.documents).map(item => [item.artifact_ref, item.mime_type ?? null]));
  const visit = (items: unknown, path: string) => {
    if (!Array.isArray(items)) return;
    items.forEach((value, index) => {
      if (!value || typeof value !== 'object') return;
      const block = value as Block;
      const address = `${path}[${index}]`;
      const type = String(block.type ?? '');
      const evaluated = blocks[address];
      if (type in LIVE_BLOCKS) {
        if (evaluated) {
          for (const [name, column] of Object.entries(LIVE_BLOCKS[type])) {
            const rows = evaluated.fields[name];
            if (!Array.isArray(rows)) continue;
            for (const row of rows) {
              if (row && typeof row === 'object' && row[column] !== null && row[column] !== undefined && !purpose.has(row[column])) row[column] = null;
            }
          }
          const files = evaluated.fields.documents;
          if (Array.isArray(files)) {
            for (const row of files) {
              if (!row || typeof row !== 'object') continue;
              const mime = typeof row.artifact === 'string' ? documents.get(row.artifact) ?? null : null;
              row.mime_type = mime;
              if (mime === null) row.artifact = null;
            }
          }
        }
        return;
      }
      if (type === 'data_table' && Array.isArray(block.columns)
        && block.columns.some(column => column && typeof column === 'object' && (column as Block).format === 'image')) {
        const rows = (evaluated ? evaluated.fields.rows : block.rows);
        if (Array.isArray(rows)) {
          const columns = structuredClone(block.columns) as Block[];
          for (const column of columns) {
            if (!column || column.format !== 'image') continue;
            const values = new Set(rows.flatMap(row => row && typeof row === 'object' && typeof row[column.key as string] === 'string' ? [row[column.key as string]] : []));
            column.images = [
              ...(Array.isArray(column.images) ? column.images : []),
              ...Object.entries(media).filter(([, item]) => values.has(item.artifact_ref)).map(([key]) => ({ key })),
            ];
          }
          const target = blocks[address] ??= { status: 'fresh', fields: {}, error: null, source_time: null };
          target.fields.columns = columns;
        }
      }
      for (const key of ['blocks', 'children']) visit(block[key], `${address}.${key}`);
      if (['accordion', 'gallery', 'modal', 'tabs'].includes(type)) visit(block.items, `${address}.items`);
    });
  };
  if (Array.isArray(payload.pages)) payload.pages.forEach((page, index) => visit((page as Block).blocks, `$.pages[${index}].blocks`));
  else visit(payload.blocks, '$.blocks');
  return media;
}

/** Evaluate one page (or the whole document) like `GET /deliverables/{id}/data`. */
export async function evaluateLive(
  payload: Record<string, unknown>, manifest: LiveManifest, engine: LiveQueryEngine,
  supplied: Record<string, unknown>, page: string | undefined, now: number,
): Promise<RichDataWire> {
  const definitions = (payload.params ?? {}) as Record<string, Definition>;
  const zone = typeof payload.timezone === 'string' ? payload.timezone : 'UTC';
  const { params: canonical, invalid } = canonicalParameters(definitions, supplied, manifest.snapshot, now, zone);
  const { params: defaults } = canonicalParameters(definitions, {}, manifest.snapshot, now, zone);
  const addresses = manifest.pages === null || page === undefined
    ? Object.keys(manifest.blocks)
    : manifest.pages[page] ?? (() => { throw Object.assign(new Error('invalid_page'), { status: 422 }); })();
  // Like the data route, queries read the canonical params canonicalized once more: a
  // skipped local hour moves to its later wall time on that pass, and a range it inverts
  // fails every block instead of the request.
  let params: Record<string, unknown> | null = null;
  try {
    params = canonicalParameters(definitions, canonical, manifest.snapshot, now, zone).params;
  } catch (error) {
    if (!(error instanceof InvalidParameters)) throw error;
  }
  const blocks: Record<string, BlockResult> = {};
  for (const address of addresses) {
    const plan = manifest.blocks[address];
    if (params === null) {
      blocks[address] = { status: 'failed', fields: {}, error: 'invalid_parameters', source_time: null };
      continue;
    }
    try {
      if (invalid.length && plan.depends.some(name => invalid.includes(name))) {
        blocks[address] = { status: 'empty', fields: {}, error: 'no_data_for_selection', source_time: null };
        continue;
      }
      blocks[address] = await evaluateBlock(blockAt(payload, address), plan, manifest.snapshot.blocks[address], params, engine, manifest);
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      blocks[address] = {
        status: 'failed', fields: {}, error: 'binding_failed', source_time: null,
        diagnostic: `${error instanceof Error ? error.name : 'Error'}: ${message.split('\n')[0].slice(0, 1000)}`,
      };
    }
  }
  const sourceTime = Object.values(manifest.snapshot.source_vector).map(source => source.source_time).sort().at(-1) ?? manifest.exported_at;
  for (const block of Object.values(blocks)) block.source_time = sourceTime;
  const media = applyMedia(payload, blocks, manifest);
  const evaluated = Object.fromEntries(Object.entries(blocks).filter(([, block]) => block.status === 'fresh').map(([key, block]) => [key, block.fields]));
  return {
    deliverable_id: manifest.snapshot.deliverable_id,
    source_vector: manifest.snapshot.source_vector,
    params: canonical, options: manifest.snapshot.options, invalid_params: invalid, default_params: defaults,
    blocks, media_manifest: media, series_colors: evaluatedSeriesColors(payload, evaluated),
    evaluated_at: new Date(now).toISOString(), evaluator_version: manifest.snapshot.evaluator_version,
    action_choices: {}, action_choice_sets: [],
  };
}
