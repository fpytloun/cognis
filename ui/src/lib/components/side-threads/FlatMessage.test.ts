import { describe, expect, it } from 'vitest';
import { render } from '@testing-library/svelte';
import FlatMessageHarness from './FlatMessageHarness.test-fixture.svelte';
import type { MessageTimelineItem } from '$lib/timeline-render-model';

const message = (role: 'user' | 'assistant', content: string): MessageTimelineItem => ({
  id: `${role}-1`, kind: 'message', role, content, html: `<p>${content}</p>`, seq: null, timestamp: null,
});

describe('flat side-thread transcript', () => {
  it('shows an answer as plain prose without bubble, meta row or actions', () => {
    const view = render(FlatMessageHarness, { item: message('assistant', 'The explanation.'), flat: true });
    expect(view.getByText('The explanation.')).toBeTruthy();
    expect(view.container.querySelector('.chat-message-bubble')).toBeNull();
    expect(view.queryByRole('button')).toBeNull();
    expect(view.container.querySelector('.chat-message-meta')).toBeNull();
  });

  it('shows a follow-up as a one-line "You:" quote, not a bubble', () => {
    const view = render(FlatMessageHarness, { item: message('user', 'Who approves?'), flat: true });
    expect(view.container.textContent?.replace(/\s+/g, ' ').trim()).toBe('You: Who approves?');
    expect(view.container.querySelector('.chat-message-bubble')).toBeNull();
  });

  it('leaves ordinary messages as bubbles with their actions', () => {
    const view = render(FlatMessageHarness, { item: message('assistant', 'Normal.'), flat: false });
    expect(view.container.querySelector('.chat-message-bubble')).not.toBeNull();
    expect(view.getByRole('button', { name: 'Copy raw markdown' })).toBeTruthy();
  });
});
