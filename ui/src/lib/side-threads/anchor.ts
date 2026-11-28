import type { FeedbackAnchorCandidate, FeedbackSourceRef } from '$lib/feedback/types';
import type { CreateExplainRequest } from './types';

/** Build the Explain request from a mapped text selection of a stable assistant transcript source. */
export function explainRequest(
  candidate: FeedbackAnchorCandidate,
  source: FeedbackSourceRef
): Omit<CreateExplainRequest, 'kind'> | null {
  if (candidate.locator.kind !== 'text' || source.kind !== 'transcript') return null;
  const range = candidate.locator.range;
  return {
    anchor: {
      source_item_id: source.source_item_id,
      source_event_id: source.source_event.event_id ?? null,
      field_path: source.field_path,
      start: range.start,
      end: range.end,
      text_digest: range.text_digest,
    },
    quote: range.exact,
    context_before: range.prefix,
    context_after: range.suffix,
  };
}
