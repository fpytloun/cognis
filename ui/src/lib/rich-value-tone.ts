// Status tones and number-format resolution for Rich deliverables. Kept apart from
// rich-value-format.ts so eager blocks that only show a tone do not load the unit catalog.

export interface NumberFormatSpec {
  locale?: string;
  grouping?: string;
}

/** Locale (undefined = viewer locale) and optional grouping-separator override. */
export interface ResolvedNumberFormat {
  locale: string | undefined;
  grouping: string | null;
}

export const DEFAULT_NUMBER_FORMAT: ResolvedNumberFormat = { locale: undefined, grouping: null };

// Accessible names of status tones by document language; English for any other language.
// Mirrors TONE_LABELS in value_format.py.
const TONE_LABELS: Record<string, Record<string, string>> = {
  en: { positive: 'OK', warning: 'Warning', critical: 'Critical', info: 'Information' },
  cs: { positive: 'V pořádku', warning: 'Upozornění', critical: 'Kritické', info: 'Informace' },
};
const TONE_ALIASES: Record<string, string> = { success: 'positive', danger: 'critical' };

/** Canonical status tone (aliases resolved), or null for neutral and unknown values. */
export function statusTone(tone: unknown): string | null {
  if (typeof tone !== 'string') return null;
  const canonical = TONE_ALIASES[tone] ?? tone;
  return canonical in TONE_LABELS.en ? canonical : null;
}

/**
 * Accessible name of a status tone in the document locale (viewer language when unset), with
 * the language it is written in for its ``lang`` attribute. Mirrors ``tone_label``.
 */
export function toneLabel(tone: unknown, locale: string | undefined): { lang: string; label: string } | null {
  const canonical = statusTone(tone);
  if (!canonical) return null;
  const requested = (locale ?? (typeof navigator === 'undefined' ? 'en' : navigator.language)).split('-')[0].toLowerCase();
  const lang = requested in TONE_LABELS ? requested : 'en';
  return { lang, label: TONE_LABELS[lang][canonical] };
}

/** Merge ``number_format`` objects; later layers override earlier ones. */
export function resolveNumberFormat(...layers: unknown[]): ResolvedNumberFormat {
  let locale: string | undefined;
  let grouping: string | null = null;
  for (const layer of layers) {
    if (!layer || typeof layer !== 'object' || Array.isArray(layer)) continue;
    const record = layer as Record<string, unknown>;
    if (typeof record.locale === 'string' && record.locale.trim()) locale = record.locale.trim();
    if (typeof record.grouping === 'string') grouping = record.grouping;
  }
  return { locale, grouping };
}
