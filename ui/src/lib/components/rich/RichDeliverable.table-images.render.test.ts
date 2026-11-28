import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterAll, afterEach, beforeAll, expect, it, vi } from 'vitest';
import RichDeliverable from './RichDeliverable.svelte';
import { applyEvaluation } from './live-data';

vi.mock('$lib/feedback/transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(async () => ({ items: [], can_act: false, can_inspect: false })),
}));
afterEach(cleanup);
// jsdom has no native dialog methods; Playwright exercises the real dialog.
const dialogMethods = {
  showModal: Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, 'showModal'),
  close: Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, 'close'),
};
const originalAnimate = Object.getOwnPropertyDescriptor(Element.prototype, 'animate');
beforeAll(async () => {
  await Promise.all([import('./blocks/MetricBlock.svelte'), import('./blocks/DataTableBlock.svelte'), import('./ImageViewer.svelte')]);
  Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
    configurable: true, value(this: HTMLDialogElement) { this.open = true; },
  });
  Object.defineProperty(HTMLDialogElement.prototype, 'close', {
    configurable: true, value(this: HTMLDialogElement) { this.open = false; },
  });
  Object.defineProperty(Element.prototype, 'animate', { configurable: true, value: vi.fn(() => ({
    cancel: vi.fn(), pause: vi.fn(), play: vi.fn(), finished: Promise.resolve(), currentTime: 0,
    effect: { getComputedTiming: () => ({ progress: 1 }) },
  })) });
});
afterAll(() => {
  if (originalAnimate) Object.defineProperty(Element.prototype, 'animate', originalAnimate);
  else Reflect.deleteProperty(Element.prototype, 'animate');
  for (const [name, descriptor] of Object.entries(dialogMethods)) {
    if (descriptor) Object.defineProperty(HTMLDialogElement.prototype, name, descriptor);
    else Reflect.deleteProperty(HTMLDialogElement.prototype, name);
  }
});

it('uses native disclosures with visible state and keeps signed deltas beside their value', async () => {
  const { container } = render(RichDeliverable, { props: {
    surface: 'standalone',
    payload: { blocks: [
      { type: 'accordion', items: [{ title: 'Sources', content: 'Source details' }] },
      { type: 'metric', label: 'Spend', value: 2043.13, delta: 28.89, tone: 'warning' },
    ] },
  } });
  await screen.findByText('2043.13');
  const details = container.querySelector('details.rich-panel')!;
  expect(details).not.toHaveAttribute('open');
  expect(details.querySelector('summary')).toHaveTextContent('Sources');
  expect(details.querySelector('.when-closed')).toHaveTextContent('Collapsed');
  expect(container.querySelector('.metric-reading')).toHaveTextContent(/2043.13\s*\+28.89/);
});

const key = `media_${'a'.repeat(24)}`;
const ref = `art_${'b'.repeat(32)}`;
it('renders only manifest-authorized image refs and opens the shared larger viewer', async () => {
  render(RichDeliverable, { props: {
    surface: 'standalone',
    mediaUrlFor: () => '/authorized-label.png',
    payload: {
      media_manifest: { [key]: { artifact_ref: ref, mime_type: 'image/png' } },
      blocks: [{
        type: 'data_table',
        row_key: 'photo',
        columns: [{ key: 'photo', label: 'Photo', format: 'image', images: [
          { key, alt: 'Label photo' },
          { ref: 'att_unlisted', url: 'https://untrusted.test/image.png' },
        ] }],
        rows: [{ photo: ref }, { photo: null }, { photo: 'att_unlisted' }, { photo: 'https://untrusted.test/image.png' }],
      }],
    },
  } });
  expect(await screen.findAllByRole('img', { name: 'Label photo' })).toHaveLength(1);
  expect(screen.getByRole('img', { name: 'Label photo' })).toHaveAttribute('src', '/authorized-label.png');
  expect(screen.queryByText(ref)).not.toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Enlarge Label photo' }));
  expect(await screen.findByRole('dialog')).toBeInTheDocument();
  expect(screen.getAllByRole('img', { name: 'Label photo' })).toHaveLength(2);
});

it('does not render author-supplied image URLs without an authorized manifest', async () => {
  const { container } = render(RichDeliverable, { props: {
    surface: 'standalone',
    payload: { blocks: [{
      type: 'data_table', row_key: 'photo', columns: [{ key: 'photo', format: 'image', images: [{ ref, url: 'https://untrusted.test/image.png' }] }],
      rows: [{ photo: ref }],
    }] },
  } });
  await screen.findByRole('table');
  expect(container.querySelector('.table-thumbnail')).toBeNull();
});

it('shows a newly evaluated action upload without replacing the document payload', async () => {
  const uploadKey = `media_${'b'.repeat(32)}`;
  const payload = { blocks: [{
    type: 'data_table', columns: [{ key: 'photo', label: 'Photo', format: 'image' }], rows: [],
  }] };
  const { rerender } = render(RichDeliverable, { props: {
    surface: 'standalone', payload, mediaUrlFor: () => '/document-media/action-upload',
  } });
  await screen.findByRole('table');
  expect(screen.queryByRole('img')).not.toBeInTheDocument();
  const evaluated = applyEvaluation(payload, {
    deliverable_id: 'dlv_bags', params: {}, source_vector: {}, options: {}, invalid_params: [],
    evaluated_at: '2026-01-01T00:00:00Z', evaluator_version: '1',
    media_manifest: { [uploadKey]: { artifact_ref: ref, mime_type: 'image/png' } },
    blocks: { '$.blocks[0]': { status: 'fresh', error: null, source_time: null, fields: {
      columns: [{ key: 'photo', label: 'Photo', format: 'image', images: [{ key: uploadKey }] }],
      rows: [{ photo: ref }],
    } } },
  });
  await rerender({ surface: 'standalone', payload: evaluated,
    mediaUrlFor: () => '/document-media/action-upload' });
  expect(await screen.findByRole('img')).toHaveAttribute('src', '/document-media/action-upload');
  expect(payload.blocks[0].rows).toEqual([]);
});

it('keeps secondary columns in keyed row detail across sorting and live updates', async () => {
  const block = {
    type: 'data_table', row_key: 'id',
    columns: [
      { key: 'coffee', label: 'Coffee', priority: 1 },
      { key: 'bought', label: 'Bought', priority: 2 },
      { key: 'review', label: 'Needs review', format: 'flag' },
      { key: 'stocked', label: 'Stocked' },
    ],
    rows: [
      { id: 1, coffee: 'Beta', bought: '2026-11-16', review: true, stocked: false },
      { id: 2, coffee: 'Alpha', bought: '2026-11-15', review: false, stocked: true },
    ],
  };
  const { rerender } = render(RichDeliverable, { surface: 'standalone', payload: { blocks: [block] } });
  await screen.findByRole('button', { name: 'Details · 1' });
  expect(screen.queryByRole('columnheader', { name: 'Needs review' })).not.toBeInTheDocument();
  expect(screen.getByRole('columnheader', { name: 'Bought' })).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Details · 1' }));
  expect(screen.getByRole('img', { name: 'Needs review: yes' })).toHaveTextContent('Review');
  expect(screen.getByRole('img', { name: 'Stocked: no' })).toHaveTextContent('—');
  await fireEvent.click(screen.getByRole('button', { name: 'Coffee' }));
  expect(screen.getByRole('button', { name: 'Details · 1' })).toHaveAttribute('aria-expanded', 'true');
  await rerender({ surface: 'standalone', payload: { blocks: [{ ...block, rows: [
    { ...block.rows[0], review: false, stocked: true }, block.rows[1],
  ] }] } });
  expect(screen.getByRole('img', { name: 'Needs review: no' })).toHaveTextContent('—');
  expect(screen.getByRole('img', { name: 'Stocked: yes' })).toHaveTextContent('✓');
  await fireEvent.click(screen.getByRole('button', { name: 'Details · 1' }));
  expect(screen.queryByRole('img', { name: 'Stocked: yes' })).not.toBeInTheDocument();
});
