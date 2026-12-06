import { describe, expect, it } from 'vitest';
import {
  COMPACT_TREE_METRICS, COPY, TREE_METRICS, buildGraph, fold, layoutTree, lifeSpan, siblingsOf, type TreeLayout,
} from './genealogy';

const { width: W, height: H, gapX, gapY, coupleGap } = TREE_METRICS;
const row = (level: number) => level * (H + gapY);
const rows = (pairs: string[][]) => pairs.map(([child, parent, relation]) => ({ child, parent, relation }));
const at = (layout: TreeLayout, id: string) => layout.nodes.find((item) => item.id === id)!;

/** Straight segments of every drawn line, tagged with the line they belong to. */
function segmentsOf(layout: TreeLayout) {
  return layout.lines.flatMap((line, group) => [...line.d.matchAll(/M(-?[\d.]+) (-?[\d.]+)([HV])(-?[\d.]+)/g)].map((match) => {
    const [x1, y1, end] = [Number(match[1]), Number(match[2]), Number(match[4])];
    return { group, dashed: line.dashed, family: line.family, ...(match[3] === 'V' ? { x1, y1, x2: x1, y2: end } : { x1, y1, x2: end, y2: y1 }) };
  }));
}

/** The line into a card, followed up through its bar to the couple (or parent) it starts from. */
function familyOf(layout: TreeLayout, child: { x: number; y: number }, enter = 0) {
  const segments = segmentsOf(layout).filter((s) => s.family);
  const drop = segments.find((s) => s.x1 === child.x + enter && s.x2 === child.x + enter && s.y2 === child.y)!;
  // A parent straight above has no bar: the line comes down onto the drop.
  const bar = segments.find((s) => s.y1 === drop.y1 && s.y2 === drop.y1 && Math.min(s.x1, s.x2) <= drop.x1 && drop.x1 <= Math.max(s.x1, s.x2))
    ?? { x1: drop.x1, x2: drop.x1, y1: drop.y1 };
  const origin = segments.find((s) => s.x1 === s.x2 && s.y2 === bar.y1 && s.y1 < bar.y1 && Math.min(bar.x1, bar.x2) <= s.x1 && s.x1 <= Math.max(bar.x1, bar.x2))!;
  return { bar: bar.y1, origin: origin.x1, from: origin.y1, dashed: drop.dashed };
}

/** Offset from a card's centre of the dashed line that enters it. */
function dashedEnter(layout: TreeLayout, child: { x: number; y: number }) {
  const drop = segmentsOf(layout).find((s) => s.dashed && s.x1 === s.x2 && s.y2 === child.y && Math.abs(s.x1 - child.x) < W / 2)!;
  return drop.x1 - child.x;
}

/** A label pill is at most about 70 x 16 tree units; no two may cover each other. */
function expectLabelsApart(layout: TreeLayout) {
  for (const [index, a] of layout.labels.entries()) for (const b of layout.labels.slice(index + 1)) {
    expect(Math.abs(a.x - b.x) >= 72 || Math.abs(a.y - b.y) >= 18).toBe(true);
  }
}

/** Every line that ends at a row of cards ends inside one of them. */
function expectDropsReachCards(layout: TreeLayout, width = W) {
  const tops = new Set(layout.nodes.map((node) => node.y));
  for (const s of segmentsOf(layout).filter((item) => item.family && item.x1 === item.x2 && tops.has(item.y2) && item.y2 > item.y1)) {
    expect(layout.nodes.some((node) => node.y === s.y2 && Math.abs(node.x - s.x1) < width / 2)).toBe(true);
  }
}

function expectNoOverlap(layout: TreeLayout) {
  for (const y of new Set(layout.nodes.map((item) => item.y))) {
    const xs = layout.nodes.filter((item) => item.y === y).map((item) => item.x).sort((a, b) => a - b);
    for (let index = 1; index < xs.length; index++) expect(xs[index] - xs[index - 1]).toBeGreaterThanOrEqual(W);
  }
}

describe('a family without relation columns', () => {
  const people = [
    { id: 'gf', name: 'Grandfather', birth: '1900', gender: 'M' },
    { id: 'gm', name: 'Grandmother', birth: '1902', gender: 'F' },
    { id: 'dad', name: 'Dad', birth: '1930', gender: 'M' },
    { id: 'mum', name: 'Mum', birth: '1932', gender: 'F' },
    { id: 'uncle', name: 'Uncle', birth: '1935', gender: 'M' },
    { id: 'older', name: 'Older sister', birth: '1955', gender: 'F' },
    { id: 'me', name: 'Me', birth: '1960', gender: 'M' },
    { id: 'younger', name: 'Younger brother', birth: '1965', gender: 'M' },
    { id: 'wife', name: 'Wife', birth: '1962', gender: 'F' },
    { id: 'son', name: 'Son', birth: '1990', gender: 'M' },
    { id: 'daughter', name: 'Daughter', birth: '1988', gender: 'F' },
    { id: 'grandson', name: 'Grandson', birth: '2015', gender: 'M' },
  ];
  const graph = buildGraph(people, rows([
    ['dad', 'gf'], ['dad', 'gm'], ['uncle', 'gf'], ['uncle', 'gm'],
    ['me', 'mum'], ['me', 'dad'], ['older', 'dad'], ['older', 'mum'], ['younger', 'dad'], ['younger', 'mum'],
    ['son', 'me'], ['son', 'wife'], ['daughter', 'me'], ['daughter', 'wife'], ['grandson', 'son'],
  ]), [{ a: 'me', b: 'wife' }], COPY.en);
  const layout = layoutTree(graph, 'me', { ancestors: 2, descendants: 1 });
  const node = (id: string) => at(layout, id);

  it('centres the focus between its parents and over its children', () => {
    expect(node('me')).toMatchObject({ kind: 'focus', x: 0, y: 0 });
    expect([node('dad').y, node('mum').y]).toEqual([row(-1), row(-1)]);
    expect(node('dad').x).toBeLessThan(node('mum').x);
    expect((node('dad').x + node('mum').x) / 2).toBe(0);
    expect([node('gf').y, node('gm').y]).toEqual([row(-2), row(-2)]);
    expect(node('daughter').x).toBeLessThan(node('son').x);
    expect(siblingsOf(graph, 'me')).toEqual(['older', 'younger']);
  });

  it('draws the focus and partner as a couple and the siblings apart under their parents', () => {
    // The wife stands right beside the focus, joined by a couple line with its mark.
    expect(node('wife')).toMatchObject({ kind: 'partner', y: 0, x: W + coupleGap });
    expect(layout.couples).toContainEqual({ x: (W + coupleGap) / 2, y: H / 2 });
    // Both siblings stand on the other side, clearly apart from the couple.
    for (const id of ['older', 'younger']) {
      expect(node(id)).toMatchObject({ kind: 'sibling', y: 0 });
      expect(node(id).x + W / 2).toBeLessThanOrEqual(-W / 2 - 3 * gapX);
    }
    expect(node('older').x).toBeLessThan(node('younger').x);
    // Siblings and the focus hang from the parents' couple; the children from the focus's couple.
    for (const id of ['older', 'younger', 'me']) expect(familyOf(layout, node(id)).origin).toBe(0);
    expect(familyOf(layout, node('son')).origin).toBe((W + coupleGap) / 2);
  });

  it('draws only birth lines and marks people with more relatives', () => {
    expect(layout.labels).toEqual([]);
    expect(layout.lines.some((line) => line.dashed)).toBe(false);
    expect(node('son').moreDown).toBe(true);
    expect(layout.nodes.some((item) => item.id === 'grandson' || item.id === 'uncle')).toBe(false);
    expectNoOverlap(layout);
  });

  it('frames the focus with its parents', () => {
    expect(layout.frame).toEqual({ left: node('dad').x - W / 2, right: node('mum').x + W / 2, top: row(-1), bottom: H });
  });
});

describe('a family with adoption, two partners and a half sibling', () => {
  // My father has birth parents and was adopted by his mother's later husband; he also has a
  // son with another woman. I have a child with each of two wives and my first wife's son.
  const people = [
    { id: 'gf', name: 'Birth grandfather', birth: '1920', gender: 'M' },
    { id: 'gm', name: 'Grandmother', birth: '1922', gender: 'F' },
    { id: 'agf', name: 'Adoptive grandfather', birth: '1918', gender: 'M' },
    { id: 'father', name: 'Father', birth: '1945', gender: 'M' },
    { id: 'mother', name: 'Mother', birth: '1947', gender: 'F' },
    { id: 'other', name: 'Other woman', birth: '1950', gender: 'F' },
    { id: 'half', name: 'Half brother', birth: '1975', gender: 'M' },
    { id: 'me', name: 'Me', birth: '1970', gender: 'M' },
    { id: 'wife1', name: 'First wife', birth: '1971', gender: 'F' },
    { id: 'wife2', name: 'Second wife', birth: '1980', gender: 'F' },
    { id: 'kid1', name: 'Kid one', birth: '1995', gender: 'F' },
    { id: 'kid2', name: 'Kid two', birth: '2005', gender: 'M' },
    { id: 'stepkid', name: 'Step kid', birth: '1992', gender: 'M' },
  ];
  const graph = buildGraph(people, rows([
    ['father', 'gf', 'birth'], ['father', 'gm'], ['father', 'agf', 'adopted'], ['father', 'gm', 'birth'],
    ['me', 'father'], ['me', 'mother'], ['half', 'father'], ['half', 'other'],
    ['kid1', 'me'], ['kid1', 'wife1'], ['kid2', 'me'], ['kid2', 'wife2'],
    ['stepkid', 'wife1'], ['stepkid', 'me', 'step'],
  ]), [{ a: 'gm', b: 'agf' }, { a: 'me', b: 'wife1' }, { a: 'me', b: 'wife2' }], COPY.cs);
  const layout = layoutTree(graph, 'me', { ancestors: 2, descendants: 1 });
  const node = (id: string) => at(layout, id);

  it('keeps the birth parents as the line of ancestors with the adoptive father beside them', () => {
    expect([node('gf').y, node('gm').y, node('agf').y]).toEqual([row(-2), row(-2), row(-2)]);
    expect(node('gf').x).toBeLessThan(node('gm').x);
    // Beside the grandmother he married, joined to her as a couple.
    expect(node('agf').x).toBe(node('gm').x + W + gapX);
    expect(layout.couples).toContainEqual({ x: (node('gm').x + node('agf').x) / 2, y: row(-2) + H / 2 });
    // The father is centred under his birth parents with a solid line, the adoption is dashed.
    expect(node('father').x).toBe((node('gf').x + node('gm').x) / 2);
    expect(familyOf(layout, node('father'))).toMatchObject({ origin: node('father').x, dashed: false });
    const adoption = familyOf(layout, node('father'), W / 4);
    expect(adoption).toMatchObject({ origin: node('agf').x, from: row(-2) + H, dashed: true });
    expect(layout.labels).toContainEqual(expect.objectContaining({ x: node('agf').x, relation: 'adopted' }));
  });

  it('puts the partners on both sides of the focus and the half brother apart with his own parents', () => {
    expect(node('wife1').x).toBe(W + coupleGap);
    expect(node('wife2').x).toBe(-(W + coupleGap));
    expect(node('other')).toMatchObject({ kind: 'partner', y: row(-1) });
    expect(node('other').x).toBeLessThan(node('father').x);
    const half = familyOf(layout, node('half'));
    expect(half.origin).toBe((node('other').x + node('father').x) / 2);
    expect(familyOf(layout, node('me')).origin).toBe((node('father').x + node('mother').x) / 2);
    expect(node('half').x + W / 2).toBeLessThanOrEqual(node('wife2').x - W / 2 - 3 * gapX);
  });

  it('hangs each child from its own couple, the step son dashed', () => {
    expect(node('kid2').x).toBeLessThan(node('kid1').x);
    expect(familyOf(layout, node('kid2')).origin).toBe(-(W + coupleGap) / 2);
    expect(familyOf(layout, node('kid1')).origin).toBe((W + coupleGap) / 2);
    expect(familyOf(layout, node('stepkid'))).toMatchObject({ origin: (W + coupleGap) / 2, dashed: true });
    expect(layout.labels.map((label) => label.relation).sort()).toEqual(['adopted', 'step']);
    expect(COPY.cs.relations.adopted).toBe('adoptivní');
    expectNoOverlap(layout);
  });

  it('refocused on the father, shows his birth and adoptive parents above him', () => {
    const moved = layoutTree(graph, 'father', { ancestors: 1, descendants: 1 });
    expect(at(moved, 'agf')).toMatchObject({ y: row(-1) });
    expect(new Set(moved.nodes.filter((item) => item.y === 0).map((item) => item.id))).toEqual(new Set(['father', 'mother', 'other']));
    expectNoOverlap(moved);
  });
});

describe('shapes the review found', () => {
  it('shows an adoptive partner of the focus as a dashed line to the child', () => {
    // C: birth father B, birth mother M, adopted by A, M's later partner. Focus on M.
    const family = buildGraph([
      { id: 'B', name: 'B', birth: '1940', gender: 'M' }, { id: 'M', name: 'M', birth: '1942', gender: 'F' },
      { id: 'A', name: 'A', birth: '1938', gender: 'M' }, { id: 'C', name: 'C', birth: '1965', gender: 'M' },
    ], rows([['C', 'B'], ['C', 'M'], ['C', 'A', 'adopted']]), [{ a: 'M', b: 'B' }, { a: 'M', b: 'A' }], COPY.cs);
    const drawn = layoutTree(family, 'M', { ancestors: 1, descendants: 1 });
    const child = at(drawn, 'C');
    expect(familyOf(drawn, child)).toMatchObject({ dashed: false, origin: (at(drawn, 'B').x + at(drawn, 'M').x) / 2 });
    expect(familyOf(drawn, child, dashedEnter(drawn, child))).toMatchObject({ dashed: true, origin: at(drawn, 'A').x });
    // Named under the adoptive father's card.
    expect(drawn.labels).toEqual([expect.objectContaining({ x: at(drawn, 'A').x, relation: 'adopted' })]);
  });

  it('hangs a half sibling from its own couple when the focus has one known parent', () => {
    const family = buildGraph([
      { id: 'M', name: 'M', birth: '1940', gender: 'F' }, { id: 'P', name: 'P', birth: '1938', gender: 'M' },
      { id: 'F', name: 'F', birth: '1960', gender: 'F' }, { id: 'S', name: 'S', birth: '1965', gender: 'M' },
    ], rows([['F', 'M'], ['S', 'M'], ['S', 'P']]), [], COPY.en);
    const drawn = layoutTree(family, 'F', { ancestors: 1, descendants: 1 });
    expect(at(drawn, 'P')).toMatchObject({ y: row(-1) });
    expect(familyOf(drawn, at(drawn, 'S')).origin).toBe((at(drawn, 'M').x + at(drawn, 'P').x) / 2);
    expect(familyOf(drawn, at(drawn, 'F')).origin).toBe(at(drawn, 'M').x);
  });

  it('keeps the labels of several parent groups apart', () => {
    const family = buildGraph([
      { id: 'b1', name: 'b1', birth: '1940', gender: 'M' }, { id: 'b2', name: 'b2', birth: '1941', gender: 'F' },
      { id: 'a1', name: 'a1', birth: '1935', gender: 'M' }, { id: 'a2', name: 'a2', birth: '1936', gender: 'F' },
      { id: 'f1', name: 'f1', birth: '1930', gender: 'M' }, { id: 'f2', name: 'f2', birth: '1931', gender: 'F' },
      { id: 'me', name: 'me', birth: '1965', gender: 'M' },
    ], rows([['me', 'b1'], ['me', 'b2'], ['me', 'a1', 'adopted'], ['me', 'a2', 'adopted'], ['me', 'f1', 'foster'], ['me', 'f2', 'foster']]), [], COPY.cs);
    const drawn = layoutTree(family, 'me', { ancestors: 1, descendants: 0 });
    expect(drawn.labels.map((label) => label.relation).sort()).toEqual(['adopted', 'foster']);
    expectLabelsApart(drawn);
    expectNoOverlap(drawn);
    // On a phone: a birth pair and one adoptive, one step and one foster parent.
    const single = buildGraph([
      ...['b1', 'b2', 'a', 's', 'f', 'u'].map((id, index) => ({ id, name: id, birth: String(1930 + index), gender: index % 2 ? 'F' : 'M' })),
      { id: 'me', name: 'me', birth: '1965', gender: 'M' },
    ], rows([['me', 'b1'], ['me', 'b2'], ['me', 'a', 'adopted'], ['me', 's', 'step'], ['me', 'f', 'foster'], ['me', 'u', 'unknown']]), [], COPY.cs);
    const phone = layoutTree(single, 'me', { ancestors: 1, descendants: 0 }, COMPACT_TREE_METRICS);
    expect(phone.labels.map((label) => label.relation).sort()).toEqual(['adopted', 'foster', 'step', 'unknown']);
    expectLabelsApart(phone);
    // Every parent group's line reaches the card, however many groups there are.
    expectDropsReachCards(phone, COMPACT_TREE_METRICS.width);
    expectDropsReachCards(drawn);
  });

  it('joins each copy of a person only to the family it stands in', () => {
    // Two brothers both married X; X stands once beside each brother.
    const family = buildGraph([
      { id: 'F', name: 'F', birth: '1920', gender: 'M' }, { id: 'A', name: 'A', birth: '1945', gender: 'M' },
      { id: 'B', name: 'B', birth: '1948', gender: 'M' }, { id: 'X', name: 'X', birth: '1947', gender: 'F' },
    ], rows([['A', 'F'], ['B', 'F']]), [{ a: 'A', b: 'X' }, { a: 'B', b: 'X' }], COPY.en);
    const drawn = layoutTree(family, 'F', { ancestors: 1, descendants: 1 });
    const copies = drawn.nodes.filter((item) => item.id === 'X');
    expect(copies).toHaveLength(2);
    const marks = drawn.couples.filter((mark) => mark.y === row(1) + H / 2);
    expect(marks).toHaveLength(2);
    for (const brother of ['A', 'B']) {
      const card = at(drawn, brother);
      const own = copies.reduce((best, copy) => (Math.abs(copy.x - card.x) < Math.abs(best.x - card.x) ? copy : best));
      expect(marks).toContainEqual({ x: (card.x + own.x) / 2, y: row(1) + H / 2 });
    }
    expect(drawn.lines.some((line) => !line.family && line.d.includes('V'))).toBe(false);
  });

  it('frames only the parents row when one generation of ancestors is shown', () => {
    const family = buildGraph([
      ...['g1', 'g2', 'g3', 'g4', 'x1', 'x2', 'y1', 'y2'].map((id, index) => ({ id, name: id, birth: String(1900 + index), gender: index % 2 ? 'F' : 'M' })),
      { id: 'dad', name: 'dad', birth: '1940', gender: 'M' }, { id: 'mum', name: 'mum', birth: '1942', gender: 'F' },
      { id: 'me', name: 'me', birth: '1970', gender: 'M' },
    ], rows([
      ['dad', 'g1'], ['dad', 'g2'], ['dad', 'x1', 'adopted'], ['dad', 'x2', 'adopted'],
      ['mum', 'g3'], ['mum', 'g4'], ['mum', 'y1', 'adopted'], ['mum', 'y2', 'adopted'], ['me', 'dad'], ['me', 'mum'],
    ]), [], COPY.cs);
    const metrics = COMPACT_TREE_METRICS;
    const two = layoutTree(family, 'me', { ancestors: 2, descendants: 0 }, metrics);
    const one = layoutTree(family, 'me', { ancestors: 1, descendants: 0 }, metrics);
    expect(two.frame.right - two.frame.left).toBeGreaterThan(360 / 0.78);
    expect(one.frame.right - one.frame.left).toBe(2 * metrics.width + metrics.gapX);
    expect(at(one, 'dad').moreUp && at(one, 'mum').moreUp).toBe(true);
  });
});

describe('several unions in one generation', () => {
  it('never runs one family line along another', () => {
    const crossing = buildGraph([
      { id: 'me', name: 'Me', birth: '1960', gender: 'M' },
      { id: 'p1', name: 'P1', birth: '1960', gender: 'F' },
      { id: 'p2', name: 'P2', birth: '1961', gender: 'F' },
      { id: 'p3', name: 'P3', birth: '1962', gender: 'F' },
      ...['k1', 'k2', 'k3', 'k4', 'k5'].map((id, index) => ({ id, name: id, birth: String(1980 + index) })),
    ], rows([['k1', 'me'], ['k1', 'p1'], ['k2', 'me'], ['k2', 'p1'], ['k3', 'me'], ['k3', 'p3'], ['k4', 'me'], ['k4', 'p2'], ['k5', 'me']]),
    [{ a: 'me', b: 'p1' }, { a: 'me', b: 'p2' }, { a: 'me', b: 'p3' }], COPY.en);
    const drawn = layoutTree(crossing, 'me', { ancestors: 1, descendants: 1 });
    const segments = segmentsOf(drawn).filter((s) => s.family && Math.max(s.y1, s.y2) > H)
      .map((s) => ({ ...s, y1: Math.max(s.y1, H), y2: Math.max(s.y2, H) }));
    for (const a of segments) for (const b of segments) {
      if (a.group === b.group || (a.x1 === a.x2) !== (b.x1 === b.x2)) continue;
      const overlap = a.x1 === a.x2
        ? a.x1 === b.x1 && Math.max(Math.min(a.y1, a.y2), Math.min(b.y1, b.y2)) < Math.min(Math.max(a.y1, a.y2), Math.max(b.y1, b.y2))
        : a.y1 === b.y1 && Math.max(Math.min(a.x1, a.x2), Math.min(b.x1, b.x2)) < Math.min(Math.max(a.x1, a.x2), Math.max(b.x1, b.x2));
      expect(overlap).toBe(false);
    }
    expectNoOverlap(drawn);
  });

  it('joins a third partner to the focus and starts the children line outside every card', () => {
    const three = buildGraph([
      { id: 'me', name: 'Me', birth: '1960', gender: 'M' },
      ...['p1', 'p2', 'p3'].map((id, index) => ({ id, name: id, birth: String(1960 + index), gender: 'F' })),
      { id: 'k3', name: 'K3', birth: '1990' },
    ], rows([['k3', 'me'], ['k3', 'p3']]), [{ a: 'me', b: 'p1' }, { a: 'me', b: 'p2' }, { a: 'me', b: 'p3' }], COPY.en);
    const drawn = layoutTree(three, 'me', { ancestors: 1, descendants: 1 });
    expect(drawn.couples).toHaveLength(3);
    const { origin } = familyOf(drawn, at(drawn, 'k3'));
    for (const card of drawn.nodes.filter((item) => item.y === 0)) expect(Math.abs(origin - card.x)).toBeGreaterThan(W / 2);
    // The origin lies between the focus and the third partner.
    expect(Math.min(at(drawn, 'me').x, at(drawn, 'p3').x)).toBeLessThan(origin);
    expect(origin).toBeLessThan(Math.max(at(drawn, 'me').x, at(drawn, 'p3').x));
  });

  it('keeps every bar between the parents and the children on a phone', () => {
    const partners = ['p1', 'p2', 'p3', 'p4'];
    const many = buildGraph([
      { id: 'me', name: 'Me', birth: '1950', gender: 'M' },
      ...partners.map((id, index) => ({ id, name: id, birth: String(1950 + index), gender: 'F' })),
      ...partners.map((id, index) => ({ id: `k${id}`, name: `k${id}`, birth: String(1975 + index) })),
    ], partners.flatMap((id) => [{ child: `k${id}`, parent: 'me' }, { child: `k${id}`, parent: id }]),
    partners.map((id) => ({ a: 'me', b: id })), COPY.en);
    const metrics = COMPACT_TREE_METRICS;
    const drawn = layoutTree(many, 'me', { ancestors: 1, descendants: 1 }, metrics);
    for (const id of partners) {
      const { bar } = familyOf(drawn, at(drawn, `k${id}`));
      expect(bar).toBeGreaterThan(metrics.height);
      expect(bar).toBeLessThan(metrics.height + metrics.gapY);
    }
  });
});

describe('labels and search', () => {
  it('formats life spans and folds accents for search', () => {
    expect(lifeSpan({ birth: '1890', death: '1960' })).toBe('1890–1960');
    expect(lifeSpan({ birth: '1950', death: '' })).toBe('* 1950');
    expect(lifeSpan({ birth: '', death: '1960' })).toBe('† 1960');
    expect(fold('Dvořáková')).toBe('dvorakova');
    expect(COPY.cs.people(3)).toBe('3 osoby');
    expect(COPY.cs.people(5)).toBe('5 osob');
  });
});
