import { fireEvent, render as renderComponent, screen, waitFor } from '@testing-library/svelte';
import { beforeAll, describe, expect, it, vi } from 'vitest';

import RichDeliverable from './RichDeliverable.svelte';
import './RichChart.svelte';
import { requireRichScenario } from '$lib/rich-scenarios/registry';

const richDeliverableDataScenario = requireRichScenario('interactive-data-dashboard');

beforeAll(async () => {
  // Lazily loaded blocks: transform them up front so the first findByText is not a cold start.
  await import('./blocks/FilterBlock.svelte');
  await import('./blocks/MetricBlock.svelte');
});

function render(_: typeof RichDeliverable, props: { payload: unknown; surface?: 'embedded' | 'standalone' } & Record<string, unknown>) {
  return renderComponent(RichDeliverable, { surface: 'standalone', ...props });
}

vi.mock('chart.js/auto', () => ({
  default: class ChartMock {
    data = { labels: [], datasets: [] };
    options = {};
    config = { type: 'line' };

    constructor(_canvas: HTMLCanvasElement, config: { type: string; data: unknown; options: unknown }) {
      this.config.type = config.type;
      this.data = config.data as typeof this.data;
      this.options = config.options ?? {};
    }

    update() {}
    destroy() {}
    getElementsAtEventForMode() {
      return [{ index: 0, datasetIndex: 0 }];
    }
  },
}));

describe('RichDeliverable data/dashboard rendering', () => {
  it('never exposes deferred fields or options before evaluation arrives', async () => {
    const bind = { bind: '{{ data.coffee.value }}' };
    const query = { query: 'SELECT value FROM coffee' };
    const { container } = render(RichDeliverable, { payload: {
      params: { origin: { type: 'enum', default: null, options: { source: 'coffee', column: 'origin' } } },
      blocks: [
        { type: 'metric', title: 'Stock', value: bind, delta: query },
        { type: 'dashboard', blocks: [{ type: 'metric', title: 'Spend', value: query, delta: bind }] },
        { type: 'markdown', content: bind },
        { type: 'key_value', items: [{ label: 'Roaster', value: query }] },
        { type: 'status_grid', items: [{ title: 'Supply', value: bind }] },
        { type: 'status_grid', items: bind },
        { type: 'chart', series: query },
        { type: 'table', rows: bind },
        { type: 'data_table', rows: query },
        { type: 'select', title: 'Origin', param: 'origin', options: bind },
      ],
    } });
    expect(await screen.findByText('Stock')).toBeVisible();
    expect(screen.getAllByLabelText('Loading value')).toHaveLength(2);
    expect(screen.getAllByRole('status').length).toBeGreaterThanOrEqual(6);
    expect(container.textContent).not.toMatch(/bind|query|\{\{|\[object Object\]/);
    expect(screen.getByText('Spend')).toBeVisible();
  });

  it('previews declared parameter defaults before a document has been saved', async () => {
    render(RichDeliverable, { payload: {
      params: { delivered: { type: 'boolean', default: true } },
      blocks: [{ type: 'toggle', title: 'Delivered only', param: 'delivered' }],
    } });
    const toggle = await screen.findByRole('button', { name: 'On' });
    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    await fireEvent.click(toggle);
    expect(toggle).toHaveTextContent('Off');
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
  });

  it('renders dashboard, chart controls, and incident checklist without unsupported fallback', async () => {
    render(RichDeliverable, {
      title: richDeliverableDataScenario.title,
      content: richDeliverableDataScenario.content,
      payload: richDeliverableDataScenario.payload,
    });

    expect(screen.getAllByText('Service health summary').length).toBeGreaterThan(0);
    expect(screen.getByText('Availability')).toBeTruthy();
    expect(await screen.findByRole('button', { name: '7D' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Requests' })).toBeTruthy();
    expect(screen.getAllByText('Retry storm remediation').length).toBeGreaterThan(0);
    expect(screen.getByText('Remediation checklist')).toBeTruthy();
    expect(screen.queryByText(/Unsupported block:/)).toBeNull();
  });

  it('supports renderer-owned chart and disclosure interactions', async () => {
    render(RichDeliverable, {
      title: richDeliverableDataScenario.title,
      content: richDeliverableDataScenario.content,
      payload: richDeliverableDataScenario.payload,
    });

    await fireEvent.click(await screen.findByRole('button', { name: '30D' }));
    expect(screen.getByRole('button', { name: '30D' })).toHaveAttribute('aria-pressed', 'true');

    // A legend click isolates that series; the others dim, and a second click restores all.
    await fireEvent.click(screen.getByRole('button', { name: 'Errors' }));
    expect(screen.getByRole('button', { name: 'Errors' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: 'Requests' })).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByRole('button', { name: 'Show all' })).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Show all' }));
    expect(screen.getByRole('button', { name: 'Requests' })).toHaveAttribute('aria-pressed', 'true');
    await fireEvent.click(screen.getByRole('button', { name: 'Errors' }));

    await Promise.resolve();
    const chartArea = screen.getAllByRole('img', { name: 'Chart area' })[0];
    const block = chartArea.closest('[data-rich-block-type="chart"]')!;
    // Hover, tap and keys are the Chart.js canvas tooltip only; nothing is inserted below the chart.
    const before = block.innerHTML;
    await fireEvent.mouseMove(chartArea, { clientX: 10, clientY: 10 });
    await fireEvent.pointerDown(chartArea, { pointerType: 'touch', clientX: 10, clientY: 10 });
    await fireEvent.click(chartArea, { clientX: 10, clientY: 10 });
    await fireEvent.keyDown(chartArea, { key: 'Enter' });
    expect(block.innerHTML).toBe(before);

    await fireEvent.click(screen.getAllByText('Details')[0]);
    expect(screen.getByText('API gateway: 99.98%')).toBeTruthy();

    await fireEvent.click(screen.getByText('Traffic shifted'));
    expect(screen.getByText('Requests were shifted away from the degraded provider while queue depth drained.')).toBeTruthy();
  });

  it.each(['top', 'right', 'bottom', 'none'] as const)(
    'honors the %s canonical chart legend position',
    async (legendPosition) => {
      render(RichDeliverable, {
        content: 'Chart fallback',
        payload: {
          blocks: [{
            type: 'chart',
            spec_version: 'cognis.chart.v1',
            chart_type: 'line',
            series: [
              { id: 'first', label: 'First', points: [{ x: 'A', y: 1 }] },
              { id: 'second', label: 'Second', points: [{ x: 'A', y: 2 }] },
            ],
            legend_position: legendPosition,
          }],
        },
      });

      await screen.findByText('Chart data table');
      const legend = screen.queryByRole('group', { name: 'Chart series' });
      if (legendPosition === 'none') {
        expect(legend).toBeNull();
      } else {
        expect(legend?.parentElement).toHaveClass(`legend-${legendPosition}`);
        expect(screen.getByRole('button', { name: 'First' })).toBeTruthy();
        expect(screen.getByRole('button', { name: 'Second' })).toBeTruthy();
      }
    },
  );

  it('renders donut category labels in the canonical legend', async () => {
    render(RichDeliverable, {
      content: 'Donut fallback',
      payload: {
        blocks: [{
          type: 'chart',
          spec_version: 'cognis.chart.v1',
          chart_type: 'donut',
          series: [{
            id: 'share',
            label: 'Share',
            points: [{ x: 'Chrome', y: 55 }, { x: 'Safari', y: 45 }],
          }],
          legend_position: 'bottom',
          palette_token: 'categorical',
        }],
      },
    });

    const legend = await screen.findByRole('group', { name: 'Chart series' });
    const colour = (name: string) => legend.querySelector(`[data-chart-category="${name}"]`)?.getAttribute('style');
    expect(colour('Chrome')).toMatch(/--legend-color: rgb\(/);
    expect(colour('Chrome')).not.toBe(colour('Safari'));
  });

  it('formats values with the document number format and unit, with shares and provenance in the data table', async () => {
    const { container } = render(RichDeliverable, {
      content: 'Spend',
      payload: {
        number_format: { locale: 'cs-CZ', grouping: '.' },
        blocks: [{
          type: 'chart',
          spec_version: 'cognis.chart.v1',
          chart_type: 'donut',
          title: 'Komu šly peníze',
          series: [{ id: 'series-1', unit: 'currencyCZK', points: [{ x: 'Stavba', y: 100000 }, { x: 'Stavba', y: 750000 }, { x: 'Projekt', y: 250000 }] }],
          source: 'Účetnictví',
          source_url: 'https://example.test/ledger',
          observed_at: '2026-11-26',
        }],
      },
    });

    await screen.findByText('Chart data table');
    const disclosure = container.querySelector('details.rich-chart-fallback')!;
    // A repeated category shows its last point, the one the slice plots, next to its share.
    expect(disclosure.textContent).toContain('750.000\u00a0Kč');
    expect(disclosure.textContent).not.toContain('100.000\u00a0Kč');
    expect(disclosure.textContent).toContain('75\u00a0%');
    // A lone unlabelled series is named after the chart, never by its generated id.
    expect([...disclosure.querySelectorAll('thead th')].map((th) => th.textContent)).toEqual(['Category', 'Komu šly peníze', 'Share']);
    // Provenance is the last element inside the disclosure, after the table.
    const provenance = screen.getByTestId('rich-chart-provenance');
    expect(provenance.parentElement).toBe(disclosure);
    expect(disclosure.lastElementChild).toBe(provenance);
    expect(screen.getByRole('link', { name: 'Účetnictví' })).toHaveAttribute('href', 'https://example.test/ledger');
    expect(provenance.textContent).toContain('Updated: 2026-11-26');
    const legend = screen.getByRole('group', { name: 'Chart series' });
    expect(legend.querySelector('[data-chart-category="Stavba"]')?.textContent).toContain('750.000\u00a0Kč · 75\u00a0%');
  });

  it('adds footer aggregates over all filtered numeric rows and skips pre-formatted text', async () => {
    const { container } = render(RichDeliverable, {
      content: 'Invoices',
      payload: {
        number_format: { locale: 'cs-CZ', grouping: '.' },
        blocks: [{
          type: 'data_table',
          title: 'Invoices',
          page_size: 10,
          columns: [
            { key: 'name', label: 'Supplier' },
            { key: 'amount', label: 'Amount', unit: 'currencyCZK', footer: 'sum' },
            { key: 'count', label: 'Items', footer: 'count' },
          ],
          // 12 rows over two pages; one amount is a pre-formatted string the sum skips.
          rows: Array.from({ length: 12 }, (_, index) => ({
            name: `S${index}`,
            amount: index === 11 ? '470.000 Kč' : 100000,
            count: index,
          })),
        }],
      },
    });

    await screen.findByText('Invoices');
    const footer = container.querySelector('[data-rich-block-type="data_table"] tfoot')!;
    expect(footer.textContent).toContain('Total');
    expect(footer.textContent).toContain('Sum: 1.100.000\u00a0Kč');
    expect(footer.textContent).toContain('Count: 12');
    expect(container.querySelector('tbody')?.textContent).toContain('100.000\u00a0Kč');
  });

  it('shows a unit-formatted table only once formatted, never its raw numbers', async () => {
    const { container } = render(RichDeliverable, {
      content: 'Budget',
      payload: {
        number_format: { locale: 'cs-CZ', grouping: '.' },
        blocks: [
          { type: 'table', title: 'Plain', columns: [{ key: 'name', label: 'Name' }, { key: 'qty', label: 'Qty' }], rows: [{ name: 'Bolts', qty: 1200 }] },
          {
            type: 'table',
            title: 'Budget',
            columns: [{ key: 'name', label: 'Item' }, { key: 'amount', label: 'Amount', unit: 'currencyCZK', footer: 'sum' }],
            rows: [{ name: 'Stavba', amount: 750000 }, { name: 'Projekt', amount: 250000 }],
          },
        ],
      },
    });

    // A table without units renders at once; the formatted one holds a placeholder, never raw cells.
    expect(screen.getByText('Bolts')).toBeInTheDocument();
    expect(container.querySelector('[data-loading-type="table"]')).not.toBeNull();
    expect(container.textContent).not.toContain('750000');
    await waitFor(() => expect(container.querySelector('tfoot')?.textContent).toContain('Sum: 1.000.000\u00a0Kč'));
    expect(screen.getAllByRole('table')[1].querySelector('tbody')?.textContent).toContain('750.000\u00a0Kč');
    expect(container.querySelector('[data-loading-type="table"]')).toBeNull();
    expect(container.textContent).not.toContain('750000');
  });

  it('colours a metric by tone with a marker named in the document language and a unit-formatted value', async () => {
    const { container } = render(RichDeliverable, {
      content: 'Budget',
      payload: {
        number_format: { locale: 'cs-CZ', grouping: '.' },
        blocks: [{ type: 'metric', title: 'Zbývá', value: -120000, unit: 'currencyCZK', tone: 'critical' }],
      },
    });

    await screen.findByText('Zbývá');
    expect(container.querySelector('.rich-metric')).toHaveClass('tone-critical');
    expect(screen.getByRole('img', { name: 'Kritické' })).toBeTruthy();
    expect(container.textContent?.toLowerCase()).not.toContain('critical');
    expect(container.querySelector('.rich-metric-value')?.textContent).toBe('-120.000\u00a0Kč');
  });

  it('marks a toned key-value item with a localized icon and no raw tone text', async () => {
    const { container } = render(RichDeliverable, {
      content: 'Auto',
      payload: {
        number_format: { locale: 'cs-CZ' },
        blocks: [{
          type: 'key_value',
          title: 'Stav',
          items: [
            { label: 'STK', value: 'do 22. 1. 2026 – po termínu', tone: 'critical' },
            { label: 'Pojištění', value: 'platné' },
          ],
        }],
      },
    });

    await screen.findByText('Stav');
    const [toned, plain] = container.querySelectorAll('.rich-kv dl > div');
    expect(toned).toHaveClass('tone-critical');
    expect(toned.querySelector('dd [role="img"]')).toHaveAttribute('aria-label', 'Kritické');
    expect(toned.querySelector('dd [role="img"]')).toHaveAttribute('lang', 'cs');
    expect(toned.querySelector('dd')?.textContent).toBe('do 22. 1. 2026 – po termínu');
    expect(plain.querySelector('[role="img"]')).toBeNull();
  });

  it('keeps a free-text metric unit as its label when decimals format the value', async () => {
    const { container } = render(RichDeliverable, {
      content: 'Stock',
      payload: { blocks: [{ type: 'metric', title: 'Stock', value: 12, unit: 'widgets', decimals: 2 }] },
    });

    await screen.findByText('Stock');
    const reading = container.querySelector('.metric-reading')!;
    expect(reading.querySelector('.rich-metric-value')?.textContent).toBe('12.00');
    expect(reading.textContent).toContain('widgets');
  });

  it('renders a typed delta with direction colour, a tap-to-open detail and a sparkline', async () => {
    const { container } = render(RichDeliverable, {
      payload: { number_format: { locale: 'cs-CZ' }, blocks: [{
        type: 'metric', title: 'Nájezd', value: 16500, unit: 'km',
        delta: -4.2, delta_unit: 'percent', delta_detail: '−720 km proti předchozím 12 měsícům',
        sparkline: [{ x: '2024-06-01', y: 14000 }, { x: '2025-06-01', y: 16500 }],
      }] },
    });

    await screen.findByText('Nájezd');
    const delta = container.querySelector('button.metric-delta')!;
    expect(delta).toHaveAttribute('data-delta-tone', 'critical');
    expect(delta.textContent).toContain('▼−4,2\u00a0%');
    expect(delta).toHaveAccessibleName('−4,2\u00a0%: −720 km proti předchozím 12 měsícům');
    expect(screen.queryByRole('tooltip')).toBeNull();
    await fireEvent.focusIn(delta);
    expect(await screen.findByRole('tooltip')).toHaveTextContent('−720 km proti předchozím 12 měsícům');
    expect(container.querySelectorAll('.metric-sparkline polyline')).toHaveLength(1);
  });

  const containedMetric = {
    type: 'metric', title: 'Spotřeba', value: 49.2, unit: 'massg', tone: 'positive', description: 'Průměr za 7 dní',
    delta: -3.5, delta_unit: 'percent', delta_polarity: 'lower_is_better', delta_detail: '−1,8 g proti minulému týdnu',
    sparkline: [{ x: '2026-11-01', y: 52 }, { x: '2026-11-15', y: 50.5 }, { x: '2026-11-29', y: 49.2 }],
  };
  it.each([
    ['top level', containedMetric],
    ['dashboard', { type: 'dashboard', title: 'Přehled', blocks: [containedMetric] }],
    ['grid', { type: 'grid', blocks: [containedMetric] }],
    ['columns', { type: 'columns', blocks: [containedMetric] }],
    ['stack', { type: 'stack', blocks: [containedMetric] }],
    ['section', { type: 'section', title: 'Přehled', blocks: [containedMetric] }],
  ])('renders a metric inside %s with its unit, typed delta and sparkline', async (_, block) => {
    const { container } = render(RichDeliverable, {
      payload: { number_format: { locale: 'cs-CZ' }, blocks: [block] },
    });

    await screen.findByText('Spotřeba');
    const metric = container.querySelector('.rich-metric')!;
    expect(metric).toHaveClass('tone-positive');
    expect(metric.querySelector('.rich-metric-value')?.textContent).toBe('49,2\u00a0g');
    const delta = metric.querySelector('button.metric-delta')!;
    expect(delta).toHaveAttribute('data-delta-tone', 'positive');
    expect(delta.textContent).toContain('▼−3,5\u00a0%');
    expect(delta).toHaveAccessibleName('−3,5\u00a0%: −1,8 g proti minulému týdnu');
    expect(metric.querySelectorAll('.metric-sparkline polyline')).toHaveLength(1);
    expect(metric.querySelector('p')).toHaveTextContent('Průměr za 7 dní');
    expect(container.querySelector('.rich-block-list details')).toBeNull();
  });

  it('opens the delta detail on a touch tap and closes it on a second tap', async () => {
    const { container } = render(RichDeliverable, {
      payload: { blocks: [{ type: 'metric', title: 'Km', value: 1, delta: 2, delta_unit: 'percent', delta_detail: '+20 km' }] },
    });

    await screen.findByText('Km');
    const delta = container.querySelector('button.metric-delta')!;
    await fireEvent.pointerDown(delta, { pointerType: 'touch' });
    expect(await screen.findByRole('tooltip')).toHaveTextContent('+20 km');
    await fireEvent.pointerDown(delta, { pointerType: 'touch' });
    expect(screen.queryByRole('tooltip')).toBeNull();
  });

  it('keeps a text delta in the old markup and style', async () => {
    const { container } = render(RichDeliverable, {
      payload: { blocks: [{ type: 'metric', title: 'Stock', value: 3, delta: 'up vs last week' }] },
    });

    await screen.findByText('Stock');
    expect(container.querySelector('.metric-delta-wrap')).toBeNull();
    expect(container.querySelector('.metric-reading > em.metric-delta')).toHaveTextContent('up vs last week');
  });

  it('keeps a plain numeric delta without delta_unit as text', async () => {
    const { container } = render(RichDeliverable, {
      payload: { blocks: [{ type: 'metric', title: 'Stock', value: 3, delta: 1.0 }] },
    });

    await screen.findByText('Stock');
    const delta = container.querySelector('.metric-delta')!;
    expect(delta.tagName).toBe('EM');
    expect(delta.textContent).toBe('+1');
    expect(delta).not.toHaveAttribute('data-delta-tone');
    expect(container.querySelector('.metric-sparkline')).toBeNull();
  });
});

