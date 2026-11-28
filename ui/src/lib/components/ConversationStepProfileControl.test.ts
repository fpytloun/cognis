import { fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { api } from '$lib/api/client';
import type { Conversation, StepProfileDefinition } from '$lib/types/api';
import ConversationStepProfileControl from './ConversationStepProfileControl.svelte';

const profiles = [
  { profile_id: 'system:research', name: 'Research', mode: 'soft', config: {} },
  { profile_id: 'office-lite', name: 'Office lite', mode: 'hard', config: {} }
] as StepProfileDefinition[];

function conversation(overrides: Partial<Conversation> = {}): Conversation {
  return {
    conversation_id: 'conv-1', user_email: 'u@example.com', agent_id: 'agent-1', project_id: null,
    step_profile_id: null, ...overrides
  } as Conversation;
}

afterEach(() => vi.restoreAllMocks());

describe('ConversationStepProfileControl', () => {
  it('loads profiles only when opened and reports the chosen profile', async () => {
    const load = vi.spyOn(api.workflows, 'stepProfiles').mockResolvedValue(profiles);
    const onchange = vi.fn();
    render(ConversationStepProfileControl, { conversation: conversation(), onchange });

    expect(load).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByRole('button', { name: 'Tool profile: Default tools' }));
    const select = await screen.findByLabelText('Tool profile for this chat');
    expect(screen.getByRole('option', { name: 'Office lite (hard)' })).toBeInTheDocument();
    await fireEvent.change(select, { target: { value: 'office-lite' } });

    expect(onchange).toHaveBeenCalledWith('office-lite');
    expect(load).toHaveBeenCalledTimes(1);
  });

  it('clears a selection back to the default and keeps read-only chats unchanged', async () => {
    vi.spyOn(api.workflows, 'stepProfiles').mockResolvedValue(profiles);
    const onchange = vi.fn();
    const view = render(ConversationStepProfileControl, {
      conversation: conversation({ step_profile_id: 'system:research' }),
      onchange
    });

    await fireEvent.click(screen.getByRole('button', { name: 'Tool profile: system:research' }));
    await fireEvent.change(await screen.findByLabelText('Tool profile for this chat'), { target: { value: '' } });
    expect(onchange).toHaveBeenCalledWith(null);

    view.unmount();
    render(ConversationStepProfileControl, {
      conversation: conversation({ is_readonly_for_caller: true }),
      onchange: vi.fn()
    });
    expect(screen.getByRole('button', { name: 'Tool profile: Default tools' })).toBeDisabled();
  });
});
