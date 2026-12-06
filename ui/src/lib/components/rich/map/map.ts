/** Model of the Rich `map` block: rows, kinds, search and action prefill. Leaflet-free. */
import { browserTimeRangeLocale } from '$lib/time-range';
import { CHART_HUE_TOKENS, type ChartHueToken } from '$lib/rich-chart-colors';
import { richMediaDisplayUrl, type RichMediaUrlFor, type RichMediaWidth } from '$lib/rich-deliverable';
import type { TableRowAction } from '../actions';

export type Row = Record<string, unknown>;
export type Language = 'cs' | 'en';

export interface MapPoint {
  id: string;
  /** Null when the place has no coordinates yet. */
  lat: number | null;
  lon: number | null;
  label: string;
  kind: string;
  detail: string;
  photo: string;
  row: Row;
}

export interface MapKind {
  value: string;
  label: string;
  /** A chart hue token; every kind gets one. */
  color: ChartHueToken;
  icon: string;
  count: number;
}

/** An add or move action: inputs map action inputs to row columns (`lat`/`lon` are the map position). */
export interface MapAction extends TableRowAction {}

export const MAP_ICONS = [
  'map-pin', 'house', 'baby', 'heart', 'cross', 'church', 'star', 'flag', 'camera', 'building', 'tent', 'plane', 'car',
  'briefcase', 'graduation-cap',
] as const;
export type MapIcon = (typeof MAP_ICONS)[number];

export const COPY = {
  cs: {
    map: 'Mapa', search: 'Hledat místo', noMatch: 'Nic neodpovídá', fit: 'Zobrazit vše', add: 'Přidat bod',
    addHint: 'Klepněte do mapy na místo nového bodu.', cancel: 'Zrušit', move: 'Přesunout',
    moveHint: 'Přetáhněte bod nebo klepněte na nové místo.', close: 'Zavřít', open: 'Otevřít', noCoordinates: 'bez souřadnic',
    missing: (count: number) => `${count} ${count === 1 ? 'místo' : count >= 2 && count <= 4 ? 'místa' : 'míst'} bez souřadnic`,
    points: (count: number) => `${count} ${count === 1 ? 'bod' : count >= 2 && count <= 4 ? 'body' : 'bodů'}`,
    filter: 'Kategorie', tilesUnavailable: 'Podkladová mapa není dostupná.', loading: 'Načítám mapu…',
    empty: 'Žádná místa', unknown: '(bez názvu)', failed: 'Mapu se nepodařilo načíst. Obnovte stránku.',
  },
  en: {
    map: 'Map', search: 'Search places', noMatch: 'Nothing matches', fit: 'Show all', add: 'Add point',
    addHint: 'Click the map where the new point belongs.', cancel: 'Cancel', move: 'Move',
    moveHint: 'Drag the point or tap its new place.', close: 'Close', open: 'Open', noCoordinates: 'no coordinates',
    missing: (count: number) => `${count} ${count === 1 ? 'place' : 'places'} without coordinates`,
    points: (count: number) => `${count} ${count === 1 ? 'point' : 'points'}`,
    filter: 'Categories', tilesUnavailable: 'The base map is unavailable.', loading: 'Loading map…',
    empty: 'No places', unknown: '(untitled)', failed: 'The map could not be loaded. Reload the page.',
  },
} as const;
export type Copy = (typeof COPY)[Language];

export function mapCopy(language: Language | undefined): Copy {
  return COPY[language ?? browserTimeRangeLocale()];
}

const text = (value: unknown): string =>
  typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';
const coordinate = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

export function rowsOf(value: unknown): Row[] {
  return Array.isArray(value) ? value.filter((row): row is Row => !!row && typeof row === 'object' && !Array.isArray(row)) : [];
}

/** Rows as points; rows without an id are dropped, rows without both coordinates keep null ones. */
export function toPoints(rows: Row[], copy: Copy): MapPoint[] {
  const points: MapPoint[] = [];
  for (const row of rows) {
    const raw = text(row.id);
    if (!raw) continue;
    // Integer 1 and string "1" are different points; actions still map the original row.id.
    const id = `${typeof row.id === 'number' ? 'n' : 's'}:${raw}`;
    const lat = coordinate(row.lat), lon = coordinate(row.lon);
    const located = lat !== null && lon !== null;
    points.push({
      id, lat: located ? lat : null, lon: located ? lon : null,
      label: text(row.label).trim() || copy.unknown, kind: text(row.kind), detail: text(row.detail), photo: text(row.photo), row,
    });
  }
  return points;
}

export const located = (point: MapPoint): point is MapPoint & { lat: number; lon: number } =>
  point.lat !== null && point.lon !== null;

// Hues for kinds the document does not declare, in a stable, well separated order.
const AUTO_HUES: ChartHueToken[] = ['blue', 'orange', 'teal', 'violet', 'rose', 'green', 'amber', 'cyan', 'pink', 'indigo', 'lime', 'red'];
const isHue = (value: unknown): value is ChartHueToken =>
  typeof value === 'string' && (CHART_HUE_TOKENS as readonly string[]).includes(value);
const isIcon = (value: unknown): value is MapIcon =>
  typeof value === 'string' && (MAP_ICONS as readonly string[]).includes(value);

/**
 * Kinds in legend order: declared kinds first (in declaration order), then undeclared kinds the
 * rows use, in order of first appearance. Points without a kind are counted under ''.
 */
export function mapKinds(declared: unknown, points: MapPoint[]): MapKind[] {
  const spec = declared && typeof declared === 'object' && !Array.isArray(declared) ? declared as Record<string, unknown> : {};
  const counts = new Map<string, number>();
  for (const point of points) counts.set(point.kind, (counts.get(point.kind) ?? 0) + 1);
  const entries: { value: string; label: string; color: ChartHueToken | null; icon: string }[] = [];
  for (const [value, raw] of Object.entries(spec)) {
    const entry = raw && typeof raw === 'object' ? raw as Record<string, unknown> : {};
    entries.push({ value, label: text(entry.label) || value, color: isHue(entry.color) ? entry.color : null, icon: isIcon(entry.icon) ? entry.icon : '' });
  }
  for (const value of counts.keys()) {
    if (value && !Object.hasOwn(spec, value)) entries.push({ value, label: value, color: null, icon: '' });
  }
  // Kinds without a declared colour take the next automatic hue no declared kind uses.
  const used = new Set(entries.map(entry => entry.color));
  const free = AUTO_HUES.filter(hue => !used.has(hue));
  const pool = free.length ? free : AUTO_HUES;
  let next = 0;
  return entries.map(entry => ({
    ...entry, color: entry.color ?? pool[next++ % pool.length], count: counts.get(entry.value) ?? 0,
  }));
}

/** Lower case without diacritics, for accent-insensitive search ("Třebíč" matches "trebic"). */
export function fold(value: string): string {
  return value.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
}

/** Points whose label, detail or kind label contain every word of the query. */
export function searchPoints(points: MapPoint[], kinds: MapKind[], query: string, limit = 20): MapPoint[] {
  const words = fold(query).split(/\s+/).filter(Boolean);
  if (!words.length) return [];
  const labels = new Map(kinds.map(kind => [kind.value, kind.label]));
  const matches: MapPoint[] = [];
  for (const point of points) {
    const haystack = fold(`${point.label} ${point.detail} ${labels.get(point.kind) ?? point.kind}`);
    if (words.every(word => haystack.includes(word))) matches.push(point);
    if (matches.length >= limit) break;
  }
  return matches;
}

/** Points of the kinds that are not hidden. */
export function visiblePoints(points: MapPoint[], hidden: ReadonlySet<string>): MapPoint[] {
  return hidden.size ? points.filter(point => !hidden.has(point.kind)) : points;
}

/** Coordinates rounded to 6 decimals (about 10 cm), as the add and move forms receive them. */
export function roundCoordinate(value: number): number {
  return Math.round(value * 1e6) / 1e6;
}

/** Wraps a longitude Leaflet reports after panning across the antimeridian into -180..180. */
export function wrapLongitude(lon: number): number {
  return ((((lon + 180) % 360) + 360) % 360) - 180;
}

/**
 * The row an add or move form is prefilled from: the point's own row (for a move) with the
 * map position as `lat` and `lon`. `rowActionValues` then maps its columns to action inputs.
 */
export function positionedRow(row: Row, lat: number, lon: number): Row {
  return { ...row, lat: roundCoordinate(lat), lon: roundCoordinate(wrapLongitude(lon)) };
}

/** URL of an authorized photo sized for a slot; empty otherwise. */
export function photoUrl(artifactId: string, mediaUrlFor: RichMediaUrlFor, width: RichMediaWidth): string {
  if (!/^art_[0-9a-f]{32}$/.test(artifactId)) return '';
  const url = mediaUrlFor(`media_${artifactId.slice(4)}`);
  return url ? richMediaDisplayUrl(url, width) : '';
}

const MEDIA_ROUTE = /^(\/api\/v1\/deliverables\/(?:share\/[^/?#]+|[^/?#]+))\/media\/[^/?#]+(\?[^#]*)?$/;

/**
 * Same-origin tile URL template for the document a media URL belongs to, keeping the media URL's
 * query (the reader's chat scope). Empty when the viewer has no media route (offline copies).
 */
export function tileUrlTemplate(mediaUrlFor: RichMediaUrlFor): string {
  const probe = mediaUrlFor('media_00000000000000000000000000000000');
  const match = MEDIA_ROUTE.exec(probe);
  return match ? `${match[1]}/map-tiles/{z}/{x}/{y}.png${match[2] ?? ''}` : '';
}

export interface MapBounds { south: number; west: number; north: number; east: number }

/** Bounds of the located points, or null when none has coordinates. */
export function pointBounds(points: MapPoint[]): MapBounds | null {
  let bounds: MapBounds | null = null;
  for (const point of points) {
    if (!located(point)) continue;
    bounds = bounds
      ? { south: Math.min(bounds.south, point.lat), west: Math.min(bounds.west, point.lon),
          north: Math.max(bounds.north, point.lat), east: Math.max(bounds.east, point.lon) }
      : { south: point.lat, west: point.lon, north: point.lat, east: point.lon };
  }
  return bounds;
}
