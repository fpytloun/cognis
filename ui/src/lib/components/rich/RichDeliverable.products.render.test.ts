import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterAll, afterEach, beforeAll, expect, it, vi } from 'vitest';
import RichDeliverable from './RichDeliverable.svelte';
import { formatPrice } from './blocks/product-comparison';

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
beforeAll(async () => {
  await Promise.all([import('./blocks/ProductComparisonBlock.svelte'), import('./ImageViewer.svelte')]);
  // jsdom has no element scrolling; the viewer resets its canvas scroll when paging.
  Element.prototype.scrollTo ??= () => {};
  Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
    configurable: true, value(this: HTMLDialogElement) { this.open = true; },
  });
  Object.defineProperty(HTMLDialogElement.prototype, 'close', {
    configurable: true, value(this: HTMLDialogElement) { this.open = false; },
  });
  // jsdom has no element scrolling; the viewer resets its canvas scroll when paging.
  Object.defineProperty(Element.prototype, 'scrollTo', { configurable: true, value() {} });
});
afterAll(() => {
  Reflect.deleteProperty(Element.prototype, 'scrollTo');
  for (const [name, descriptor] of Object.entries(dialogMethods)) {
    if (descriptor) Object.defineProperty(HTMLDialogElement.prototype, name, descriptor);
    else Reflect.deleteProperty(HTMLDialogElement.prototype, name);
  }
});

const media = (letter: string, alt: string) => ({ key: `media_${letter.repeat(24)}`, alt, credit: 'Shop photo' });
const manifest = Object.fromEntries(['a', 'b', 'c', 'd'].map(letter => [
  `media_${letter.repeat(24)}`, { artifact_ref: `art_${letter.repeat(32)}`, mime_type: 'image/png' },
]));
const payload = { media_manifest: manifest, blocks: [{
  type: 'product_comparison', title: 'Beds', locale: 'cs-CZ', cta_label: 'Do obchodu',
  criteria: [
    { key: 'parent', label: 'Bedtime', kind: 'rating' },
    { key: 'price', label: 'Price', kind: 'price' },
    { key: 'risk', label: 'Watch out', kind: 'text' },
  ],
  products: [
    {
      id: 'lucky', title: 'Benlemi LUCKY', brand: 'Benlemi', recommended: true, badge: 'Doporučení',
      media: [media('a', 'House bed'), media('b', 'Trundle')],
      price: { from: 8491, to: 11090, currency: 'CZK', note: '−10 %' },
      href: 'https://www.benlemi.cz/lucky/', summary: 'A parent lies next to the child.',
      values: { parent: { score: 5, label: 'Výborné', note: 'room for two' }, risk: 'Needs space' },
      pros: ['Solid wood'], cons: ['Trundle sold separately'],
    },
    {
      id: 'slakt', title: 'IKEA SLÄKT', media: [media('c', 'White bed')],
      price: { from: 6790, currency: 'CZK' }, href: 'javascript:alert(1)',
      values: { parent: { score: 3 } },
    },
  ],
}] };

it('formats prices for the document locale', () => {
  expect(formatPrice({ from: 8491, to: 11090, currency: 'CZK' }, 'cs-CZ').replace(/\s/g, ' ')).toBe('8 491–11 090 Kč');
  expect(formatPrice({ from: 19.5, currency: 'EUR' }, 'en-US')).toBe('€19.50');
});

it('renders image-first product cards, a highlighted pick and a comparison table', async () => {
  const { container } = render(RichDeliverable, { props: {
    surface: 'standalone', payload, mediaUrlFor: (key: string) => `/media/${key}.png`,
  } });
  const cards = await screen.findAllByRole('article');
  expect(cards).toHaveLength(2);
  for (const card of cards) expect(card.firstElementChild).toHaveClass('rich-product-media');

  const pick = cards[0];
  expect(pick).toHaveClass('recommended');
  expect(within(pick).getByText('Doporučení')).toBeInTheDocument();
  expect(within(pick).getByText(/8\s491\s*–\s*11\s090\s*Kč/)).toBeInTheDocument();
  expect(within(pick).getByText('benlemi.cz')).toBeInTheDocument();
  expect(within(pick).getByRole('img', { name: '5 / 5' })).toBeInTheDocument();
  expect(within(pick).getByRole('link', { name: 'Do obchodu: Benlemi LUCKY (benlemi.cz)' }))
    .toHaveAttribute('href', 'https://www.benlemi.cz/lucky/');
  expect(within(pick).getAllByRole('button', { name: /Image \d of 2/ })).toHaveLength(2);
  // An unsafe href never becomes a link.
  expect(within(cards[1]).queryByRole('link', { name: /^Do obchodu/ })).toBeNull();

  const table = container.querySelector('table.rich-product-table')!;
  expect(cards[1].compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(table.querySelector('thead th.recommended')).toHaveTextContent('Benlemi LUCKY');
  const rows = Array.from(table.querySelectorAll('tbody tr'), row => row.textContent?.replace(/\s+/g, ' ').trim());
  expect(rows[0]).toBe('Bedtime Výborné room for two');
  expect(table.querySelectorAll('tbody tr')[0].querySelectorAll('[role="img"]')).toHaveLength(2);
  expect(rows[1]).toBe('Price 8 491–11 090 Kč 6 790 Kč');
  expect(rows[2]).toBe('Watch out Needs space —');
});

it('opens the shared viewer on a product photo and pages to its next image', async () => {
  render(RichDeliverable, { props: {
    surface: 'standalone', payload, mediaUrlFor: (key: string) => `/media/${key}.png`,
  } });
  const trigger = await screen.findByRole('link', { name: 'Enlarge image: House bed' });
  await fireEvent.click(trigger);
  const dialog = await screen.findByRole('dialog', { name: 'Benlemi LUCKY' });
  expect(within(dialog).getByText('1 / 2')).toBeInTheDocument();
  expect(within(dialog).getByText('Shop photo')).toBeInTheDocument();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Next image' }));
  expect(within(dialog).getByText('2 / 2')).toBeInTheDocument();
  expect(dialog.querySelector('.image-canvas img')).toHaveAttribute('alt', 'Trundle');
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Close image preview' }));
  expect(screen.queryByRole('dialog')).toBeNull();
});

it('places a visual card image above its text and opens it in the viewer', async () => {
  const { container } = render(RichDeliverable, { props: {
    surface: 'standalone', mediaUrlFor: (key: string) => `/media/${key}.png`,
    payload: { media_manifest: manifest, blocks: [{ type: 'card_grid', blocks: [
      { type: 'card', variant: 'visual', title: 'IKEA SLÄKT', summary: 'Cheapest.', media: media('d', 'White bed') },
    ] }] },
  } });
  const card = await screen.findByRole('link', { name: 'Enlarge image: White bed' });
  const article = container.querySelector('.rich-card.has-media')!;
  expect(article.querySelector('.rich-media.background')).toBeNull();
  expect(card.closest('.rich-media')).toHaveClass('cover');
  expect(card.closest('.rich-media')!.compareDocumentPosition(article.querySelector('h4')!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  await fireEvent.click(card);
  expect(await screen.findByRole('dialog', { name: 'IKEA SLÄKT' })).toBeInTheDocument();
});
