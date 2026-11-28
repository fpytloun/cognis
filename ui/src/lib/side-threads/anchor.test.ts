import { describe, expect, it } from 'vitest';
import { explainRequest } from './anchor';
import type { FeedbackAnchorCandidate, FeedbackSourceRef } from '$lib/feedback/types';

const source: FeedbackSourceRef = {
  kind: 'transcript', conversation_id: 'c1', source_item_id: 'item-7', field_path: ['content'],
  source_event: { store: 's', session_id: 'sess', seq: 4, event_id: 'ev-9', event_type: 'assistant_message' },
};
const candidate = (kind: 'text' | 'whole'): FeedbackAnchorCandidate => ({
  locator: kind === 'text'
    ? { kind: 'text', range: { representation: 'feedback-text-v1', text_digest: 'dig', start: 12, end: 20, exact: 'the quote', prefix: 'before ', suffix: ' after' } }
    : { kind: 'whole' },
} as FeedbackAnchorCandidate);

describe('explainRequest', () => {
  it('maps a text selection of a transcript item to the contract anchor', () => {
    expect(explainRequest(candidate('text'), source)).toEqual({
      anchor: { source_item_id: 'item-7', source_event_id: 'ev-9', field_path: ['content'], start: 12, end: 20, text_digest: 'dig' },
      quote: 'the quote', context_before: 'before ', context_after: ' after',
    });
  });

  it('rejects non-text locators and non-transcript sources', () => {
    expect(explainRequest(candidate('whole'), source)).toBeNull();
    expect(explainRequest(candidate('text'), { kind: 'document', content_ref: 'x' })).toBeNull();
  });
});
