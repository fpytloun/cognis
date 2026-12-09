import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, expect, it, vi } from 'vitest';
import RichDeliverable from './RichDeliverable.svelte';

vi.mock('$lib/feedback/transport', async (original) => ({
  ...await original<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(async () => ({ items: [], can_act: false, can_inspect: false })),
}));

const id = 'dlv_' + 'a'.repeat(32);
const payload = {
  title: 'Studio',
  data_sources: { state: { artifact: 'art_' + 'b'.repeat(32) } },
  params: {
    rated: { type: 'boolean', default: false },
    other: { type: 'boolean', default: false },
  },
  pages: [
    { id: 'overview', title: 'Overview', blocks: [{ type: 'markdown', content: '## Notes\nUnfiltered content.' }] },
    { id: 'data', title: 'Data', blocks: [
      { type: 'toggle', title: 'Rated only', param: 'rated' },
      { type: 'metric', label: 'Selected beans', value: { bind: '{{ params.rated }}' } },
    ] },
    { id: 'shared', title: 'Shared', blocks: [{ type: 'toggle', title: 'Rated only', param: 'rated' }] },
    { id: 'other', title: 'Other', blocks: [{ type: 'toggle', title: 'Another filter', param: 'other' }] },
  ],
};
let saved: Record<string, unknown> | undefined;
beforeAll(async () => {
  await Promise.all([import('./blocks/MetricBlock.svelte'), import('./blocks/FilterBlock.svelte'),
    import('../ui/ChoiceMenu.svelte'), import('../ui/TimeRangePicker.svelte'),
    import('./blocks/DisclosureBlock.svelte'), import('./blocks/MarkdownBlock.svelte')]);
});
beforeEach(() => {
  saved = undefined;
  history.replaceState({}, '', '/dashboard');
  localStorage.clear();
  vi.stubGlobal('EventSource', class { close() {} addEventListener() {} });
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith('/defaults')) {
      saved = JSON.parse(String(init?.body)).params;
      return Response.json({});
    }
    const params = { rated: false, other: false,
      ...JSON.parse(new URL(String(input), location.origin).searchParams.get('params') ?? '{}') };
    return Response.json({
      deliverable_id: id, params, options: {}, invalid_params: [], source_vector: {},
      default_params: { rated: false, other: false }, evaluated_at: '2026-11-14T00:00:00Z',
      blocks: { '$.pages[1].blocks[1]': { status: 'fresh', fields: { value: params.rated ? 250 : 750 } } },
    }, { headers: { 'X-Rich-Can-Edit': 'true' } });
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each(['standalone', 'embedded'] as const)('deep-links %s pages and scopes synced controls, counts and saved defaults to the authored page', async (surface) => {
  history.replaceState({}, '', '/dashboard#data');
  render(RichDeliverable, { props: { payload, instanceId: id, surface, standaloneUrl: '/view' } });
  expect(await screen.findByText('750')).toBeVisible();
  expect(await screen.findByRole('tab', { name: 'Data' })).toHaveAttribute('aria-selected', 'true');
  await fireEvent.click(within(screen.getByRole('group', { name: 'Rated only' })).getByRole('button', { name: 'Off' }));
  expect(await screen.findByText('250')).toBeVisible();
  await fireEvent.click(screen.getByRole('tab', { name: 'Other' }));
  expect(screen.queryByText('1 active')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Save filters as defaults' })).toBeNull();
  await fireEvent.click(within(await screen.findByRole('group', { name: 'Another filter' })).getByRole('button', { name: 'Off' }));
  await screen.findByLabelText('1 active filters');
  await fireEvent.click(screen.getByRole('tab', { name: 'Shared' }));
  expect(await within(await screen.findByRole('group', { name: 'Rated only' })).findByRole('button', { name: 'On' })).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByLabelText('1 active filters')).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Save filters as defaults' }));
  await waitFor(() => expect(saved).toEqual({ rated: true }));
  await fireEvent.click(screen.getByRole('tab', { name: 'Overview' }));
  expect(location.hash).toBe('#overview');
  expect(await screen.findByText('Unfiltered content.')).toBeVisible();
  expect(screen.queryByText(/active/)).toBeNull();
  expect(screen.queryByRole('checkbox')).toBeNull();
  expect(screen.queryByText('Filters')).toBeNull();
  history.replaceState(history.state, '', '/dashboard#data');
  window.dispatchEvent(new PopStateEvent('popstate'));
  expect(await screen.findByText('250')).toBeVisible();
});

it('tabs expose one panel with keyboard navigation and retain the choice across page changes', async () => {
  render(RichDeliverable, { props: { instanceId: id, surface: 'standalone', payload: {
    title: 'Alternatives', pages: [
      { id: 'first', title: 'First page', blocks: [{ type: 'tabs', title: 'Alternatives', items: [
        { title: 'Alpha', blocks: [{ type: 'markdown', content: 'Alpha content.' }] },
        { title: 'Beta', blocks: [{ type: 'markdown', content: 'Beta content.' }] },
      ] }] },
      { id: 'second', title: 'Second page', blocks: [{ type: 'markdown', content: 'Other page.' }] },
    ],
  } } });
  const tabs = await screen.findByRole('tablist', { name: 'Alternatives' });
  await fireEvent.keyDown(within(tabs).getByRole('tab', { name: 'Alpha' }), { key: 'End' });
  await waitFor(() => expect(within(tabs).getByRole('tab', { name: 'Beta' })).toHaveFocus());
  expect(await screen.findByText('Beta content.')).toBeVisible();
  expect(screen.getByText('Alpha content.')).not.toBeVisible();
  await fireEvent.click(await screen.findByRole('tab', { name: 'Second page' }));
  await fireEvent.click(await screen.findByRole('tab', { name: 'First page' }));
  expect(await screen.findByText('Beta content.')).toBeVisible();
  await fireEvent.keyDown(await screen.findByRole('tab', { name: 'Beta' }), { key: 'Home' });
  expect(await screen.findByText('Alpha content.')).toBeVisible();
  expect(screen.getByText('Beta content.')).not.toBeVisible();
});

const headed = (first: Record<string, unknown>) => ({
  title: 'Proposal', metadata: { subtitle: 'Three options.', badges: ['Draft'] },
  pages: [
    { id: 'overview', title: 'Overview', blocks: [first, { type: 'markdown', content: 'Overview text.' }] },
    { id: 'option', title: 'Option', blocks: [{ type: 'markdown', content: 'Option text.' }] },
  ],
});

it.each(['standalone', 'embedded'] as const)('%s: a hero opening the first page is the one header above the page bar on every page', async (surface) => {
  render(RichDeliverable, { props: { payload: headed({ type: 'hero', title: 'Edge without internet' }), instanceId: id, surface, standaloneUrl: '/view' } });
  const header = await screen.findByTestId('rich-document-header');
  const bar = await screen.findByRole('tablist', { name: 'Document pages' });
  expect(header.compareDocumentPosition(bar) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(within(header).getByText('Edge without internet')).toBeInTheDocument();
  expect(await screen.findByText('Overview text.')).toBeVisible();
  await fireEvent.click(screen.getByRole('tab', { name: 'Option' }));
  expect(await screen.findByText('Option text.')).toBeVisible();
  expect(screen.getAllByTestId('rich-document-header')).toHaveLength(1);
  expect(screen.getAllByText('Edge without internet')).toHaveLength(1);
  await fireEvent.click(screen.getByRole('tab', { name: 'Overview' }));
  expect(screen.getAllByText('Edge without internet')).toHaveLength(1);
});

it('without an identity block the title, lede and badges head every page, above the page bar', async () => {
  render(RichDeliverable, { props: { payload: headed({ type: 'markdown', content: 'Intro.' }), instanceId: id, surface: 'standalone', standaloneUrl: '/view' } });
  const header = await screen.findByTestId('rich-document-header');
  for (const page of ['Overview', 'Option']) {
    await fireEvent.click(await screen.findByRole('tab', { name: page }));
    expect(within(header).getByRole('heading', { name: 'Proposal' })).toBeInTheDocument();
    expect(within(header).getByText('Three options.')).toBeInTheDocument();
    expect(within(header).getByText('Draft')).toBeInTheDocument();
  }
  expect(header.compareDocumentPosition(screen.getByRole('tablist', { name: 'Document pages' })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

it('a leading title line heads every page and the rest of its block keeps its headings in the contents', async () => {
  render(RichDeliverable, { props: { instanceId: id, surface: 'standalone', standaloneUrl: '/view', payload: {
    title: 'Proposal', metadata: { toc: { enabled: true } }, pages: [
      { id: 'overview', title: 'Overview', blocks: [{ type: 'markdown', content: '# Edge without internet\n\n## Setup\n\nSetup text.' }] },
      { id: 'option', title: 'Option', blocks: [{ type: 'markdown', content: 'Option text.' }] },
    ],
  } } });
  const header = await screen.findByTestId('rich-document-header');
  expect(within(header).getByRole('heading', { name: 'Edge without internet' })).toBeInTheDocument();
  expect(within(header).queryByText('Setup')).toBeNull();
  expect(await screen.findByRole('heading', { name: 'Setup' })).toHaveAttribute('id');
  await fireEvent.click(await screen.findByRole('tab', { name: 'Option' }));
  expect(await screen.findByText('Option text.')).toBeVisible();
  expect(within(screen.getByTestId('rich-document-header')).getByRole('heading', { name: 'Edge without internet' })).toBeInTheDocument();
  expect(screen.queryByRole('heading', { name: 'Setup' })).toBeNull();
});

it('a title line keeps the link reference definitions of its Markdown block', async () => {
  render(RichDeliverable, { props: { instanceId: id, surface: 'standalone', standaloneUrl: '/view', payload: {
    title: 'Proposal', pages: [
      { id: 'overview', title: 'Overview', blocks: [{ type: 'markdown', content: '# [Setup guide][guide]\n\nBody text.\n\n[guide]: https://example.com/setup' }] },
      { id: 'option', title: 'Option', blocks: [{ type: 'markdown', content: 'Option text.' }] },
    ],
  } } });
  const header = await screen.findByTestId('rich-document-header');
  expect(within(header).getByRole('link', { name: 'Setup guide' })).toHaveAttribute('href', 'https://example.com/setup');
});

it('evaluates only the shown page, reuses loaded pages and reloads them after a filter change', async () => {
  const requested: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), location.origin);
    const page = url.searchParams.get('page') ?? 'document';
    const params = { rated: false, ...JSON.parse(url.searchParams.get('params') ?? '{}') };
    requested.push(`${page}:${params.rated}`);
    const blocks = page === 'overview'
      ? { '$.pages[0].blocks[0]': { status: 'fresh', fields: { value: 100 } } }
      : { '$.pages[1].blocks[1]': { status: 'fresh', fields: { value: params.rated ? 20 : 200 } } };
    return Response.json({
      deliverable_id: id, params, options: {}, invalid_params: [], source_vector: {},
      default_params: { rated: false }, evaluated_at: '2026-11-26T00:00:00Z', blocks,
    });
  }));
  render(RichDeliverable, { props: { instanceId: id, surface: 'standalone', standaloneUrl: '/view', payload: {
    title: 'Ledger',
    data_sources: payload.data_sources,
    params: { rated: { type: 'boolean', default: false } },
    pages: [
      { id: 'overview', title: 'Overview', blocks: [{ type: 'metric', label: 'Total', value: { query: 'SELECT 1 AS value FROM state' } }] },
      { id: 'detail', title: 'Detail', blocks: [
        { type: 'toggle', title: 'Rated only', param: 'rated' },
        { type: 'metric', label: 'Rated', value: { query: 'SELECT 2 AS value FROM state' } },
      ] },
    ],
  } } });
  expect(await screen.findByText('100')).toBeVisible();
  expect(requested).toEqual(['overview:false']);

  await fireEvent.click(screen.getByRole('tab', { name: 'Detail' }));
  expect(await screen.findByText('200')).toBeVisible();
  await fireEvent.click(screen.getByRole('tab', { name: 'Overview' }));
  expect(await screen.findByText('100')).toBeVisible();
  expect(requested).toEqual(['overview:false', 'detail:false']);

  // A filter is document-wide: it reloads the shown page now and the other page when shown.
  await fireEvent.click(screen.getByRole('tab', { name: 'Detail' }));
  await fireEvent.click(within(await screen.findByRole('group', { name: 'Rated only' })).getByRole('button', { name: 'Off' }));
  expect(await screen.findByText('20')).toBeVisible();
  expect(requested).toEqual(['overview:false', 'detail:false', 'detail:true']);
  await fireEvent.click(screen.getByRole('tab', { name: 'Overview' }));
  await waitFor(() => expect(requested).toEqual(['overview:false', 'detail:false', 'detail:true', 'overview:true']));
  expect(await screen.findByText('100')).toBeVisible();
});

it('offline HTML navigates document pages but keeps authored tab panels expanded and live controls hidden', async () => {
  history.replaceState({}, '', '/dashboard#data');
  render(RichDeliverable, { props: { instanceId: id, surface: 'standalone', exportMode: true, payload: {
    title: 'Export', pages: [
      { id: 'overview', title: 'Overview', blocks: [{ type: 'markdown', content: 'First page.' }] },
      { id: 'data', title: 'Data', blocks: [{ type: 'tabs', items: [
        { title: 'Alpha', content: 'First alternative.' }, { title: 'Beta', content: 'Second alternative.' },
      ] }, { type: 'actions', items: [{ run: 'refresh', label: 'Refresh ledger' }] }] },
    ],
    actions: { refresh: { label: 'Refresh ledger' } },
    chat: {},
  } } });
  const pages = await screen.findByRole('tablist', { name: 'Document pages' });
  expect(within(pages).getByRole('tab', { name: 'Data' })).toHaveAttribute('aria-selected', 'true');
  expect(await screen.findByText('First alternative.')).toBeVisible();
  expect(screen.getByText('Second alternative.')).toBeVisible();
  expect(screen.queryByText('First page.')).not.toBeInTheDocument();
  expect(screen.getAllByRole('tablist')).toEqual([pages]);
  expect(screen.queryByRole('button', { name: /refresh ledger|document actions|chat|comments/i })).not.toBeInTheDocument();

  await fireEvent.click(within(pages).getByRole('tab', { name: 'Overview' }));
  expect(location.hash).toBe('#overview');
  const panel = await screen.findByRole('tabpanel', { name: 'Overview' });
  expect(await within(panel).findByText('First page.')).toBeVisible();
  expect(screen.queryByText('First alternative.')).not.toBeInTheDocument();
});

it('shows one localized snapshot summary instead of the filters inside a columns block', async () => {
  render(RichDeliverable, { props: { surface: 'standalone', exportMode: true, payload: {
    number_format: { locale: 'en-GB' },
    params: {
      period: { type: 'date_range', default: 'today', max_span_days: 366 },
      rating: { type: 'enum', options: ['All', 'Rated'], default: 'Rated' },
      buyer: { type: 'enum', options: ['Everyone'], default: 'Everyone' },
      origin: { type: 'enum', options: ['Kenya'], multiple: true, default: ['Kenya'] },
      search: { type: 'text', default: '', max_length: 80 },
      rated: { type: 'boolean', default: false },
    },
    pages: [{ id: 'coffee', title: 'Coffee', blocks: [{ type: 'columns', blocks: [
      { type: 'date_range', title: 'Period', param: 'period', value: ['2025-12-08T00:00:00+01:00', '2026-12-08T00:00:00+01:00'] },
      { type: 'select', label: 'Rating', param: 'rating', value: 'All' },
      { type: 'select', title: 'Bought by', param: 'buyer' },
      { type: 'search', title: 'Find coffee', param: 'search' },
      { type: 'select', title: 'Origin', param: 'origin', value: [] },
      { type: 'toggle', title: 'Rated only', param: 'rated' },
    ] }] }],
  } } });
  const panel = await screen.findByRole('tabpanel', { name: 'Coffee' });
  expect(within(panel).getByText('Snapshot · Period: 8 Dec 2025 – 7 Dec 2026 · Rating: All · Bought by: Everyone · Rated only: Off')).toBeVisible();
  expect(within(panel).queryByRole('searchbox')).toBeNull();
  expect(within(panel).queryByText('Origin')).toBeNull();
});

it('keeps the document-wide Markdown fallback out of a page with only the shared header', async () => {
  render(RichDeliverable, { props: {
    surface: 'standalone', exportMode: true, content: 'Second page body from the document fallback.',
    payload: { pages: [
      { id: 'overview', title: 'Overview', blocks: [{ type: 'hero', title: 'Dashboard heading' }] },
      { id: 'data', title: 'Data', blocks: [{ type: 'markdown', content: 'Second page body.' }] },
    ] },
  } });
  expect(await screen.findByRole('heading', { name: 'Dashboard heading' })).toBeVisible();
  expect(await screen.findByRole('tabpanel', { name: 'Overview' })).toBeInTheDocument();
  expect(screen.queryByText(/Second page body/)).not.toBeInTheDocument();
});
