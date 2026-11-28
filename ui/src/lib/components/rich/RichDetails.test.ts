import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import { writable } from 'svelte/store';
import { tick } from 'svelte';
import { request } from '$lib/feedback/transport';
import type { LiveContext, LiveState } from './live-data';
import type { ActionState } from './actions';
import type { RichDetails as DetailsResponse } from './details';
import RichDetails from './RichDetails.svelte';

vi.mock('$lib/feedback/transport', () => ({ request: vi.fn() }));
afterEach(cleanup);

const base = {
  data: [{ name: 'ledger', format: 'text/csv', pinned: true, artifact_id: null,
    filename: null, revision: null, changed_at: null }],
  media: [], size_bytes: 46000, can_view_source: false, source: null, errors: {},
};
function props() {
  const live: LiveContext = { change() {}, saveDefaults: async () => {}, refresh: async () => {},
    filterParams: writable<string[]>([]), state: writable<LiveState>({
    loading: false, error: '', definitions: {}, params: {}, options: {}, invalid: [],
    result: { deliverable_id: 'coffee', source_vector: {}, params: {}, options: {}, invalid_params: [],
      blocks: { '$.blocks[0]': { status: 'failed', fields: {}, error: 'binding_failed', source_time: null } },
      evaluated_at: '2026-11-16T00:00:00Z', evaluator_version: '1' },
  }) };
  return { id: 'coffee', endpoint: '/coffee', live, payload: { blocks: [{ title: 'Stock' }] },
    actions: { runtime: null, state: writable<ActionState>({ definitions: {}, items: [], pending: [], canAct: false,
      canInspect: false, interactive: false, open: false, selected: null, error: '', agentName: null }) } };
}
it('shows safe dependencies and opens errors without offering source to a guest', async () => {
  vi.mocked(request).mockResolvedValue(base);
  render(RichDetails, { props: props() });
  expect(await screen.findByText('Rich payload · 46,000 bytes')).toBeInTheDocument();
  await fireEvent.click(screen.getByText('Data (1)'));
  expect(screen.getByText('ledger')).toBeInTheDocument();
  expect(screen.queryByRole('link')).not.toBeInTheDocument();
  expect(screen.queryByText('Source')).not.toBeInTheDocument();
  expect(screen.getByText('binding_failed').closest('details')).toHaveAttribute('open');
  expect(screen.getByText('Stock')).toBeInTheDocument();
});
it('shows a stored UTC revision time in the same zone as the evaluation time', async () => {
  vi.mocked(request).mockResolvedValue({ ...base, data: [{ ...base.data[0], artifact_id: 'art_1',
    filename: 'ledger.csv', revision: 2, changed_at: '2026-11-16T14:30:12' }] });
  render(RichDetails, { props: props() });
  await fireEvent.click(await screen.findByText('Data (1)'));
  expect(screen.getByText(`Changed ${new Date(Date.UTC(2026, 10, 16, 14, 30, 12)).toLocaleString()}`)).toBeInTheDocument();
});
it('lets an editor inspect and copy read-only source and see the diagnostic', async () => {
  let copied = '';
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
    writeText: async (value: string) => { copied = value; },
  } });
  vi.mocked(request).mockResolvedValue({ ...base, can_view_source: true,
    errors: { '$.blocks[0]': "UndefinedError: 'stock' is undefined" } });
  render(RichDetails, { props: props() });
  await screen.findByText("UndefinedError: 'stock' is undefined");
  await fireEvent.click(screen.getByText('Source'));
  vi.mocked(request).mockResolvedValue({ ...base, can_view_source: true, source: '{"title":"Coffee"}' });
  await fireEvent.click(screen.getByRole('button', { name: 'View source' }));
  expect(await screen.findByLabelText('Rich payload JSON')).toHaveTextContent('{"title":"Coffee"}');
  await fireEvent.click(screen.getByRole('button', { name: 'Copy JSON' }));
  expect(copied).toBe('{"title":"Coffee"}');
  expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
});

it('asks for the details of the shown page only once the viewer has evaluated it', async () => {
  vi.mocked(request).mockClear();
  vi.mocked(request).mockResolvedValue(base);
  const view = props();
  view.payload = { data_sources: { ledger: { artifact: 'art_' + '1'.repeat(32) } }, pages: [
    { id: 'one', title: 'One', blocks: [{ title: 'Stock' }] }, { id: 'two', title: 'Two', blocks: [{ title: 'Beans' }] },
  ] } as never;
  const evaluated = view.live.state;
  const result = (await new Promise<LiveState>(resolve => evaluated.subscribe(resolve)())).result;
  evaluated.update(state => ({ ...state, loading: true, result: null }));
  render(RichDetails, { props: view });
  await tick();
  expect(request).not.toHaveBeenCalled();

  evaluated.update(state => ({ ...state, loading: false, page: 'two', result: { ...result!, params: { roast: 'dark' } } }));
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(1));
  const url = new URL(String(vi.mocked(request).mock.calls[0][0]), location.origin);
  expect(url.pathname).toBe('/coffee/details');
  expect(url.searchParams.get('page')).toBe('two');
  expect(JSON.parse(url.searchParams.get('params')!)).toEqual({ roast: 'dark' });
  expect(await screen.findByText('Rich payload · 46,000 bytes')).toBeInTheDocument();
});

it('still loads details for one page when the viewer could not start', async () => {
  vi.mocked(request).mockClear();
  vi.mocked(request).mockResolvedValue(base);
  const view = props();
  view.payload = { data_sources: { ledger: { artifact: 'art_' + '1'.repeat(32) } }, pages: [
    { id: 'one', title: 'One', blocks: [{ title: 'Stock' }] }, { id: 'two', title: 'Two', blocks: [{ title: 'Beans' }] },
  ] } as never;
  view.live.state.update(state => ({ ...state, loading: false, result: null, error: 'Could not load document controls.' }));
  render(RichDetails, { props: view });
  expect(await screen.findByText('Rich payload · 46,000 bytes')).toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(1);
  expect(new URL(String(vi.mocked(request).mock.calls[0][0]), location.origin).searchParams.get('page')).toBe('one');
});

it('a share link reads its details without waiting for the data', async () => {
  vi.mocked(request).mockClear();
  const details = vi.fn(async () => base);
  const view = { ...props(), client: { details, evaluate: vi.fn(), definition: vi.fn(), watch: () => () => {} } };
  view.payload = { data_sources: { ledger: { artifact: 'art_' + '1'.repeat(32) } }, blocks: [{ title: 'Stock' }] } as never;
  view.live.state.update(state => ({ ...state, loading: true, result: null }));
  render(RichDetails, { props: view as never });
  expect(await screen.findByText('Rich payload · 46,000 bytes')).toBeInTheDocument();
  expect(details).toHaveBeenCalledTimes(1);
  expect(request).not.toHaveBeenCalled();
});

it('does not reveal a superseded source response after switching to a guest document', async () => {
  vi.mocked(request).mockResolvedValue({ ...base, can_view_source: true });
  const original = props();
  const view = render(RichDetails, { props: original });
  await screen.findByText('Source');
  await fireEvent.click(screen.getByText('Source'));
  let resolveSource!: (value: DetailsResponse) => void;
  const pending = new Promise<DetailsResponse>(resolve => { resolveSource = resolve; });
  vi.mocked(request).mockReturnValueOnce(pending);
  await fireEvent.click(screen.getByRole('button', { name: 'View source' }));
  vi.mocked(request).mockResolvedValue({ ...base, data: [{ ...base.data[0], name: 'guest ledger' }] });
  await view.rerender({ ...original, id: 'guest-coffee', endpoint: '/guest-coffee' });
  await screen.findByText('Data (1)');
  resolveSource({ ...base, can_view_source: true, source: '{"private":"owner source"}' });
  await pending;
  await tick();
  expect(screen.queryByLabelText('Rich payload JSON')).not.toBeInTheDocument();
  expect(screen.queryByText('Source')).not.toBeInTheDocument();
});
