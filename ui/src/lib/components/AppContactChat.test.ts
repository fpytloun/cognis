import { fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AppContactView } from '$lib/app-contacts';
import AppContactChat from './AppContactChat.svelte';

const mocks = vi.hoisted(() => ({
  get: vi.fn(), reply: vi.fn(), end: vi.fn(), update: vi.fn(), confirm: vi.fn(),
  attachment: vi.fn(), textPreview: vi.fn(), deliverable: vi.fn(), deleteQueued: vi.fn(),
}));
const ws = vi.hoisted(() => {
  const listeners = new Set<(event: unknown) => void>();
  const states = new Set<(state: { status: string }) => void>();
  return {
    client: {
      subscribe(listener: (event: unknown) => void) {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
      state: {
        subscribe(listener: (state: { status: string }) => void) {
          listener({ status: 'connected' });
          states.add(listener);
          return () => states.delete(listener);
        },
      },
    },
    emit(event: unknown) {
      for (const listener of listeners) listener(event);
    },
    connection(status: string) {
      for (const listener of states) listener({ status });
    },
  };
});
vi.mock('$lib/ws/client', () => ({ wsClient: ws.client }));
vi.mock('$lib/api/client', () => ({
  api: {
    appContacts: {
      get: mocks.get, reply: mocks.reply, end: mocks.end, attachment: mocks.attachment,
      textPreview: mocks.textPreview, deleteQueued: mocks.deleteQueued,
    },
    conversations: { update: mocks.update },
    deliverables: { get: mocks.deliverable },
  },
}));
vi.mock('$lib/stores/confirm', () => ({ confirmAction: mocks.confirm }));

function contact(): AppContactView {
  return {
    id: 'contact-binding', conversation_id: 'recipient-conversation',
    agent_name: 'Incoming agent', sender_email: 'sender@cognis.test', title: 'Friday evening',
    agent_avatar_url: '/api/v1/images/contact-avatar?conversation_id=recipient-conversation',
    state: 'waiting_external', expires_at: '2036-10-28T20:00:00Z', can_reply: true,
    blocked: false, main_conversation_id: null,
    messages: [{
      id: 'delivered-message', direction: 'incoming', content: 'Public assistant answer',
      occurred_at: '2026-10-28T20:00:00Z', attachments: [], deliverables: [],
    }],
  };
}

beforeAll(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
});

beforeEach(() => {
  vi.clearAllMocks();
  mocks.get.mockResolvedValue(contact());
  mocks.reply.mockResolvedValue({ status: 'accepted' });
  mocks.update.mockResolvedValue({});
  mocks.confirm.mockResolvedValue(true);
  mocks.attachment.mockResolvedValue({ url: '/api/v1/artifacts/download/delivered-image.png' });
  mocks.textPreview.mockResolvedValue({ content: 'Delivered file contents', truncated: false, rich_payload: null });
  mocks.deleteQueued.mockResolvedValue({ status: 'deleted' });
});

function answering(): AppContactView {
  const call = (id: string, status: 'running' | 'complete') => ({
    kind: 'tool_call' as const, id: `tool:${id}`, sort_key: id, call_id: id, tool_name: 'web_search',
    turn_id: 'turn-live', status, is_error: false, created_at: '2026-10-28T20:01:00Z',
    updated_at: '2026-10-28T20:01:05Z',
  });
  return {
    ...contact(), state: 'processing', working: true,
    activity: [call('call-1', 'complete'), call('call-2', 'running')],
    queued: [{ id: 'held-1', content: 'Or Wednesday?', occurred_at: '2026-10-28T20:02:00Z' }],
  };
}

describe('recipient chat', () => {
  it('uses the shared normal composer and only renders delivered messages', async () => {
    const initialLoaded = vi.fn();
    render(AppContactChat, { contactId: 'contact-binding', onInitialLoaded: initialLoaded });
    await screen.findByRole('heading', { name: 'Friday evening' });
    expect(screen.getByText('Public assistant answer')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'Message' })).toHaveAttribute('rows', '1');
    expect(screen.getByRole('textbox', { name: 'Message' })).toHaveAttribute('maxlength', '32000');
    expect(screen.queryByTitle('Attach file')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Open conversation mode' })).not.toBeInTheDocument();
    expect(initialLoaded).toHaveBeenCalledOnce();
    const avatars = screen.getAllByRole('img', { name: 'Incoming agent' });
    expect(avatars).toHaveLength(3);
    for (const avatar of avatars) expect(avatar).toHaveAttribute('src', contact().agent_avatar_url);
  });

  it('retains the normal draft and idempotency key after an ambiguous send failure', async () => {
    mocks.reply.mockRejectedValueOnce(new Error('Reply not confirmed'));
    render(AppContactChat, { contactId: 'contact-binding' });
    const composer = await screen.findByRole('textbox', { name: 'Message' });
    await fireEvent.input(composer, { target: { value: 'Tuesday works' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await screen.findByRole('alert');
    expect(composer).toHaveValue('Tuesday works');
    await fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(composer).toHaveValue(''));
    expect(mocks.reply).toHaveBeenCalledTimes(2);
    expect(mocks.reply.mock.calls[0]).toEqual(mocks.reply.mock.calls[1]);
  });

  it('sends slash-prefixed participant text literally without controller autocomplete', async () => {
    render(AppContactChat, { contactId: 'contact-binding' });
    const composer = await screen.findByRole('textbox', { name: 'Message' });
    await fireEvent.input(composer, { target: { value: '/executor is just my question' } });
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(mocks.reply).toHaveBeenCalledWith(
      'contact-binding', '/executor is just my question', expect.any(String),
    ));
  });

  it('renames only the recipient-owned display conversation', async () => {
    render(AppContactChat, { contactId: 'contact-binding' });
    await screen.findByRole('heading', { name: 'Friday evening' });
    await fireEvent.click(screen.getByRole('button', { name: 'More conversation options' }));
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Rename conversation' }));
    await fireEvent.input(screen.getByRole('textbox', { name: 'Conversation title' }), { target: { value: 'My evening plan' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByRole('heading', { name: 'My evening plan' });
    expect(mocks.update).toHaveBeenCalledWith('recipient-conversation', { title: 'My evening plan' });
  });

  it('keeps ended history visible without offering another send', async () => {
    mocks.get.mockResolvedValue({ ...contact(), can_reply: false, state: 'cancelled' });
    render(AppContactChat, { contactId: 'contact-binding' });
    await screen.findByRole('heading', { name: 'Friday evening' });
    expect(screen.getByText('Public assistant answer')).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Message' })).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('not accepting replies');
  });

  it('shows a one-shot message and all attachments without a reply composer', async () => {
    const delivered = contact();
    mocks.get.mockResolvedValue({
      ...delivered, id: 'one-shot-delivery', state: 'one_shot', can_reply: false, expires_at: null,
      messages: [{
        ...delivered.messages[0],
        attachments: [1, 2, 3, 4].map(index => ({
          artifact_id: `one-shot-image-${index}`, filename: `view-${index}.png`,
          kind: 'image', mime_type: 'image/png', size_bytes: 3_000_000,
          href: `/api/v1/app-contacts/messages/one-shot-delivery/attachments/one-shot-image-${index}`,
          app_delivery_id: 'one-shot-delivery',
        })),
      }],
    });
    render(AppContactChat, { contactId: 'one-shot-delivery' });
    await screen.findByRole('heading', { name: 'Friday evening' });
    expect(screen.getByText('Public assistant answer')).toBeInTheDocument();
    expect(screen.getAllByRole('img', { name: 'Incoming agent' })).toHaveLength(3);
    for (const index of [1, 2, 3, 4]) {
      expect(await screen.findByRole('button', { name: `View view-${index}.png` })).toBeVisible();
      expect(screen.getByRole('img', { name: `view-${index}.png` })).toHaveAttribute('src', '/api/v1/artifacts/download/delivered-image.png');
    }
    expect(screen.queryByRole('textbox', { name: 'Message' })).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('One-way message');
  });

  it('uses the normal file card and text preview without offering private document actions', async () => {
    const delivered = contact();
    delivered.messages[0].attachments = [{
      artifact_id: 'delivered-file', filename: 'notes.txt', kind: 'file', mime_type: 'text/plain',
      size_bytes: 23, href: '/api/v1/app-contacts/messages/delivered-message/attachments/delivered-file',
      app_delivery_id: 'delivered-message',
    }];
    mocks.get.mockResolvedValue(delivered);
    render(AppContactChat, { contactId: delivered.id });
    await fireEvent.click(await screen.findByRole('button', { name: 'Preview notes.txt' }));
    await screen.findByRole('dialog', { name: 'notes.txt' });
    expect(await screen.findByText('Delivered file contents')).toBeVisible();
    expect(screen.queryByRole('button', { name: /favorite/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /share link/i })).not.toBeInTheDocument();
  });

  it('shows a sent deliverable in the normal deliverable viewer, not as a file', async () => {
    const delivered = contact();
    delivered.messages[0].deliverables = [{
      deliverable_id: 'dlv_sent', lineage_id: 'dlv_lineage', revision: 2,
      title: 'Product comparison', format: 'rich',
    }];
    mocks.get.mockResolvedValue(delivered);
    mocks.deliverable.mockResolvedValue({
      deliverable_id: 'dlv_sent', lineage_id: 'dlv_lineage', revision: 2, latest_deliverable_id: 'dlv_newer',
      latest_revision: 3, revision_count: 3, is_latest: false, content: 'Comparison body', format: 'markdown',
      title: 'Product comparison', status: 'buffered', outputs: {}, rich_payload: null, validation_warnings: [],
      render_metadata: {}, export_metadata: {}, step_run_id: null, version: 1, attempt_number: 1,
      supersedes_deliverable_id: 'dlv_lineage', target: null, evaluator_feedback: null, created_at: null, updated_at: null,
    });
    render(AppContactChat, { contactId: delivered.id });
    await screen.findByRole('heading', { name: 'Friday evening' });
    const card = await waitFor(() => {
      const found = document.querySelector('[data-deliverable-id="dlv_sent"]');
      expect(found).toHaveTextContent('Revision 2 of 3');
      return found as HTMLElement;
    });
    expect(card).toHaveTextContent('Product comparison');
    // The message keeps the sent revision and offers the newer one.
    expect(card).toHaveTextContent('Superseded by revision 3');
    expect(within(card).getByRole('button', { name: /View latest/ })).toBeVisible();
    expect(mocks.deliverable.mock.calls[0][0]).toBe('dlv_sent');
    expect(screen.queryByRole('button', { name: /Preview .*\.md/ })).not.toBeInTheDocument();
    expect(mocks.attachment).not.toHaveBeenCalled();
  });

  it('shows the running turn like a normal chat, without opening its tool calls', async () => {
    mocks.get.mockResolvedValue(answering());
    render(AppContactChat, { contactId: 'contact-binding' });
    await screen.findByRole('heading', { name: 'Friday evening' });
    expect(await screen.findByRole('status', { name: 'Working' })).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Cancel turn' })).not.toBeInTheDocument();
    const group = screen.getByTestId('app-contact-activity');
    expect(group).toHaveTextContent('Searching web');
    expect(group).toHaveTextContent('2 tools');
    expect(within(group).queryByRole('button')).not.toBeInTheDocument();
    expect(document.querySelector('[data-testid="activity-avatar-orbit"]')).not.toBeNull();

    const queue = screen.getByRole('region', { name: 'Queued messages' });
    expect(queue).toHaveTextContent('Or Wednesday?');
    expect(within(queue).queryByRole('button', { name: /Edit/ })).not.toBeInTheDocument();
    mocks.get.mockResolvedValue({ ...answering(), queued: [] });
    await fireEvent.click(within(queue).getByRole('button', { name: /Delete queued message/ }));
    await waitFor(() => expect(mocks.deleteQueued).toHaveBeenCalledWith('contact-binding', 'held-1'));
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Queued messages' })).not.toBeInTheDocument());
  });

  it('keeps held replies deletable after the exchange stops accepting replies', async () => {
    mocks.get.mockResolvedValue({ ...answering(), can_reply: false });
    render(AppContactChat, { contactId: 'contact-binding' });
    const queue = await screen.findByRole('region', { name: 'Queued messages' });
    expect(within(queue).getByRole('button', { name: /Delete queued message/ })).toBeEnabled();
    // The last reply is still being delivered: the indicator stays, sending does not.
    expect(screen.getByRole('status', { name: 'Working' })).toBeVisible();
    expect(screen.getByRole('textbox', { name: 'Message' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: /Send|Queue message/ })).not.toBeInTheDocument();
  });

  it('re-reads once when the exchange changes during the first read', async () => {
    let finish: (view: AppContactView) => void = () => {};
    mocks.get.mockImplementationOnce(() => new Promise<AppContactView>((resolve) => { finish = resolve; }));
    mocks.get.mockResolvedValue(answering());
    render(AppContactChat, { contactId: 'contact-binding' });
    ws.emit({ type: 'sidebar_conversation_upsert', conversation_id: 'recipient-conversation' });
    finish(contact());
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole('status', { name: 'Working' })).toBeVisible();
  });

  it('queues a reply while the agent works', async () => {
    mocks.get.mockResolvedValue(answering());
    render(AppContactChat, { contactId: 'contact-binding' });
    const composer = await screen.findByRole('textbox', { name: 'Message' });
    await fireEvent.input(composer, { target: { value: 'Morning is best' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Queue message' }));
    await waitFor(() => expect(mocks.reply).toHaveBeenCalledWith(
      'contact-binding', 'Morning is best', expect.any(String),
    ));
  });

  it('re-reads the exchange when it is pushed or reconnects, never on a timer', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(AppContactChat, { contactId: 'contact-binding' });
      await screen.findByRole('heading', { name: 'Friday evening' });
      expect(mocks.get).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(mocks.get).toHaveBeenCalledTimes(1);

      ws.emit({ type: 'sidebar_conversation_upsert', conversation_id: 'another-conversation' });
      expect(mocks.get).toHaveBeenCalledTimes(1);
      mocks.get.mockResolvedValue(answering());
      ws.emit({ type: 'sidebar_conversation_upsert', conversation_id: 'recipient-conversation' });
      await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
      expect(await screen.findByRole('status', { name: 'Working' })).toBeVisible();

      ws.connection('reconnecting');
      ws.connection('connected');
      await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(3));
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens recipient details and navigates back to conversations without exposing agent controls', async () => {
    const openSidebar = vi.fn();
    render(AppContactChat, { contactId: 'contact-binding', onOpenSidebar: openSidebar });
    await screen.findByRole('heading', { name: 'Friday evening' });
    await fireEvent.click(screen.getByRole('button', { name: 'Open conversations' }));
    expect(openSidebar).toHaveBeenCalledOnce();
    await fireEvent.click(screen.getByRole('button', { name: 'Toggle session details' }));
    expect(screen.getByRole('region', { name: 'Conversation details' })).toHaveTextContent('On behalf of sender@cognis.test');
    await fireEvent.click(screen.getByRole('button', { name: 'More conversation options' }));
    expect(await screen.findByRole('menuitem', { name: 'Block sender' })).toBeEnabled();
    expect(screen.queryByRole('menuitem', { name: 'Search conversation' })).not.toBeInTheDocument();
    await fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('menu')).not.toBeInTheDocument();
  });
});
