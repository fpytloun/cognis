import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ChatMessage from './ChatMessage.svelte';
import { failedUserMessageActionsContext } from '$lib/chat-message-actions';
import type { MessageTimelineItem } from '$lib/timeline-render-model';

afterEach(cleanup);

const item: MessageTimelineItem = {
  id: 'user:rejected-message', kind: 'message', sessionId: null,
  role: 'user', content: 'Review attachment', html: '<p>Review attachment</p>',
  seq: null, timestamp: null, optimistic: true, deliveryStatus: 'failed',
  clientMessageId: 'rejected-message',
};

describe('failed unsent message actions', () => {
  it.each([false, true])('retries and deletes the original message, blocking repeat actions (compact: %s)', async compact => {
    let finishRetry!: () => void;
    const retry = vi.fn(() => new Promise<void>(resolve => { finishRetry = resolve; }));
    const discard = vi.fn(async () => undefined);
    render(ChatMessage, {
      props: { item, compact },
      context: new Map([[failedUserMessageActionsContext, { enabled: () => true, retry, discard }]]),
    });
    const retryButton = screen.getByRole('button', { name: 'Retry sending message' });
    const deleteButton = screen.getByRole('button', { name: 'Delete unsent message' });
    await fireEvent.click(retryButton);
    expect(retry).toHaveBeenCalledExactlyOnceWith('rejected-message');
    expect(retryButton).toBeDisabled();
    expect(deleteButton).toBeDisabled();
    finishRetry();
    await waitFor(() => expect(deleteButton).toBeEnabled());
    await fireEvent.click(deleteButton);
    expect(discard).toHaveBeenCalledExactlyOnceWith('rejected-message');
  });

  it('offers to send without the failed attachment only when one failed', async () => {
    const sendWithoutFailed = vi.fn(async () => undefined);
    const actions = { enabled: () => true, retry: vi.fn(), discard: vi.fn(), sendWithoutFailed };
    const uploaded = { artifact_id: 'art_ok', kind: 'image' as const, mime_type: 'image/png', filename: 'ok.png', size_bytes: 1 };
    const view = render(ChatMessage, {
      props: { item: { ...item, attachments: [uploaded] } },
      context: new Map([[failedUserMessageActionsContext, actions]]),
    });
    expect(screen.queryByRole('button', { name: 'Send without failed' })).toBeNull();
    view.unmount();
    render(ChatMessage, {
      props: { item: { ...item, attachments: [uploaded, { ...uploaded, artifact_id: 'local:big', local_id: 'big',
        filename: 'big.zip', upload_state: 'failed', upload_error: 'Upload failed (502)' }] } },
      context: new Map([[failedUserMessageActionsContext, actions]]),
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Send without failed' }));
    expect(sendWithoutFailed).toHaveBeenCalledExactlyOnceWith('rejected-message');
  });

  it('does not offer unsent-message actions for accepted history or read-only views', async () => {
    const actions = { enabled: () => true, retry: vi.fn(), discard: vi.fn() };
    const view = render(ChatMessage, {
      props: { item: { ...item, turnId: 'accepted-turn' } },
      context: new Map([[failedUserMessageActionsContext, actions]]),
    });
    expect(screen.queryByRole('button', { name: 'Delete unsent message' })).toBeNull();
    view.unmount();
    render(ChatMessage, {
      props: { item },
      context: new Map([[failedUserMessageActionsContext, { ...actions, enabled: () => false }]]),
    });
    expect(screen.queryByRole('button', { name: 'Retry sending message' })).toBeNull();
  });
});
