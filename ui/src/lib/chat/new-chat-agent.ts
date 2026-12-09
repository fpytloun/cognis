import { CHAT_STORAGE_KEYS, parseStoredMultiFilter } from '$lib/chat-page';
import type { Agent } from '$lib/types/api';

/**
 * Reuse the current chat context, then the Chat app's stored single-agent filter,
 * then the caller's fallback. Without any of those, start with the user's own
 * agent: an agent shared only through a project would put the chat in that project.
 */
export function preferredNewChatAgentId(
  agents: Agent[],
  currentAgentIds: (string | null | undefined)[] = [],
  fallbackAgentId?: string,
): string {
  const primary = agents.filter((agent) => agent.agent_type === 'primary' && agent.status === 'active');
  const eligible = new Set(primary.map((agent) => agent.agent_id));
  const current = currentAgentIds.find((id) => id && eligible.has(id));
  if (current) return current;
  try {
    const stored = typeof window === 'undefined'
      ? [] : parseStoredMultiFilter(window.localStorage.getItem(CHAT_STORAGE_KEYS.selectedAgent));
    if (stored.length === 1 && eligible.has(stored[0])) return stored[0];
  } catch {
    // Browser storage can be unavailable; keep the normal eligible-agent fallback.
  }
  if (fallbackAgentId && eligible.has(fallbackAgentId)) return fallbackAgentId;
  const usableEverywhere = primary.filter((agent) => !agent.shared_via_project_ids?.length);
  return (usableEverywhere.find((agent) => !agent.is_shared_with_me) ?? usableEverywhere[0] ?? primary[0])
    ?.agent_id ?? '';
}
