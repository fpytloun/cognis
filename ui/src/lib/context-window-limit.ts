import type { ContextWindowOption, ContextWindowPreview, ContextWindowPreviewRequest } from '$lib/types/api';
import { formatTokenCount } from '$lib/providers';

/** Logarithmic slider axis in tokens; the right end is the model maximum. */
export interface ContextWindowAxis {
  min: number;
  max: number;
  step: number;
}

/** Editor scope: agents store null for the model maximum; profiles store null to inherit the agent value. */
export type ContextWindowScope = { kind: 'agent' } | { kind: 'profile'; inheritedValue: number | null };

export interface ContextWindowTick {
  value: number;
  position: number;
  label: string;
  align: 'start' | 'center' | 'end';
}

/** Share of the track within which a dragged value snaps to an anchor. */
export const ANCHOR_SNAP_TOLERANCE = 0.015;

/** Round to whole thousands so derived targets read as "225k", not "225.1k". */
export function formatTargetTokens(tokens: number | null | undefined): string {
  if (typeof tokens !== 'number' || tokens <= 0) return 'unknown';
  return formatTokenCount(tokens >= 1_000_000 ? tokens : Math.round(tokens / 1_000) * 1_000);
}

export function contextWindowPreviewRequest(params: {
  providerId: string;
  model: string;
  maxTokens: number | null;
  includeLimits: number[];
}): ContextWindowPreviewRequest {
  return {
    provider_id: params.providerId === 'cognis' ? null : params.providerId || null,
    model: params.model || null,
    max_tokens: params.maxTokens && params.maxTokens > 0 ? params.maxTokens : null,
    include_limits: params.includeLimits
  };
}

/** Slider axis for a preview, or null when the model window leaves no range below its maximum. */
export function contextWindowAxis(preview: ContextWindowPreview): ContextWindowAxis | null {
  const max = preview.catalog_context_window;
  const min = preview.slider_min_tokens;
  if (!(max > min) || !(min > 0)) return null;
  return { min, max, step: preview.slider_step_tokens };
}

export function positionForValue(axis: ContextWindowAxis, value: number): number {
  const clamped = Math.min(axis.max, Math.max(axis.min, value));
  return Math.log(clamped / axis.min) / Math.log(axis.max / axis.min);
}

/** Inverse of positionForValue, rounded to the axis step; the right end is exactly the model maximum. */
export function valueForPosition(axis: ContextWindowAxis, position: number): number {
  if (position >= 1) return axis.max;
  if (position <= 0) return axis.min;
  const raw = axis.min * Math.pow(axis.max / axis.min, position);
  const stepped = Math.round(raw / axis.step) * axis.step;
  return Math.min(axis.max, Math.max(axis.min, stepped));
}

/** Snap a dragged value to the nearest anchor or the model maximum when it lies within the tolerance. */
export function snapToAnchor(
  axis: ContextWindowAxis,
  value: number,
  anchors: number[],
  tolerance = ANCHOR_SNAP_TOLERANCE
): number {
  const position = positionForValue(axis, value);
  let best = value;
  let bestDistance = tolerance;
  for (const anchor of [...anchors, axis.max]) {
    const distance = Math.abs(positionForValue(axis, anchor) - position);
    if (distance <= bestDistance) {
      best = anchor;
      bestDistance = distance;
    }
  }
  return best;
}

/** Value chosen at a slider position: log mapping, step rounding, then soft anchor snapping. */
export function sliderValueAt(axis: ContextWindowAxis, position: number, anchors: number[]): number {
  return snapToAnchor(axis, valueForPosition(axis, position), anchors);
}

/** Next value for a keyboard step: one axis step, or the neighbouring anchor for page keys. */
export function keyboardValue(
  axis: ContextWindowAxis,
  current: number,
  key: string,
  anchors: number[]
): number | null {
  const stops = [axis.min, ...anchors.filter((anchor) => anchor > axis.min && anchor < axis.max), axis.max];
  switch (key) {
    case 'ArrowRight':
    case 'ArrowUp':
      return Math.min(axis.max, (Math.floor(current / axis.step) + 1) * axis.step);
    case 'ArrowLeft':
    case 'ArrowDown':
      return Math.max(axis.min, (Math.ceil(current / axis.step) - 1) * axis.step);
    case 'PageUp':
      return stops.find((stop) => stop > current) ?? axis.max;
    case 'PageDown':
      return [...stops].reverse().find((stop) => stop < current) ?? axis.min;
    case 'Home':
      return axis.min;
    case 'End':
      return axis.max;
    default:
      return null;
  }
}

/** The limit a stored value means for this model; the catalog window stands for the model maximum. */
export function effectiveLimit(
  value: number | null,
  scope: ContextWindowScope,
  catalogContextWindow: number
): number {
  const resolved = value ?? (scope.kind === 'profile' ? scope.inheritedValue : null);
  if (resolved === null || resolved >= catalogContextWindow) return catalogContextWindow;
  return resolved;
}

/** Value to store for a chosen limit. Profiles store the catalog window for the model maximum. */
export function storedLimit(limit: number, scope: ContextWindowScope, catalogContextWindow: number): number | null {
  if (limit >= catalogContextWindow) return scope.kind === 'agent' ? null : catalogContextWindow;
  return limit;
}

export function optionForLimit(preview: ContextWindowPreview, limit: number): ContextWindowOption | null {
  const key = limit >= preview.catalog_context_window ? null : limit;
  return preview.options.find((option) => option.context_window_limit === key) ?? null;
}

/** Stored values below the model window that the preview has no derived budget for yet. */
export function missingLimits(preview: ContextWindowPreview | null, values: Array<number | null | undefined>): number[] {
  return values.filter(
    (value): value is number =>
      typeof value === 'number' &&
      (preview === null ||
        (value < preview.catalog_context_window && optionForLimit(preview, value) === null))
  );
}

/** True when the derived budget at this limit already equals the model maximum's. */
export function hasNoEffect(preview: ContextWindowPreview, limit: number): boolean {
  const from = preview.no_effect_from_limit;
  return from !== null && limit >= from && limit < preview.catalog_context_window;
}

/** Numeric input text in thousands of tokens: 272000 -> "272", 300500 -> "300.5". */
export function formatKiloInput(tokens: number): string {
  return String(Math.round(tokens) / 1_000);
}

/** Parse thousands of tokens; null for empty, non-numeric, or non-positive input. */
export function parseKiloInput(text: string): number | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  const kilo = Number(trimmed);
  if (!Number.isFinite(kilo) || kilo <= 0) return null;
  return Math.round(kilo * 1_000);
}

/**
 * Tick marks at their exact axis positions. Labels sit centred on the tick, the
 * start label is left-aligned and "Model max" right-aligned at the end. Labels
 * that would overlap a neighbour at the given track width are dropped; their
 * tick mark stays.
 */
export function contextWindowTicks(
  axis: ContextWindowAxis,
  anchors: number[],
  trackWidthPx: number,
  { charWidthPx = 6.5, gapPx = 10 }: { charWidthPx?: number; gapPx?: number } = {}
): { ticks: ContextWindowTick[]; labelled: Set<number> } {
  const ticks: ContextWindowTick[] = [
    { value: axis.min, position: 0, label: formatTokenCount(axis.min), align: 'start' },
    ...anchors
      .filter((anchor) => anchor > axis.min && anchor < axis.max)
      .map((anchor) => ({
        value: anchor,
        position: positionForValue(axis, anchor),
        label: formatTokenCount(anchor),
        align: 'center' as const
      })),
    { value: axis.max, position: 1, label: `Model max (${formatTokenCount(axis.max)})`, align: 'end' }
  ];
  const span = (tick: ContextWindowTick): [number, number] => {
    const x = tick.position * trackWidthPx;
    const width = tick.label.length * charWidthPx;
    if (tick.align === 'start') return [x, x + width];
    if (tick.align === 'end') return [x - width, x];
    return [x - width / 2, x + width / 2];
  };
  const end = span(ticks[ticks.length - 1]);
  const labelled = new Set<number>([ticks[ticks.length - 1].value]);
  let lastRight = -Infinity;
  for (const tick of ticks.slice(0, -1)) {
    const [left, right] = span(tick);
    if (left >= lastRight + gapPx && right + gapPx <= end[0]) {
      labelled.add(tick.value);
      lastRight = right;
    }
  }
  return { ticks, labelled };
}
