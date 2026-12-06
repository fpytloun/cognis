import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterAll, afterEach, beforeAll, expect, it, vi } from 'vitest';
import RichDeliverable from './RichDeliverable.svelte';

vi.mock('$lib/feedback/transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(async () => ({ items: [], can_act: false, can_inspect: false })),
}));
afterEach(cleanup);
// jsdom has no Web Animations; card transitions run in the real browser checks.
const originalAnimate = Object.getOwnPropertyDescriptor(Element.prototype, 'animate');
afterAll(() => {
  if (originalAnimate) Object.defineProperty(Element.prototype, 'animate', originalAnimate);
  else Reflect.deleteProperty(Element.prototype, 'animate');
});
beforeAll(async () => {
  Object.defineProperty(Element.prototype, 'animate', { configurable: true, value: vi.fn(() => ({
    cancel: vi.fn(), pause: vi.fn(), play: vi.fn(), finished: Promise.resolve(), currentTime: 0, onfinish: null,
    effect: { getComputedTiming: () => ({ progress: 1 }) },
  })) });
  await Promise.all([
    import('./genealogy/FamilyTreeBlock.svelte'), import('./genealogy/PersonProfileBlock.svelte'),
    import('./genealogy/PersonGridBlock.svelte'), import('./genealogy/PhotoGridBlock.svelte'),
  ]);
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as unknown as typeof ResizeObserver;
});

const photo = `art_${'a'.repeat(32)}`;
const unlisted = `art_${'b'.repeat(32)}`;
const scan = `art_${'c'.repeat(32)}`;
const media = {
  [`media_${'a'.repeat(32)}`]: { artifact_ref: photo, mime_type: 'image/jpeg' },
  [`media_${'c'.repeat(32)}`]: { artifact_ref: scan, mime_type: 'application/pdf' },
};
const people = [
  { id: 'I1', name: 'Jan Novák', birth: '1950', gender: 'M', photo },
  { id: 'I2', name: 'Marie Nováková', birth: '1952', gender: 'F', photo: unlisted },
  { id: 'I3', name: 'Petr Novák', birth: '1980', gender: 'M' },
];
const params = {
  focus: { type: 'text', max_length: 32, default: '', transient: true },
  person: { type: 'text', max_length: 32, default: '', transient: true },
};
const profile = {
  type: 'person_profile', param: 'person', focus_param: 'focus',
  person: [{ id: 'I1', name: 'Jan Novák', birth: '1950', photo, birth_text: '3. 5. 1950', birth_place: 'Lipová' }],
  events: [{ label: 'Narození', date: '3. 5. 1950', place: 'Lipová' }, { label: 'Sňatek', date: '1975' }],
  relatives: [{ relation: 'partner', id: 'I2', name: 'Marie Nováková', birth: '1952' },
    { relation: 'child', id: 'I3', name: 'Petr Novák', birth: '1980' }],
  photos: [{ photo, caption: 'Svatba' }, { photo: unlisted, caption: 'Nepovolená' }],
  // As the server sends them: a granted PDF, and a file outside the grant without its artifact.
  documents: [
    { id: 'D1', artifact: scan, title: 'Křestní list', date: '1950', kind: 'matrika', mime_type: 'application/pdf' },
    { id: 'D2', artifact: null, title: 'Dopis z fronty', mime_type: null },
  ],
  notes: [{ text: 'Pracoval jako kovář.' }],
  sources: [{ title: 'Matrika narozených', detail: 'fol. 12' }],
};

function show(blocks: Record<string, unknown>[]) {
  return render(RichDeliverable, { props: {
    surface: 'standalone', mediaUrlFor: (key: string) => `/media/${key}`,
    payload: { language: 'cs', params, media_manifest: media, blocks },
  } });
}

it('draws the tree around the focus with authorized photos only and opens a person card', async () => {
  const { container } = show([
    { type: 'family_tree', title: 'Strom', focus_param: 'focus', open_param: 'person', people, home: [{ id: 'I3' }],
      parents: [{ child: 'I3', parent: 'I1', relation: 'adopted' }, { child: 'I3', parent: 'I2' }] },
    profile,
  ]);
  const focus = await screen.findByRole('button', { name: 'Petr Novák, * 1980' });
  expect(focus).toHaveAttribute('aria-current', 'true');
  // The adoptive father's line is named in the document language; the mother's is not.
  expect([...container.querySelectorAll('.tree-relation')].map((label) => label.textContent)).toEqual(['adoptivní']);
  const cards = [...container.querySelectorAll('.tree-card')];
  expect(cards.map((card) => card.getAttribute('data-person')).sort()).toEqual(['I1', 'I2', 'I3']);
  // The photo the evaluation authorized loads; a reference outside the manifest shows the silhouette.
  expect(container.querySelector('[data-person="I1"] img')).toHaveAttribute('src', `/media/media_${'a'.repeat(32)}`);
  expect(container.querySelector('[data-person="I2"] img')).toBeNull();

  await fireEvent.click(screen.getByRole('button', { name: 'Jan Novák, * 1950' }));
  const card = await screen.findByRole('dialog', { name: 'Jan Novák' });
  const body = within(card);
  expect(body.getByRole('heading', { level: 2, name: 'Jan Novák' })).toBeInTheDocument();
  expect(body.getByText('3. 5. 1950, Lipová')).toBeInTheDocument();
  expect(body.getByText('Sňatek')).toBeInTheDocument();
  expect(body.getByText('Pracoval jako kovář.')).toBeInTheDocument();
  expect(body.getByText('Matrika narozených')).toBeInTheDocument();
  expect(body.getAllByRole('button', { name: /Zvětšit fotku/ })).toHaveLength(1);
  // A granted document opens and downloads from the media route; one outside the grant only names itself.
  const scanUrl = `/media/media_${'c'.repeat(32)}`;
  expect(body.getByRole('link', { name: 'Křestní list' })).toHaveAttribute('href', scanUrl);
  expect(body.getByText('matrika · 1950')).toBeInTheDocument();
  expect(body.getByRole('link', { name: 'Otevřít: Křestní list' })).toHaveAttribute('target', '_blank');
  expect(body.getByRole('link', { name: 'Stáhnout: Křestní list' })).toHaveAttribute('download');
  expect(body.getByText('Dopis z fronty')).toBeInTheDocument();
  expect(body.getByText('Soubor není k dispozici')).toBeInTheDocument();
  expect(body.queryByRole('link', { name: /Dopis z fronty/ })).toBeNull();

  // A relative opens in the same card from what the tree already knows.
  await fireEvent.click(body.getByRole('button', { name: 'Marie Nováková, * 1952' }));
  expect(await screen.findByRole('dialog', { name: 'Marie Nováková' })).toBeInTheDocument();
});

it('shows only the crop of a profile photo in every avatar of the person', async () => {
  const spies = [
    vi.spyOn(HTMLImageElement.prototype, 'naturalWidth', 'get').mockReturnValue(400),
    vi.spyOn(HTMLImageElement.prototype, 'naturalHeight', 'get').mockReturnValue(300),
  ];
  const cropped = people.map(row => row.id === 'I1' ? { ...row, photo_crop: [50, 0, 100, 50] } : row);
  const { container } = show([{ type: 'person_grid', people: cropped, open_param: 'person' }]);
  await screen.findByText('3 osoby');
  const image = container.querySelector<HTMLImageElement>('.genealogy-avatar img')!;
  await fireEvent.load(image);
  // The top right quarter is 200 x 150 px of a 400 x 300 photo: its centre 150 px square
  // (x 225-375, y 0-150) fills the frame.
  expect(parseFloat(image.style.width)).toBeCloseTo(400 / 150 * 100);
  expect(image.style.height).toBe('200%');
  expect(parseFloat(image.style.left)).toBeCloseTo(-150);
  expect(image.style.top).toBe('0%');
  for (const spy of spies) spy.mockRestore();
});

it('lists people and photos with search, and a photo names everyone pictured', async () => {
  show([
    { type: 'person_grid', people, open_param: 'person' },
    { type: 'photo_grid', open_param: 'person', photos: [
      { photo, caption: 'Svatba', person: 'I1', person_name: 'Jan Novák' },
      { photo, caption: 'Svatba', person: 'I2', person_name: 'Marie Nováková' },
    ] },
    profile,
  ]);
  expect(await screen.findByText('3 osoby')).toBeInTheDocument();
  await fireEvent.input(screen.getAllByRole('searchbox', { name: 'Hledat osobu' })[0], { target: { value: 'novakova' } });
  expect(screen.getByText('1 osoba')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Marie Nováková, * 1952' })).toBeInTheDocument();

  expect(screen.getByText('1 fotka')).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Jan Novák' }));
  expect(await screen.findByRole('dialog', { name: 'Jan Novák' })).toBeInTheDocument();
});
