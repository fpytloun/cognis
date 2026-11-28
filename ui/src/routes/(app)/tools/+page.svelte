<script lang="ts">
import { findTarget } from '$lib/find';
import { onMount } from 'svelte';
  import type { PageData } from './$types';
import HookRegistry from '$lib/components/hooks/HookRegistry.svelte';
import RegistryCard from '$lib/components/ui/RegistryCard.svelte';
import BrainCircuit from 'lucide-svelte/icons/brain-circuit';
import ChevronDown from 'lucide-svelte/icons/chevron-down';
import ChevronRight from 'lucide-svelte/icons/chevron-right';
import ExternalLink from 'lucide-svelte/icons/external-link';
import GitBranch from 'lucide-svelte/icons/git-branch';
import Import from 'lucide-svelte/icons/import';
import ListChecks from 'lucide-svelte/icons/list-checks';
import LoaderCircle from 'lucide-svelte/icons/loader-circle';
import RotateCcw from 'lucide-svelte/icons/rotate-ccw';
import Plug from 'lucide-svelte/icons/plug';
import Plus from 'lucide-svelte/icons/plus';
import Search from 'lucide-svelte/icons/search';
import Settings from 'lucide-svelte/icons/settings';
import ShieldCheck from 'lucide-svelte/icons/shield-check';
import FileText from 'lucide-svelte/icons/file-text';
import Terminal from 'lucide-svelte/icons/terminal';
import Globe from 'lucide-svelte/icons/globe';
import Wrench from 'lucide-svelte/icons/wrench';
import Server from 'lucide-svelte/icons/server';
  import BookOpen from 'lucide-svelte/icons/book-open';

  import { api } from '$lib/api/client';
  import SkillDetailSheet from '$lib/components/skills/SkillDetailSheet.svelte';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Badge from '$lib/components/ui/Badge.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { addToast } from '$lib/stores/toasts';
  import { connectivity, isConnectivityError, onConnectivityRestored } from '$lib/connectivity';
  import {
    buildRegistryWarnings,
    CATEGORY_ORDER,
    filterTools,
    filterMcpTools,
    formatMcpCommand,
    formatSourceSummary,
    getSourceLabel,
    getSourceType,
    getToolKey,
    groupToolsByCategory,
    groupToolsByServer,
    isCachedObservedTool,
    mergeToolInventories
  } from '$lib/tools-registry';
  import {
    degradedExecutors,
    executorDegradedDetails,
    executorRuntimeSummary
  } from '$lib/executors';
  import { STEP_PROFILE_CAPABILITIES, STEP_PROFILE_GROUPS } from '$lib/workflows';
  import type { ExecutorConfig, MCPServerConfigResponse, IntarisMCPServer, Skill, ToolDefinitionSummary, SystemDiagnostics } from '$lib/types/api';

  type ToolsTab = 'builtin' | 'intaris_mcp' | 'executor_mcp' | 'skills' | 'hooks';
  type SkillImportMode = 'url' | 'content' | 'package';

  let activeTab: ToolsTab = 'builtin';
  export let data: PageData;
  $: activeTab = ['builtin', 'intaris_mcp', 'executor_mcp', 'skills', 'hooks'].includes(data.tab)
    ? data.tab as ToolsTab : 'builtin';
  let staticTools: ToolDefinitionSummary[] = [];
  let intarisMcpTools: ToolDefinitionSummary[] = [];
  let observedLocalMcpTools: ToolDefinitionSummary[] = [];
  let intarisMcpServers: IntarisMCPServer[] = [];
  let skills: Skill[] = [];
  let executors: ExecutorConfig[] = [];
  let mcpServerConfigs: MCPServerConfigResponse[] = [];
  let loading = true;
  let allRegistryWarnings: string[] = [];
  let nonConnectivityRegistryWarnings: string[] = [];
  // While the global connection banner applies, it owns connectivity
  // failures; only other registry failures are shown here.
  $: registryWarnings = $connectivity.degraded ? nonConnectivityRegistryWarnings : allRegistryWarnings;
  let intarisUrl: string | null = null;

  let builtinSearch = '';
  let builtinCategoryFilter = 'all';
  let intarisSearch = '';
  let executorMcpSearch = '';

  let expandedTools: Set<string> = new Set();
  let expandedGroups: Set<string> = new Set();
  let overrideEditors: Record<string, { profile_group: string; capabilities: string[] }> = {};
  let actionBusyKeys: Set<string> = new Set();
  let skillsSearch = '';

  function toggleGroup(key: string) {
    if (expandedGroups.has(key)) {
      expandedGroups.delete(key);
    } else {
      expandedGroups.add(key);
    }
    expandedGroups = expandedGroups;
  }

  let showImportForm = false;
  let importMode: SkillImportMode = 'url';
  let skillSheetOpen = false;
  let skillSheetMode: 'view' | 'edit' | 'create' = 'view';
  let selectedSkillId: string | null = null;
  let selectedSkill: Skill | null = null;
  let importForm = {
    url: '',
    content: '',
    contentFormat: '',
    packageName: '',
    packageB64: '',
    name: '',
    tags: '',
    autoLoad: false
  };

  $: selectedSkill = skills.find((skill) => skill.skill_id === selectedSkillId) || null;
  $: skillBindableTools = mergeToolInventories([
    staticTools,
    intarisMcpTools,
    observedLocalMcpTools
  ]).filter((tool) => tool.source?.type !== 'skill' && tool.configurable !== false);
  $: filteredSkills = skills
    .filter((skill) => {
      const query = skillsSearch.trim().toLowerCase();
      if (!query) return true;
      return [skill.name, skill.description || '', ...(skill.tags || [])]
        .join(' ')
        .toLowerCase()
        .includes(query);
    })
    .sort((left, right) => {
      const leftPinned = Number(Boolean(left.attach_to_all_agents ?? left.auto_load)) + Number(left.is_system);
      const rightPinned = Number(Boolean(right.attach_to_all_agents ?? right.auto_load)) + Number(right.is_system);
      if (leftPinned !== rightPinned) return rightPinned - leftPinned;
      return left.name.localeCompare(right.name);
    });

  // A load that failed for connectivity reasons stays quiet (the global
  // connection banner covers it) and reloads when the connection returns.
  let reloadOnRestore = false;

  onMount(() => {
    void loadData();
    return onConnectivityRestored(() => { if (reloadOnRestore) void loadData(); });
  });

  async function loadData() {
    loading = true;
    allRegistryWarnings = [];
    nonConnectivityRegistryWarnings = [];
    try {
      const [toolsResult, intarisToolsResult, observedToolsResult, intarisServersResult, skillsResult, executorsResult, mcpServersResult, diagResult] = await Promise.allSettled([
        api.tools.list(),
        api.tools.intarisMcpTools(),
        api.tools.observedLocalMcpTools(),
        api.tools.intarisMcpServers(),
        api.skills.list(),
        api.executor.list(),
        api.tools.listMcpServerConfigs(),
        api.system.diagnostics()
      ]);
      const connectivityRejected = (result: PromiseSettledResult<unknown>) =>
        result.status === 'rejected' && isConnectivityError(result.reason);
      reloadOnRestore = [
        toolsResult, intarisToolsResult, observedToolsResult, intarisServersResult,
        skillsResult, executorsResult, mcpServersResult, diagResult,
      ].some(connectivityRejected);

      staticTools = toolsResult.status === 'fulfilled' ? toolsResult.value : [];
      intarisMcpTools = intarisToolsResult.status === 'fulfilled' ? intarisToolsResult.value : [];
      observedLocalMcpTools = observedToolsResult.status === 'fulfilled' ? observedToolsResult.value : [];
      intarisMcpServers = intarisServersResult.status === 'fulfilled' ? intarisServersResult.value : [];
      skills = skillsResult.status === 'fulfilled' ? skillsResult.value : [];
      executors = executorsResult.status === 'fulfilled' ? executorsResult.value : [];
      mcpServerConfigs = mcpServersResult.status === 'fulfilled' ? mcpServersResult.value : [];

      if (diagResult.status === 'fulfilled') {
        const config = (diagResult.value as SystemDiagnostics).config as Record<string, unknown>;
        const url = config?.public_intaris_ui_url ?? config?.intaris_url;
        intarisUrl = typeof url === 'string' && url ? url : null;
      }

      allRegistryWarnings = buildRegistryWarnings({
        staticTools: toolsResult.status === 'fulfilled',
        intarisMcpTools: intarisToolsResult.status === 'fulfilled',
        observedLocalMcpTools: observedToolsResult.status === 'fulfilled',
        skills: skillsResult.status === 'fulfilled',
        executors: executorsResult.status === 'fulfilled',
        mcpServers: mcpServersResult.status === 'fulfilled'
      });
      // Warnings that remain when connectivity failures are left to the
      // global connection banner (shown while it is degraded).
      const okOrConnectivity = (result: PromiseSettledResult<unknown>) =>
        result.status === 'fulfilled' || connectivityRejected(result);
      nonConnectivityRegistryWarnings = buildRegistryWarnings({
        staticTools: okOrConnectivity(toolsResult),
        intarisMcpTools: okOrConnectivity(intarisToolsResult),
        observedLocalMcpTools: okOrConnectivity(observedToolsResult),
        skills: okOrConnectivity(skillsResult),
        executors: okOrConnectivity(executorsResult),
        mcpServers: okOrConnectivity(mcpServersResult)
      });
    } catch (err) {
      if (isConnectivityError(err)) reloadOnRestore = true;
      else addToast('Failed to load tools data', 'error');
    } finally {
      loading = false;
    }
  }

  function classificationManageable(tool: ToolDefinitionSummary): boolean {
    return tool.source.type === 'local_mcp' || tool.source.type === 'intaris_mcp';
  }

  function setActionBusy(key: string, busy: boolean): void {
    if (busy) {
      actionBusyKeys = new Set([...actionBusyKeys, key]);
    } else {
      const next = new Set(actionBusyKeys);
      next.delete(key);
      actionBusyKeys = next;
    }
  }

  function isActionBusy(key: string): boolean {
    return actionBusyKeys.has(key);
  }

  function ensureOverrideEditor(tool: ToolDefinitionSummary): void {
    const key = getToolKey(tool);
    if (overrideEditors[key]) return;
    overrideEditors = {
      ...overrideEditors,
      [key]: {
        profile_group: tool.profile_group || 'development',
        capabilities: [...(tool.capabilities || ['read'])]
      }
    };
  }

  function overrideDraft(tool: ToolDefinitionSummary): { profile_group: string; capabilities: string[] } {
    const key = getToolKey(tool);
    return overrideEditors[key] ?? {
      profile_group: tool.profile_group || 'development',
      capabilities: [...(tool.capabilities || ['read'])]
    };
  }

  function toggleOverrideCapability(tool: ToolDefinitionSummary, capability: string): void {
    const key = getToolKey(tool);
    ensureOverrideEditor(tool);
    const current = overrideEditors[key];
    const nextCaps = current.capabilities.includes(capability)
      ? current.capabilities.filter((item) => item !== capability)
      : [...current.capabilities, capability].sort();
    overrideEditors = {
      ...overrideEditors,
      [key]: { ...current, capabilities: nextCaps }
    };
  }

  async function rerunToolClassification(tool: ToolDefinitionSummary): Promise<void> {
    if (!tool.tool_id) return;
    const busyKey = `rerun:${tool.tool_id}`;
    setActionBusy(busyKey, true);
    try {
      await api.tools.requeueClassification({ tool_id: tool.tool_id });
      addToast('Tool classification queued.', 'success');
      await loadData();
    } catch (err) {
      addToast(err instanceof Error ? err.message : 'Failed to queue classification', 'error');
    } finally {
      setActionBusy(busyKey, false);
    }
  }

  async function rerunAllPending(): Promise<void> {
    const busyKey = 'rerun:pending';
    setActionBusy(busyKey, true);
    try {
      const result = await api.tools.requeueClassification({ pending_only: true });
      addToast(`Queued ${result.updated} pending classifications.`, 'success');
      await loadData();
    } catch (err) {
      addToast(err instanceof Error ? err.message : 'Failed to queue pending classifications', 'error');
    } finally {
      setActionBusy(busyKey, false);
    }
  }

  async function saveToolOverride(tool: ToolDefinitionSummary): Promise<void> {
    if (!tool.tool_id) return;
    const key = getToolKey(tool);
    ensureOverrideEditor(tool);
    const draft = overrideEditors[key];
    const busyKey = `override:${tool.tool_id}`;
    setActionBusy(busyKey, true);
    try {
      await api.tools.overrideClassification({
        tool_id: tool.tool_id,
        profile_group: draft.profile_group,
        capabilities: draft.capabilities
      });
      addToast('Tool classification override saved.', 'success');
      await loadData();
    } catch (err) {
      addToast(err instanceof Error ? err.message : 'Failed to save classification override', 'error');
    } finally {
      setActionBusy(busyKey, false);
    }
  }

  async function resetToolOverride(tool: ToolDefinitionSummary): Promise<void> {
    if (!tool.tool_id) return;
    const busyKey = `reset:${tool.tool_id}`;
    setActionBusy(busyKey, true);
    try {
      await api.tools.resetClassificationOverride({ tool_id: tool.tool_id });
      addToast('Tool classification override reset.', 'success');
      await loadData();
    } catch (err) {
      addToast(err instanceof Error ? err.message : 'Failed to reset classification override', 'error');
    } finally {
      setActionBusy(busyKey, false);
    }
  }

  function getCategoryIcon(category: string) {
    switch (category) {
      case 'memory': return BrainCircuit;
      case 'filesystem': return FileText;
      case 'shell': return Terminal;
      case 'web': return Globe;
      case 'mcp': return Plug;
      case 'workflow': return ListChecks;
      case 'orchestration': return GitBranch;
      case 'system': return Server;
      default: return Wrench;
    }
  }

  function getCategoryLabel(category: string): string {
    switch (category) {
      case 'memory': return 'Memory';
      case 'filesystem': return 'Filesystem';
      case 'shell': return 'Shell';
      case 'web': return 'Web';
      case 'mcp': return 'MCP';
      case 'workflow': return 'Workflow';
      case 'orchestration': return 'Orchestration';
      case 'system': return 'System';
      default: return category.charAt(0).toUpperCase() + category.slice(1);
    }
  }

  function classificationPending(tool: ToolDefinitionSummary): boolean {
    return (tool.classification_status || 'ready') !== 'ready';
  }

  function toolAliases(tool: ToolDefinitionSummary): Array<Record<string, unknown>> {
    return Array.isArray(tool.aliases) ? tool.aliases : [];
  }

  function aliasName(alias: Record<string, unknown>): string {
    return typeof alias.name === 'string' ? alias.name : '';
  }

  function aliasSurface(alias: Record<string, unknown>): string {
    return typeof alias.surface === 'string' ? alias.surface : '';
  }

  function toolSurfaces(tool: ToolDefinitionSummary): Array<[string, string]> {
    const surfaces = tool.surfaces || {};
    return Object.entries(surfaces).filter((entry): entry is [string, string] => typeof entry[1] === 'string');
  }

  $: filteredBuiltinTools = filterTools(staticTools, { searchQuery: builtinSearch, categoryFilter: builtinCategoryFilter });
  $: groupedBuiltinTools = groupToolsByCategory(filteredBuiltinTools);
  $: builtinCategoryTypes = [...new Set(staticTools.map(t => t.category))];
  $: orderedBuiltinCategories = [
    ...CATEGORY_ORDER.filter((c) => builtinCategoryTypes.includes(c)),
    ...builtinCategoryTypes.filter((c) => !CATEGORY_ORDER.includes(c)).sort()
  ];

  $: filteredIntarisTools = filterMcpTools(intarisMcpTools, intarisSearch);
  $: intarisServerGroups = groupToolsByServer(filteredIntarisTools);

  $: filteredExecutorMcpTools = filterMcpTools(observedLocalMcpTools, executorMcpSearch);
  $: executorMcpServerGroups = groupToolsByServer(filteredExecutorMcpTools);
  $: degradedExecutorConfigs = degradedExecutors(executors);

  function toggleTool(key: string) {
    if (expandedTools.has(key)) {
      expandedTools.delete(key);
    } else {
      expandedTools.add(key);
    }
    expandedTools = expandedTools;
  }

  function openSkillSheet(skill?: Skill | null, mode: 'view' | 'edit' | 'create' = 'view') {
    selectedSkillId = skill?.skill_id ?? null;
    skillSheetMode = mode;
    skillSheetOpen = true;
    showImportForm = false;
  }

  function closeSkillSheet() {
    skillSheetOpen = false;
    skillSheetMode = 'view';
    selectedSkillId = null;
  }

  function openImportForm() {
    importMode = 'url';
    importForm = {
      url: '',
      content: '',
      contentFormat: '',
      packageName: '',
      packageB64: '',
      name: '',
      tags: '',
      autoLoad: false
    };
    showImportForm = true;
    skillSheetOpen = false;
  }

  async function loadPackageFile(event: Event) {
    const target = event.currentTarget as HTMLInputElement;
    const file = target.files?.[0];
    if (!file) return;
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = '';
    for (const byte of bytes) {
      binary += String.fromCharCode(byte);
    }
    importForm.packageB64 = btoa(binary);
    importForm.packageName = file.name;
  }

  async function importSkill() {
    const tags = importForm.tags.split(',').map(t => t.trim()).filter(Boolean);
    try {
      if (importMode === 'url' && !importForm.url.trim()) {
        addToast('URL is required', 'error');
        return;
      }
      if (importMode === 'content' && !importForm.content.trim()) {
        addToast('Content is required', 'error');
        return;
      }
      if (importMode === 'package' && !importForm.packageB64) {
        addToast('Package file is required', 'error');
        return;
      }
      await api.skills.import({
        url: importMode === 'url' ? importForm.url.trim() : undefined,
        content: importMode === 'content' ? importForm.content : undefined,
        content_b64: importMode === 'package' ? importForm.packageB64 : undefined,
        filename: importMode === 'package' ? importForm.packageName : undefined,
        format: importMode === 'content' ? (importForm.contentFormat || undefined) : (importMode === 'package' ? 'cognis_package' : undefined),
        name: importForm.name.trim() || undefined,
        tags: tags.length ? tags : undefined,
        attach_to_all_agents: importForm.autoLoad
      });
      addToast('Skill imported successfully', 'success');
      showImportForm = false;
      await loadData();
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed to import skill';
      addToast(msg, 'error');
    }
  }
</script>

<svelte:head>
  <title>{activeTab === 'hooks' ? 'Hooks · Tools' : 'Tools & Skills'} - Cognis</title>
</svelte:head>

<div class="max-w-6xl mx-auto px-4 py-6">
  <div class="flex items-center justify-between mb-6">
    <h1 class="text-2xl font-bold text-foreground">Tools & Skills</h1>
  </div>

  <nav aria-label="Tool registries" class="flex gap-1 mb-6 border-b border-control-border overflow-x-auto">
    <a href="/tools" aria-current={activeTab === 'builtin' ? 'page' : undefined} class="px-4 py-2 text-sm font-medium transition-colors whitespace-nowrap {activeTab === 'builtin' ? 'text-accent border-b-2 border-accent' : 'text-muted hover:text-foreground'}">
      Native Tools ({staticTools.length})
    </a>
    <a href="/tools?tab=intaris_mcp" aria-current={activeTab === 'intaris_mcp' ? 'page' : undefined} class="px-4 py-2 text-sm font-medium transition-colors whitespace-nowrap {activeTab === 'intaris_mcp' ? 'text-accent border-b-2 border-accent' : 'text-muted hover:text-foreground'}">
      Intaris MCP ({intarisMcpTools.length})
    </a>
    <a href="/tools?tab=executor_mcp" aria-current={activeTab === 'executor_mcp' ? 'page' : undefined} class="px-4 py-2 text-sm font-medium transition-colors whitespace-nowrap {activeTab === 'executor_mcp' ? 'text-accent border-b-2 border-accent' : 'text-muted hover:text-foreground'}">
      Executor MCP ({observedLocalMcpTools.length})
    </a>
    <a href="/tools?tab=skills" aria-current={activeTab === 'skills' ? 'page' : undefined} class="px-4 py-2 text-sm font-medium transition-colors whitespace-nowrap {activeTab === 'skills' ? 'text-accent border-b-2 border-accent' : 'text-muted hover:text-foreground'}">
      Skills ({skills.length})
    </a>
    <a href="/tools?tab=hooks" aria-current={activeTab === 'hooks' ? 'page' : undefined} class="px-4 py-2 text-sm font-medium transition-colors whitespace-nowrap {activeTab === 'hooks' ? 'text-accent border-b-2 border-accent' : 'text-muted hover:text-foreground'}">Hooks</a>
  </nav>

  {#if activeTab === 'hooks'}
    <HookRegistry />
  {:else if loading}
    <div class="text-muted text-center py-12">Loading...</div>

  {:else if activeTab === 'builtin'}
    <div class="space-y-4">
      {#if registryWarnings.some(w => w.includes('Static'))}
        <div class="rounded-lg border border-accent/30 bg-accent-subtle px-4 py-2 text-sm text-accent">Native tool registry failed to load.</div>
      {/if}

      <div class="flex gap-3 items-center flex-wrap">
        <div class="relative flex-1 max-w-md">
          <Search class="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-quiet" />
          <input use:findTarget type="text" placeholder="Search tools..." bind:value={builtinSearch} class="w-full pl-10 pr-4 py-2 bg-raised border border-control-border rounded-lg text-sm text-foreground placeholder-quiet focus:outline-none focus:border-accent" />
        </div>
        <select bind:value={builtinCategoryFilter} class="px-3 py-2 bg-raised border border-control-border rounded-lg text-sm text-foreground focus:outline-none focus:border-accent">
          <option value="all">All categories</option>
          {#each orderedBuiltinCategories as cat}
            <option value={cat}>{getCategoryLabel(cat)}</option>
          {/each}
        </select>
        <span class="text-sm text-quiet">{filteredBuiltinTools.length} tools</span>
        <Button size="sm" variant="secondary" disabled={isActionBusy('rerun:pending')} onclick={() => void rerunAllPending()}>
          <RotateCcw class="w-4 h-4 mr-1" /> Re-run all pending
        </Button>
      </div>

      {#each groupedBuiltinTools as group}
        <div class="bg-raised/50 border border-control-border rounded-lg overflow-hidden">
          <button class="w-full px-4 py-3 bg-raised border-b border-control-border flex items-center gap-2 text-left hover:bg-inset transition-colors" onclick={() => toggleGroup(group.category)}>
            {#if expandedGroups.has(group.category)}
              <ChevronDown class="w-4 h-4 text-quiet shrink-0" />
            {:else}
              <ChevronRight class="w-4 h-4 text-quiet shrink-0" />
            {/if}
            <svelte:component this={getCategoryIcon(group.category)} class="w-4 h-4 text-muted" />
            <span class="text-sm font-medium text-foreground">{getCategoryLabel(group.category)}</span>
            <Badge>{group.tools.length}</Badge>
            <span class="text-xs text-quiet ml-auto">{formatSourceSummary(group.sourceTypes)}</span>
          </button>
          {#if expandedGroups.has(group.category)}
            <div class="divide-y divide-control-border/50">
              {#each group.tools as tool}
                {@const toolKey = getToolKey(tool)}
                {@render toolRow(tool, toolKey)}
              {/each}
            </div>
          {/if}
        </div>
      {/each}

      {#if filteredBuiltinTools.length === 0}
        <div class="text-center py-12 text-quiet">No tools match your search.</div>
      {/if}
    </div>

  {:else if activeTab === 'intaris_mcp'}
    <div class="space-y-4">
      {#if registryWarnings.some(w => w.includes('Intaris'))}
        <div class="rounded-lg border border-accent/30 bg-accent-subtle px-4 py-2 text-sm text-accent">Intaris MCP tools are unavailable right now.</div>
      {/if}

      <div class="flex gap-3 items-center flex-wrap">
        <div class="relative flex-1 max-w-md">
          <Search class="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-quiet" />
          <input use:findTarget type="text" placeholder="Search Intaris MCP tools..." bind:value={intarisSearch} class="w-full pl-10 pr-4 py-2 bg-raised border border-control-border rounded-lg text-sm text-foreground placeholder-quiet focus:outline-none focus:border-accent" />
        </div>
        <span class="text-sm text-quiet">{filteredIntarisTools.length} tools</span>
        <Button size="sm" variant="secondary" disabled={isActionBusy('rerun:pending')} onclick={() => void rerunAllPending()}>
          <RotateCcw class="w-4 h-4 mr-1" /> Re-run all pending
        </Button>
        <div class="ml-auto">
          {#if intarisUrl}
            <a href={intarisUrl} target="_blank" rel="noopener noreferrer" class="inline-flex items-center gap-1.5 px-3 py-1.5 text-sm text-accent hover:text-accent-hover border border-control-border rounded-lg hover:border-control-border transition-colors">
              <ExternalLink class="w-3.5 h-3.5" />
              Configure in Intaris
            </a>
          {/if}
        </div>
      </div>

      {#if intarisServerGroups.length === 0 && !intarisSearch}
        <div class="text-center py-12 text-quiet">
          <Plug class="w-8 h-8 mx-auto mb-2 opacity-50" />
          <p>No Intaris MCP servers configured.</p>
          {#if intarisUrl}
            <p class="text-sm mt-1">Configure MCP servers in the <a href={intarisUrl} target="_blank" rel="noopener noreferrer" class="text-accent hover:text-accent-hover">Intaris web UI</a>.</p>
          {/if}
        </div>
      {:else}
        {#each intarisServerGroups as serverGroup}
          {@const groupKey = `intaris:${serverGroup.serverName}`}
          <div class="bg-raised/50 border border-control-border rounded-lg overflow-hidden">
            <button class="w-full px-4 py-3 bg-raised border-b border-control-border flex items-center gap-2 text-left hover:bg-inset transition-colors" onclick={() => toggleGroup(groupKey)}>
              {#if expandedGroups.has(groupKey)}
                <ChevronDown class="w-4 h-4 text-quiet shrink-0" />
              {:else}
                <ChevronRight class="w-4 h-4 text-quiet shrink-0" />
              {/if}
              <Plug class="w-4 h-4 text-muted" />
              <span class="text-sm font-medium text-foreground">{serverGroup.serverName}</span>
              <Badge>{serverGroup.tools.length}</Badge>
              <span class="text-xs text-quiet ml-auto">Intaris MCP</span>
            </button>
            {#if expandedGroups.has(groupKey)}
              <div class="divide-y divide-control-border/50">
                {#each serverGroup.tools as tool}
                  {@const toolKey = getToolKey(tool)}
                  {@render mcpToolRow(tool, toolKey)}
                {/each}
              </div>
            {/if}
          </div>
        {/each}
        {#if filteredIntarisTools.length === 0 && intarisSearch}
          <div class="text-center py-12 text-quiet">No Intaris MCP tools match your search.</div>
        {/if}
      {/if}
    </div>

  {:else if activeTab === 'executor_mcp'}
    <div class="space-y-4">
      {#if registryWarnings.some(w => w.includes('local MCP') || w.includes('MCP servers'))}
        {#each registryWarnings.filter(w => w.includes('local MCP') || w.includes('MCP servers')) as warning}
          <div class="rounded-lg border border-accent/30 bg-accent-subtle px-4 py-2 text-sm text-accent">{warning}</div>
        {/each}
      {/if}
      {#if degradedExecutorConfigs.length > 0}
        <div class="space-y-2 rounded-lg border border-accent/30 bg-accent-subtle px-4 py-3 text-sm text-accent">
          <div class="font-medium">{degradedExecutorConfigs.length} degraded executor(s) may affect executor-hosted tools or capabilities.</div>
          {#each degradedExecutorConfigs as exec}
            <div class="text-xs text-accent/90">
              <span class="font-medium">{exec.name}</span>
              {#if executorRuntimeSummary(exec)}
                <span> — {executorRuntimeSummary(exec)}</span>
              {/if}
              {#if executorDegradedDetails(exec).length > 0}
                <ul class="mt-1 list-disc pl-5">
                  {#each executorDegradedDetails(exec) as detail}
                    <li>{detail}</li>
                  {/each}
                </ul>
              {/if}
            </div>
          {/each}
        </div>
      {/if}

      <div class="flex gap-3 items-center flex-wrap">
        <div class="relative flex-1 max-w-md">
          <Search class="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-quiet" />
          <input use:findTarget type="text" placeholder="Search executor MCP tools..." bind:value={executorMcpSearch} class="w-full pl-10 pr-4 py-2 bg-raised border border-control-border rounded-lg text-sm text-foreground placeholder-quiet focus:outline-none focus:border-accent" />
        </div>
        <span class="text-sm text-quiet">{filteredExecutorMcpTools.length} tools</span>
        <Button size="sm" variant="secondary" disabled={isActionBusy('rerun:pending')} onclick={() => void rerunAllPending()}>
          <RotateCcw class="w-4 h-4 mr-1" /> Re-run all pending
        </Button>
        <div class="ml-auto">
          <a href="/settings#tools" class="inline-flex items-center gap-1.5 px-3 py-1.5 text-sm text-accent hover:text-accent-hover border border-control-border rounded-lg hover:border-control-border transition-colors">
            <Settings class="w-3.5 h-3.5" />
            Configure MCP Servers
          </a>
        </div>
      </div>

      {#if executorMcpServerGroups.length > 0}
        {#each executorMcpServerGroups as serverGroup}
          {@const groupKey = `executor:${serverGroup.serverName}`}
          <div class="bg-raised/50 border border-control-border rounded-lg overflow-hidden">
            <button class="w-full px-4 py-3 bg-raised border-b border-control-border flex items-center gap-2 text-left hover:bg-inset transition-colors" onclick={() => toggleGroup(groupKey)}>
              {#if expandedGroups.has(groupKey)}
                <ChevronDown class="w-4 h-4 text-quiet shrink-0" />
              {:else}
                <ChevronRight class="w-4 h-4 text-quiet shrink-0" />
              {/if}
              <Plug class="w-4 h-4 text-muted" />
              <span class="text-sm font-medium text-foreground">{serverGroup.serverName}</span>
              <Badge>{serverGroup.tools.length}</Badge>
              <Badge class="border-accent/30 bg-accent-subtle text-accent">cached</Badge>
              <span class="text-xs text-quiet ml-auto">Executor MCP</span>
            </button>
            {#if expandedGroups.has(groupKey)}
              <div class="divide-y divide-control-border/50">
                {#each serverGroup.tools as tool}
                  {@const toolKey = getToolKey(tool)}
                  {@render mcpToolRow(tool, toolKey)}
                {/each}
              </div>
            {/if}
          </div>
        {/each}
      {/if}

      {#if filteredExecutorMcpTools.length === 0 && executorMcpSearch}
        <div class="text-center py-12 text-quiet">No executor MCP tools match your search.</div>
      {/if}

      {#if mcpServerConfigs.length > 0}
        <div class="space-y-3 {executorMcpServerGroups.length > 0 ? 'mt-6 pt-6 border-t border-control-border' : ''}">
          <div>
            <h2 class="text-lg font-medium text-foreground">Configured MCP Servers</h2>
            <p class="text-sm text-muted">Server definitions managed in Settings. Tools above are cached from executor inventory.</p>
          </div>
          <div class="grid gap-3 md:grid-cols-2">
            {#each mcpServerConfigs as server}
              <div class="rounded-lg border border-control-border bg-raised/50 p-4 space-y-2">
                <div class="flex items-center gap-2">
                  <span class="font-medium text-foreground">{server.name}</span>
                  <Badge>{server.transport}</Badge>
                  <Badge class={server.status === 'active' ? 'border-success-border bg-success-subtle text-success' : 'border-control-border bg-raised text-muted'}>{server.status}</Badge>
                </div>
                {#if server.description}
                  <p class="text-sm text-muted">{server.description}</p>
                {/if}
                <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-quiet">
                  {#if server.command}
                    <span>Command: <span class="font-mono text-muted">{formatMcpCommand(server.command, server.args)}</span></span>
                  {/if}
                  {#if server.url}
                    <span>URL: <span class="text-muted">{server.url}</span></span>
                  {/if}
                  <span>Timeout: <span class="text-muted">{server.timeout_seconds}s</span></span>
                </div>
              </div>
            {/each}
          </div>
        </div>
      {:else if executorMcpServerGroups.length === 0 && !executorMcpSearch}
        <div class="text-center py-12 text-quiet">
          <Plug class="w-8 h-8 mx-auto mb-2 opacity-50" />
          <p>No MCP servers configured.</p>
          <p class="text-sm mt-1">Add MCP servers in <a href="/settings#tools" class="text-accent hover:text-accent-hover">Settings</a> and assign them to executors.</p>
        </div>
      {/if}
    </div>

  {:else}
    <div class="space-y-4">
      <div class="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
        <p class="text-sm text-muted">Skills are versioned instruction, tool, and asset bundles stored in Cognis and staged to executors only when needed.</p>
        <div class="flex flex-wrap gap-2">
          <Button variant="ghost" size="sm" onclick={openImportForm}><Import class="w-4 h-4 mr-1" /> Import</Button>
          <Button variant="primary" size="sm" onclick={() => openSkillSheet(null, 'create')}><Plus class="w-4 h-4 mr-1" /> New Skill</Button>
        </div>
      </div>

      <div class="flex gap-3 items-center flex-wrap">
        <div class="relative flex-1 max-w-md">
          <Search class="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-quiet" />
          <input use:findTarget type="text" placeholder="Search skills..." bind:value={skillsSearch} class="w-full pl-10 pr-4 py-2 bg-raised border border-control-border rounded-lg text-sm text-foreground placeholder-quiet focus:outline-none focus:border-accent" />
        </div>
        <span class="text-sm text-quiet">{filteredSkills.length} skills</span>
      </div>

      {#if showImportForm}
        <BlockingDialog label="Import skill" panelClass="max-w-2xl" bodyClass="space-y-4" onClose={() => showImportForm = false}
          backdropDismissible={!importForm.url && !importForm.content && !importForm.packageB64 && !importForm.name && !importForm.tags}>
          <h3 class="text-lg font-semibold text-strong">Import skill</h3>
          <div class="flex flex-wrap gap-2">
            <Button size="sm" variant={importMode === 'url' ? 'primary' : 'secondary'} onclick={() => importMode = 'url'}>URL</Button>
            <Button size="sm" variant={importMode === 'content' ? 'primary' : 'secondary'} onclick={() => importMode = 'content'}>Paste content</Button>
            <Button size="sm" variant={importMode === 'package' ? 'primary' : 'secondary'} onclick={() => importMode = 'package'}>Package</Button>
          </div>
          {#if importMode === 'url'}
            <p class="text-sm text-muted">Import a SKILL.md file or GitHub skill URL. Cognis will best-effort parse upstream/community formats.</p>
            <label class="block text-sm text-muted space-y-1"><span>URL</span><input type="url" bind:value={importForm.url} class="w-full px-3 py-2 bg-surface border border-control-border rounded-lg text-sm text-foreground focus:outline-none focus:border-accent" placeholder="https://github.com/user/repo/blob/main/skills/my-skill/SKILL.md" /></label>
          {:else if importMode === 'content'}
            <p class="text-sm text-muted">Paste SKILL.md or Cognis YAML content directly.</p>
            <label class="block text-sm text-muted space-y-1">
              <span>Format (optional)</span>
              <select bind:value={importForm.contentFormat} class="w-full px-3 py-2 bg-surface border border-control-border rounded-lg text-sm text-foreground focus:outline-none focus:border-accent">
                <option value="">Auto-detect</option>
                <option value="skill_md">SKILL.md</option>
                <option value="cognis_yaml">Cognis YAML</option>
              </select>
            </label>
            <label class="block text-sm text-muted space-y-1"><span>Content</span><textarea bind:value={importForm.content} rows="12" class="w-full px-3 py-2 bg-surface border border-control-border rounded-lg text-sm text-foreground font-mono focus:outline-none focus:border-accent" placeholder="---&#10;name: my-skill&#10;---&#10;&#10;Instructions..."></textarea></label>
          {:else}
            <p class="text-sm text-muted">Upload a full Cognis package to import instructions together with assets.</p>
            <label class="block text-sm text-muted space-y-1"><span>Package file</span><input type="file" accept=".zip,application/zip" onchange={loadPackageFile} class="w-full px-3 py-2 bg-surface border border-control-border rounded-lg text-sm text-foreground focus:outline-none focus:border-accent" /></label>
            {#if importForm.packageName}
              <p class="text-xs text-quiet">Loaded {importForm.packageName}</p>
            {/if}
          {/if}
          <div class="grid gap-4 md:grid-cols-2">
            <label class="block text-sm text-muted space-y-1"><span>Name override (optional)</span><input type="text" bind:value={importForm.name} class="w-full px-3 py-2 bg-surface border border-control-border rounded-lg text-sm text-foreground focus:outline-none focus:border-accent" placeholder="Leave empty to use imported name" /></label>
            <label class="block text-sm text-muted space-y-1"><span>Tags (comma-separated)</span><input type="text" bind:value={importForm.tags} class="w-full px-3 py-2 bg-surface border border-control-border rounded-lg text-sm text-foreground focus:outline-none focus:border-accent" placeholder="e.g. imported, claude" /></label>
          </div>
          <label class="flex items-center gap-2 text-sm text-muted"><input type="checkbox" bind:checked={importForm.autoLoad} class="rounded border-control-border" /> Attach to all agents</label>
          <div class="flex gap-2 justify-end">
            <Button variant="secondary" size="sm" onclick={() => showImportForm = false}>Cancel</Button>
            <Button variant="primary" size="sm" onclick={importSkill}>Import</Button>
          </div>
        </BlockingDialog>
      {/if}

      {#if filteredSkills.length === 0}
        <div class="text-center py-12 text-quiet">
          <BookOpen class="w-8 h-8 mx-auto mb-2 opacity-50" />
          <p>{skillsSearch ? 'No skills match your search.' : 'No skills defined yet.'}</p>
          <p class="text-sm mt-1">{skillsSearch ? 'Try a different search term.' : 'Create a skill to bundle instructions and tools for your agents.'}</p>
        </div>
      {:else}
        <div class="space-y-2">
          {#each filteredSkills as skill}
            <RegistryCard onclick={() => openSkillSheet(skill, 'view')}>
              <div class="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
                <div class="flex-1 min-w-0">
                  <div class="flex flex-wrap items-center gap-2">
                    <BookOpen class="w-4 h-4 text-muted" />
                    <span class="font-medium text-foreground">{skill.name}</span>
                    <Badge>{skill.source}</Badge>
                    {#if skill.is_system}<Badge class="border-accent/30 bg-accent-subtle text-accent">system</Badge>{/if}
                    {#if skill.attach_to_all_agents ?? skill.auto_load}<Badge class="border-accent/30 bg-accent-subtle text-accent">attached to all agents</Badge>{/if}
                    {#if skill.current_version?.steps && skill.current_version.steps.length > 0}<Badge class="border-success-border bg-success-subtle text-success">workflow</Badge>{/if}
                    {#if skill.current_version?.decomposition_stale}<Badge class="border-accent/30 bg-accent-subtle text-accent">stale</Badge>{/if}
                  </div>
                  {#if skill.description}<p class="mt-1 text-sm text-muted">{skill.description}</p>{/if}
                  {#if skill.tags && skill.tags.length > 0}<div class="mt-2 flex flex-wrap gap-1">{#each skill.tags as tag}<Badge>{tag}</Badge>{/each}</div>{/if}
                </div>
                <div class="text-xs text-quiet">Open details</div>
              </div>
              {#if skill.current_version}
                <div class="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-quiet">
                  <span>Version: <span class="text-muted">v{skill.current_version.version_number}</span></span>
                  <span>Hash: <span class="font-mono text-muted">{skill.current_version.content_hash.slice(0, 8)}</span></span>
                  {#if skill.current_version.tools && skill.current_version.tools.length > 0}<span>Tools: <span class="text-muted">{skill.current_version.tools.length}</span></span>{/if}
                  {#if skill.current_version.steps && skill.current_version.steps.length > 0}<span>Workflow steps: <span class="text-muted">{skill.current_version.steps.length}</span></span>{/if}
                  {#if skill.current_version.asset_manifest && skill.current_version.asset_manifest.length > 0}<span>Assets: <span class="text-muted">{skill.current_version.asset_manifest.length}</span></span>{/if}
                  {#if skill.current_version.secret_placeholders && skill.current_version.secret_placeholders.length > 0}<span>Secrets: <span class="text-muted">{skill.current_version.secret_placeholders.length}</span></span>{/if}
                </div>
              {/if}
            </RegistryCard>
          {/each}
        </div>
      {/if}

      <SkillDetailSheet
        open={skillSheetOpen}
        skill={selectedSkill}
        mode={skillSheetMode}
        availableTools={skillBindableTools}
        onClose={closeSkillSheet}
        allowManage={true}
        onSaved={async (savedSkill) => {
          await loadData();
          selectedSkillId = savedSkill.skill_id;
          skillSheetMode = 'view';
          skillSheetOpen = true;
        }}
        onDeleted={async () => {
          await loadData();
          closeSkillSheet();
        }}
      />
    </div>
  {/if}
</div>

{#snippet toolRow(tool: ToolDefinitionSummary, toolKey: string)}
  <div class="px-4 py-3">
    <button class="w-full flex items-center gap-3 text-left" onclick={() => toggleTool(toolKey)}>
      {#if expandedTools.has(toolKey)}<ChevronDown class="w-4 h-4 text-quiet shrink-0" />{:else}<ChevronRight class="w-4 h-4 text-quiet shrink-0" />{/if}
      <span class="font-mono text-sm text-foreground">{tool.name}</span>
      <Badge class={getSourceType(tool) === 'executor' ? 'border-success-border bg-success-subtle text-success' : 'border-accent/30 bg-accent-subtle text-accent'}>
        {getSourceLabel(getSourceType(tool))}
      </Badge>
      {#if tool.configurable === false}
        <Badge class="border-purple-border bg-purple-subtle text-purple-tone">core</Badge>
      {/if}
      {#if toolAliases(tool).length > 0}
        <Badge class="border-control-border bg-raised text-secondary">aliases: {toolAliases(tool).length}</Badge>
      {/if}
      <span class="text-sm text-muted truncate flex-1">{tool.description}</span>
      <div class="flex items-center gap-2 shrink-0">
        {#if tool.read_only}<Badge>read-only</Badge>{/if}
        {#if classificationPending(tool)}
          <span class="inline-flex items-center gap-1 text-xs text-accent" title="Classification is being refined in the background.">
            <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
            <span>classification pending</span>
          </span>
        {/if}
        {#if tool.non_bypassable}<span title="Non-bypassable (always evaluated by guardrails)"><ShieldCheck class="w-4 h-4 text-accent" /></span>{/if}
      </div>
    </button>
    {#if expandedTools.has(toolKey)}
      {@render toolDetail(tool)}
    {/if}
  </div>
{/snippet}

{#snippet mcpToolRow(tool: ToolDefinitionSummary, toolKey: string)}
  <div class="px-4 py-3">
    <button class="w-full flex items-center gap-3 text-left" onclick={() => toggleTool(toolKey)}>
      {#if expandedTools.has(toolKey)}<ChevronDown class="w-4 h-4 text-quiet shrink-0" />{:else}<ChevronRight class="w-4 h-4 text-quiet shrink-0" />{/if}
      <span class="font-mono text-sm text-foreground">{tool.source.raw_tool_name || tool.name}</span>
      <span class="text-sm text-muted truncate flex-1">{tool.description}</span>
      <div class="flex items-center gap-2 shrink-0">
        {#if tool.read_only}<Badge>read-only</Badge>{/if}
        {#if classificationPending(tool)}
          <span class="inline-flex items-center gap-1 text-xs text-accent" title="Classification is being refined in the background.">
            <LoaderCircle class="h-3.5 w-3.5 animate-spin" />
            <span>classification pending</span>
          </span>
        {/if}
        {#if tool.non_bypassable}<span title="Non-bypassable"><ShieldCheck class="w-4 h-4 text-accent" /></span>{/if}
      </div>
    </button>
    {#if expandedTools.has(toolKey)}
      {@render toolDetail(tool)}
    {/if}
  </div>
{/snippet}

{#snippet toolDetail(tool: ToolDefinitionSummary)}
  <div class="mt-2 ml-11 p-3 bg-surface/50 rounded-lg text-sm space-y-3">
    <p class="text-secondary">{tool.description}</p>
    <div class="flex flex-wrap items-center gap-2">
      <Badge>{tool.profile_group || 'development'}</Badge>
      {#each tool.capabilities || [] as capability}
        <Badge class="border-accent/30 bg-accent-subtle text-accent">{capability}</Badge>
      {/each}
      <Badge class="border-control-border bg-raised text-secondary">{tool.classification_source || 'heuristic'}</Badge>
      {#if tool.configurable === false}
        <Badge class="border-purple-border bg-purple-subtle text-purple-tone">core / not assignable</Badge>
      {/if}
      {#if tool.classification_confidence != null}
        <Badge class="border-control-border bg-raised text-secondary">{Math.round(tool.classification_confidence * 100)}%</Badge>
      {/if}
      {#if classificationPending(tool)}
        <Badge class="border-accent/30 bg-accent-subtle text-accent">pending refinement</Badge>
      {/if}
    </div>
    {#if toolAliases(tool).length > 0 || toolSurfaces(tool).length > 0}
      <div class="rounded-lg border border-separator bg-canvas/40 p-3">
        <span class="text-quiet text-xs uppercase tracking-wider">Names and aliases</span>
        <div class="mt-2 flex flex-wrap gap-2 text-xs">
          <span class="rounded bg-raised px-2 py-1 font-mono text-foreground">canonical: {tool.canonical_name || tool.name}</span>
          {#if tool.primary_name}
            <span class="rounded bg-raised px-2 py-1 font-mono text-secondary">primary: {tool.primary_name}</span>
          {/if}
          {#each toolAliases(tool) as alias}
            {@const name = aliasName(alias)}
            {@const surface = aliasSurface(alias)}
            {#if name}
              <span class="rounded border border-accent/30 bg-accent-subtle px-2 py-1 font-mono text-accent">
                alias: {name}{#if surface}<span class="ml-1 font-sans text-accent/80">({surface})</span>{/if}
              </span>
            {/if}
          {/each}
        </div>
        {#if toolSurfaces(tool).length > 0}
          <div class="mt-2 flex flex-wrap gap-2 text-xs">
            {#each toolSurfaces(tool) as [surface, name]}
              <span class="rounded border border-control-border bg-surface px-2 py-1 text-secondary">
                <span class="text-quiet">{surface}:</span> <span class="font-mono">{name}</span>
              </span>
            {/each}
          </div>
        {/if}
      </div>
    {/if}
    {#if tool.parameters?.properties && Object.keys(tool.parameters.properties).length > 0}
      <div>
        <span class="text-quiet text-xs uppercase tracking-wider">Parameters</span>
        <!-- Mobile: stacked card per parameter. Desktop: 3-column table. -->
        <div class="mt-1.5 md:hidden space-y-2">
          {#each Object.entries(tool.parameters.properties) as [paramName, param]}
            {@const isRequired = (tool.parameters.required || []).includes(paramName)}
            <div class="rounded-lg border border-control-border/50 bg-surface/60 p-3">
              <div class="flex items-start justify-between gap-3">
                <span class="font-mono text-sm text-foreground break-all">{paramName}{#if isRequired}<span class="text-danger ml-0.5">*</span>{/if}</span>
                <span class="shrink-0 font-mono text-xs text-muted">{param.type || 'any'}</span>
              </div>
              {#if param.enum}
                <p class="mt-1 text-xs text-quiet">({param.enum.join(' | ')})</p>
              {/if}
              {#if param.description}
                <p class="mt-2 text-xs text-muted">{param.description}</p>
              {/if}
            </div>
          {/each}
        </div>
        <div class="mt-1.5 hidden rounded-lg border border-control-border/50 md:block overflow-x-auto">
          <table class="w-full text-sm">
            <thead><tr class="bg-raised/50"><th class="text-left px-3 py-1.5 text-muted font-medium">Name</th><th class="text-left px-3 py-1.5 text-muted font-medium">Type</th><th class="text-left px-3 py-1.5 text-muted font-medium">Description</th></tr></thead>
            <tbody class="divide-y divide-control-border/30">
              {#each Object.entries(tool.parameters.properties) as [paramName, param]}
                {@const isRequired = (tool.parameters.required || []).includes(paramName)}
                <tr>
                  <td class="px-3 py-1.5"><span class="font-mono text-foreground">{paramName}</span>{#if isRequired}<span class="text-danger ml-0.5">*</span>{/if}</td>
                  <td class="px-3 py-1.5 text-muted font-mono">{param.type || 'any'}{#if param.enum}<span class="text-quiet"> ({param.enum.join(' | ')})</span>{/if}</td>
                  <td class="px-3 py-1.5 text-muted">{param.description || ''}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </div>
    {/if}
    {#if getSourceType(tool) === 'executor' && executors.length > 0}
      <div class="flex flex-wrap gap-1.5 items-center">
        <span class="text-xs text-quiet">Enabled on:</span>
        {#each executors as exec}
          {@const enabledByGroup = (exec.enabled_tool_groups || []).includes(tool.category)}
          {@const enabledByName = (exec.enabled_tools || []).includes(tool.name) || (exec.enabled_tools || []).includes('*')}
          {#if enabledByGroup || enabledByName}
            <span class="px-2 py-0.5 bg-success-subtle border border-success-border text-success text-xs rounded">{exec.name}</span>
          {:else}
            <span class="px-2 py-0.5 bg-raised border border-control-border text-quiet text-xs rounded line-through">{exec.name}</span>
          {/if}
        {/each}
      </div>
    {/if}
    <div class="flex flex-wrap gap-x-6 gap-y-1 text-xs text-quiet">
      <span>Source: <span class="text-muted">{getSourceLabel(getSourceType(tool))}</span></span>
      <span>Group: <span class="text-muted">{tool.profile_group || 'development'}</span></span>
      <span>Timeout: <span class="text-muted">{tool.timeout_seconds}s</span></span>
      <span>Classification: <span class="text-muted">{tool.classification_status || 'ready'}</span></span>
      <span>Raw category: <span class="text-muted">{tool.category}</span></span>
      {#if tool.source.server_name}<span>Server: <span class="text-muted">{tool.source.server_name}</span></span>{/if}
      {#if !tool.read_only}<span>Non-bypassable: <span class="text-muted">{tool.non_bypassable ? 'Yes' : 'No'}</span></span>{/if}
    </div>
    {#if classificationManageable(tool)}
      {@const overrideKey = getToolKey(tool)}
      {@const draft = overrideDraft(tool)}
      <div class="space-y-3 rounded-lg border border-control-border/50 bg-canvas/60 p-3">
        <div class="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="secondary" disabled={isActionBusy('rerun:' + tool.tool_id)} onclick={() => void rerunToolClassification(tool)}>
            <RotateCcw class="w-4 h-4 mr-1" /> Re-run classification
          </Button>
          {#if tool.classification_source === 'override'}
            <Button size="sm" variant="ghost" disabled={isActionBusy('reset:' + tool.tool_id)} onclick={() => void resetToolOverride(tool)}>
              Reset override
            </Button>
          {/if}
        </div>
        <div class="grid gap-3 md:grid-cols-2">
          <label class="space-y-1 text-xs text-muted">
            <span>Override group</span>
            <select
              class="w-full rounded-lg border border-control-border bg-surface px-3 py-2 text-sm text-foreground"
              value={draft.profile_group}
              onchange={(event) => {
                ensureOverrideEditor(tool);
                overrideEditors = {
                  ...overrideEditors,
                  [overrideKey]: { ...draft, profile_group: (event.currentTarget as HTMLSelectElement).value }
                };
              }}
            >
              {#each STEP_PROFILE_GROUPS.filter((group) => group !== 'memory' && group !== 'system') as group}
                <option value={group}>{group}</option>
              {/each}
            </select>
          </label>
          <div class="space-y-1 text-xs text-muted">
            <span>Override capabilities</span>
            <div class="flex flex-wrap gap-3 rounded-lg border border-control-border bg-surface px-3 py-2 text-sm text-foreground">
              {#each STEP_PROFILE_CAPABILITIES as capability}
                <label class="inline-flex items-center gap-2">
                  <input type="checkbox" checked={draft.capabilities.includes(capability)} onchange={() => toggleOverrideCapability(tool, capability)} />
                  <span>{capability}</span>
                </label>
              {/each}
            </div>
          </div>
        </div>
        <div>
          <Button size="sm" variant="primary" disabled={isActionBusy('override:' + tool.tool_id)} onclick={() => void saveToolOverride(tool)}>Save override</Button>
        </div>
      </div>
    {/if}
  </div>
{/snippet}
