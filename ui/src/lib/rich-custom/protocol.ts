/**
 * Message contract between a custom block frame and its viewer.
 *
 * The frame is untrusted agent code in an opaque-origin sandbox. Everything it
 * sends is parsed here first: exact key sets, plain JSON only, bounded size,
 * declared names only. The viewer never sends it credentials, URLs or data the
 * block did not declare.
 */
import type { RichParameter } from '$lib/rich-deliverable';
import type { ActionDefinition, ActionInput } from '$lib/components/rich/actions';
import { cropRegion } from '$lib/components/rich/image-crop';

export const CUSTOM_CHANNEL = 'cognis-custom/1';
export const CUSTOM_FRAME_PATH = '/api/v1/deliverables/custom-frame';
export const MAX_MESSAGE_CHARS = 65_536;
export const MIN_FRAME_HEIGHT = 80;
export const MAX_FRAME_HEIGHT = 4000;
export const DEFAULT_FRAME_HEIGHT = 320;
export const MAX_LINK_CHARS = 2048;
const NAME = /^[A-Za-z][A-Za-z0-9_]{0,47}$/;
const DATE_PRESET = /^(?:today|this_week|last_week|this_month|last_month|this_year|last_year|last_[1-9][0-9]{0,3}_days)$/;

export type FrameMessage =
  | { type: 'ready' }
  | { type: 'resize'; height: number }
  | { type: 'set_params'; request: number; params: Record<string, unknown> }
  /** `activated`: the frame shell saw a gesture inside the view (stamped by the shell). */
  | { type: 'run_action'; request: number; name: string; inputs: Record<string, unknown>; activated: boolean }
  | { type: 'open_link'; request: number; url: string; activated: boolean }
  | { type: 'error'; message: string }
  | { type: 'navigated' };

const KEYS: Record<FrameMessage['type'], string> = {
  ready: 'channel,type',
  resize: 'channel,height,instance,type',
  set_params: 'channel,instance,params,request,type',
  run_action: 'activated,channel,inputs,instance,name,request,type',
  open_link: 'activated,channel,instance,request,type,url',
  error: 'channel,instance,message,type',
  navigated: 'channel,instance,type',
};

function isRecord(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

/** Only JSON shapes cross the bridge: no Blob, Map, Date or cyclic values, bounded depth. */
export function isPlainJson(value: unknown, depth = 0, budget = { nodes: 0 }): boolean {
  if (++budget.nodes > 10_000 || depth > 16) return false;
  if (value === null || typeof value === 'boolean' || typeof value === 'string') return true;
  if (typeof value === 'number') return Number.isFinite(value);
  if (Array.isArray(value)) {
    // every() skips holes and side properties; only dense, index-only arrays pass.
    if (value.length > 10_000) return false;
    const keys = Object.keys(value);
    if (keys.length !== value.length || !keys.every((key, index) => key === String(index))) return false;
    return value.every(item => isPlainJson(item, depth + 1, budget));
  }
  return isRecord(value) && Object.values(value).every(item => isPlainJson(item, depth + 1, budget));
}

function boundedRecord(value: unknown): value is Record<string, unknown> {
  return isRecord(value) && Object.keys(value).length <= 24 && Object.keys(value).every(key => NAME.test(key));
}

/** Parse one frame message; anything outside the contract is dropped as null. */
export function parseFrameMessage(data: unknown, instance: string | null): FrameMessage | null {
  if (!isRecord(data) || data.channel !== CUSTOM_CHANNEL || typeof data.type !== 'string') return null;
  const type = data.type as FrameMessage['type'];
  if (!Object.hasOwn(KEYS, type) || Object.keys(data).sort().join(',') !== KEYS[type]) return null;
  if (!isPlainJson(data) || JSON.stringify(data).length > MAX_MESSAGE_CHARS) return null;
  if (type === 'ready') return instance === null ? { type } : null;
  if (instance === null || data.instance !== instance) return null;
  const request = data.request;
  const validRequest = Number.isSafeInteger(request) && (request as number) > 0;
  switch (type) {
    case 'resize':
      return typeof data.height === 'number' ? { type, height: data.height } : null;
    case 'set_params':
      return validRequest && boundedRecord(data.params) ? { type, request: request as number, params: data.params } : null;
    case 'run_action':
      return validRequest && typeof data.name === 'string' && NAME.test(data.name) && boundedRecord(data.inputs)
        && typeof data.activated === 'boolean'
        ? { type, request: request as number, name: data.name, inputs: data.inputs, activated: data.activated } : null;
    case 'open_link':
      return validRequest && typeof data.url === 'string' && data.url.length <= MAX_LINK_CHARS
        && typeof data.activated === 'boolean'
        ? { type, request: request as number, url: data.url, activated: data.activated } : null;
    case 'error':
      return typeof data.message === 'string' && data.message.length <= 300 ? { type, message: data.message } : null;
    case 'navigated':
      return { type };
  }
  return null;
}

/**
 * The http(s) URL `cognis.openLink` may open: no credentials, its host one of the block's
 * declared `links` hosts or their subdomains (rich_custom.py validates the list). Returns
 * the normalized URL to open, or null.
 */
export function allowedLink(raw: string, hosts: readonly string[]): string | null {
  if (raw.length > MAX_LINK_CHARS || !/^https?:\/\//i.test(raw)) return null;
  let url: URL;
  try { url = new URL(raw); } catch { return null; }
  if ((url.protocol !== 'https:' && url.protocol !== 'http:') || url.username || url.password) return null;
  const host = url.hostname;
  return hosts.some(allowed => host === allowed || host.endsWith(`.${allowed}`)) ? url.href : null;
}

function scalarChoice(value: unknown, options: unknown[] | null): boolean {
  return (typeof value === 'string' || typeof value === 'number') && (options === null || options.includes(value));
}

const DAY_MS = 86_400_000;
const OFFSET_DATETIME = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d{1,6})?)?(?:Z|[+-](\d{2}):(\d{2}))$/;

/** An ISO instant with an offset whose fields Python's `fromisoformat` accepts as written. */
export function offsetInstant(value: unknown): value is string {
  const match = typeof value === 'string' ? OFFSET_DATETIME.exec(value) : null;
  if (!match) return false;
  const [year, month, day, hour, minute, second = 0, offsetHour = 0, offsetMinute = 0] = match.slice(1)
    .map(part => part === undefined ? undefined : Number(part)) as number[];
  // Day 0 of the next month is the last day of this one.
  const days = new Date(Date.UTC(year, month, 0)).getUTCDate();
  return year >= 1 && month >= 1 && month <= 12 && day >= 1 && day <= days
    && hour <= 23 && minute <= 59 && second <= 59 && offsetHour <= 23 && offsetMinute <= 59;
}
// The longest interval each preset can resolve to (resolve_date_preset in rich_evaluation.py).
const PRESET_DAYS: Record<string, number> = {
  today: 1, this_week: 7, last_week: 7, this_month: 31, last_month: 31, this_year: 366, last_year: 366,
};

/**
 * The wall time of an instant in `zone`, as evaluation compares it: Python compares two
 * datetimes in the same zone by local time, so the repeated autumn hour orders as equal.
 */
const wallClocks = new Map<string, Intl.DateTimeFormat>();
function zoneWallTime(instant: number, zone: string): { day: number; key: string } {
  let clock = wallClocks.get(zone);
  if (!clock) {
    clock = new Intl.DateTimeFormat('en-CA', {
      timeZone: zone, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit',
    });
    wallClocks.set(zone, clock);
  }
  const parts = Object.fromEntries(clock.formatToParts(new Date(instant)).map(part => [part.type, part.value]));
  const date = `${parts.year}-${parts.month}-${parts.day}`;
  const millis = String(((instant % 1000) + 1000) % 1000).padStart(3, '0');
  return { day: Date.parse(`${date}T00:00:00Z`) / DAY_MS, key: `${date}T${parts.hour}:${parts.minute}:${parts.second}.${millis}` };
}

/**
 * The date ranges evaluation accepts, checked the same way: a preset that cannot exceed the
 * span, or two offset-qualified instants whose wall times in the document's zone run forward
 * and whose calendar days are at most `maxSpanDays` apart. Presets only where allowed.
 */
function dateRange(value: unknown, maxSpanDays: number | undefined, zone: string, presets: boolean): boolean {
  if (typeof value === 'string') {
    if (!presets || !DATE_PRESET.test(value)) return false;
    const days = PRESET_DAYS[value] ?? Number(/^last_(\d+)_days$/.exec(value)?.[1]);
    return maxSpanDays === undefined || days <= maxSpanDays;
  }
  if (!Array.isArray(value) || value.length !== 2 || !value.every(offsetInstant)) return false;
  try {
    const [start, end] = value.map(item => zoneWallTime(Date.parse(item), zone));
    return end.key > start.key && (maxSpanDays === undefined || end.day - start.day <= maxSpanDays);
  } catch {
    return false;
  }
}

/** Viewer-side check of a parameter value, mirroring evaluation, which validates it again. */
export function paramValueError(
  name: string, definition: RichParameter | undefined, value: unknown, options: unknown[] | null, zone = 'UTC',
): string | null {
  if (!definition) return `Parameter ${name} is not declared.`;
  const valid = (() => {
    switch (definition.type) {
      case 'enum':
        return definition.multiple
          ? Array.isArray(value) && value.length <= 2000 && value.every(item => scalarChoice(item, options))
          : scalarChoice(value, options);
      case 'boolean': return typeof value === 'boolean';
      case 'number': {
        const whole = (definition as { integer?: boolean; display?: string }).integer
          || (definition as { display?: string }).display === 'stars';
        return typeof value === 'number' && Number.isFinite(value) && value >= definition.min && value <= definition.max
          && (!whole || Number.isInteger(value));
      }
      case 'text': return typeof value === 'string' && value.length <= definition.max_length;
      case 'date_range': return dateRange(value, definition.max_span_days, zone, true);
    }
    return false;
  })();
  return valid ? null : `Value for ${name} is outside its declared type or bounds.`;
}

function inputValid(input: ActionInput, value: unknown, options: unknown[] | null, zone: string): boolean {
  switch (input.type) {
    case 'number':
      return (value === null && input.required === false)
        || (typeof value === 'number' && Number.isFinite(value) && value >= input.min && value <= input.max
          && (!input.integer || Number.isInteger(value)));
    case 'text': return typeof value === 'string' && value.length <= input.max_length;
    case 'boolean': return typeof value === 'boolean';
    case 'enum':
      return input.multiple
        ? Array.isArray(value) && value.every(item => scalarChoice(item, options))
        : scalarChoice(value, options);
    case 'datetime': return typeof value === 'string' && value.length <= 64 && !Number.isNaN(Date.parse(value));
    case 'image_crop': return (value === null && input.required === false) || cropRegion(value) !== null;
    // A view gives absolute ranges, so the confirmation shows the interval that will run.
    case 'date_range': return dateRange(value, (input as { max_span_days?: number }).max_span_days, zone, false);
    default: return false;
  }
}

/** Viewer-side check of frame-supplied action inputs; admission validates them again. */
export function actionInputsError(
  name: string, definition: ActionDefinition | undefined, inputs: Record<string, unknown>,
  options: Record<string, unknown[]> = {}, zone = 'UTC',
): string | null {
  if (!definition) return `Action ${name} is not declared for this view.`;
  const declared = definition.inputs ?? {};
  for (const [key, value] of Object.entries(inputs)) {
    const input = declared[key];
    if (!input) return `Input ${key} is not declared for ${name}.`;
    const choices = input.type === 'enum' ? (Array.isArray(input.options) ? input.options : options[key] ?? null) : null;
    if (!inputValid(input, value, choices, zone)) return `Input ${key} is outside its declared type or bounds.`;
  }
  return null;
}

/** Declared action metadata for the frame: labels and input types, never workflows or prompts. */
export function frameActionMetadata(
  names: string[], definitions: Record<string, ActionDefinition>, options: Record<string, Record<string, unknown[]>> = {},
): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const name of names) {
    const definition = definitions[name];
    if (!definition) continue;
    const inputs: Record<string, unknown> = {};
    for (const [key, input] of Object.entries(definition.inputs ?? {})) {
      if (input.type === 'file') continue;
      const { label, description, ...shape } = input as ActionInput & { label?: string | null; description?: string | null };
      const entry: Record<string, unknown> = { ...shape, label: label ?? null, description: description ?? null };
      if (input.type === 'enum' && !Array.isArray(input.options)) entry.options = options[name]?.[key] ?? [];
      if (entry.default && typeof entry.default === 'object' && 'bind' in (entry.default as object)) delete entry.default;
      inputs[key] = entry;
    }
    result[name] = {
      label: definition.label, description: definition.description ?? null, confirm: Boolean(definition.confirm),
      one_click: definition.confirm_in_view === false, inputs,
    };
  }
  return result;
}
