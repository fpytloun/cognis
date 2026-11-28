// Table footer aggregate IDs. Kept apart from rich-value-format so column
// parsing on the chat's critical path does not pull in the unit catalog.

export const FOOTER_AGGREGATES = ['sum', 'avg', 'min', 'max', 'count'] as const;
export type FooterAggregate = (typeof FOOTER_AGGREGATES)[number];
export const FOOTER_LABELS: Record<FooterAggregate, string> = {
  sum: 'Sum',
  avg: 'Average',
  min: 'Min',
  max: 'Max',
  count: 'Count',
};

export function isFooterAggregate(value: unknown): value is FooterAggregate {
  return typeof value === 'string' && (FOOTER_AGGREGATES as readonly string[]).includes(value);
}
