import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it } from 'vitest';
import NewChatModal from './NewChatModal.svelte';
import type { Agent, Project } from '$lib/types/api';

afterEach(cleanup);

function agent(agentId: string, name: string, sharedViaProjectIds: string[] = []): Agent {
  return {
    agent_id: agentId, name, display_name: null, agent_type: 'primary', status: 'active',
    owner_email: 'owner@example.com', shared_via_project_ids: sharedViaProjectIds,
    is_shared_with_me: sharedViaProjectIds.length > 0, agent_profiles: {}, default_agent_profile_id: null,
  } as unknown as Agent;
}

function project(projectId: string, name: string): Project {
  return {
    project_id: projectId, name, status: 'active', caller_role: 'member', grants: [], is_shared_with_me: true,
  } as unknown as Project;
}

it('drops the project a project-only agent required when the user picks an own agent', async () => {
  render(NewChatModal, {
    agents: [agent('own', 'Own agent'), agent('project-only', 'Project agent', ['proj_family'])],
    selectedAgentId: 'project-only',
    projects: [project('proj_family', 'Family'), project('proj_work', 'Work')],
    oncancel: () => {},
    onconfirm: () => {},
  });
  const [agentSelect, , projectSelect] = screen.getAllByRole('combobox');
  expect(projectSelect).toHaveValue('proj_family');

  await fireEvent.change(agentSelect, { target: { value: 'own' } });

  expect(screen.getAllByRole('combobox')[2]).toHaveValue('');
});

it('keeps a project the user picked after the agent forced another one', async () => {
  render(NewChatModal, {
    agents: [agent('own', 'Own agent'), agent('project-only', 'Project agent', ['proj_family', 'proj_work'])],
    selectedAgentId: 'project-only',
    projects: [project('proj_family', 'Family'), project('proj_work', 'Work')],
    oncancel: () => {},
    onconfirm: () => {},
  });
  const [agentSelect, , projectSelect] = screen.getAllByRole('combobox');
  expect(projectSelect).toHaveValue('proj_family');
  await fireEvent.change(projectSelect, { target: { value: 'proj_work' } });
  await fireEvent.change(agentSelect, { target: { value: 'own' } });
  expect(screen.getAllByRole('combobox')[2]).toHaveValue('proj_work');

  await fireEvent.change(screen.getAllByRole('combobox')[2], { target: { value: 'proj_family' } });

  expect(screen.getAllByRole('combobox')[2]).toHaveValue('proj_family');
});

it('keeps a project the user chose for an own agent', async () => {
  render(NewChatModal, {
    agents: [agent('own', 'Own agent')],
    selectedAgentId: 'own',
    selectedProjectId: 'proj_work',
    projects: [project('proj_work', 'Work')],
    oncancel: () => {},
    onconfirm: () => {},
  });
  expect(screen.getAllByRole('combobox')[2]).toHaveValue('proj_work');
});
