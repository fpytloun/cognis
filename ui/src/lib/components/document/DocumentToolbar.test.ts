import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';

import DocumentToolbar from './DocumentToolbar.svelte';

const contents = [
  { anchor: 'a', requestedAnchor: 'a', label: 'First', level: 2 as const, block: { type: 'section', title: 'First' } },
];
const props = { title: 'Káva', titleAlways: true, contents, pages: [{ id: 'one', title: 'One' }], selectedPage: 'one' };

describe('DocumentToolbar title menu and the floating chat', () => {
  it('closes the list when the document chat opens', async () => {
    const { rerender } = render(DocumentToolbar, { ...props, chat: { open: false, show: vi.fn() } });
    const title = await screen.findByTestId('document-toolbar-title');
    await fireEvent.click(title);
    await waitFor(() => expect(title.getAttribute('aria-expanded')).toBe('true'));
    await rerender({ chat: { open: true, show: vi.fn() } });
    await waitFor(() => expect(title.getAttribute('aria-expanded')).toBe('false'));
    // The lazily loaded chunks settle inside the test, not in the suite's closing hook.
    await vi.dynamicImportSettled();
  }, 40_000);

  it('puts the chat away when the list is opened while the chat is already open', async () => {
    const show = vi.fn();
    render(DocumentToolbar, { ...props, chat: { open: true, show } });
    await fireEvent.click(await screen.findByTestId('document-toolbar-title'));
    expect(show).toHaveBeenCalledWith(false);
    await vi.dynamicImportSettled();
  }, 40_000);
});
