/** Shared model of the genealogy blocks: rows, labels, photo URLs and the family tree layout. */
import { browserTimeRangeLocale } from '$lib/time-range';
import { richMediaDisplayUrl, type RichMediaUrlFor, type RichMediaWidth } from '$lib/rich-deliverable';
import { cropRegion, type Crop } from '../image-crop';

export type Row = Record<string, unknown>;
export interface Person {
  id: string;
  name: string;
  birth: string;
  death: string;
  gender: string;
  photo: string;
  /** `photo_crop`: the part of the photo the avatar shows, `[x1, y1, x2, y2]` in percent. */
  crop: Crop | null;
  living: boolean | null;
  row: Row;
}
export type Language = 'cs' | 'en';
/** How a child belongs to a parent; rows without a relation are birth. */
export type ParentRelation = 'birth' | 'adopted' | 'step' | 'foster' | 'unknown';
/** Preference for a child's own line of ancestors, strongest first. */
export const PARENT_RELATIONS: readonly ParentRelation[] = ['birth', 'unknown', 'adopted', 'step', 'foster'];

export const COPY = {
  cs: {
    unknown: '(beze jména)', search: 'Hledat osobu', searchTree: 'Najít ve stromu', noMatch: 'Nikdo neodpovídá',
    zoomIn: 'Přiblížit', zoomOut: 'Oddálit', fit: 'Celý strom', home: 'Já', center: 'Zaostřit strom na osobu',
    moreUp: 'Další předci', moreDown: 'Další potomci', treeLabel: 'Rodokmen', open: 'Otevřít kartu osoby',
    close: 'Zavřít', showInTree: 'Zobrazit ve stromu', facts: 'Údaje', events: 'Životní události',
    family: 'Rodina', parents: 'Rodiče', partners: 'Partneři', siblings: 'Sourozenci', children: 'Děti',
    photos: 'Fotky', notes: 'Poznámky', sources: 'Prameny', born: 'Narození', died: 'Úmrtí', loading: 'Načítám…',
    people: (count: number) => `${count} ${count === 1 ? 'osoba' : count >= 2 && count <= 4 ? 'osoby' : 'osob'}`,
    photoCount: (count: number) => `${count} ${count === 1 ? 'fotka' : count >= 2 && count <= 4 ? 'fotky' : 'fotek'}`,
    withPhoto: 'Jen s fotkou', sortName: 'Jméno', sortSurname: 'Příjmení', sortBirth: 'Narození', sort: 'Řazení',
    pictured: 'Na fotce', enlarge: 'Zvětšit fotku', empty: 'Žádné záznamy', notFound: 'Osoba nebyla nalezena.',
    confidence: 'Spolehlivost', photoOf: (name: string) => `Fotka: ${name}`, showAll: (count: number) => `Zobrazit všechny (${count})`,
    relations: { birth: '', adopted: 'adoptivní', step: 'nevlastní', foster: 'pěstoun', unknown: 'neurčeno' },
    documents: 'Dokumenty', openDocument: 'Otevřít', download: 'Stáhnout', unavailable: 'Soubor není k dispozici',
  },
  en: {
    unknown: '(no name)', search: 'Search people', searchTree: 'Find in tree', noMatch: 'No one matches',
    zoomIn: 'Zoom in', zoomOut: 'Zoom out', fit: 'Whole tree', home: 'Me', center: 'Center the tree on this person',
    moreUp: 'More ancestors', moreDown: 'More descendants', treeLabel: 'Family tree', open: 'Open person profile',
    close: 'Close', showInTree: 'Show in tree', facts: 'Facts', events: 'Life events',
    family: 'Family', parents: 'Parents', partners: 'Partners', siblings: 'Siblings', children: 'Children',
    photos: 'Photos', notes: 'Notes', sources: 'Sources', born: 'Born', died: 'Died', loading: 'Loading…',
    people: (count: number) => `${count} ${count === 1 ? 'person' : 'people'}`,
    photoCount: (count: number) => `${count} ${count === 1 ? 'photo' : 'photos'}`,
    withPhoto: 'With photo only', sortName: 'Name', sortSurname: 'Surname', sortBirth: 'Birth', sort: 'Sort',
    pictured: 'Pictured', enlarge: 'Enlarge photo', empty: 'No records', notFound: 'This person was not found.',
    confidence: 'Confidence', photoOf: (name: string) => `Photo: ${name}`, showAll: (count: number) => `Show all (${count})`,
    relations: { birth: '', adopted: 'adopted', step: 'step', foster: 'foster', unknown: 'unspecified' },
    documents: 'Documents', openDocument: 'Open', download: 'Download', unavailable: 'File not available',
  },
} as const;
export type Copy = (typeof COPY)[Language];

export function genealogyCopy(language: Language | undefined): Copy {
  return COPY[language ?? browserTimeRangeLocale()];
}

const text = (value: unknown): string =>
  typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';

/** A person row in the shape every genealogy block reads; null without an id. */
export function toPerson(row: Row, copy: Copy): Person | null {
  const id = text(row.id);
  if (!id) return null;
  return {
    id, name: text(row.name).trim() || copy.unknown, birth: text(row.birth), death: text(row.death),
    gender: text(row.gender).toUpperCase(), photo: text(row.photo), crop: cropRegion(row.photo_crop),
    living: typeof row.living === 'boolean' ? row.living : null, row,
  };
}

/** "1890–1960", "* 1950" or "† 1960"; empty when neither date is known. */
export function lifeSpan(person: Pick<Person, 'birth' | 'death'>): string {
  if (person.birth && person.death) return `${person.birth}–${person.death}`;
  if (person.birth) return `* ${person.birth}`;
  if (person.death) return `† ${person.death}`;
  return '';
}

/** Lower case without diacritics, for accent-insensitive search ("Dvořák" matches "dvorak"). */
export function fold(value: string): string {
  return value.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
}

/** Full-size URL of a photo artifact the evaluation authorized (for the lightbox); empty otherwise. */
export function photoSource(artifactId: string, mediaUrlFor: RichMediaUrlFor): string {
  return /^art_[0-9a-f]{32}$/.test(artifactId) ? mediaUrlFor(`media_${artifactId.slice(4)}`) : '';
}

/** A person profile's document as the viewer shows it; `src` is empty when the reader may not load it. */
export interface ProfileDocument {
  title: string;
  meta: string;
  src: string;
  preview: string;
  pdf: boolean;
}

/** The viewer's model of a documents row: open URL, preview (a PDF's first page) and meta line. */
export function profileDocument(row: Row, mediaUrlFor: RichMediaUrlFor): ProfileDocument {
  // The server sets mime_type from the granted file, and clears artifact when it is not granted.
  const mime = text(row.mime_type);
  const src = mime ? photoSource(text(row.artifact), mediaUrlFor) : '';
  return {
    title: text(row.title),
    meta: [text(row.kind), text(row.date)].filter(Boolean).join(' · '),
    src,
    preview: src ? richMediaDisplayUrl(src, 320) : '',
    pdf: mime === 'application/pdf',
  };
}

/** URL of an authorized photo sized for a slot; empty otherwise. */
export function photoUrl(artifactId: string, mediaUrlFor: RichMediaUrlFor, width: RichMediaWidth): string {
  const url = photoSource(artifactId, mediaUrlFor);
  return url ? richMediaDisplayUrl(url, width) : '';
}

export function rowsOf(value: unknown): Row[] {
  return Array.isArray(value) ? value.filter((row): row is Row => !!row && typeof row === 'object' && !Array.isArray(row)) : [];
}

export interface Graph {
  people: Map<string, Person>;
  /** All parents of a child, fathers first. */
  parents: Map<string, string[]>;
  children: Map<string, string[]>;
  partners: Map<string, string[]>;
  /** Relation of a child to one parent, keyed by `relationKey`; absent means birth. */
  relations: Map<string, ParentRelation>;
}

const relationKey = (child: string, parent: string) => `${child}\n${parent}`;

function push(map: Map<string, string[]>, key: string, value: string) {
  const list = map.get(key);
  if (!list) map.set(key, [value]);
  else if (!list.includes(value)) list.push(value);
}

const birthOrder = (graph: Graph) => (a: string, b: string) => {
  const year = (id: string) => Number.parseInt(/\d{3,4}/.exec(graph.people.get(id)?.birth ?? '')?.[0] ?? '', 10);
  const left = year(a), right = year(b);
  if (Number.isNaN(left) || Number.isNaN(right)) return Number.isNaN(left) ? (Number.isNaN(right) ? 0 : 1) : -1;
  return left - right;
};

function parseRelation(value: unknown): ParentRelation {
  const relation = text(value).toLowerCase();
  return (PARENT_RELATIONS as readonly string[]).includes(relation) ? relation as ParentRelation : 'birth';
}

export function relationOf(graph: Graph, child: string, parent: string): ParentRelation {
  return graph.relations.get(relationKey(child, parent)) ?? 'birth';
}

/**
 * A child's parents grouped by relation, the child's own line first: birth parents, else the
 * strongest other group. Each group lists fathers first.
 */
export function parentGroups(graph: Graph, child: string): { relation: ParentRelation; parents: string[] }[] {
  const groups = new Map<ParentRelation, string[]>();
  for (const parent of graph.parents.get(child) ?? []) {
    const relation = relationOf(graph, child, parent);
    groups.set(relation, [...(groups.get(relation) ?? []), parent]);
  }
  return PARENT_RELATIONS.filter((relation) => groups.has(relation)).map((relation) => ({ relation, parents: groups.get(relation)! }));
}

/** Index people and relationships; parents of a child in one relation group count as partners. */
export function buildGraph(people: Row[], parents: Row[], partners: Row[], copy: Copy): Graph {
  const graph: Graph = { people: new Map(), parents: new Map(), children: new Map(), partners: new Map(), relations: new Map() };
  for (const row of people) {
    const person = toPerson(row, copy);
    if (person) graph.people.set(person.id, person);
  }
  for (const row of parents) {
    const child = text(row.child), parent = text(row.parent);
    if (!graph.people.has(child) || !graph.people.has(parent) || child === parent) continue;
    push(graph.parents, child, parent);
    push(graph.children, parent, child);
    // The same pair from two families (Gramps) keeps its strongest relation.
    const key = relationKey(child, parent), relation = parseRelation(row.relation);
    const known = graph.relations.get(key);
    if (!known || PARENT_RELATIONS.indexOf(relation) < PARENT_RELATIONS.indexOf(known)) graph.relations.set(key, relation);
  }
  for (const row of partners) {
    const a = text(row.a), b = text(row.b);
    if (!graph.people.has(a) || !graph.people.has(b) || a === b) continue;
    push(graph.partners, a, b);
    push(graph.partners, b, a);
  }
  // Fathers left of mothers, like a printed pedigree.
  for (const list of graph.parents.values()) list.sort((a, b) => Number(graph.people.get(a)?.gender === 'F') - Number(graph.people.get(b)?.gender === 'F'));
  for (const child of graph.parents.keys()) {
    for (const group of parentGroups(graph, child)) {
      for (const a of group.parents) for (const b of group.parents) if (a !== b) push(graph.partners, a, b);
    }
  }
  const order = birthOrder(graph);
  for (const list of graph.children.values()) list.sort(order);
  return graph;
}

/** Children of the person's own parents (their first parent group), oldest first. */
export function siblingsOf(graph: Graph, id: string): string[] {
  const result = new Set<string>();
  for (const parent of parentGroups(graph, id)[0]?.parents ?? []) {
    for (const child of graph.children.get(parent) ?? []) if (child !== id) result.add(child);
  }
  return [...result].sort(birthOrder(graph));
}

export type NodeKind = 'focus' | 'ancestor' | 'descendant' | 'partner' | 'sibling';
export interface TreeNode { key: string; id: string; x: number; y: number; kind: NodeKind; moreUp: boolean; moreDown: boolean }
/** One SVG path; `family` lines (parents to children) are drawn over a gap in earlier ones. */
export interface TreeLine { d: string; dashed: boolean; family: boolean }
/** A relation tag on a parent-to-child line other than birth. */
export interface TreeLabel { x: number; y: number; relation: ParentRelation }
export interface Box { left: number; top: number; right: number; bottom: number }
export interface TreeLayout {
  nodes: TreeNode[];
  lines: TreeLine[];
  labels: TreeLabel[];
  /** Centre of each couple line, where the couple mark sits. */
  couples: { x: number; y: number }[];
  bounds: Box;
  /** The focused person and their parents: what an opening view must show. */
  frame: Box;
}
export interface TreeMetrics { width: number; height: number; gapX: number; gapY: number; coupleGap: number }

export const TREE_METRICS: TreeMetrics = { width: 172, height: 76, gapX: 28, gapY: 76, coupleGap: 22 };
export const COMPACT_TREE_METRICS: TreeMetrics = { width: 112, height: 124, gapX: 14, gapY: 56, coupleGap: 16 };

interface Link { parents: TreeNode[]; kids: { node: TreeNode; enter: number }[] }

/**
 * Hourglass layout around `focus`. Above it each person's own parents (birth, else the strongest
 * group) continue the pedigree; other parent groups (adoptive, step, foster) stand beside them
 * without their own ancestors. The focus forms a couple unit with its partners (the first on the
 * spouse side), its siblings stand apart on one side under their parents' line, and half
 * siblings hang from their own couple. Below, every person is a couple unit over its children.
 * Node x is the card centre, y its top edge; the focus card is centred at x = 0.
 */
export function layoutTree(graph: Graph, focus: string, options: { ancestors: number; descendants: number }, metrics: TreeMetrics = TREE_METRICS): TreeLayout {
  const { width: W, height: H, gapX, gapY, coupleGap } = metrics;
  const siblingGap = gapX * 3;
  const rowY = (level: number) => level * (H + gapY);
  const nodes: TreeNode[] = [];
  const seen = new Map<string, number>();
  const add = (id: string, x: number, level: number, kind: NodeKind, moreUp = false, moreDown = false) => {
    const count = seen.get(id) ?? 0;
    seen.set(id, count + 1);
    const node = { key: count ? `${id}#${count}` : id, id, x, y: rowY(level), kind, moreUp, moreDown };
    nodes.push(node);
    return node;
  };
  const empty = { left: 0, top: 0, right: 0, bottom: 0 };
  if (!graph.people.has(focus)) return { nodes, lines: [], labels: [], couples: [], bounds: empty, frame: empty };
  const hasParents = (id: string) => (graph.parents.get(id)?.length ?? 0) > 0;
  const hasChildren = (id: string) => (graph.children.get(id)?.length ?? 0) > 0;
  const partnersOf = (id: string) => graph.partners.get(id) ?? [];
  /** Where the `index`-th of `count` further lines enters a card on one side: always inside it. */
  const entryOffset = (index: number, count: number) =>
    W / 4 + index * Math.min(14, (W / 2 - 10 - W / 4) / Math.max(1, count - 1));
  const order = birthOrder(graph);
  const links = new Map<string, Link>();
  // Couples are the card pairs placed as a couple, never matched by person: the same person can
  // appear twice (two brothers who both married X), and each copy belongs to one family only.
  const couplePairs = new Map<string, [TreeNode, TreeNode]>();
  const pair = (a: TreeNode, b: TreeNode) => [a.key, b.key].sort().join('+');
  const couple = (a: TreeNode, b: TreeNode) => { couplePairs.set(pair(a, b), [a, b]); };
  const link = (parents: TreeNode[], kid: TreeNode, enter = 0) => {
    const sorted = [...parents].sort((a, b) => a.x - b.x);
    if (sorted.length === 2) couple(sorted[0], sorted[1]);
    const key = `${sorted.map((node) => node.key).join('+')}>${kid.y}`;
    const entry = links.get(key) ?? { parents: sorted, kids: [] };
    entry.kids.push({ node: kid, enter });
    links.set(key, entry);
  };

  // Siblings of the focus and the other parents of half siblings, who join the parents' row.
  const ownParents = parentGroups(graph, focus)[0]?.parents ?? [];
  const focusGroupIds = new Set(parentGroups(graph, focus).flatMap((group) => group.parents));
  // A half sibling has a known own parent the focus lacks; a sibling missing one of the focus's
  // parents in the data hangs from the parents it shares.
  const siblings = siblingsOf(graph, focus).map((id) => {
    const shared = (graph.parents.get(id) ?? []).filter((parent) => ownParents.includes(parent));
    const other = (parentGroups(graph, id)[0]?.parents ?? []).find((parent) => !ownParents.includes(parent));
    return { id, shared, other };
  });
  const extras = new Map<string, 'left' | 'right'>();
  for (const sibling of siblings) {
    if (sibling.other && !focusGroupIds.has(sibling.other) && !extras.has(sibling.other)) {
      extras.set(sibling.other, sibling.shared[0] === ownParents[0] && ownParents.length > 1 ? 'left' : 'right');
    }
  }

  // Ancestors.
  interface Item { ids: string[]; enter: number }
  const itemWidth = (item: Item) => item.ids.length * W + (item.ids.length - 1) * coupleGap;
  const ancestorItems = (id: string, depth: number, path: Set<string>) => {
    if (depth >= options.ancestors || path.has(id)) return null;
    const [own, ...others] = parentGroups(graph, id);
    if (!own) return null;
    const left: Item[] = [], right: Item[] = [];
    for (const group of others) {
      // Beside the parent they partner, else to the right.
      const nextToFather = own.parents.length > 1 && group.parents.some((parent) => partnersOf(own.parents[0]).includes(parent))
        && !group.parents.some((parent) => partnersOf(own.parents.at(-1)!).includes(parent));
      (nextToFather ? left : right).push({ ids: group.parents, enter: 0 });
    }
    if (depth === 0) for (const [extra, side] of extras) (side === 'left' ? left : right).push({ ids: [extra], enter: Number.NaN });
    // Each further group enters the child's card at its own point, so lines stay apart.
    left.filter((item) => !Number.isNaN(item.enter)).forEach((item, index, list) => { item.enter = -entryOffset(index, list.length); });
    right.filter((item) => !Number.isNaN(item.enter)).forEach((item, index, list) => { item.enter = entryOffset(index, list.length); });
    return { own: own.parents, left, right };
  };
  const ancestorWidth = new Map<string, number>();
  const widthUp = (id: string, depth: number, path: Set<string>): number => {
    const items = ancestorItems(id, depth, path);
    const next = new Set(path).add(id);
    const widths = items ? [
      ...items.left.map(itemWidth), ...items.own.map((parent) => widthUp(parent, depth + 1, next)), ...items.right.map(itemWidth),
    ] : [];
    const width = Math.max(W, widths.reduce((sum, value) => sum + value, 0) + gapX * Math.max(0, widths.length - 1));
    ancestorWidth.set(`${id}@${depth}`, width);
    return width;
  };
  let focusParents: TreeNode[] = [];
  const extraNodes = new Map<string, TreeNode>();
  const placeUp = (id: string, depth: number, left: number, path: Set<string>, child: (x: number) => TreeNode): TreeNode => {
    const items = ancestorItems(id, depth, path);
    if (!items) return child(left + W / 2);
    const next = new Set(path).add(id);
    const level = -(depth + 1);
    let cursor = left;
    const cards = (item: Item) => {
      const placed = item.ids.map((parent, index) => add(
        parent, cursor + index * (W + coupleGap) + W / 2, level, depth === 0 && Number.isNaN(item.enter) ? 'partner' : 'ancestor', hasParents(parent),
      ));
      cursor += itemWidth(item) + gapX;
      return { item, placed };
    };
    const leftCards = [...items.left].reverse().map(cards);
    const own = items.own.map((parent) => {
      const width = ancestorWidth.get(`${parent}@${depth + 1}`) ?? W;
      const shown = depth + 1 < options.ancestors && !next.has(parent);
      const node = placeUp(parent, depth + 1, cursor, next, (x) => add(parent, x, level, 'ancestor', !shown && hasParents(parent)));
      cursor += width + gapX;
      return node;
    });
    const rightCards = items.right.map(cards);
    const node = child((own[0].x + own[own.length - 1].x) / 2);
    link(own, node);
    for (const { item, placed } of [...leftCards, ...rightCards]) {
      if (Number.isNaN(item.enter)) extraNodes.set(placed[0].id, placed[0]);
      else link(placed, node, item.enter);
      // An adoptive or step parent married to a birth parent stands as that parent's couple.
      for (const parent of placed) for (const birth of own) if (partnersOf(birth.id).includes(parent.id)) couple(birth, parent);
    }
    if (depth === 0) focusParents = own;
    return node;
  };
  const upWidth = widthUp(focus, 0, new Set());
  const focusNode = placeUp(focus, 0, -upWidth / 2, new Set(), (x) => add(focus, x, 0, 'focus'));
  const upShift = -focusNode.x;
  for (const node of nodes) node.x += upShift;

  // The focus and its descendants: couple units over their children.
  const unitPartners = (id: string) => partnersOf(id).filter((partner) => partner !== focus || id === focus);
  const sides = (id: string) => {
    const spouseRight = graph.people.get(id)?.gender !== 'F';
    const left: string[] = [], right: string[] = [];
    unitPartners(id).forEach((partner, index) => ((index % 2 === 0) === spouseRight ? right : left).push(partner));
    return { left, right };
  };
  const unitWidth = (id: string) => W + unitPartners(id).length * (W + coupleGap);
  const childrenOf = (id: string) => {
    const { left, right } = sides(id);
    const rank = new Map<string, number>([...[...left].reverse().map((partner, index) => [partner, index] as const), ['', left.length], ...right.map((partner, index) => [partner, left.length + 1 + index] as const)]);
    const unionOf = (kid: string) => (graph.parents.get(kid) ?? []).find((parent) => rank.has(parent) && parent !== '') ?? '';
    return [...(graph.children.get(id) ?? [])].sort((a, b) => (rank.get(unionOf(a))! - rank.get(unionOf(b))!) || order(a, b));
  };
  const descendantWidth = new Map<string, number>();
  const widthDown = (id: string, depth: number, path: Set<string>): number => {
    const kids = depth < options.descendants && !path.has(id) ? childrenOf(id) : [];
    const next = new Set(path).add(id);
    const kidsWidth = kids.reduce((sum, kid) => sum + widthDown(kid, depth + 1, next), 0) + gapX * Math.max(0, kids.length - 1);
    const width = Math.max(unitWidth(id), kidsWidth);
    descendantWidth.set(`${id}@${depth}`, width);
    return width;
  };
  const placeDown = (id: string, depth: number, left: number, path: Set<string>, existing?: TreeNode): TreeNode => {
    const kids = depth < options.descendants && !path.has(id) ? childrenOf(id) : [];
    const next = new Set(path).add(id);
    const width = descendantWidth.get(`${id}@${depth}`) ?? unitWidth(id);
    const kidsWidth = kids.reduce((sum, kid) => sum + (descendantWidth.get(`${kid}@${depth + 1}`) ?? W), 0) + gapX * Math.max(0, kids.length - 1);
    let cursor = left + (width - kidsWidth) / 2;
    const kidNodes = kids.map((kid) => {
      const node = placeDown(kid, depth + 1, cursor, next);
      cursor += (descendantWidth.get(`${kid}@${depth + 1}`) ?? W) + gapX;
      return node;
    });
    const { left: leftPartners, right: rightPartners } = sides(id);
    const unit = unitWidth(id);
    const centre = kidNodes.length ? (kidNodes[0].x + kidNodes[kidNodes.length - 1].x) / 2 : left + width / 2;
    const unitLeft = Math.min(Math.max(centre - unit / 2, left), left + width - unit);
    const personX = unitLeft + leftPartners.length * (W + coupleGap) + W / 2;
    const moreDown = !(depth < options.descendants) && hasChildren(id);
    const node = existing ?? add(id, personX, depth, 'descendant', false, moreDown);
    if (existing) Object.assign(existing, { x: personX, y: rowY(depth), moreDown });
    const partnerNodes = new Map<string, TreeNode>();
    leftPartners.forEach((partner, index) => partnerNodes.set(partner, add(partner, personX - (index + 1) * (W + coupleGap), depth, 'partner', hasParents(partner))));
    rightPartners.forEach((partner, index) => partnerNodes.set(partner, add(partner, personX + (index + 1) * (W + coupleGap), depth, 'partner', hasParents(partner))));
    for (const partnerNode of partnerNodes.values()) couple(node, partnerNode);
    for (const kidNode of kidNodes) {
      // The child hangs from this person and the shown partner in the same relation (else, for a
      // step child, its birth parent); every other shown partner of a different relation, such
      // as an adoptive one, gets its own line into the child's card.
      const relation = relationOf(graph, kidNode.id, id);
      const others = (graph.parents.get(kidNode.id) ?? []).filter((parent) => partnerNodes.has(parent));
      const co = others.find((parent) => relationOf(graph, kidNode.id, parent) === relation)
        ?? (relation !== 'birth' ? others.find((parent) => relationOf(graph, kidNode.id, parent) === 'birth') : undefined);
      link(co ? [node, partnerNodes.get(co)!] : [node], kidNode);
      others.filter((parent) => parent !== co).forEach((parent, index, list) => {
        const side = Math.sign(partnerNodes.get(parent)!.x - kidNode.x) || 1;
        link([partnerNodes.get(parent)!], kidNode, side * entryOffset(index, list.length));
      });
    }
    return node;
  };
  const downWidth = widthDown(focus, 0, new Set());
  const before = nodes.length;
  placeDown(focus, 0, -downWidth / 2, new Set(), focusNode);
  const downShift = -focusNode.x;
  for (const node of [focusNode, ...nodes.slice(before)]) node.x += downShift;

  // Siblings stand apart from the focus's couple unit, on the side away from its first partner.
  if (focusParents.length) {
    const row = nodes.filter((node) => node.y === 0);
    const rowLeft = Math.min(...row.map((node) => node.x)) - W / 2;
    const rowRight = Math.max(...row.map((node) => node.x)) + W / 2;
    const firstPartner = row.find((node) => node.kind === 'partner' && node.id === unitPartners(focus)[0]);
    const full = siblings.filter((sibling) => !sibling.other).map((sibling) => sibling.id);
    const half = siblings.filter((sibling) => sibling.other).sort((a, b) => (a.other! < b.other! ? -1 : a.other! > b.other! ? 1 : 0) || order(a.id, b.id));
    const leftIds: { id: string; shared: string[]; other?: string }[] = [];
    const rightIds: typeof leftIds = [];
    if (firstPartner) {
      const sideList = firstPartner.x > 0 ? leftIds : rightIds;
      sideList.push(...(firstPartner.x > 0 ? [...full].reverse() : full).map((id) => ({ id, shared: ownParents })));
    } else {
      leftIds.push(...full.filter((id) => order(id, focus) < 0).reverse().map((id) => ({ id, shared: ownParents })));
      rightIds.push(...full.filter((id) => order(id, focus) >= 0).map((id) => ({ id, shared: ownParents })));
    }
    // Half siblings stand on the side of their other parent, so their line stays short.
    for (const sibling of half) (extras.get(sibling.other!) === 'left' ? leftIds : rightIds).push(sibling);
    const place = (list: typeof leftIds, direction: -1 | 1) => list.forEach((sibling, index) => {
      const edge = direction < 0 ? rowLeft : rowRight;
      const x = edge + direction * (siblingGap + W / 2 + index * (W + gapX));
      const node = add(sibling.id, x, 0, 'sibling', false, hasChildren(sibling.id));
      const shared = focusParents.filter((parent) => sibling.shared.includes(parent.id));
      const other = sibling.other ? extraNodes.get(sibling.other) ?? nodes.find((item) => item.y === rowY(-1) && item.id === sibling.other) : undefined;
      link(other ? [...shared, other] : shared.length ? shared : focusParents, node);
    });
    place(leftIds, -1);
    place(rightIds, 1);
  }

  // Lines: every shown couple, then every family from its couple to its children. Neighbouring
  // partners join card to card; partners with cards between them (a third partner) join above
  // the row, and their children's line starts in the gap next to the farther card.
  const lines: TreeLine[] = [];
  const labels: TreeLabel[] = [];
  const couples: { x: number; y: number }[] = [];
  const coupleStart = new Map<string, { origin: number; from: number }>();
  const over = new Map<number, number>();
  const ordered = [...couplePairs.values()].map(([a, b]) => (a.x <= b.x ? [a, b] : [b, a]) as [TreeNode, TreeNode])
    .sort((p, q) => (p[1].x - p[0].x) - (q[1].x - q[0].x));
  for (const [a, b] of ordered) {
    const between = nodes.filter((node) => node.y === a.y && node.x > a.x && node.x < b.x).sort((p, q) => p.x - q.x);
    if (!between.length) {
      const y = a.y + H / 2;
      lines.push({ d: `M${a.x + W / 2} ${y}H${b.x - W / 2}`, dashed: false, family: false });
      couples.push({ x: (a.x + b.x) / 2, y });
      coupleStart.set(pair(a, b), { origin: (a.x + b.x) / 2, from: y });
      continue;
    }
    // Cards stand between the partners (a third partner): an arc above the row, and the
    // children's line starts in the gap next to the partner farther from the focus.
    const count = over.get(a.y) ?? 0;
    over.set(a.y, count + 1);
    const y = a.y - 16 - 7 * count;
    const gap = Math.abs(b.x) >= Math.abs(a.x) ? (between.at(-1)!.x + b.x) / 2 : (a.x + between[0].x) / 2;
    lines.push({ d: `M${a.x + W / 4} ${a.y}V${y}H${b.x - W / 4}V${b.y}`, dashed: false, family: false });
    couples.push({ x: gap, y });
    coupleStart.set(pair(a, b), { origin: gap, from: y });
  }
  const byRow = new Map<number, (Link & { origin: number; from: number; span: [number, number] })[]>();
  for (const entry of links.values()) {
    const top = entry.parents[0].y;
    const start = entry.parents.length > 1 ? coupleStart.get(pair(entry.parents[0], entry.parents[1])) : undefined;
    const origin = start?.origin ?? (entry.parents[0].x + entry.parents[entry.parents.length - 1].x) / 2;
    const from = start?.from ?? (entry.parents.length > 1 ? top + H / 2 : top + H);
    const xs = [origin, ...entry.kids.map((kid) => kid.node.x + kid.enter)];
    const list = byRow.get(top) ?? [];
    list.push({ ...entry, origin, from, span: [Math.min(...xs), Math.max(...xs)] });
    byRow.set(top, list);
  }
  for (const [top, list] of byRow) {
    // Families whose lines would run along each other get separate bars inside the gap.
    list.sort((a, b) => a.span[0] - b.span[0]);
    const slotEnds: number[] = [];
    const slots = list.map((entry) => {
      let slot = slotEnds.findIndex((end) => end < entry.span[0] - 4);
      if (slot < 0) slot = slotEnds.length;
      slotEnds[slot] = entry.span[1];
      return slot;
    });
    const gapTop = top + H, childTop = top + H + gapY, margin = 8;
    const step = slotEnds.length > 1 ? Math.min(10, (childTop - gapTop - 2 * margin - 14) / (slotEnds.length - 1)) : 0;
    const first = slotEnds.length > 1 ? gapTop + margin : gapTop + (childTop - gapTop) * 0.4;
    list.forEach((entry, index) => {
      const bar = first + slots[index] * step;
      const ids = entry.parents.map((parent) => parent.id);
      const kids = entry.kids.map((kid) => ({ ...kid, x: kid.node.x + kid.enter, relation: ids.map((parent) => relationOf(graph, kid.node.id, parent)).find((relation) => relation !== 'birth') ?? 'birth' as ParentRelation }));
      const own = kids.filter((kid) => kid.relation === 'birth');
      lines.push({
        d: [
          `M${entry.origin} ${entry.from}V${bar}`, entry.span[0] < entry.span[1] ? `M${entry.span[0]} ${bar}H${entry.span[1]}` : '',
          ...own.map((kid) => `M${kid.x} ${bar}V${kid.node.y}`),
        ].join(''),
        dashed: !own.length, family: true,
      });
      const other = kids.filter((item) => item.relation !== 'birth');
      for (const kid of other) lines.push({ d: `M${kid.x} ${bar}V${kid.node.y}`, dashed: true, family: true });
      if (!other.length) return;
      // A group of adoptive, step or foster parents is named right under its own cards, where
      // groups never share a spot; a step child inside a birth family is named on its own line.
      const sole = !own.length && other.every((kid) => kid.relation === other[0].relation);
      const spots = sole ? [{ x: entry.origin, y: gapTop + 11, relation: other[0].relation }]
        : other.map((kid) => ({ x: kid.x, y: kid.node.y - 12, relation: kid.relation }));
      for (const spot of spots) {
        while (labels.some((label) => Math.abs(label.x - spot.x) < 72 && Math.abs(label.y - spot.y) < 18)) spot.y += 18;
        labels.push(spot);
      }
    });
  }
  const box = (list: TreeNode[]): Box => ({
    left: Math.min(...list.map((node) => node.x)) - W / 2,
    right: Math.max(...list.map((node) => node.x)) + W / 2,
    top: Math.min(...list.map((node) => node.y)),
    bottom: Math.max(...list.map((node) => node.y)) + H,
  });
  return { nodes, lines, labels, couples, bounds: box(nodes), frame: box([focusNode, ...focusParents]) };
}
