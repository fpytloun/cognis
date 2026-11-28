import { mount } from 'svelte';
import DataTableBlock from '../../../src/lib/components/rich/blocks/DataTableBlock.svelte';
import TableBlock from '../../../src/lib/components/rich/blocks/TableBlock.svelte';
import '../../../src/app.css';
import '../../../src/lib/components/rich/rich-blocks.css';
import '../../../src/lib/components/rich/rich-publication.css';
import { liveProps } from './props.svelte';

const query = new URLSearchParams(location.search);
const kind = query.get('case');
// `?block=table` renders the case as a plain `table` block instead of a `data_table`.
const asTable = query.get('block') === 'table';
const sites = ['north-prod', 'north-test', 'east-lab', 'south-lab', 'west-prod'];
const short = {
  type: 'data_table', title: 'Every column visible', row_key: 'site',
  columns: [
    { key: 'site', label: 'Site' }, { key: 'active', label: 'Active' },
    { key: 'exact', label: 'Exact' }, { key: 'missing', label: 'Missing' },
    { key: 'note', label: 'Note' },
  ],
  rows: sites.map((site, index) => ({ site, active: 10 + index, exact: 8 + index, missing: 2, note: 'All matched' })),
};
const long = {
  type: 'data_table', title: 'Prioritised columns', row_key: 'id', page_size: 10,
  columns: [
    { key: 'id', label: 'Id', priority: 1 }, { key: 'count', label: 'Count', priority: 2 },
    { key: 'owner', label: 'Owner', priority: 3 }, { key: 'region', label: 'Region', priority: 3 },
  ],
  rows: Array.from({ length: 25 }, (_, index) => ({
    id: `row-${index + 1}`, count: index * 3, owner: `owner-${index + 1}`, region: `region-${index + 1}`,
  })),
};
const origins = ['Ethiopia · Yirgacheffe', 'Kenya · Kirinyaga', 'Colombia · Huila'];
const clipped = {
  type: 'data_table', title: 'Clipped cells', row_key: 'bag',
  columns: [
    { key: 'bag', label: 'Bag' }, { key: 'coffee', label: 'Coffee' }, { key: 'roaster', label: 'Roaster' },
    { key: 'tasting', label: 'Tasting notes' },
  ],
  rows: Array.from({ length: 12 }, (_, index) => ({
    bag: `bag-${index + 1}`, coffee: origins[index % 3], roaster: index % 2 ? 'Atlas Roastery' : 'Forge Coffee',
    tasting: index ? 'Bergamot, jasmine, stone fruit and a long honeyed finish with cocoa' : 'Cocoa',
  })),
};
// Short values with spaces (a car name, a licence plate) beside free text, like a fleet table.
const cars = {
  type: 'data_table', title: 'Vozy', row_key: 'spz', detail_columns: ['vuz', 'spz', 'poznamka'],
  columns: [
    { key: 'vuz', label: 'Vůz' }, { key: 'spz', label: 'SPZ' }, { key: 'ridic', label: 'Řidič' },
    { key: 'registrace', label: '1. registrace' }, { key: 'stk', label: 'STK do' },
    { key: 'poznamka', label: 'Poznámka' }, { key: 'servis', label: 'Servisní historie', wrap: true, max_width: 28 },
  ],
  rows: [
    { vuz: 'Audi A4 Avant', spz: '7XY 4321', ridic: 'Jana', registrace: 2012, stk: '11/2026',
      poznamka: 'Zimní pneumatiky uložené v pneuservisu, výměna před listopadem a kontrola brzd',
      servis: 'Velký servis 2024, rozvody 2023, spojka 2021' },
    { vuz: 'Škoda Octavia Combi', spz: '5AB 1234', ridic: 'Petr', registrace: 2018, stk: '6/2027',
      poznamka: 'Bez závad, nová baterie 2025', servis: 'Olej 2025' },
  ],
};
// Tall and wide: scrolls both ways, with a totals footer.
const fleet = {
  ...cars, title: 'Flotila', sticky_header: true,
  // The licence plate leads: a short label that freezes even on a phone.
  columns: [cars.columns[1], cars.columns[0], cars.columns[2], { key: 'najeto', label: 'Najeto km', footer: 'sum' }, ...cars.columns.slice(3)],
  rows: Array.from({ length: 40 }, (_, index) => ({
    ...cars.rows[index % 2], vuz: `${cars.rows[index % 2].vuz} ${index + 1}`, spz: `${index + 1}AB ${1000 + index}`, najeto: 10000 + index,
  })),
};
type Table = { rows: Record<string, unknown>[] } & Record<string, unknown>;
const blocks: Record<string, Table> = { long, clipped, cars, fleet, 'cars-unfrozen': { ...cars, freeze_first_column: false } };
const props = liveProps({ block: blocks[kind ?? ''] ?? short as Table });
// The reader's document scope supplies the Rich palette (surfaces the sticky cells paint).
const target = document.getElementById('app')!;
target.className = 'rich-deliverable';
// The reader's presentation scope, whose publication styles repaint table cells.
Object.assign(target.dataset, { presentation: 'dashboard', richDensity: 'comfortable' });
if (asTable) mount(TableBlock, { target, props: { block: { ...props.block, type: 'table' } } });
else mount(DataTableBlock, { target, props });
// Replaces one cell like a live evaluation that keeps the row and column.
Object.assign(window, { setCell(row: number, key: string, value: unknown) {
  props.block = { ...props.block, rows: props.block.rows.map((item, index) => index === row ? { ...item, [key]: value } : item) };
} });
