/** Reactive mount props, so the fixture can deliver new rows like a live data update. */
export function liveProps<T extends object>(value: T): T {
  const props = $state(value);
  return props;
}
