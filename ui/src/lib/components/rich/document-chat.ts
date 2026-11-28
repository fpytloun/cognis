/** The published `chat` declaration of a Rich document (validated by the controller). */
export interface DocumentChatDeclaration {
  agent?: string;
  step_profile?: string;
  greeting?: string;
  suggestions?: string[];
  instructions?: string;
  allow_revisions?: boolean;
  actions?: string[];
  guests?: 'read_only' | 'hidden';
}

/** Mirrors cognis.models.document_chat.DocumentChatItem. */
export interface DocumentChatItem {
  id: string;
  kind: 'message' | 'event';
  role?: 'user' | 'assistant' | null;
  content: string;
  /** `refused`: the turn did not run; `label` says why. */
  event?: 'revised' | 'action' | 'source' | 'refused' | null;
  label?: string | null;
  revision?: number | null;
  status?: 'running' | 'completed' | 'failed' | null;
  created_at?: string | null;
}

/** Mirrors cognis.models.document_chat.DocumentChatState. */
export interface DocumentChatState {
  available: boolean;
  can_chat: boolean;
  reason?: 'not_permitted' | 'join_required' | 'step_profile_unavailable' | null;
  /** Readable explanation for `step_profile_unavailable`. */
  message?: string | null;
  agent_name?: string | null;
  agent_avatar_url?: string | null;
  greeting?: string | null;
  suggestions: string[];
  conversation_id?: string | null;
  items: DocumentChatItem[];
  pending: boolean;
}

/** Mirrors cognis.models.document_chat.DocumentChatMessageRequest. */
export interface DocumentChatMessage {
  content: string;
  client_message_id: string;
  params: Record<string, unknown>;
}

export interface DocumentChatClient {
  state(id: string): Promise<DocumentChatState>;
  send(id: string, message: DocumentChatMessage): Promise<DocumentChatState>;
}

/** What a host sidebar needs to show the chat as a tab (the view stays owned by the document). */
export interface DocumentChatDock {
  view: import('./document-chat-view.svelte').DocumentChatView;
  panel: import('svelte').Snippet;
}

export const DOCUMENT_CHAT_CLIENT = Symbol('document-chat-client');
export const DOCUMENT_CHAT_MESSAGE_MAX = 4000;
