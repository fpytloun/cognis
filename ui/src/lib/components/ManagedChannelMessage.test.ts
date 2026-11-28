import { render, screen } from '@testing-library/svelte';
import { beforeAll, describe, expect, it, vi } from 'vitest';
import type { MessageTimelineItem } from '$lib/timeline-render-model';
import ChatMessage from './ChatMessage.svelte';

beforeAll(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
});

const message: MessageTimelineItem = {
  id: 'channel-message', kind: 'message', role: 'user', content: 'A message',
  seq: 1, timestamp: '2026-10-28T20:00:00Z', html: '<p>A message</p>',
};

describe('managed conversation message authorship', () => {
  it('labels a remote participant and renders a distinct participant bubble', () => {
    const { container } = render(ChatMessage, { item: {
      ...message, messageMetadata: { channel: 'web', sender: 'Sofia Novak', untrusted: true },
    } });
    expect(screen.getByText('Sofia Novak')).toBeInTheDocument();
    expect(container.querySelector('[data-message-origin="participant"]')).toBeInTheDocument();
    expect(screen.queryByText('Private instruction · Not shared')).not.toBeInTheDocument();
  });

  it('explicitly marks private managing instructions as not shared', () => {
    const { container } = render(ChatMessage, { item: {
      ...message, messageMetadata: { private_controller_instruction: true },
    } });
    expect(screen.getByText('Private instruction · Not shared')).toBeInTheDocument();
    expect(container.querySelector('[data-message-origin="private-instruction"]')).toBeInTheDocument();
    expect(screen.queryByText('Remote participant')).not.toBeInTheDocument();
  });

  it('renders a document chat reader with the same participant row as a channel participant', () => {
    // As written by agent_conversation_create_channel and by a document chat reader's turn.
    const channel = render(ChatMessage, { item: {
      ...message, messageMetadata: { channel: 'signal', sender: 'Sofia Novak', untrusted: true },
    } });
    const document = render(ChatMessage, { item: {
      ...message, id: 'document-message', messageMetadata: { channel: 'web', sender: 'Petr Malý', untrusted: true },
    } });
    for (const [rendered, name] of [[channel, 'Sofia Novak'], [document, 'Petr Malý']] as const) {
      const row = rendered.container.querySelector('[data-message-origin="participant"]');
      expect(row).toBeInTheDocument();
      expect(row).toHaveTextContent(name);
    }
    expect(document.container.querySelector('article')?.className)
      .toBe(channel.container.querySelector('article')?.className);
  });

  it("renders the document owner's own untrusted message as a normal user message", () => {
    const { container } = render(ChatMessage, { item: {
      ...message, messageMetadata: { channel: 'web', untrusted: true },
    } });
    expect(container.querySelector('[data-message-role="user"]')).toBeInTheDocument();
    expect(container.querySelector('[data-message-origin]')).not.toBeInTheDocument();
    expect(screen.queryByText('Remote participant')).not.toBeInTheDocument();
  });

  it('keeps assistant messages on the normal assistant presentation', () => {
    const { container } = render(ChatMessage, { item: { ...message, role: 'assistant' } });
    expect(container.querySelector('[data-message-role="assistant"]')).toBeInTheDocument();
    expect(container.querySelector('[data-message-origin]')).not.toBeInTheDocument();
  });
});
