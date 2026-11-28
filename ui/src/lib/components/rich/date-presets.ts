import type { TimeRangeLocale } from '$lib/time-range';

/** Calendar presets and their longest span; mirrors `CALENDAR_DATE_PRESETS` on the server. */
export const CALENDAR_DATE_PRESETS: Record<string, { label: Record<TimeRangeLocale, string>; span: number }> = {
  today: { label: { en: 'Today', cs: 'Dnes' }, span: 1 },
  this_week: { label: { en: 'This week', cs: 'Tento týden' }, span: 7 },
  last_week: { label: { en: 'Last week', cs: 'Minulý týden' }, span: 7 },
  this_month: { label: { en: 'This month', cs: 'Tento měsíc' }, span: 31 },
  last_month: { label: { en: 'Last month', cs: 'Minulý měsíc' }, span: 31 },
  this_year: { label: { en: 'This year', cs: 'Tento rok' }, span: 366 },
  last_year: { label: { en: 'Last year', cs: 'Minulý rok' }, span: 366 },
};

export interface DateRangeDefinition { default?: string | [string, string]; max_span_days: number; presets?: string[] | null }

function lastDays(days: number, locale: TimeRangeLocale): string {
  if (locale === 'en') return `Last ${days} days`;
  if (days === 1) return 'Poslední den';
  // Czech plural: 2–4 dny, otherwise dní.
  return days % 10 >= 2 && days % 10 <= 4 && (days % 100 < 10 || days % 100 >= 20)
    ? `Poslední ${days} dny` : `Posledních ${days} dní`;
}

export function datePresetLabel(preset: string, locale: TimeRangeLocale = 'en'): string {
  const days = /^last_(\d+)_days$/.exec(preset)?.[1];
  return days ? lastDays(Number(days), locale) : CALENDAR_DATE_PRESETS[preset]?.label[locale] ?? preset;
}

/** Declared presets, or the default preset followed by every calendar preset that fits. */
export function datePresetChoices(definition: DateRangeDefinition): string[] {
  if (definition.presets?.length) return definition.presets;
  const calendar = Object.entries(CALENDAR_DATE_PRESETS)
    .filter(([, preset]) => preset.span <= definition.max_span_days)
    .map(([name]) => name);
  const fallback = typeof definition.default === 'string' ? [definition.default] : [];
  return [...fallback.filter(name => !calendar.includes(name)), ...calendar];
}
