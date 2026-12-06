import { describe, expect, it } from 'vitest';
import { rowActionValues, type ActionDefinition } from '../actions';
import {
  COPY, mapKinds, pointBounds, positionedRow, searchPoints, tileUrlTemplate, toPoints, visiblePoints,
} from './map';

const copy = COPY.en;
const rows = [
  { id: 'p1', lat: 49.2, lon: 16.6, label: 'Brno', kind: 'birth', detail: 'Born here\nin 1890', person_id: 'I1' },
  { id: 'p2', lat: 50.08, lon: 14.43, label: 'Praha', kind: 'marriage' },
  { id: 3, lat: 49.21, lon: 15.88, label: 'Třebíč', kind: 'residence' },
  { id: 'p4', lat: null, lon: null, label: 'Unknown village', kind: 'birth' },
  { lat: 1, lon: 1, label: 'no id' },
];

describe('map rows', () => {
  it('keeps rows with an id and marks rows without both coordinates as not located', () => {
    const points = toPoints(rows, copy);
    expect(points.map(point => point.row.id)).toEqual(['p1', 'p2', 3, 'p4']);
    expect(points[3]).toMatchObject({ lat: null, lon: null });
    expect(points.filter(point => point.lat === null)).toHaveLength(1);
  });

  it('keeps integer and string ids apart', () => {
    const points = toPoints([{ id: 1, lat: 0, lon: 0 }, { id: '1', lat: 1, lon: 1 }, { id: 'constructor', lat: 2, lon: 2 }], copy);
    expect(new Set(points.map(point => point.id)).size).toBe(3);
  });

  it('labels a row without a label as untitled and keeps detail line breaks', () => {
    const [point] = toPoints([{ id: 'x', lat: 0, lon: 0, detail: 'a\nb' }], copy);
    expect(point.label).toBe('(untitled)');
    expect(point.detail).toBe('a\nb');
  });

  it('frames only located points', () => {
    expect(pointBounds(toPoints(rows, copy))).toEqual({ south: 49.2, west: 14.43, north: 50.08, east: 16.6 });
    expect(pointBounds(toPoints([{ id: 'a', lat: null, lon: null }], copy))).toBeNull();
  });
});

describe('map kinds', () => {
  it('orders declared kinds first, then undeclared ones, with counts and distinct hues', () => {
    const kinds = mapKinds({ marriage: { label: 'Sňatek', color: 'rose', icon: 'heart' }, death: { label: 'Úmrtí' } }, toPoints(rows, copy));
    expect(kinds.map(kind => [kind.value, kind.label, kind.count])).toEqual([
      ['marriage', 'Sňatek', 1], ['death', 'Úmrtí', 0], ['birth', 'birth', 2], ['residence', 'residence', 1],
    ]);
    expect(kinds[0]).toMatchObject({ color: 'rose', icon: 'heart' });
    expect(new Set(kinds.map(kind => kind.color)).size).toBe(4);
  });

  it('ignores icons and colours outside the supported sets', () => {
    const [kind] = mapKinds({ a: { label: 'A', color: '#ff0000', icon: 'skull' } }, []);
    expect(kind.icon).toBe('');
    expect(kind.color).not.toBe('#ff0000');
  });

  it('filters hidden kinds', () => {
    const points = toPoints(rows, copy);
    expect(visiblePoints(points, new Set(['birth'])).map(point => point.row.id)).toEqual(['p2', 3]);
  });
});

describe('map search', () => {
  const points = toPoints(rows, copy);
  const kinds = mapKinds({ marriage: { label: 'Sňatek' } }, points);
  it('matches label, detail and kind label without diacritics', () => {
    const ids = (query: string) => searchPoints(points, kinds, query).map(point => point.row.id);
    expect(ids('trebic')).toEqual([3]);
    expect(ids('snatek')).toEqual(['p2']);
    expect(ids('1890')).toEqual(['p1']);
    expect(ids('village')).toEqual(['p4']);
  });
  it('returns nothing for an empty query', () => {
    expect(searchPoints(points, kinds, '  ')).toEqual([]);
  });
});

describe('map action prefill', () => {
  const definition: ActionDefinition = {
    label: 'Move place',
    inputs: { id: { type: 'text' }, lat: { type: 'number' }, lon: { type: 'number' }, note: { type: 'text' } },
  } as unknown as ActionDefinition;

  it('prefills a move form with the row and the new rounded position', () => {
    const row = positionedRow(rows[0], 49.123456789, 16.987654321);
    const values = rowActionValues(definition, { run: 'move', inputs: { id: 'id', lat: 'lat', lon: 'lon' } }, row);
    expect(values).toEqual({ id: 'p1', lat: 49.123457, lon: 16.987654 });
  });

  it('prefills an add form with the clicked position only, wrapping the longitude', () => {
    const row = positionedRow({}, 10, 190);
    const values = rowActionValues(definition, { run: 'add', inputs: { lat: 'lat', lon: 'lon' } }, row);
    expect(values).toEqual({ lat: 10, lon: -170 });
  });
});

describe('map tiles', () => {
  it('derives the same-origin tile route of a signed-in reader, keeping the chat scope', () => {
    const template = tileUrlTemplate(key => `/api/v1/deliverables/dlv_1/media/${key}?accessor_conversation_id=conv_9`);
    expect(template).toBe('/api/v1/deliverables/dlv_1/map-tiles/{z}/{x}/{y}.png?accessor_conversation_id=conv_9');
  });
  it('derives the share-link tile route', () => {
    expect(tileUrlTemplate(key => `/api/v1/deliverables/share/tok_abc/media/${key}`))
      .toBe('/api/v1/deliverables/share/tok_abc/map-tiles/{z}/{x}/{y}.png');
  });
  it('has no tiles for offline copies or foreign URLs', () => {
    expect(tileUrlTemplate(() => '')).toBe('');
    expect(tileUrlTemplate(() => 'data:image/png;base64,AAAA')).toBe('');
    expect(tileUrlTemplate(key => `https://tile.example.org/media/${key}`)).toBe('');
  });
});
