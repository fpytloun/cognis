// Research, decision, agenda and checklist renderers. The app bundles them with the viewer, so
// they render synchronously. The standalone build replaces this module with
// specialized-blocks-lazy.ts (see vite.standalone.config.ts), which splits each renderer into
// its own chunk and loads the ones a document uses before it mounts.
import type { Component } from 'svelte';
import DayAgendaBlock from './blocks/DayAgendaBlock.svelte';
import DecisionMatrixBlock from './blocks/DecisionMatrixBlock.svelte';
import EvidenceReportBlock from './blocks/EvidenceReportBlock.svelte';
import IncidentBlock from './blocks/IncidentBlock.svelte';
import ResearchAnswerBlock from './blocks/ResearchAnswerBlock.svelte';
import SourceListBlock from './blocks/SourceListBlock.svelte';

/** Props every specialized renderer accepts; each reads only the ones it declares. */
export type SpecializedBlockComponent = Component<{ block: Record<string, unknown>; sources: Record<string, unknown>[]; type: string }>;

const BLOCKS: Record<string, unknown> = {
  research_answer: ResearchAnswerBlock,
  evidence_report: EvidenceReportBlock,
  claim_cards: EvidenceReportBlock,
  decision_matrix: DecisionMatrixBlock,
  comparison_matrix: DecisionMatrixBlock,
  day_agenda: DayAgendaBlock,
  incident_timeline: IncidentBlock,
  incident_checklist: IncidentBlock,
  checklist: IncidentBlock,
  source_list: SourceListBlock,
};

export function isSpecializedBlockType(type: string): boolean {
  return Object.hasOwn(BLOCKS, type);
}

/** The renderer for a specialized block type when it is loaded, otherwise undefined. */
export function loadedSpecializedBlock(type: string): SpecializedBlockComponent | undefined {
  return BLOCKS[type] as SpecializedBlockComponent | undefined;
}

/** Load the renderer for a specialized block type. */
export async function loadSpecializedBlock(type: string): Promise<SpecializedBlockComponent> {
  const block = loadedSpecializedBlock(type);
  if (!block) throw new Error(`Unknown block type ${type}`);
  return block;
}

/**
 * Load the renderers a payload uses that are not loaded yet, so it renders without a loading
 * state; null when nothing needs loading. A renderer that fails to load reports in its block.
 */
export function pendingSpecializedBlocks(_payload: unknown): Promise<void> | null {
  return null;
}
