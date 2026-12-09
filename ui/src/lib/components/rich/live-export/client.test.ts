import { describe, expect, it } from 'vitest';
import { liveExportClient } from './client';
import type { LiveManifest, LiveQueryEngine } from './evaluate';

describe('live app data client', () => {
  it('shows the exported evaluation with its images before the engine is ready', async () => {
    const photo = `art_${'e'.repeat(32)}`;
    const key = `media_${'e'.repeat(32)}`;
    const item = { artifact_ref: photo, mime_type: 'image/png' };
    const table = {
      type: 'data_table', row_key: 'id', columns: [{ key: 'photo', label: 'Photo', format: 'image' }],
      rows: [{ id: 1, photo }],
    };
    const manifest = {
      exported_at: '2026-03-15T10:30:00.000+00:00', frozen: true, timezone: 'UTC', viewer_param: 'viewer_email',
      blocks: {}, pages: null,
      snapshot: {
        deliverable_id: 'dlv_frozen', source_vector: {}, params: {}, options: {}, invalid_params: [], blocks: {},
        media_manifest: { [key]: item }, evaluated_at: '2026-03-15T10:30:00+00:00', evaluator_version: 'rich-data-2',
      },
      media: { purpose: {}, documents: {}, uploads: {} }, tiles: null,
    } as LiveManifest;
    const pending = new Promise<LiveQueryEngine>(() => {});
    const result = await liveExportClient({ blocks: [table] }, manifest, pending).evaluate({});
    expect(result.media_manifest).toEqual({ [key]: item });
    expect(result.blocks['$.blocks[0]'].fields.columns).toEqual([{ ...table.columns[0], images: [{ key }] }]);
  });
});
