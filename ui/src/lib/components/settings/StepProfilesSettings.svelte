<script lang="ts">
  import { onMount } from 'svelte';
  import Copy from 'lucide-svelte/icons/copy';
  import Pencil from 'lucide-svelte/icons/pencil';
  import RotateCcw from 'lucide-svelte/icons/rotate-ccw';
  import Trash2 from 'lucide-svelte/icons/trash-2';
  import X from 'lucide-svelte/icons/x';
  import { api, asApiError } from '$lib/api/client';
  import Badge from '$lib/components/ui/Badge.svelte';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import Input from '$lib/components/ui/Input.svelte';
  import Panel from '$lib/components/ui/Panel.svelte';
  import SegmentedControl from '$lib/components/ui/SegmentedControl.svelte';
  import Select from '$lib/components/ui/Select.svelte';
  import { confirmAction } from '$lib/stores/confirm';
  import { addToast } from '$lib/stores/toasts';
  import type { StepProfileDefinition, StepProfileReferences, ToolDefinitionSummary } from '$lib/types/api';
  import { STEP_PROFILE_CAPABILITIES, STEP_PROFILE_GROUPS } from '$lib/workflows';

  /** Admin settings for stored step profiles: list, create, edit, duplicate, delete. */
  let { dirty = $bindable(false) }: { dirty?: boolean } = $props();

  type Mode = 'soft' | 'hard';
  type ProfileForm = {
    profile_id: string;
    name: string;
    description: string;
    mode: Mode;
    allowToolSearch: boolean;
    matrix: Record<string, string[]>;
    include: string[];
    exclude: string[];
  };
  type Editor = { kind: 'create' | 'edit'; form: ProfileForm; baseline: string };
  type Removal = { profile: StepProfileDefinition; references: StepProfileReferences; replacementId: string };

  const MODE_OPTIONS: { value: Mode; label: string }[] = [
    { value: 'soft', label: 'Soft' },
    { value: 'hard', label: 'Hard' }
  ];
  const MODE_FACT: Record<Mode, string> = {
    soft: 'Profile tools are shown directly. Other tools stay available through tool search.',
    hard: 'Steps can see and call only the tools this profile selects.'
  };
  const USAGE_LABELS: Record<string, [string, string]> = {
    workflows: ['workflow', 'workflows'],
    system_workflow_overrides: ['system workflow override', 'system workflow overrides'],
    tasks: ['task', 'tasks'],
    schedules: ['schedule', 'schedules'],
    agents: ['agent', 'agents'],
    conversations: ['chat', 'chats'],
    task_workflows: ['unfinished task workflow', 'unfinished task workflows'],
    task_step_chats: ['task step chat', 'task step chats'],
    system_agent_overrides: ['system agent override', 'system agent overrides'],
    deliverables: ['document chat declaration', 'document chat declarations'],
    document_chats: ['document chat', 'document chats']
  };
  // Uses a replacement cannot take over: the owner changes or finishes them.
  const BLOCKING_KINDS = new Set([
    'workflows', 'system_workflow_overrides', 'task_workflows', 'task_step_chats', 'deliverables', 'document_chats'
  ]);
  const SOURCE_LABELS: Record<string, string> = {
    builtin: 'Builtin',
    controller: 'Builtin',
    executor: 'Executor',
    local_mcp: 'MCP',
    intaris_mcp: 'MCP',
    skill: 'Skill'
  };
  const MAX_TOOL_RESULTS = 40;

  let profiles = $state<StepProfileDefinition[]>([]);
  let loadError = $state('');
  let busy = $state(false);
  let editor = $state<Editor | null>(null);
  let duplicating = $state<{ source: StepProfileDefinition; profile_id: string; name: string } | null>(null);
  let removal = $state<Removal | null>(null);
  let catalog = $state<ToolDefinitionSummary[] | null>(null);
  let catalogError = $state('');
  let toolQuery = $state('');

  $effect(() => {
    dirty = editor !== null && JSON.stringify(editor.form) !== editor.baseline;
  });

  onMount(() => {
    void load();
  });

  async function load(): Promise<void> {
    try {
      profiles = await api.settings.stepProfiles();
      loadError = '';
    } catch (caught) {
      loadError = asApiError(caught).message;
    }
  }

  async function loadCatalog(): Promise<void> {
    if (catalog !== null) return;
    try {
      catalog = await api.tools.catalog();
      catalogError = '';
    } catch (caught) {
      catalogError = asApiError(caught).message;
    }
  }

  function formFrom(profile: StepProfileDefinition): ProfileForm {
    const overrides = profile.config.tool_overrides ?? {};
    return {
      profile_id: profile.profile_id,
      name: profile.name,
      description: profile.description ?? '',
      mode: profile.mode === 'hard' ? 'hard' : 'soft',
      allowToolSearch: profile.config.allow_tool_search !== false,
      matrix: Object.fromEntries(
        Object.entries(profile.config.matrix ?? {}).map(([group, caps]) => [group, [...caps].sort()])
      ),
      include: [...(overrides.include ?? [])],
      exclude: [...(overrides.exclude ?? [])]
    };
  }

  function openEditor(kind: Editor['kind'], form: ProfileForm): void {
    editor = { kind, form, baseline: JSON.stringify(form) };
    toolQuery = '';
    void loadCatalog();
  }

  function openCreate(): void {
    openEditor('create', {
      profile_id: '', name: '', description: '', mode: 'soft', allowToolSearch: true,
      matrix: {}, include: [], exclude: []
    });
  }

  async function closeEditor(): Promise<void> {
    if (dirty && !await confirmAction({
      title: 'Discard unsaved changes?', message: 'Your changes to this profile will be lost.'
    })) return;
    editor = null;
  }

  function payload(form: ProfileForm): Record<string, unknown> {
    const matrix = Object.fromEntries(
      Object.entries(form.matrix).filter(([, caps]) => caps.length > 0).sort(([a], [b]) => a.localeCompare(b))
    );
    return {
      name: form.name.trim() || form.profile_id.trim(),
      description: form.description.trim(),
      mode: form.mode,
      config: {
        matrix,
        tool_overrides: { include: form.include, exclude: form.exclude },
        allow_tool_search: form.allowToolSearch
      }
    };
  }

  async function saveEditor(): Promise<void> {
    if (!editor) return;
    const { kind, form } = editor;
    busy = true;
    try {
      if (kind === 'create') {
        await api.settings.createStepProfile({ profile_id: form.profile_id.trim(), ...payload(form) });
      } else {
        await api.settings.updateStepProfile(form.profile_id, payload(form));
      }
      editor = null;
      await load();
      addToast(kind === 'create' ? 'Step profile created.' : 'Step profile saved.', 'success');
    } catch (caught) {
      addToast(asApiError(caught).message, 'error', 4_000, 'Unable to save step profile');
    } finally {
      busy = false;
    }
  }

  async function saveDuplicate(): Promise<void> {
    if (!duplicating) return;
    const { source, profile_id, name } = duplicating;
    busy = true;
    try {
      const copy = await api.settings.duplicateStepProfile(source.profile_id, {
        profile_id: profile_id.trim(), name: name.trim() || undefined
      });
      duplicating = null;
      await load();
      addToast('Step profile duplicated.', 'success');
      openEditor('edit', formFrom(copy));
    } catch (caught) {
      addToast(asApiError(caught).message, 'error', 4_000, 'Unable to duplicate step profile');
    } finally {
      busy = false;
    }
  }

  async function resetOrDelete(profile: StepProfileDefinition): Promise<void> {
    if (!profile.is_custom) {
      if (!await confirmAction({
        title: 'Reset profile', message: `Reset "${profile.name}" to its built-in configuration?`
      })) return;
      await runRemoval(profile);
      return;
    }
    busy = true;
    let references: StepProfileReferences;
    try {
      references = await api.settings.stepProfileReferences(profile.profile_id);
    } catch (caught) {
      addToast(asApiError(caught).message, 'error', 4_000, 'Unable to check where the profile is used');
      return;
    } finally {
      busy = false;
    }
    if (Object.keys(references.counts).length === 0) {
      if (!await confirmAction({
        title: 'Delete profile', message: `Delete "${profile.name}"? This cannot be undone.`, variant: 'danger'
      })) return;
      await runRemoval(profile);
      return;
    }
    const fallback = profiles.find((item) => item.profile_id !== profile.profile_id);
    removal = { profile, references, replacementId: fallback?.profile_id ?? '' };
  }

  async function runRemoval(profile: StepProfileDefinition, replacementId?: string): Promise<void> {
    busy = true;
    try {
      await api.settings.resetStepProfile(profile.profile_id, replacementId);
      removal = null;
      await load();
      addToast(profile.is_custom ? 'Step profile deleted.' : 'Step profile reset.', 'success');
    } catch (caught) {
      addToast(asApiError(caught).message, 'error', 4_000, 'Unable to remove step profile');
    } finally {
      busy = false;
    }
  }

  function usageText(usage: Record<string, number> | undefined): string {
    return Object.entries(usage ?? {})
      .filter(([, count]) => count > 0)
      .map(([kind, count]) => {
        const [one, many] = USAGE_LABELS[kind] ?? [kind, kind];
        return `${count} ${count === 1 ? one : many}`;
      })
      .join(', ');
  }

  function matrixGroups(form: ProfileForm): string[] {
    return [...new Set<string>([...STEP_PROFILE_GROUPS, ...Object.keys(form.matrix)])];
  }

  function toggleCapability(group: string, capability: string): void {
    if (!editor) return;
    const current = editor.form.matrix[group] ?? [];
    const next = current.includes(capability)
      ? current.filter((item) => item !== capability)
      : [...current, capability].sort();
    editor.form.matrix = { ...editor.form.matrix, [group]: next };
  }

  type ListName = 'include' | 'exclude';

  function addSelector(list: ListName, selector: string): void {
    if (!editor || !selector.trim()) return;
    const other: ListName = list === 'include' ? 'exclude' : 'include';
    editor.form[other] = editor.form[other].filter((item) => item !== selector);
    if (!editor.form[list].includes(selector)) editor.form[list] = [...editor.form[list], selector];
  }

  function removeSelector(list: ListName, selector: string): void {
    if (!editor) return;
    editor.form[list] = editor.form[list].filter((item) => item !== selector);
  }

  function toolId(tool: ToolDefinitionSummary): string {
    return tool.tool_id ?? tool.name;
  }

  function toolLabel(selector: string): string {
    const tool = catalog?.find((item) => toolId(item) === selector || item.name === selector);
    return tool ? tool.name : selector;
  }

  const toolResults = $derived.by(() => {
    const query = toolQuery.trim().toLowerCase();
    if (!query || !catalog) return [];
    return catalog
      .filter((tool) => [tool.name, toolId(tool), tool.description, tool.profile_group ?? '']
        .some((field) => field.toLowerCase().includes(query)))
      .slice(0, MAX_TOOL_RESULTS);
  });
  const queryIsTool = $derived(
    catalog?.some((tool) => toolId(tool) === toolQuery.trim() || tool.name === toolQuery.trim()) ?? false
  );
  const editorValid = $derived(
    editor !== null && (editor.kind === 'edit' || /^[a-zA-Z0-9:_-]{1,80}$/.test(editor.form.profile_id.trim()))
  );
</script>

<Panel title="Step profiles">
  {#snippet actions()}
    <Button variant="secondary" size="sm" disabled={busy} onclick={openCreate}>New profile</Button>
  {/snippet}
  <p class="text-sm text-muted">
    A profile decides which tools a workflow step, task, agent or chat can use. The default profile applies everywhere else.
  </p>
  {#if loadError}
    <p class="mt-3 text-sm text-danger" role="alert">Unable to load step profiles: {loadError}</p>
  {/if}
  <ul class="mt-3 divide-y divide-separator">
    {#each profiles as profile (profile.profile_id)}
      <li class="flex flex-wrap items-start justify-between gap-3 py-3" data-testid="step-profile-row">
        <div class="min-w-0 flex-1 space-y-1">
          <div class="flex flex-wrap items-center gap-2">
            <p class="font-medium text-foreground">{profile.name}</p>
            <Badge>{profile.mode === 'hard' ? 'Hard' : 'Soft'}</Badge>
            {#if profile.is_custom}
              <Badge>Custom</Badge>
            {:else if profile.has_override}
              <Badge>Customized</Badge>
            {/if}
          </div>
          <p class="break-all font-mono text-xs text-muted">{profile.profile_id}</p>
          {#if profile.description}<p class="text-sm text-secondary">{profile.description}</p>{/if}
          {#if usageText(profile.usage)}
            <p class="text-xs text-muted">Used by {usageText(profile.usage)}</p>
          {/if}
        </div>
        <div class="flex shrink-0 gap-2">
          <Button size="icon" variant="secondary" title="Edit" aria-label={`Edit ${profile.name}`} disabled={busy}
            onclick={() => openEditor('edit', formFrom(profile))}>
            <Pencil class="h-4 w-4" aria-hidden="true" />
          </Button>
          <Button size="icon" variant="secondary" title="Duplicate" aria-label={`Duplicate ${profile.name}`} disabled={busy}
            onclick={() => { duplicating = { source: profile, profile_id: `${profile.profile_id.replace(/^system:/, '')}-copy`, name: `${profile.name} copy` }; }}>
            <Copy class="h-4 w-4" aria-hidden="true" />
          </Button>
          {#if profile.is_custom || profile.has_override}
            <Button size="icon" variant="secondary"
              title={profile.is_custom ? 'Delete' : 'Reset to built-in'}
              aria-label={profile.is_custom ? `Delete ${profile.name}` : `Reset ${profile.name}`}
              disabled={busy} onclick={() => resetOrDelete(profile)}>
              {#if profile.is_custom}<Trash2 class="h-4 w-4" aria-hidden="true" />{:else}<RotateCcw class="h-4 w-4" aria-hidden="true" />{/if}
            </Button>
          {/if}
        </div>
      </li>
    {/each}
  </ul>
</Panel>

{#if editor}
  {@const form = editor.form}
  {#snippet editorHeader()}
    <h3 class="text-lg font-semibold text-foreground">{editor?.kind === 'create' ? 'New step profile' : `Edit ${form.name || form.profile_id}`}</h3>
    {#if editor?.kind === 'edit'}<p class="mt-1 break-all font-mono text-xs text-muted">{form.profile_id}</p>{/if}
  {/snippet}
  {#snippet editorFooter()}
    <div class="flex justify-end gap-2">
      <Button size="sm" variant="secondary" disabled={busy} onclick={closeEditor}>Cancel</Button>
      <Button size="sm" disabled={busy || !editorValid} onclick={saveEditor}>
        {busy ? 'Saving…' : editor?.kind === 'create' ? 'Create profile' : 'Save profile'}
      </Button>
    </div>
  {/snippet}
  <BlockingDialog label={editor.kind === 'create' ? 'New step profile' : `Edit step profile ${form.name}`}
    panelClass="max-w-4xl" bodyClass="space-y-5" onClose={closeEditor} dismissible={!busy}
    backdropDismissible={!dirty} header={editorHeader} footer={editorFooter}>
    <div class="grid gap-4 md:grid-cols-2">
      {#if editor.kind === 'create'}
        <label class="space-y-1 text-sm text-foreground">
          <span>ID</span>
          <Input bind:value={form.profile_id} placeholder="office-lite" />
        </label>
      {/if}
      <label class="space-y-1 text-sm text-foreground">
        <span>Name</span>
        <Input bind:value={form.name} placeholder="Office lite" />
      </label>
      <label class="space-y-1 text-sm text-foreground md:col-span-2">
        <span>Description</span>
        <Input bind:value={form.description} placeholder="What this profile is for" />
      </label>
    </div>

    <div class="space-y-2">
      <SegmentedControl label="Mode" options={MODE_OPTIONS} value={form.mode} onchange={(value) => { form.mode = value; }} />
      <p class="text-sm text-muted">{MODE_FACT[form.mode]}</p>
      <label class="flex items-center gap-2 text-sm text-foreground">
        <input type="checkbox" class="h-4 w-4" bind:checked={form.allowToolSearch} />
        <span>Allow tool search</span>
      </label>
    </div>

    <section class="space-y-2" aria-label="Capabilities">
      <h4 class="text-sm font-semibold text-foreground">Capabilities</h4>
      <p class="text-sm text-muted">Select tool groups by what their tools can do.</p>
      <div class="overflow-x-auto">
        <table class="w-full text-sm text-foreground">
          <thead>
            <tr class="text-left text-xs text-muted">
              <th class="py-2 pr-3 font-medium">Group</th>
              {#each STEP_PROFILE_CAPABILITIES as capability}
                <th class="px-2 py-2 text-center font-medium">{capability}</th>
              {/each}
            </tr>
          </thead>
          <tbody class="divide-y divide-separator">
            {#each matrixGroups(form) as group (group)}
              <tr>
                <td class="py-2 pr-3">{group}</td>
                {#each STEP_PROFILE_CAPABILITIES as capability}
                  <td class="px-2 py-2 text-center">
                    <input type="checkbox" class="h-4 w-4" aria-label={`${group} ${capability}`}
                      checked={(form.matrix[group] ?? []).includes(capability)}
                      onchange={() => toggleCapability(group, capability)} />
                  </td>
                {/each}
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    </section>

    <section class="space-y-3" aria-label="Tools">
      <h4 class="text-sm font-semibold text-foreground">Tools</h4>
      {#each [['include', 'Always included'], ['exclude', 'Excluded']] as [list, title] (list)}
        {@const selectors = form[list as ListName]}
        <div class="space-y-1">
          <p class="text-xs font-medium text-muted">{title}</p>
          {#if selectors.length === 0}
            <p class="text-sm text-muted">None</p>
          {:else}
            <ul class="flex flex-wrap gap-2" aria-label={title}>
              {#each selectors as selector (selector)}
                <li>
                  <Badge class="gap-1">
                    <span title={selector}>{toolLabel(selector)}</span>
                    <Button size="inline" variant="ghost" aria-label={`Remove ${toolLabel(selector)} from ${title.toLowerCase()}`}
                      onclick={() => removeSelector(list as ListName, selector)}>
                      <X class="h-3 w-3" aria-hidden="true" />
                    </Button>
                  </Badge>
                </li>
              {/each}
            </ul>
          {/if}
        </div>
      {/each}
      <label class="block space-y-1 text-sm text-foreground">
        <span>Find a tool</span>
        <Input bind:value={toolQuery} placeholder="Name, ID or group" />
      </label>
      {#if catalogError}
        <p class="text-sm text-danger" role="alert">Unable to load tools: {catalogError}</p>
      {:else if catalog === null}
        <p class="text-sm text-muted">Loading tools…</p>
      {/if}
      {#if toolQuery.trim()}
        <ul class="divide-y divide-separator" aria-label="Matching tools">
          {#each toolResults as tool (toolId(tool))}
            {@const id = toolId(tool)}
            <li class="flex flex-wrap items-center justify-between gap-2 py-2">
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="font-medium text-foreground">{tool.name}</span>
                  <Badge>{SOURCE_LABELS[tool.source.type] ?? tool.source.type}</Badge>
                </div>
                <p class="break-all font-mono text-xs text-muted">{id}</p>
              </div>
              <div class="flex shrink-0 gap-2">
                <Button size="sm" variant="secondary" disabled={form.include.includes(id)}
                  aria-label={`Include ${tool.name}`} onclick={() => addSelector('include', id)}>Include</Button>
                <Button size="sm" variant="secondary" disabled={form.exclude.includes(id)}
                  aria-label={`Exclude ${tool.name}`} onclick={() => addSelector('exclude', id)}>Exclude</Button>
              </div>
            </li>
          {/each}
          {#if !queryIsTool}
            <li class="flex flex-wrap items-center justify-between gap-2 py-2">
              <p class="min-w-0 flex-1 break-all text-sm text-muted">Selector <span class="font-mono">{toolQuery.trim()}</span></p>
              <div class="flex shrink-0 gap-2">
                <Button size="sm" variant="secondary" onclick={() => { addSelector('include', toolQuery.trim()); toolQuery = ''; }}>Include</Button>
                <Button size="sm" variant="secondary" onclick={() => { addSelector('exclude', toolQuery.trim()); toolQuery = ''; }}>Exclude</Button>
              </div>
            </li>
          {/if}
        </ul>
      {/if}
    </section>
  </BlockingDialog>
{/if}

{#if duplicating}
  {@const draft = duplicating}
  {#snippet duplicateHeader()}
    <h3 class="text-lg font-semibold text-foreground">Duplicate {draft.source.name}</h3>
  {/snippet}
  {#snippet duplicateFooter()}
    <div class="flex justify-end gap-2">
      <Button size="sm" variant="secondary" disabled={busy} onclick={() => { duplicating = null; }}>Cancel</Button>
      <Button size="sm" disabled={busy || !/^[a-zA-Z0-9:_-]{1,80}$/.test(draft.profile_id.trim())} onclick={saveDuplicate}>Duplicate</Button>
    </div>
  {/snippet}
  <BlockingDialog label={`Duplicate step profile ${draft.source.name}`} panelClass="max-w-xl" bodyClass="space-y-4"
    onClose={() => { duplicating = null; }} dismissible={!busy} header={duplicateHeader} footer={duplicateFooter}>
    <label class="block space-y-1 text-sm text-foreground">
      <span>ID</span>
      <Input bind:value={draft.profile_id} />
    </label>
    <label class="block space-y-1 text-sm text-foreground">
      <span>Name</span>
      <Input bind:value={draft.name} />
    </label>
  </BlockingDialog>
{/if}

{#if removal}
  {@const pending = removal}
  {@const others = profiles.filter((item) => item.profile_id !== pending.profile.profile_id)}
  {#snippet removalHeader()}
    <h3 class="text-lg font-semibold text-foreground">Delete {pending.profile.name}</h3>
  {/snippet}
  {#snippet removalFooter()}
    <div class="flex justify-end gap-2">
      <Button size="sm" variant="secondary" disabled={busy} onclick={() => { removal = null; }}>
        {pending.references.replaceable ? 'Cancel' : 'Close'}
      </Button>
      {#if pending.references.replaceable}
        <Button size="sm" variant="danger" disabled={busy || !pending.replacementId}
          onclick={() => runRemoval(pending.profile, pending.replacementId)}>Delete and replace</Button>
      {/if}
    </div>
  {/snippet}
  <BlockingDialog label={`Delete step profile ${pending.profile.name}`} panelClass="max-w-xl" bodyClass="space-y-4"
    onClose={() => { removal = null; }} dismissible={!busy} header={removalHeader} footer={removalFooter}>
    <p class="text-sm text-foreground">This profile is used by {usageText(pending.references.counts)}.</p>
    {#if pending.references.replaceable}
      <div class="space-y-1">
        <Select label="Replacement profile" value={pending.replacementId}
          options={others.map((item) => ({ value: item.profile_id, label: item.name }))}
          onchange={(value) => { pending.replacementId = value; }} />
        <p class="text-sm text-muted">Its tasks, schedules, agents and chats move to the replacement.</p>
      </div>
    {:else}
      {@const blockingCount = Object.entries(pending.references.counts)
        .filter(([kind]) => BLOCKING_KINDS.has(kind))
        .reduce((total, [, count]) => total + count, 0)}
      {@const ownBlocking = Object.entries(pending.references.references).filter(([kind]) => BLOCKING_KINDS.has(kind))}
      {@const ownCount = ownBlocking.reduce((total, [, ids]) => total + ids.length, 0)}
      <p class="text-sm text-muted">Change these workflows and documents to another profile, or finish these tasks and chats, first:</p>
      <ul class="space-y-1 text-sm">
        {#each ownBlocking as [kind, ids] (kind)}
          {#each ids as id (id)}
            <li class="break-all font-mono text-xs text-secondary">{(USAGE_LABELS[kind] ?? [kind])[0]} {id}</li>
          {/each}
        {/each}
      </ul>
      {#if blockingCount > ownCount}
        <p class="text-sm text-muted">{blockingCount - ownCount} more belong to other users.</p>
      {/if}
    {/if}
  </BlockingDialog>
{/if}
