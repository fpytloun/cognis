import type { RichDataWire } from '$lib/rich-deliverable';
import type { DocumentDataClient } from '../live-data';
import { applyMedia, canonicalParameters, evaluateLive, type LiveManifest, type LiveQueryEngine } from './evaluate';

/**
 * The data client of a live export: evaluation runs in the page, nothing is watched and the
 * definition never changes. A frozen export shows its own evaluation until the engine is ready
 * when the reader opens it with the exported filters.
 */
export function liveExportClient(
  payload: Record<string, unknown>, manifest: LiveManifest, engine: Promise<LiveQueryEngine>,
): DocumentDataClient {
  const exportedAt = Date.parse(manifest.exported_at);
  const now = () => manifest.frozen ? exportedAt : Date.now();
  let ready: LiveQueryEngine | null = null;
  void engine.then(value => { ready = value; }, () => undefined);
  return {
    async evaluate(params, page): Promise<RichDataWire> {
      if (!ready && manifest.frozen) {
        const zone = typeof payload.timezone === 'string' ? payload.timezone : 'UTC';
        const { params: canonical } = canonicalParameters(
          (payload.params ?? {}) as Parameters<typeof canonicalParameters>[0], params, manifest.snapshot, exportedAt, zone,
        );
        if (JSON.stringify(canonical) === JSON.stringify(manifest.snapshot.params)) {
          const shown = page === undefined || manifest.pages === null ? null : new Set(manifest.pages[page] ?? []);
          const blocks = structuredClone(Object.fromEntries(Object.entries(manifest.snapshot.blocks)
            .filter(([address]) => !shown || shown.has(address))));
          // The same media step as an evaluation in the page (literal image tables included).
          return { ...manifest.snapshot, blocks, media_manifest: applyMedia(payload, blocks, manifest) };
        }
      }
      return evaluateLive(payload, manifest, await engine, params, page, now());
    },
    definition: async () => ({ deliverable_id: manifest.snapshot.deliverable_id, rich_payload: payload as never }),
    watch: () => () => {},
  };
}
