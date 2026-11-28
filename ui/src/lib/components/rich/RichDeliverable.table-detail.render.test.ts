import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeAll, expect, it, vi } from 'vitest';
import RichDeliverable from './RichDeliverable.svelte';

vi.mock('$lib/feedback/transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(async () => ({ items: [], can_act: false, can_inspect: false })),
}));
afterEach(cleanup);
beforeAll(async () => {
  await import('./blocks/DataTableBlock.svelte');
  Object.defineProperty(Element.prototype, 'animate', { configurable: true, value: vi.fn(() => ({
    cancel: vi.fn(), pause: vi.fn(), play: vi.fn(), finished: Promise.resolve(), currentTime: 0,
    effect: { getComputedTiming: () => ({ progress: 1 }) },
  })) });
});

const plainRows = (count: number) => Array.from({ length: count }, (_, index) => ({
  id: index + 1, name: `Name ${index + 1}`, total: index * 2,
}));

it('hides pagination and row details when every row fits and every column is visible', async () => {
  render(RichDeliverable, { surface: 'standalone', payload: { blocks: [{
    type: 'data_table', row_key: 'id',
    columns: [{ key: 'id', label: 'Id' }, { key: 'name', label: 'Name' }, { key: 'total', label: 'Total' }],
    rows: plainRows(5),
  }] } });
  await screen.findByRole('table');
  expect(screen.queryByRole('navigation', { name: 'Table pages' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /^Details/ })).not.toBeInTheDocument();
});

it('keeps pagination for several pages and shows the whole record in the detail', async () => {
  render(RichDeliverable, { surface: 'standalone', payload: { blocks: [{
    type: 'data_table', row_key: 'id', page_size: 10,
    columns: [
      { key: 'id', label: 'Id', priority: 1 }, { key: 'name', label: 'Name', priority: 2 },
      { key: 'total', label: 'Total', priority: 3 },
    ],
    rows: plainRows(25),
  }] } });
  await screen.findByRole('table');
  expect(screen.getByRole('navigation', { name: 'Table pages' })).toHaveTextContent('1 / 3');
  await fireEvent.click(screen.getByRole('button', { name: 'Details · 2' }));
  const detail = document.querySelector('dl[aria-label="Details · 2"]');
  expect(detail).toHaveTextContent(/^Id\s*2\s*Name\s*Name 2\s*Total\s*2$/);
});

it('lists the declared detail columns in their order and leaves images out by default', async () => {
  const table = (extra: Record<string, unknown>) => ({
    type: 'data_table', row_key: 'id', ...extra,
    columns: [
      { key: 'photo', label: 'Photo', format: 'image', priority: 1 }, { key: 'id', label: 'Id', priority: 1 },
      { key: 'name', label: 'Name', priority: 2 }, { key: 'rating', label: 'Rating', priority: 3 },
    ],
    rows: [{ id: 'a', name: 'Zoban', rating: 5, photo: '' }],
  });
  render(RichDeliverable, { surface: 'standalone', payload: { blocks: [table({})] } });
  await fireEvent.click(await screen.findByRole('button', { name: 'Details · a' }));
  expect(document.querySelector('dl[aria-label="Details · a"]')).toHaveTextContent(/^Id\s*a\s*Name\s*Zoban\s*Rating\s*5$/);
  cleanup();
  render(RichDeliverable, { surface: 'standalone', payload: { blocks: [table({ detail_columns: ['rating', 'name'] })] } });
  await fireEvent.click(await screen.findByRole('button', { name: 'Details · a' }));
  expect(document.querySelector('dl[aria-label="Details · a"]')).toHaveTextContent(/^Rating\s*5\s*Name\s*Zoban$/);
});

it('renders rows whose ids collide with Object.prototype members', async () => {
  render(RichDeliverable, { surface: 'standalone', payload: { blocks: [{
    type: 'data_table', row_key: 'id',
    columns: [{ key: 'id', label: 'Id', priority: 1 }, { key: 'name', label: 'Name', priority: 3 }],
    rows: [{ id: 'constructor', name: 'A' }, { id: '__proto__', name: 'B' }, { id: 'toString', name: 'C' }],
  }] } });
  await screen.findByRole('button', { name: 'Details · constructor' });
  await fireEvent.click(screen.getByRole('button', { name: 'Details · __proto__' }));
  expect(document.querySelector('dl[aria-label="Details · __proto__"]')).toHaveTextContent(/^Id\s*__proto__\s*Name\s*B$/);
});

it('offers the full record on every row once a cell is clipped', async () => {
  const descriptor = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollWidth');
  Object.defineProperty(HTMLElement.prototype, 'scrollWidth', { configurable: true, get(this: HTMLElement) {
    return this.classList.contains('truncate') && this.textContent?.includes('much longer') ? 400 : 0;
  } });
  try {
    render(RichDeliverable, { surface: 'standalone', payload: { blocks: [{
      type: 'data_table', row_key: 'id',
      columns: [{ key: 'id', label: 'Id' }, { key: 'note', label: 'Note' }],
      rows: [{ id: 1, note: 'a note much longer than the column can show' }, { id: 2, note: 'short note' }],
    }] } });
    await screen.findByRole('button', { name: 'Details · 1' });
    await fireEvent.click(screen.getByRole('button', { name: 'Details · 1' }));
    expect(document.querySelector('dl[aria-label="Details · 1"]')).toHaveTextContent(/^Id\s*1\s*Note\s*a note much longer than the column can show$/);
    await fireEvent.click(screen.getByRole('button', { name: 'Details · 2' }));
    expect(document.querySelector('dl[aria-label="Details · 2"]')).toHaveTextContent(/^Id\s*2\s*Note\s*short note$/);
  } finally {
    if (descriptor) Object.defineProperty(HTMLElement.prototype, 'scrollWidth', descriptor);
    else delete (HTMLElement.prototype as unknown as Record<string, unknown>).scrollWidth;
  }
});
