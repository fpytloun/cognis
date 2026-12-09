import { afterEach, describe, expect, it, vi } from 'vitest';
import { CHAT_STORAGE_KEYS } from '$lib/chat-page';
import type { Agent } from '$lib/types/api';
import { preferredNewChatAgentId } from './new-chat-agent';

const agents = [
  { agent_id: 'first', agent_type: 'primary', status: 'active' },
  { agent_id: 'previous', agent_type: 'primary', status: 'active' },
  { agent_id: 'inactive', agent_type: 'primary', status: 'suspended' },
] as Agent[];

afterEach(() => { localStorage.clear(); vi.restoreAllMocks(); });

describe('preferredNewChatAgentId', () => {
  it('prefers the current chat or explicit agent over stored selection', () => {
    localStorage.setItem(CHAT_STORAGE_KEYS.selectedAgent, JSON.stringify(['first']));
    expect(preferredNewChatAgentId(agents, ['previous'])).toBe('previous');
  });

  it.each(['previous', JSON.stringify(['previous'])])('reads the Chat app selection %s', (stored) => {
    localStorage.setItem(CHAT_STORAGE_KEYS.selectedAgent, stored);
    expect(preferredNewChatAgentId(agents)).toBe('previous');
  });

  it.each(['inactive', 'removed', JSON.stringify(['first', 'previous'])])('ignores unavailable or ambiguous selection %s', (stored) => {
    localStorage.setItem(CHAT_STORAGE_KEYS.selectedAgent, stored);
    expect(preferredNewChatAgentId(agents, [], 'previous')).toBe('previous');
  });

  it('retains previous dialog selection when eligible and falls back safely', () => {
    expect(preferredNewChatAgentId(agents, ['removed', 'previous'])).toBe('previous');
    expect(preferredNewChatAgentId(agents, ['inactive'])).toBe('first');
    expect(preferredNewChatAgentId([])).toBe('');
  });

  it('defaults to an own agent before shared and project-only agents', () => {
    const mixed = [
      { agent_id: 'project-only', agent_type: 'primary', status: 'active', is_shared_with_me: true, shared_via_project_ids: ['proj_a'] },
      { agent_id: 'shared', agent_type: 'primary', status: 'active', is_shared_with_me: true, shared_via_project_ids: [] },
      { agent_id: 'own', agent_type: 'primary', status: 'active', is_shared_with_me: false },
    ] as unknown as Agent[];
    expect(preferredNewChatAgentId(mixed)).toBe('own');
    expect(preferredNewChatAgentId(mixed.slice(0, 2))).toBe('shared');
    expect(preferredNewChatAgentId(mixed.slice(0, 1))).toBe('project-only');
    expect(preferredNewChatAgentId(mixed, ['project-only'])).toBe('project-only');
  });

  it('works when browser storage is unavailable', () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('Storage blocked'); });
    expect(preferredNewChatAgentId(agents)).toBe('first');
  });
});
