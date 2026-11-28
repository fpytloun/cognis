// Standalone replacement for specialized-blocks.ts (same exports). Each renderer is its own
// chunk; standalone.ts loads the ones a document uses before it mounts, and the server shell
// preloads the same chunks (STANDALONE_LAZY_BLOCK_SOURCES in cognis/rendering/deliverables.py).
import type { SpecializedBlockComponent } from './specialized-blocks';

export type { SpecializedBlockComponent } from './specialized-blocks';

type BlockModule = { default: SpecializedBlockComponent } | undefined;

const LOADERS: Record<string, () => Promise<BlockModule>> = {
  research_answer: () => import('./blocks/ResearchAnswerBlock.svelte') as Promise<BlockModule>,
  evidence_report: () => import('./blocks/EvidenceReportBlock.svelte') as Promise<BlockModule>,
  claim_cards: () => import('./blocks/EvidenceReportBlock.svelte') as Promise<BlockModule>,
  decision_matrix: () => import('./blocks/DecisionMatrixBlock.svelte') as Promise<BlockModule>,
  comparison_matrix: () => import('./blocks/DecisionMatrixBlock.svelte') as Promise<BlockModule>,
  day_agenda: () => import('./blocks/DayAgendaBlock.svelte') as Promise<BlockModule>,
  incident_timeline: () => import('./blocks/IncidentBlock.svelte') as Promise<BlockModule>,
  incident_checklist: () => import('./blocks/IncidentBlock.svelte') as Promise<BlockModule>,
  checklist: () => import('./blocks/IncidentBlock.svelte') as Promise<BlockModule>,
  source_list: () => import('./blocks/SourceListBlock.svelte') as Promise<BlockModule>,
};

const loaded = new Map<string, SpecializedBlockComponent>();
const pending = new Map<string, Promise<SpecializedBlockComponent>>();

export function isSpecializedBlockType(type: string): boolean {
  return Object.hasOwn(LOADERS, type);
}

export function loadedSpecializedBlock(type: string): SpecializedBlockComponent | undefined {
  return loaded.get(type);
}

export function loadSpecializedBlock(type: string): Promise<SpecializedBlockComponent> {
  const ready = loaded.get(type);
  if (ready) return Promise.resolve(ready);
  const loader = LOADERS[type];
  if (!loader) return Promise.reject(new Error(`Unknown block type ${type}`));
  let request = pending.get(type);
  if (!request) {
    // Vite resolves a failed chunk to undefined when a preloadError listener cancels it.
    request = loader().then((module) => {
      if (!module?.default) throw new Error('This block could not be loaded.');
      loaded.set(type, module.default);
      return module.default;
    }).finally(() => pending.delete(type));
    pending.set(type, request);
  }
  return request;
}

/** Specialized block types anywhere in a payload: blocks, nested children, pages and tabs. */
function specializedTypes(value: unknown, found: Set<string>, depth = 0): Set<string> {
  if (depth > 64 || !value || typeof value !== 'object') return found;
  if (Array.isArray(value)) {
    for (const item of value) specializedTypes(item, found, depth + 1);
    return found;
  }
  for (const [key, item] of Object.entries(value)) {
    if (key === 'type' && typeof item === 'string' && isSpecializedBlockType(item)) found.add(item);
    else if (item && typeof item === 'object') specializedTypes(item, found, depth + 1);
  }
  return found;
}

/**
 * Load every renderer a payload uses, on all its pages, so no page or tab ever shows a loading
 * state. The shell preloads the same chunks beside the entry script, so this rarely waits longer
 * than the entry itself.
 */
export function pendingSpecializedBlocks(payload: unknown): Promise<void> | null {
  const missing = [...specializedTypes(payload, new Set())].filter((type) => !loaded.has(type));
  if (!missing.length) return null;
  // A failed load surfaces in the block itself; the rest of the document still renders.
  return Promise.allSettled(missing.map(loadSpecializedBlock)).then(() => undefined);
}
