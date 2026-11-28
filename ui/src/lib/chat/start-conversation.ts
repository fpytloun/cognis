/** Start a web conversation from a "new chat" choice. */
import { api } from '$lib/api/client';
import { createIndexedDbChatV2Outbox } from '$lib/chat-v2/outbox';
import { DocumentDrafts } from '$lib/offline/document-drafts';
import type { AttachmentRef, Conversation } from '$lib/types/api';

export interface ConversationStart {
  agentId: string;
  agentProfileId?: string | null;
  agentProfileMode?: 'auto' | 'default' | null;
  projectId?: string | null;
  title?: string | null;
  platformData?: Record<string, unknown>;
}

export function createWebConversation(start: ConversationStart): Promise<Conversation> {
  return api.conversations.create({
    agent_id: start.agentId,
    agent_profile_id: start.agentProfileId || null,
    agent_profile_mode: start.agentProfileMode ?? null,
    project_id: start.projectId || null,
    ...(start.title ? { title: start.title } : {}),
    context: { type: 'web', ref: null, platform_data: start.platformData ?? {}, memory_labels: {} },
  });
}

/** What the new conversation opens with. */
export interface ConversationSeed {
  message: string;
  attachments: AttachmentRef[];
}

/**
 * Identity of one start. The caller keeps it across retries, so a retry
 * reuses the created conversation and the queued message instead of making
 * new ones. Reuse needs the create response: if that response is lost, a
 * retry creates a second conversation and the first one stays empty, but
 * the message is still sent only once.
 */
export interface StartAttempt {
  conversationId: string | null;
  clientTxnId: string;
  clientMessageId: string;
}

export function newStartAttempt(): StartAttempt {
  return { conversationId: null, clientTxnId: crypto.randomUUID(), clientMessageId: crypto.randomUUID() };
}

/**
 * Create the conversation, then either queue the message in the outbox (the
 * chat view sends it when it opens) or save an unsent draft with the
 * attachments. Returns the conversation id.
 */
export async function startSeededConversation(
  start: ConversationStart, seed: ConversationSeed, attempt: StartAttempt,
): Promise<string> {
  attempt.conversationId ??= (await createWebConversation(start)).conversation_id;
  const conversationId = attempt.conversationId;
  const content = seed.message.trim();
  if (content) {
    const outbox = createIndexedDbChatV2Outbox();
    if (!(await outbox.get(attempt.clientTxnId))) {
      const now = new Date().toISOString();
      await outbox.put({
        client_txn_id: attempt.clientTxnId, client_message_id: attempt.clientMessageId,
        conversation_id: conversationId, content, attachments: seed.attachments, chat_mode: null,
        status: 'pending', created_at: now, updated_at: now,
      });
    }
    // An in-memory outbox would not reach the chat view after navigation.
    if (!outbox.isDurable()) throw new Error('This browser cannot keep the message until the chat opens.');
  } else {
    const saved = await new DocumentDrafts().writeComposite(`cognis-chat-draft:${conversationId}`, {
      input_revision: attempt.clientTxnId, text: '', attachments: seed.attachments, chat_mode: null,
    });
    if (!saved) throw new Error('The draft could not be saved. Try again.');
  }
  return conversationId;
}
