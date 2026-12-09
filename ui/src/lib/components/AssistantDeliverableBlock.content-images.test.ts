import { render, screen } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { AssistantDeliverableTimelineItem } from '$lib/chat-v2/types';
import type { Deliverable } from '$lib/types/api';
import AssistantDeliverableBlock from './AssistantDeliverableBlock.svelte';
import { CONTENT_IMAGE_RESOLVER_CONTEXT, type ContentImageResolver } from '$lib/content-images';

const resolve = vi.fn<ContentImageResolver>();
const context = new Map([[CONTENT_IMAGE_RESOLVER_CONTEXT, resolve]]);

const qr = `art_${'d'.repeat(32)}`;

function delivered(deliverable: Deliverable): AssistantDeliverableTimelineItem {
  return {
    id: `assistant-deliverable:${deliverable.deliverable_id}`,
    kind: 'assistant_deliverable',
    sort_key: `00000000000000000001:assistant-deliverable:${deliverable.deliverable_id}`,
    source_refs: [],
    stable: true,
    status: 'complete',
    deliverable_id: deliverable.deliverable_id,
    format: deliverable.format,
    title: deliverable.title,
    deliverable,
  };
}

function taskDeliverable(overrides: Partial<Deliverable>): Deliverable {
  return {
    deliverable_id: 'dlv-task-notice',
    step_run_id: 'run-act',
    version: 1,
    attempt_number: 1,
    content: '',
    format: 'markdown',
    title: 'Záloha po splatnosti',
    target: null,
    outputs: {},
    rich_payload: null,
    validation_warnings: [],
    render_metadata: {},
    export_metadata: {},
    status: 'approved',
    evaluator_feedback: null,
    created_at: null,
    updated_at: null,
    ...overrides,
  };
}

describe('task outcome deliverables with an image the task created', () => {
  beforeEach(() => {
    resolve.mockReset().mockImplementation(async (id: string) => `https://files.example.test/${id}.png`);
  });

  it('shows a Markdown file-ID image inline in the delivered document', async () => {
    const view = render(AssistantDeliverableBlock, { context, props: {
      item: delivered(taskDeliverable({
        content: '# Záloha po splatnosti\n\nČástka 32 213 Kč.\n\n![QR Platba](' + qr + ')\n\nOdpověz prosím do pátku.',
      })),
      loadDeliverable: vi.fn(),
      conversational: true,
    } });

    const image = await screen.findByRole('img', { name: 'QR Platba' });
    expect(image).toHaveAttribute('src', `https://files.example.test/${qr}.png`);
    expect(view.container.querySelector('.rich-markdown')?.contains(image)).toBe(true);
    expect(resolve).toHaveBeenCalledWith(qr, expect.any(AbortSignal));
  });

  it('shows Rich figure media through the delivered document media route', async () => {
    render(AssistantDeliverableBlock, { context, props: {
      item: delivered(taskDeliverable({
        format: 'rich',
        content: 'Záloha po splatnosti',
        rich_payload: {
          version: 1,
          blocks: [{ type: 'figure', media: { key: 'media_qr', alt: 'QR Platba' } }],
          media_manifest: {
            media_qr: { artifact_ref: qr, mime_type: 'image/png', filename: 'qr.png', width: 300, height: 300 },
          },
        },
      })),
      loadDeliverable: vi.fn(),
      conversational: true,
    } });

    const image = await screen.findByRole('img', { name: 'QR Platba' });
    expect(image.getAttribute('src')).toContain('/deliverables/dlv-task-notice/media/media_qr');
  });
});
