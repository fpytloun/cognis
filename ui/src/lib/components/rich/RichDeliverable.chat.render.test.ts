import { cleanup, configure, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import RichDeliverable from './RichDeliverable.svelte';
import { DOCUMENT_CHAT_CLIENT, type DocumentChatClient, type DocumentChatState } from './document-chat';

const id = 'dlv_' + 'c'.repeat(32);
const chat = { greeting: 'Hi, I am the barista.', suggestions: ['How fresh are my beans?'] };

// The toolbar and the chat panel are lazy chunks; a cold transform can take seconds.
configure({ asyncUtilTimeout: 20000 });

class Events {
  readyState = 1;
  addEventListener() {}
  close() { this.readyState = 2; }
}

function state(overrides: Partial<DocumentChatState> = {}): DocumentChatState {
  return { available: true, can_chat: true, agent_name: 'Barista', greeting: chat.greeting,
    suggestions: chat.suggestions, items: [], pending: false, ...overrides };
}

// The ⋯ menu repeats the entry as a row that only a phone capsule shows (CSS, not rendered in jsdom), so the toolbar button is addressed by its test id.
const chatToggle = () => screen.findByTestId('document-chat-toggle');

function mount(
  client: DocumentChatClient, payload: Record<string, unknown>,
  props: { surface: 'standalone' | 'embedded' } & Record<string, unknown> = { surface: 'standalone' },
) {
  render(RichDeliverable, {
    props: { instanceId: id, payload: { title: 'Coffee', blocks: [], ...payload }, ...props },
    context: new Map([[DOCUMENT_CHAT_CLIENT, client]]),
  });
}

beforeEach(() => {
  vi.stubGlobal('EventSource', Events);
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ deliverable_id: id, source_vector: {}, params: {}, default_params: {}, blocks: {},
    items: [], pending: [], can_act: false, can_inspect: false })));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('document chat entry', { timeout: 60000 }, () => {
  it('is absent when the document declares no chat', async () => {
    const client = { state: vi.fn(async () => state()), send: vi.fn() };
    mount(client, {});
    await screen.findByRole('heading', { name: 'Coffee' });
    await new Promise(resolve => setTimeout(resolve, 50));
    expect(client.state).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Chat about this document' })).toBeNull();
  });

  it('is absent when the declaration hides chat from this reader', async () => {
    const client = { state: vi.fn(async () => ({ ...state(), available: false, can_chat: false })), send: vi.fn() };
    mount(client, { chat });
    await waitFor(() => expect(client.state).toHaveBeenCalledWith(id));
    expect(screen.queryByRole('button', { name: 'Chat about this document' })).toBeNull();
  });

  it('opens the chat and sends a suggested prompt with the reader params', async () => {
    let current = state();
    const client: DocumentChatClient = {
      state: vi.fn(async () => current),
      send: vi.fn(async (_id, message) => {
        current = state({ items: [
          { id: 'u1', kind: 'message', role: 'user', content: message.content },
          { id: 'e1', kind: 'event', content: '', event: 'action', label: 'Check the ledger', status: 'completed' },
          { id: 'a1', kind: 'message', role: 'assistant', content: 'Your beans are **fresh**.' },
        ] });
        return current;
      }),
    };
    mount(client, { chat });
    await fireEvent.click(await chatToggle());
    const panel = await screen.findByTestId('document-chat-panel');
    expect(panel.textContent).toContain(chat.greeting);
    await fireEvent.click(await screen.findByRole('button', { name: 'How fresh are my beans?' }));
    await waitFor(() => expect(client.send).toHaveBeenCalledWith(id, expect.objectContaining({
      content: 'How fresh are my beans?', params: {},
    })));
    expect((await screen.findByTestId('document-chat-event')).textContent).toContain('Ran Check the ledger');
    expect((await screen.findByText('fresh')).tagName).toBe('STRONG');
    // The suggestions belong to an empty conversation only.
    expect(screen.queryByRole('button', { name: 'How fresh are my beans?' })).toBeNull();
  });

  it('is offered in the Library viewer but not on an inline chat card', async () => {
    const inline = { state: vi.fn(async () => state()), send: vi.fn() };
    mount(inline, { chat }, { surface: 'embedded', conversational: true });
    await screen.findByRole('heading', { name: 'Coffee' });
    await new Promise(resolve => setTimeout(resolve, 50));
    expect(inline.state).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Chat about this document' })).toBeNull();
    cleanup();

    const library = { state: vi.fn(async () => state()), send: vi.fn() };
    mount(library, { chat }, { surface: 'embedded', hosted: true, showHostedHeader: true, conversational: true, inLibrary: true });
    expect(await chatToggle()).toBeTruthy();
  });

  it('shows a read-only notice to a reader without action permission', async () => {
    const client = { state: vi.fn(async () => state({ can_chat: false, reason: 'not_permitted' })), send: vi.fn() };
    mount(client, { chat });
    await fireEvent.click(await chatToggle());
    expect((await screen.findByTestId('document-chat-notice')).textContent).toContain('permission to run its actions');
    expect(screen.queryByTestId('document-chat-message')).toBeNull();
    expect(screen.queryByRole('button', { name: 'How fresh are my beans?' })).toBeNull();
  });

  it('says why the chat is closed when its step profile is gone', async () => {
    const message = "Step profile 'barista' is no longer available (selected by the document chat).";
    const client = {
      state: vi.fn(async () => state({ can_chat: false, reason: 'step_profile_unavailable', message })),
      send: vi.fn(),
    };
    mount(client, { chat });
    await fireEvent.click(await chatToggle());
    expect((await screen.findByTestId('document-chat-notice')).textContent).toBe(message);
    expect(screen.queryByTestId('document-chat-message')).toBeNull();
  });

  it('says why a sent message was not answered', async () => {
    const reason = "Step profile 'barista' is no longer available (selected by the conversation).";
    const client = {
      state: vi.fn(async () => state({ items: [
        { id: 'u1', kind: 'message', role: 'user', content: 'How fresh?' },
        { id: 'r1', kind: 'event', content: '', event: 'refused', label: reason, status: 'failed' },
      ] })),
      send: vi.fn(),
    };
    mount(client, { chat });
    await fireEvent.click(await chatToggle());
    const event = await screen.findByTestId('document-chat-event');
    expect(event.textContent?.trim()).toBe(reason);
    expect(event.classList.contains('failed')).toBe(true);
  });
});
