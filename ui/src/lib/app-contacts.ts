/** Recipient-visible transport messages, never the sender's execution session. */
import { prepareTimelineRows, type ToolGroupRow } from '$lib/chat-v2/tool-groups';
import type { QueueMessage, ToolCallTimelineItem } from '$lib/chat-v2/types';
import type { AttachmentRef, Conversation, UserPreferences } from '$lib/types/api';

export function appContactBindingId(conversation: Pick<Conversation, 'context'> | null): string | null {
  const value = conversation?.context?.platform_data?.app_contact_binding_id;
  return typeof value === 'string' && value ? value : null;
}

export function shouldReplaceAgentSidebarConversation(existing: Conversation, incoming: Conversation): boolean {
  const existingContact = appContactBindingId(existing);
  const incomingContact = appContactBindingId(incoming);
  if (!incomingContact) return true;
  if (!existingContact) return false;
  if (existing.conversation_id === incoming.conversation_id) return true;
  // Reading an older contact must not replace a newer contact or a normal main chat.
  const activity = (conversation: Conversation) =>
    Date.parse(conversation.last_message_at ?? conversation.created_at ?? '') || 0;
  return activity(incoming) > activity(existing);
}

export interface AppContactAttachment extends AttachmentRef {
  href: string;
}

/** A sent deliverable revision; opening it uses normal document access. */
export interface AppContactDeliverable {
  deliverable_id: string;
  lineage_id: string;
  revision: number;
  title: string | null;
  format: string;
}

export interface AppContactMessage {
  id: string;
  direction: 'incoming' | 'outgoing';
  content: string;
  occurred_at: string;
  attachments: AppContactAttachment[];
  deliverables: AppContactDeliverable[];
}

export interface AppContactView {
  id: string;
  conversation_id?: string | null;
  agent_name: string;
  agent_avatar_url: string | null;
  sender_email: string;
  sender_disabled?: boolean;
  title: string;
  state: string;
  expires_at: string | null;
  can_reply: boolean;
  blocked: boolean;
  main_conversation_id: string | null;
  messages: AppContactMessage[];
  /** The agent is answering: a turn runs or its reply is being delivered. */
  working?: boolean;
  /** Replies held until the running turn finishes; the recipient may delete them. */
  queued?: AppContactQueuedMessage[];
  /** Tool names and timing of the running turn; never arguments or output. */
  activity?: AppContactToolCall[];
}

export interface AppContactQueuedMessage {
  id: string;
  content: string;
  occurred_at: string;
}

export type AppContactToolCall = Pick<
  ToolCallTimelineItem,
  | 'kind' | 'id' | 'sort_key' | 'call_id' | 'tool_name' | 'display_name' | 'parent_call_id' | 'turn_id'
  | 'assistant_phase_index' | 'turn_cycle_index' | 'status' | 'is_error' | 'duration_ms'
  | 'created_at' | 'updated_at'
>;

/**
 * The running turn's tool groups, grouped like a normal chat. Grouping is
 * always on here: the recipient sees what kind of work runs, never single calls.
 */
export function contactActivityGroups(
  calls: AppContactToolCall[] = [],
  preferences: UserPreferences,
): ToolGroupRow[] {
  const items: ToolCallTimelineItem[] = calls.map((call) => ({
    ...call,
    source_refs: [],
    stable: true,
    attachments: [],
    file_diffs: [],
    truncated: false,
    has_full_output: false,
  }));
  const grouped = {
    ...preferences,
    chat: { ...preferences.chat, group_tool_calls: true, keep_assistant_messages_separate: true },
  };
  return prepareTimelineRows(items, grouped).filter(
    (row): row is ToolGroupRow => row.kind === 'tool_group',
  );
}

/** Queued replies in the normal queue panel's shape: deletable, never editable. */
export function contactQueueMessages(queued: AppContactQueuedMessage[] = []): QueueMessage[] {
  return queued.map((message, index) => ({
    queue_id: message.id,
    content: message.content,
    attachments: [],
    position: index + 1,
    created_at: message.occurred_at,
    status: 'queued',
    can_edit: false,
  }));
}
