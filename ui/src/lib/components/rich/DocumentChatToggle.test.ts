import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import DocumentChatToggle from './DocumentChatToggle.svelte';

afterEach(() => cleanup());

const view = (open = false, available = true) => {
  const show = vi.fn();
  return { chat: { state: { available }, open, show } as never, show };
};

describe('DocumentChatToggle', () => {
  it('is the toolbar button that opens the chat', async () => {
    const { chat, show } = view();
    render(DocumentChatToggle, { props: { view: chat } });
    await fireEvent.click(screen.getByRole('button', { name: 'Chat about this document' }));
    expect(show).toHaveBeenCalledOnce();
  });

  it('is a labelled menu row for the phone capsule, which has no room for the button', async () => {
    const { chat, show } = view(true);
    render(DocumentChatToggle, { props: { view: chat, menu: true } });
    const row = screen.getByRole('button', { name: 'Hide chat' });
    expect(row.textContent?.trim()).toBe('Hide chat');
    await fireEvent.click(row);
    expect(show).toHaveBeenCalledOnce();
  });

  it('shows nothing when the reader may not see the chat', () => {
    const { chat } = view(false, false);
    render(DocumentChatToggle, { props: { view: chat } });
    render(DocumentChatToggle, { props: { view: chat, menu: true } });
    expect(screen.queryByRole('button')).toBeNull();
  });
});
