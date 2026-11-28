/**
 * Series colours derived from the active theme.
 *
 * A palette is generated in OKLCH from three resolved theme colours (the
 * accent, danger and warning tones) and the surface they sit on, so every
 * skin and both modes get hues anchored to their own accent and a lightness
 * that stays readable on their background. Nothing here is a fixed colour.
 *
 * A series takes its slot from a stable hash of its normalised name. The same
 * name therefore keeps the same colour in every chart of a document, whatever
 * its position, the other series present, or isolation. Only a collision
 * inside one chart moves the lower-priority series to another slot, so
 * neighbouring stack segments never share a colour.
 */
import type { ChartPaletteToken } from './rich-data';

export interface Rgb { r: number; g: number; b: number }

/** Resolved theme colours a palette is built from. */
export interface ChartPaletteBasis {
  accent: Rgb;
  danger: Rgb;
  warning: Rgb;
  surface: Rgb;
}

/** Dark slate theme, used when no live theme can be resolved (tests, SSR). */
export const DEFAULT_PALETTE_BASIS: ChartPaletteBasis = {
  accent: { r: 56, g: 189, b: 248 },
  danger: { r: 251, g: 113, b: 133 },
  warning: { r: 251, g: 191, b: 36 },
  surface: { r: 14, g: 20, b: 30 },
};

const HUES = 12;
const TIERS = 3;
/** Slots per palette: HUES hues in each of TIERS lightness tiers. */
export const PALETTE_SLOTS = HUES * TIERS;
// A stride coprime with PALETTE_SLOTS visits every slot, and lands far from the taken one.
const PROBE_STRIDE = 13;

/** Parse a computed CSS colour in comma or space syntax, with or without alpha. */
export const cssRgb = ({ r, g, b }: Rgb): string => ['rgb(', [r, g, b].join(', '), ')'].join('');

export function parseCssColor(value: string): Rgb | null {
  const match = /^rgba?\(\s*([\d.]+)[\s,]+([\d.]+)[\s,]+([\d.]+)/.exec(value.trim());
  return match ? { r: Number(match[1]), g: Number(match[2]), b: Number(match[3]) } : null;
}

const toLinear = (channel: number) => {
  const value = channel / 255;
  return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
};
const fromLinear = (value: number) => {
  const clamped = Math.min(1, Math.max(0, value));
  return 255 * (clamped <= 0.0031308 ? 12.92 * clamped : 1.055 * clamped ** (1 / 2.4) - 0.055);
};

function rgbToOklch({ r, g, b }: Rgb): { l: number; c: number; h: number } {
  const [lr, lg, lb] = [toLinear(r), toLinear(g), toLinear(b)];
  const l = Math.cbrt(0.4122214708 * lr + 0.5363325363 * lg + 0.0514459929 * lb);
  const m = Math.cbrt(0.2119034982 * lr + 0.6806995451 * lg + 0.1073969566 * lb);
  const s = Math.cbrt(0.0883024619 * lr + 0.2817188376 * lg + 0.6299787005 * lb);
  const L = 0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s;
  const a = 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s;
  const bb = 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s;
  return { l: L, c: Math.hypot(a, bb), h: ((Math.atan2(bb, a) * 180) / Math.PI + 360) % 360 };
}

function oklchToLinear(l: number, c: number, h: number): [number, number, number] {
  const a = c * Math.cos((h * Math.PI) / 180);
  const b = c * Math.sin((h * Math.PI) / 180);
  const l_ = (l + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const m_ = (l - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const s_ = (l - 0.0894841775 * a - 1.291485548 * b) ** 3;
  return [
    4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
    -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
    -0.0041960863 * l_ - 0.7034186147 * m_ + 1.707614701 * s_,
  ];
}

/** OKLCH to an `rgb()` string; chroma shrinks until the colour fits sRGB. */
function oklchColor(l: number, c: number, h: number): string {
  let chroma = c;
  let linear = oklchToLinear(l, chroma, h);
  for (let step = 0; step < 24 && linear.some((value) => value < -0.001 || value > 1.001); step += 1) {
    chroma *= 0.92;
    linear = oklchToLinear(l, chroma, h);
  }
  const [r, g, b] = linear.map((value) => Math.round(fromLinear(value)));
  return cssRgb({ r, g, b });
}

const luminance = ({ r, g, b }: Rgb) => 0.2126 * toLinear(r) + 0.7152 * toLinear(g) + 0.0722 * toLinear(b);

/** Signed shortest hue distance from `from` to `to`, in degrees. */
const hueDelta = (from: number, to: number) => ((to - from + 540) % 360) - 180;

function hueRamp(token: ChartPaletteToken, basis: ChartPaletteBasis): number[] {
  const accent = rgbToOklch(basis.accent).h;
  if (token === 'cool') return Array.from({ length: HUES }, (_, index) => accent - 60 + index * 12);
  if (token === 'warm') {
    const danger = rgbToOklch(basis.danger).h;
    const warning = danger + hueDelta(danger, rgbToOklch(basis.warning).h);
    return Array.from({ length: HUES }, (_, index) => danger - 20 + ((warning - danger + 45) * index) / (HUES - 1));
  }
  return Array.from({ length: HUES }, (_, index) => accent + index * (360 / HUES));
}

/** All slot colours of a palette token on the given theme, as `rgb()` strings. */
export function buildSeriesPalette(token: ChartPaletteToken, basis: ChartPaletteBasis): string[] {
  const light = luminance(basis.surface) > 0.5;
  // Lightness tiers keep 3:1 against the surface; chroma follows the accent's, within bounds.
  const lightness = light ? [0.55, 0.43, 0.65] : [0.76, 0.63, 0.86];
  const accentChroma = rgbToOklch(basis.accent).c;
  const chroma = [0, 1, 2].map((tier) => Math.min(0.17, Math.max(0.1, accentChroma)) - tier * 0.015);
  const hues = hueRamp(token, basis);
  return Array.from({ length: PALETTE_SLOTS }, (_, slot) => {
    const tier = Math.floor(slot / HUES);
    return oklchColor(lightness[tier], chroma[tier], hues[slot % HUES]);
  });
}

/** Stable key of a series or category name: case, spacing and diacritics do not matter. */
export function seriesKey(name: string): string {
  return name.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase().replace(SERIES_KEY_SPACE, ' ').trim();
}

// \s plus what Python's str.strip() trims from server-side chart labels; same set as chart_colors.py.
const SERIES_KEY_SPACE = /[\s\x1c-\x1f\x85]+/g;

function hashKey(key: string): number {
  let hash = 0x811c9dc5;
  for (let index = 0; index < key.length; index += 1) {
    hash ^= key.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return hash;
}

/**
 * Palette index per name. Names claim their hashed slot in hash order, so the
 * outcome does not depend on series order; a taken slot moves the later claimant.
 */
export function assignSeriesSlots(names: readonly string[]): number[] {
  const keyed = names.map((name, index) => {
    const key = seriesKey(name);
    return { index, key, hash: hashKey(key) };
  });
  const claim = [...keyed].sort((a, b) => a.hash - b.hash || (a.key < b.key ? -1 : a.key > b.key ? 1 : a.index - b.index));
  const taken = new Set<number>();
  const slots = new Array<number>(names.length);
  for (const { index, hash } of claim) {
    let slot = hash % PALETTE_SLOTS;
    for (let probe = 0; taken.has(slot) && probe < PALETTE_SLOTS; probe += 1) slot = (slot + PROBE_STRIDE) % PALETTE_SLOTS;
    taken.add(slot);
    slots[index] = slot;
  }
  return slots;
}

export function assignSeriesColors(names: readonly string[], palette: readonly string[]): string[] {
  return assignSeriesSlots(names).map((slot) => palette[slot % palette.length]);
}

/** Hue tokens an author may pin; each theme renders them itself (rich-chart-hues.css). */
export const CHART_HUE_TOKENS = [
  'red', 'orange', 'amber', 'yellow', 'lime', 'green', 'teal', 'cyan', 'sky', 'blue',
  'indigo', 'violet', 'purple', 'pink', 'rose', 'slate', 'black', 'gray', 'white',
] as const;
export type ChartHueToken = (typeof CHART_HUE_TOKENS)[number];
export type ChartHueColors = Partial<Record<ChartHueToken, string>>;
/** A document colour: a palette slot, a hue token or an exact `#rrggbb`. */
export type SeriesColorValue = number | string;

const HEX_COLOR = /^#[0-9a-fA-F]{6}$/;
const isHueToken = (value: unknown): value is ChartHueToken =>
  typeof value === 'string' && (CHART_HUE_TOKENS as readonly string[]).includes(value);
export const isColorPin = (value: unknown): value is string =>
  isHueToken(value) || (typeof value === 'string' && HEX_COLOR.test(value));

// OKLCH hue angle of each chromatic token; neutrals carry none.
const HUE_ANGLES: Record<Exclude<ChartHueToken, 'black' | 'gray' | 'white'>, number> = {
  red: 27, orange: 50, amber: 72, yellow: 95, lime: 128, green: 150, teal: 182, cyan: 208,
  sky: 233, blue: 262, indigo: 278, violet: 293, purple: 306, pink: 350, rose: 12, slate: 255,
};

/** A token's rendition derived from a theme's accent and surface, for palettes that define none. */
export function deriveHueColor(token: ChartHueToken, basis: ChartPaletteBasis): string {
  const light = luminance(basis.surface) > 0.5;
  const surface = rgbToOklch(basis.surface);
  const neutral = { black: light ? 0.3 : 0.48, gray: light ? 0.55 : 0.68, white: light ? 0.86 : 0.95 };
  if (token === 'black' || token === 'gray' || token === 'white') {
    // Neutrals lean slightly toward the surface's own tint.
    return oklchColor(neutral[token], Math.min(0.02, surface.c), surface.h);
  }
  const chroma = token === 'slate' ? 0.04 : Math.min(0.17, Math.max(0.1, rgbToOklch(basis.accent).c));
  return oklchColor(light ? 0.52 : 0.76, chroma, HUE_ANGLES[token]);
}

/** Keys in hash order, ties by key, as `sorted(..., key=(_hash_key, key))` on the server. */
function byHash(keys: Iterable<string>): string[] {
  return [...keys].sort((a, b) => hashKey(a) - hashKey(b) || (a < b ? -1 : a > b ? 1 : 0));
}

/**
 * Hash-ordered slots for distinct keys around `taken`, as the server assigns
 * them (cognis/rendering/chart_colors.py `assign_slots`).
 */
export function assignSlots(keys: Iterable<string>, taken: Iterable<number> = []): Map<string, number> {
  const occupied = new Set(taken);
  const slots = new Map<string, number>();
  for (const key of byHash(new Set(keys))) {
    let slot = hashKey(key) % PALETTE_SLOTS;
    for (let probe = 0; occupied.has(slot) && probe < PALETTE_SLOTS; probe += 1) slot = (slot + PROBE_STRIDE) % PALETTE_SLOTS;
    occupied.add(slot);
    slots.set(key, slot);
  }
  return slots;
}

/** Pins of a `chart_colors`/`series_colors` mapping by series key; invalid entries are ignored. */
export function colorPins(value: unknown): Record<string, string> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  return Object.fromEntries(Object.entries(value).filter(([, pin]) => isColorPin(pin)).map(([name, pin]) => [seriesKey(name), pin]));
}

/**
 * Colour per name of one chart. A block pin wins over the document map; names
 * the map does not know take slots around those this chart already uses.
 */
export function resolveSeriesColors(
  names: readonly string[],
  palette: readonly string[],
  hues: ChartHueColors,
  basis: ChartPaletteBasis,
  documentColors: Readonly<Record<string, SeriesColorValue>> = {},
  blockPins: Readonly<Record<string, string>> = {},
): string[] {
  const keys = names.map(seriesKey);
  const known = new Map<string, SeriesColorValue>();
  const shown = new Set<number>();
  // When two keys of this chart share a slot, the first in hash order keeps it and the
  // other is assigned anew below, whatever order the series come in (as on the server).
  for (const key of byHash(new Set(keys))) {
    const value = Object.hasOwn(blockPins, key) ? blockPins[key] : Object.hasOwn(documentColors, key) ? documentColors[key] : undefined;
    if (typeof value === 'number' && Number.isInteger(value) && value >= 0 && !shown.has(value)) {
      known.set(key, value);
      shown.add(value);
    } else if (isColorPin(value)) known.set(key, value);
  }
  const used = [...known.values()].filter((value): value is number => typeof value === 'number');
  const rest = assignSlots(keys.filter((key) => !known.has(key)), used);
  return keys.map((key) => {
    const value = known.get(key) ?? rest.get(key)!;
    if (typeof value === 'number') return palette[value % palette.length];
    return isHueToken(value) ? hues[value] || deriveHueColor(value, basis) : value;
  });
}
