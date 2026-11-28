import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '$lib/api/client';
import { confirmAction } from '$lib/stores/confirm';
import Settings from './+page.svelte';
import { DEFAULT_USER_PREFERENCES } from '$lib/user-preferences';
import { saveUserPreferences, userPreferences } from '$lib/stores/userPreferences';
import type { UserPreferences } from '$lib/types/api';

vi.mock('$lib/stores/userPreferences', async () => {
  const { writable, get } = await import('svelte/store');
  const { DEFAULT_USER_PREFERENCES } = await import('$lib/user-preferences');
  const state = writable(structuredClone(DEFAULT_USER_PREFERENCES));
  return {
    userPreferences: state,
    loadUserPreferences: vi.fn(async () => get(state)),
    saveUserPreferences: vi.fn(async (next: UserPreferences) => { state.set(next); return next; })
  };
});

const navigation = vi.hoisted(() => ({
  callback: undefined as undefined | ((event: { cancel: () => void }) => void),
  reset: undefined as undefined | (() => void)
}));
vi.mock('$app/navigation', () => ({
  beforeNavigate: (callback: typeof navigation.callback) => { navigation.callback = callback; },
  goto: vi.fn()
}));
vi.mock('$lib/stores/auth', async () => {
  const { writable } = await import('svelte/store');
  const state = writable({ user: { role: 'admin', email: 'owner@cognis.local', name: 'Owner' } });
  return { auth: {
    subscribe: state.subscribe,
    getSnapshot: vi.fn(() => ({ user: { role: 'admin', email: 'owner@cognis.local', name: 'Owner' } })),
    updateUser: vi.fn()
  } };
});
vi.mock('$lib/stores/tabReset', () => ({
  onTabReset: (_href: string, callback: () => void) => { navigation.reset = callback; return () => {}; }
}));
vi.mock('$lib/stores/confirm', () => ({ confirmAction: vi.fn().mockResolvedValue(true) }));
vi.mock('$lib/stores/toasts', () => ({ addToast: vi.fn() }));

function leavePage(): { prompted: boolean; cancelled: boolean } {
  const cancel = vi.fn();
  navigation.callback?.({ cancel });
  return { prompted: vi.mocked(window.confirm).mock.calls.length > 0, cancelled: cancel.mock.calls.length > 0 };
}

beforeEach(() => {
  vi.restoreAllMocks();
  (userPreferences as unknown as { set(value: UserPreferences): void }).set(structuredClone(DEFAULT_USER_PREFERENCES));
  vi.mocked(saveUserPreferences).mockClear();
  HTMLElement.prototype.scrollIntoView = vi.fn();
  vi.spyOn(window, 'confirm').mockReturnValue(false);
  window.history.replaceState({}, '', '/settings');
  vi.spyOn(api.llmProviders, 'list').mockResolvedValue({ items: [], has_more: false, cursor: null });
  vi.spyOn(api.secrets, 'list').mockResolvedValue([]);
  vi.spyOn(api.credentials, 'list').mockResolvedValue([]);
  vi.spyOn(api.executor, 'list').mockResolvedValue([]);
  vi.spyOn(api.localModels, 'deployments').mockResolvedValue([]);
  vi.spyOn(api.system, 'diagnostics').mockReturnValue(new Promise(() => {}));
  vi.spyOn(api.system, 'health').mockReturnValue(new Promise(() => {}));
  vi.spyOn(api.tools, 'listMcpServerConfigs').mockResolvedValue([]);
  vi.spyOn(api.tools, 'executorTools').mockResolvedValue([]);
  vi.spyOn(api.executor, 'status').mockResolvedValue({
    executor_type: 'websocket', status: 'healthy', active_executors: 0,
    capabilities: {}, native_tools: [], available_executor_types: ['websocket']
  });
  vi.spyOn(api.auth, 'listApiKeys').mockResolvedValue([]);
  vi.spyOn(api.users, 'list').mockResolvedValue({ items: [], cursor: null, has_more: false });
  vi.spyOn(api.settings, 'stepProfiles').mockResolvedValue([]);
  vi.spyOn(api.settings, 'list').mockResolvedValue([]);
});
afterEach(cleanup);

describe('Settings loading and unsaved changes', () => {
  it('saves independent Family and Appearance choices without replacing unrelated preferences', async () => {
    window.history.replaceState({}, '', '/settings?tab=display');
    render(Settings);
    const family = await screen.findByRole('combobox', { name: /^Family/ });
    const appearance = screen.getByRole('combobox', { name: /^Appearance/ });
    expect(family).toHaveValue('classic');
    expect(appearance).toHaveValue('system');
    expect([...family.querySelectorAll('option')].map((option) => option.textContent)).toEqual([
      'Porcelain', 'Classic', 'Gruvbox', 'Paper'
    ]);
    await fireEvent.change(family, { target: { value: 'paper' } });
    await waitFor(() => expect(family).not.toBeDisabled());
    expect(saveUserPreferences).toHaveBeenLastCalledWith({
      ...DEFAULT_USER_PREFERENCES,
      display: { ...DEFAULT_USER_PREFERENCES.display, theme_family: 'paper' }
    });
    await fireEvent.change(appearance, { target: { value: 'dark' } });
    await waitFor(() => expect(appearance).not.toBeDisabled());
    expect(saveUserPreferences).toHaveBeenLastCalledWith({
      ...DEFAULT_USER_PREFERENCES,
      display: { ...DEFAULT_USER_PREFERENCES.display, theme_family: 'paper', theme: 'dark' }
    });
    expect(family).toHaveValue('paper');
  });
  it('loads provider settings without diagnostics, other tabs or rollout targets', async () => {
    vi.mocked(api.localModels.deployments).mockReturnValue(new Promise(() => {}));
    render(Settings);
    await screen.findByRole('heading', { name: 'LLM providers' });
    await tick();
    expect(api.system.diagnostics).not.toHaveBeenCalled();
    expect(api.system.health).not.toHaveBeenCalled();
    expect(api.auth.listApiKeys).not.toHaveBeenCalled();
    expect(api.tools.listMcpServerConfigs).not.toHaveBeenCalled();
    expect(api.users.list).not.toHaveBeenCalled();
    expect(leavePage()).toEqual({ prompted: false, cancelled: false });
  });

  it('does not warn on leaving while data is pending or after a failed load', async () => {
    let reject!: (error: Error) => void;
    vi.mocked(api.llmProviders.list).mockReturnValue(new Promise((_resolve, rejectRequest) => { reject = rejectRequest; }));
    render(Settings);
    expect(leavePage().prompted).toBe(false);
    reject(new Error('Provider registry unavailable'));
    await screen.findByRole('button', { name: 'Retry settings' });
    expect(leavePage().prompted).toBe(false);
    expect(screen.queryByPlaceholderText('My OpenAI')).not.toBeInTheDocument();
  });

  it('warns on genuine provider edits, but not after reverting them', async () => {
    render(Settings);
    const name = await screen.findByPlaceholderText('My OpenAI');
    await tick();
    await fireEvent.input(name, { target: { value: 'Edited provider' } });
    expect(leavePage()).toEqual({ prompted: true, cancelled: true });
    vi.mocked(window.confirm).mockClear();
    await fireEvent.input(name, { target: { value: '' } });
    expect(leavePage()).toEqual({ prompted: false, cancelled: false });
  });

  it('loads account deep links without provider or executor registries and initializes a clean baseline', async () => {
    window.history.replaceState({}, '', '/settings?tab=account');
    render(Settings);
    await screen.findByText('Change password');
    await tick();
    expect(api.auth.listApiKeys).toHaveBeenCalledTimes(1);
    expect(api.llmProviders.list).not.toHaveBeenCalled();
    expect(api.executor.list).not.toHaveBeenCalled();
    expect(leavePage().prompted).toBe(false);
  });

  it('loads another tab on demand without counting mounted bindings as edits', async () => {
    render(Settings);
    await screen.findByRole('heading', { name: 'LLM providers' });
    await tick();
    await fireEvent.click(screen.getAllByRole('tab', { name: /^account$/ })[0]);
    await screen.findByText('Change password');
    await tick();
    expect(confirmAction).not.toHaveBeenCalled();
    expect(api.auth.listApiKeys).toHaveBeenCalledTimes(1);
    expect(leavePage().prompted).toBe(false);
  });

  it('reloads the default tab and clean baseline through the mobile Settings reset', async () => {
    window.history.replaceState({}, '', '/settings?tab=account');
    render(Settings);
    await screen.findByText('Change password');
    await tick();
    navigation.reset?.();
    await screen.findByRole('heading', { name: 'LLM providers' });
    await tick();
    expect(api.llmProviders.list).toHaveBeenCalledTimes(1);
    expect(leavePage().prompted).toBe(false);
  });

  describe('executor settings draft', () => {
    const executor = {
      executor_id: 'maitrea', name: 'Maitrea', executor_type: 'websocket', available: true,
      unavailable_reason: null, labels: {}, enabled_tools: ['*'], enabled_tool_groups: [],
      config: { lsp_python_type_diagnostics: true }, status: 'active', runtime_state: 'active',
      desired_config_version: 459, applied_config_version: 459, runtime_metadata: {},
      resource_snapshot: null, last_observed_at: null, is_default: false, shared: false,
      owner_email: 'owner@cognis.local', created_at: null, updated_at: '2026-11-18T20:00:00Z',
      local_inference_enabled: false, ollama_management_enabled: false, ollama_port: 11434,
      ollama_endpoint: null, local_inference_config_status: 'confirmed'
    } as never;

    async function openRuntime(loaded: unknown = executor): Promise<HTMLInputElement> {
      vi.mocked(api.executor.list).mockResolvedValue([loaded as never]);
      window.history.replaceState({}, '', '/settings?tab=executors');
      render(Settings);
      await fireEvent.click(await screen.findByTestId('executor-card-maitrea'));
      await fireEvent.click(await screen.findByRole('button', { name: 'Runtime' }));
      return (await screen.findByTestId('executor-program-runtime-toggle')) as HTMLInputElement;
    }

    it('collects edits locally and saves them once with the loaded config version', async () => {
      const update = vi.spyOn(api.executor, 'update').mockResolvedValue(executor);
      const toggle = await openRuntime();
      expect(toggle.checked).toBe(true);

      await fireEvent.click(toggle);
      await fireEvent.click(toggle);
      await fireEvent.click(toggle);
      expect(update).not.toHaveBeenCalled();
      expect(toggle.checked).toBe(false);

      await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
      await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
      expect(update).toHaveBeenCalledWith('maitrea', {
        config: { lsp_python_type_diagnostics: true, program_runtime: { host_enabled: false } },
        expected_config_version: 459,
        expected_updated_at: '2026-11-18T20:00:00Z'
      });
    });

    it('keeps an edit made while Save is in flight as a new draft', async () => {
      let finish: (value: never) => void = () => {};
      const update = vi.spyOn(api.executor, 'update').mockReturnValue(
        new Promise((resolve) => { finish = resolve; })
      );
      // Start from an explicit value so the reverted draft equals the stale baseline.
      const toggle = await openRuntime({
        ...(executor as object),
        config: { lsp_python_type_diagnostics: true, program_runtime: { host_enabled: true } }
      });
      await fireEvent.click(toggle);
      await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
      await fireEvent.click(toggle);
      // The follow-up refresh fails; the saved response alone must drive the UI.
      vi.mocked(api.executor.list).mockRejectedValue(new Error('offline'));
      finish({
        ...(executor as object),
        config: { lsp_python_type_diagnostics: true, program_runtime: { host_enabled: false } },
        desired_config_version: 460,
        updated_at: '2026-11-18T20:05:00Z'
      } as never);

      await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled());
      expect(toggle.checked).toBe(true);
      await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
      await waitFor(() => expect(update).toHaveBeenCalledTimes(2));
      expect(update).toHaveBeenLastCalledWith('maitrea', expect.objectContaining({
        config: { lsp_python_type_diagnostics: true, program_runtime: { host_enabled: true } },
        expected_config_version: 460,
        expected_updated_at: '2026-11-18T20:05:00Z'
      }));
    });

    it('discards a draft without writing', async () => {
      const update = vi.spyOn(api.executor, 'update').mockResolvedValue(executor);
      const toggle = await openRuntime();
      await fireEvent.click(toggle);
      await fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
      expect(toggle.checked).toBe(true);
      expect(screen.queryByTestId('executor-draft-bar')).not.toBeInTheDocument();
      expect(update).not.toHaveBeenCalled();
    });

    it('shows a real conflict and keeps the draft instead of overwriting', async () => {
      const conflict = Object.assign(new Error('Executor configuration changed; reload it before saving'), {
        status: 409, code: 'executor_config_conflict'
      });
      const update = vi.spyOn(api.executor, 'update').mockRejectedValue(conflict);
      const toggle = await openRuntime();
      await fireEvent.click(toggle);
      await fireEvent.click(screen.getByRole('button', { name: 'Save' }));

      expect(await screen.findByRole('alert')).toHaveTextContent('configuration changed since you started editing');
      expect(update).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
      expect(toggle.checked).toBe(false);
    });
  });

  describe('MCP server executor assignment', () => {
    const baseExecutor = {
      executor_type: 'websocket', available: true, unavailable_reason: null, labels: {},
      enabled_tools: ['*'], enabled_tool_groups: [], status: 'active', runtime_state: 'active',
      applied_config_version: 7, runtime_metadata: {}, resource_snapshot: null, last_observed_at: null,
      is_default: false, shared: false, owner_email: 'owner@cognis.local', created_at: null,
      local_inference_enabled: false, ollama_management_enabled: false, ollama_port: 11434,
      ollama_endpoint: null, local_inference_config_status: 'confirmed'
    };
    const maitrea = {
      ...baseExecutor, executor_id: 'maitrea', name: 'Maitrea', desired_config_version: 7,
      updated_at: '2026-11-20T10:00:00Z', config: { mcp_server_ids: ['github', 'todoist'], lsp_enabled: true }
    } as never;
    const olorin = {
      ...baseExecutor, executor_id: 'olorin', name: 'Olorin', desired_config_version: 3,
      updated_at: null, config: {}
    } as never;
    const server = {
      server_id: 'github', name: 'github', transport: 'stdio', command: 'npx', args: [], url: null,
      env: {}, headers: {}, auth_config: { type: 'none' }, timeout_seconds: 30, description: null,
      status: 'active', shared: false, owner_email: 'owner@cognis.local', invalid_reason: null
    } as never;

    it('shows where a server is assigned and saves a changed assignment per executor', async () => {
      vi.mocked(api.executor.list).mockResolvedValue([maitrea, olorin]);
      vi.mocked(api.tools.listMcpServerConfigs).mockResolvedValue([server]);
      const update = vi.spyOn(api.executor, 'update').mockImplementation(async (id) => (id === 'maitrea' ? maitrea : olorin));
      window.history.replaceState({}, '', '/settings?tab=tools');
      render(Settings);

      expect(await screen.findByTestId('mcp-server-executors')).toHaveTextContent('Executors: Maitrea');
      await fireEvent.click(screen.getByRole('button', { name: 'Assign github to executors' }));
      const dialog = await screen.findByRole('dialog', { name: 'Executors for github' });
      const boxes = dialog.querySelectorAll<HTMLInputElement>('input[type="checkbox"]');
      expect([...boxes].map((box) => box.checked)).toEqual([true, false]);

      await fireEvent.click(boxes[0]);
      await fireEvent.click(boxes[1]);
      expect(update).not.toHaveBeenCalled();
      await fireEvent.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() => expect(update).toHaveBeenCalledTimes(2));
      expect(update).toHaveBeenCalledWith('maitrea', {
        config: { mcp_server_ids: ['todoist'], lsp_enabled: true },
        expected_config_version: 7,
        expected_updated_at: '2026-11-20T10:00:00Z'
      });
      expect(update).toHaveBeenCalledWith('olorin', {
        config: { mcp_server_ids: ['github'] },
        expected_config_version: 3
      });
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Executors for github' })).not.toBeInTheDocument());
    });

    it('flags an unassigned server and keeps a private server off shared executors', async () => {
      const sharedExecutor = { ...(olorin as object), executor_id: 'shared', name: 'Shared', shared: true } as never;
      vi.mocked(api.executor.list).mockResolvedValue([olorin, sharedExecutor]);
      vi.mocked(api.tools.listMcpServerConfigs).mockResolvedValue([server]);
      window.history.replaceState({}, '', '/settings?tab=tools');
      render(Settings);
      expect(await screen.findByTestId('mcp-server-executors')).toHaveTextContent('Not assigned to any executor');

      await fireEvent.click(screen.getByRole('button', { name: 'Assign github to executors' }));
      const dialog = await screen.findByRole('dialog', { name: 'Executors for github' });
      const boxes = dialog.querySelectorAll<HTMLInputElement>('input[type="checkbox"]');
      expect([...boxes].map((box) => box.disabled)).toEqual([false, true]);
      expect(dialog).toHaveTextContent('Private servers cannot run on shared executors');
    });
  });

  it('creates a secret from its dialog and keeps the dialog open on validation errors', async () => {
    const upsert = vi.spyOn(api.secrets, 'upsert').mockImplementation(async () => {
      vi.mocked(api.secrets.list).mockResolvedValue([
        { name: 'github_token', scope: 'user', agent_id: null, description: null }
      ]);
      return {} as never;
    });
    vi.spyOn(api.agents, 'list').mockResolvedValue({ items: [] } as never);
    window.history.replaceState({}, '', '/settings?tab=secrets');
    render(Settings);

    expect(await screen.findByText('No secrets yet.')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'New secret' }));
    const dialog = await screen.findByRole('dialog', { name: 'New secret' });
    await fireEvent.click(screen.getByRole('button', { name: 'Save secret' }));
    expect(dialog).toHaveTextContent('Secret name and value are required.');
    expect(upsert).not.toHaveBeenCalled();

    const [name, value] = dialog.querySelectorAll('input');
    await fireEvent.input(name, { target: { value: 'github_token' } });
    await fireEvent.input(value, { target: { value: 's3cret' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save secret' }));

    await waitFor(() => expect(upsert).toHaveBeenCalledWith({
      name: 'github_token', value: 's3cret', scope: 'user', agent_id: null, description: null
    }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'New secret' })).not.toBeInTheDocument());
    expect(await screen.findByText('github_token')).toBeInTheDocument();
  });

  it.each(['tools', 'executors'])('loads cross-panel tool dependencies on a fresh %s deep link', async (tab) => {
    window.history.replaceState({}, '', `/settings?tab=${tab}`);
    render(Settings);
    await waitFor(() => expect(api.tools.executorTools).toHaveBeenCalled());
    await waitFor(() => expect(api.tools.listMcpServerConfigs).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText('Loading settings')).not.toBeInTheDocument());
  });
});
