// @vitest-environment node
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { gunzipSync } from 'node:zlib';
import { describe, expect, it } from 'vitest';
import { evaluateLive, InvalidParameters, type LiveManifest, type LiveQueryEngine } from './evaluate';

// The server's evaluation of the fixture document, pinned by tests/unit/test_rich_live_parity.py.
const fixture = path.resolve(__dirname, '../../../../../../tests/fixtures/rich_live_parity');
const document = JSON.parse(readFileSync(path.join(fixture, 'document.json'), 'utf8'));
const expected = JSON.parse(readFileSync(path.join(fixture, 'expected.json'), 'utf8'));

async function engine(): Promise<LiveQueryEngine> {
  const require = createRequire(import.meta.url);
  const dist = path.dirname(require.resolve('@duckdb/duckdb-wasm/dist/duckdb-node-blocking.cjs'));
  const duckdb = require('@duckdb/duckdb-wasm/dist/duckdb-node-blocking.cjs');
  const bundles = {
    mvp: { mainModule: path.join(dist, 'duckdb-mvp.wasm'), mainWorker: '' },
    eh: { mainModule: path.join(dist, 'duckdb-eh.wasm'), mainWorker: '' },
  };
  const db = await duckdb.createDuckDB(bundles, new duckdb.VoidLogger(), duckdb.NODE_RUNTIME);
  await db.instantiate();
  db.open({});
  db.registerFileBuffer('catalog.duckdb', gunzipSync(readFileSync(path.join(fixture, 'catalog.duckdb.gz'))));
  const connection = db.connect();
  for (const statement of [
    'SET autoload_known_extensions=false',
    "ATTACH 'catalog.duckdb' AS catalog (READ_ONLY)",
    'USE catalog',
    'SET enable_external_access=false',
  ]) connection.query(statement);
  return { query: async (sql: string) => connection.query(sql) };
}

describe('live app evaluation', () => {
  it('returns what the server returns for every pinned parameter set', async () => {
    const defaults = expected.cases[0];
    const manifest: LiveManifest = {
      exported_at: expected.now, frozen: true, timezone: 'UTC',
      viewer_param: expected.plan.viewer_param, blocks: expected.plan.blocks, pages: expected.plan.pages,
      snapshot: {
        deliverable_id: 'dlv_parity', source_vector: {}, params: defaults.params, options: defaults.options,
        invalid_params: [], default_params: defaults.default_params, blocks: defaults.blocks,
        evaluated_at: expected.now, evaluator_version: 'rich-data-2',
      },
      media: { purpose: {}, documents: {}, uploads: {} }, tiles: null,
    };
    const queries = await engine();
    for (const kase of expected.cases) {
      const evaluation = evaluateLive(document, manifest, queries, kase.supplied, undefined, Date.parse(expected.now));
      if (kase.error) {
        await expect(evaluation, JSON.stringify(kase.supplied)).rejects.toBeInstanceOf(InvalidParameters);
        continue;
      }
      const result = await evaluation;
      expect({ supplied: kase.supplied, params: result.params }).toEqual({ supplied: kase.supplied, params: kase.params });
      expect(result.invalid_params).toEqual(kase.invalid_params);
      const blocks = Object.fromEntries(Object.entries(result.blocks).map(([address, block]) => [
        address, { status: block.status, fields: block.fields, error: block.error },
      ]));
      expect(blocks).toEqual(kase.blocks);
    }
  }, 60_000);

  it('evaluates only the blocks of the requested page', async () => {
    const manifest = {
      exported_at: expected.now, frozen: true, timezone: 'UTC', viewer_param: 'viewer_email',
      blocks: expected.plan.blocks, pages: expected.plan.pages,
      snapshot: { ...expected.cases[0], deliverable_id: 'dlv_parity', source_vector: {}, evaluated_at: expected.now, evaluator_version: 'rich-data-2' },
      media: { purpose: {}, documents: {}, uploads: {} }, tiles: null,
    } as LiveManifest;
    const result = await evaluateLive(document, manifest, await engine(), {}, 'entries', Date.parse(expected.now));
    expect(Object.keys(result.blocks).sort()).toEqual([...expected.plan.pages.entries].sort());
  }, 60_000);

  it('keeps images the export authorized for literal table rows', async () => {
    const photo = `art_${'e'.repeat(32)}`;
    const key = `media_${'e'.repeat(32)}`;
    const item = { artifact_ref: photo, mime_type: 'image/png' };
    const table = {
      type: 'data_table', row_key: 'id', columns: [{ key: 'photo', label: 'Photo', format: 'image' }],
      rows: [{ id: 1, photo }],
    };
    const manifest = {
      exported_at: expected.now, frozen: true, timezone: 'UTC', viewer_param: 'viewer_email', blocks: {}, pages: null,
      snapshot: {
        deliverable_id: 'dlv_parity', source_vector: {}, params: {}, options: {}, invalid_params: [], blocks: {},
        media_manifest: { [key]: item }, evaluated_at: expected.now, evaluator_version: 'rich-data-2',
      },
      media: { purpose: {}, documents: {}, uploads: {} }, tiles: null,
    } as LiveManifest;
    const result = await evaluateLive({ blocks: [table] }, manifest, { query: async () => { throw new Error('no queries'); } }, {}, undefined, Date.parse(expected.now));
    expect(result.media_manifest).toEqual({ [key]: item });
    expect(result.blocks['$.blocks[0]'].fields.columns).toEqual([{ ...table.columns[0], images: [{ key }] }]);
  });
});
