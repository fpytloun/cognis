import { beforeEach, describe, expect, it, vi } from 'vitest';
import 'fake-indexeddb/auto';
import { documentCoordination } from '$lib/document-coordination';
import { hydrateComposer } from '$lib/chat-v2/composer-hydration';
import { DocumentDrafts } from '$lib/offline/document-drafts';
import { pendingOutboxEntries } from '$lib/chat-v2/outbox-send';
import { createIndexedDbChatV2Outbox } from '$lib/chat-v2/outbox';
import type { AttachmentRef } from '$lib/types/api';

const mocks = vi.hoisted(() => ({ create: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { conversations: { create: mocks.create } } }));

import { newStartAttempt, startSeededConversation } from './start-conversation';

const recording: AttachmentRef = {
  artifact_id: 'art_rec', kind: 'recording', mime_type: 'application/vnd.cognis.recording+json',
  filename: 'Weekly sync', size_bytes: 120,
};
const start = { agentId: 'agent-a' };
let created = 0;

beforeEach(async () => {
  localStorage.clear();
  created = 0;
  mocks.create.mockReset().mockImplementation(async () => ({ conversation_id: `conv-${++created}` }));
  await documentCoordination().initialize();
  await documentCoordination().invalidate(false);
  await documentCoordination().verified(`start-${crypto.randomUUID()}@cognis.test`);
});

describe('startSeededConversation', () => {
  it('opens the new chat with an unsent draft holding the recording', async () => {
    const id = await startSeededConversation(start, { message: '  ', attachments: [recording] }, newStartAttempt());
    expect(id).toBe('conv-1');
    expect(mocks.create).toHaveBeenCalledWith(expect.objectContaining({ agent_id: 'agent-a', context: expect.objectContaining({ type: 'web' }) }));
    const draft = hydrateComposer(new DocumentDrafts(), id).input;
    expect(draft.text).toBe('');
    expect(draft.attachments).toEqual([recording]);
    expect(await pendingOutboxEntries(createIndexedDbChatV2Outbox(), id)).toEqual([]);
  });

  it('queues a message with the recording for the chat to send', async () => {
    const id = await startSeededConversation(start, { message: 'Summarize the decisions', attachments: [recording] }, newStartAttempt());
    const entries = await pendingOutboxEntries(createIndexedDbChatV2Outbox(), id);
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ content: 'Summarize the decisions', attachments: [recording], status: 'pending' });
    expect(hydrateComposer(new DocumentDrafts(), id).input.attachments).toEqual([]);
  });

  it('a retry reuses the conversation and the queued message', async () => {
    const attempt = newStartAttempt();
    mocks.create.mockRejectedValueOnce(new Error('offline'));
    await expect(startSeededConversation(start, { message: 'Hi', attachments: [recording] }, attempt)).rejects.toThrow('offline');
    const first = await startSeededConversation(start, { message: 'Hi', attachments: [recording] }, attempt);
    // For example, navigation failed and the user pressed the button again.
    const second = await startSeededConversation(start, { message: 'Hi', attachments: [recording] }, attempt);
    expect(second).toBe(first);
    expect(created).toBe(1);
    expect(await pendingOutboxEntries(createIndexedDbChatV2Outbox(), first)).toHaveLength(1);
  });

  it('a retry after a lost create response sends the first message only once', async () => {
    // Known limitation: the server created conv-1 but the response was lost, so the
    // retry creates conv-2. The message is queued once, for the chat that opens.
    const attempt = newStartAttempt();
    mocks.create.mockImplementationOnce(async () => { ++created; throw new Error('network'); });
    await expect(startSeededConversation(start, { message: 'Hi', attachments: [recording] }, attempt)).rejects.toThrow('network');
    const id = await startSeededConversation(start, { message: 'Hi', attachments: [recording] }, attempt);
    expect(id).toBe('conv-2');
    const outbox = createIndexedDbChatV2Outbox();
    expect(await pendingOutboxEntries(outbox, 'conv-1')).toEqual([]);
    expect(await pendingOutboxEntries(outbox, id)).toHaveLength(1);
  });

  it('a retry of a draft start keeps one draft and one conversation', async () => {
    const attempt = newStartAttempt();
    const first = await startSeededConversation(start, { message: '', attachments: [recording] }, attempt);
    await startSeededConversation(start, { message: '', attachments: [recording] }, attempt);
    expect(created).toBe(1);
    expect(hydrateComposer(new DocumentDrafts(), first).input.attachments).toEqual([recording]);
  });
});
