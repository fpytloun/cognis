<script lang="ts">
  import { untrack } from 'svelte';
  import ArrowDown from 'lucide-svelte/icons/arrow-down';
  import ArrowUp from 'lucide-svelte/icons/arrow-up';
  import Lock from 'lucide-svelte/icons/lock';
  import Plus from 'lucide-svelte/icons/plus';
  import Badge from '$lib/components/ui/Badge.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import SegmentedControl from '$lib/components/ui/SegmentedControl.svelte';
  import Sheet from '$lib/components/ui/Sheet.svelte';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import RuleEditor from './RuleEditor.svelte';
  import RulePreview from './RulePreview.svelte';
  import RuleRuns from './RuleRuns.svelte';
  import { api } from '$lib/api/client';
  import { confirmAction } from '$lib/stores/confirm';
  import { addToast } from '$lib/stores/toasts';
  import {
    MODE_LABELS, actionEffect, activationGate, describeRule, formatWhen, monitorSummary, ruleErrorMessage, ruleStatus, runSummary,
    type LifecycleRule, type LifecycleRulePreview, type RuleLevel, type RuleState,
  } from '$lib/library-rules';

  /**
   * Library → Lifecycle rules. Mine lists every rule that can act on the person's content in the
   * order they apply; Instance (admins) edits the instance rules. The scope lives in the URL.
   */
  let { scope = 'user', isAdmin = false, readOnly = false, onScope }: {
    scope?: RuleLevel;
    isAdmin?: boolean;
    readOnly?: boolean;
    onScope: (scope: RuleLevel) => void;
  } = $props();

  let rules = $state<LifecycleRule[]>([]);
  let applicable = $state<LifecycleRule[]>([]);
  let switches = $state<Record<string, unknown> | null>(null);
  let loading = $state(true);
  let error = $state('');
  let editing = $state<LifecycleRule | null>(null);
  let editorLevel = $state<RuleLevel>('user');
  let editorOpen = $state(false);
  let detail = $state<LifecycleRule | null>(null);
  let detailTab = $state<'runs' | 'preview'>('runs');
  let preview = $state<LifecycleRulePreview | null>(null);
  let previewError = $state('');
  let busy = $state('');
  // Newest list and detail-preview requests; answers to older ones are dropped.
  let loadRequest = 0;
  let previewRequest = 0;

  const instance = $derived(scope === 'instance');
  const enforced = $derived(rules.filter((rule) => rule.mode === 'enforced'));
  const defaults = $derived(rules.filter((rule) => rule.mode !== 'enforced'));
  const appliedEnforced = $derived(applicable.filter((rule) => rule.mode === 'enforced'));
  const appliedDefault = $derived(applicable.filter((rule) => rule.mode !== 'enforced'));
  const canEdit = $derived(!readOnly && (!instance || isAdmin));
  // Run history of an instance rule is for admins; a person sees their own rules' runs.
  const detailRuns = $derived(!!detail && (detail.editable || (detail.level === 'instance' && isAdmin)));

  async function load(): Promise<void> {
    const request = ++loadRequest;
    const forInstance = instance;
    loading = true;
    error = '';
    try {
      const [own, applied] = forInstance
        ? [await api.library.rules.list('instance'), []]
        : await Promise.all([api.library.rules.list('user'), api.library.rules.list('applicable')]);
      if (request !== loadRequest) return;
      rules = own;
      applicable = applied;
    } catch (failure) {
      if (request === loadRequest) error = ruleErrorMessage(failure);
    } finally {
      if (request === loadRequest) loading = false;
    }
  }
  async function loadSwitches(): Promise<void> {
    try {
      const content = (await api.settings.list()).find((category) => category.category === 'content');
      switches = Object.fromEntries((content?.items ?? []).map((item) => [item.key, item.value]));
    } catch {
      switches = {};
    }
  }
  $effect(() => {
    const current = scope;
    untrack(() => {
      // Rows of the previous scope never show (or act) under this one.
      detail = null;
      rules = [];
      applicable = [];
      void load();
      if (current === 'instance' && switches === null) void loadSwitches();
    });
  });

  function openEditor(rule: LifecycleRule | null): void {
    editing = rule;
    // The editor keeps the level it opened at, even if the scope changes (browser Back).
    editorLevel = rule?.level ?? scope;
    editorOpen = true;
  }
  function openDetail(rule: LifecycleRule, tab: 'runs' | 'preview'): void {
    previewRequest += 1;
    detail = rule;
    preview = null;
    previewError = '';
    detailTab = tab === 'runs' && (rule.editable || (rule.level === 'instance' && isAdmin)) ? 'runs' : 'preview';
    if (detailTab === 'preview') void loadPreview();
  }
  async function loadPreview(): Promise<void> {
    if (!detail) return;
    const request = ++previewRequest;
    previewError = '';
    try {
      // Mine previews against the person's own content; Instance aggregates across everyone.
      const result = await api.library.rules.preview({ rule_id: detail.rule_id, scope: instance ? 'instance' : 'mine' });
      if (request === previewRequest) preview = result;
    } catch (failure) {
      if (request === previewRequest) previewError = ruleErrorMessage(failure);
    }
  }

  async function setState(rule: LifecycleRule, state: RuleState): Promise<void> {
    if (state === rule.state || !rule.conditions) return;
    if (state === 'active') {
      const confirmed = await confirmAction({
        title: `Activate “${rule.name}”?`,
        message: rule.last_run
          ? `Its last run ${runSummary(rule.last_run)}. Once active, it ${actionEffect(rule.action)}.`
          : `Once active, it ${actionEffect(rule.action)}. Preview it first to see what it would do.`,
        confirmLabel: 'Activate',
        variant: 'danger',
      });
      if (!confirmed) return;
    }
    busy = rule.rule_id;
    const generation = loadRequest;
    try {
      const saved = await api.library.rules.update(rule.rule_id, {
        level: rule.level, name: rule.name, mode: rule.mode, state, conditions: rule.conditions, action: rule.action,
      }, rule.revision);
      // A list loaded since (another scope, or a reload) already shows the newer state.
      if (generation === loadRequest) rules = rules.map((item) => (item.rule_id === saved.rule_id ? saved : item));
      addToast(`“${saved.name}” is now ${state === 'active' ? 'active' : state === 'monitor' ? 'in monitor' : 'off'}`, 'success');
    } catch (failure) {
      addToast(ruleErrorMessage(failure), 'error');
      await load();
    } finally {
      busy = '';
    }
  }

  async function move(list: LifecycleRule[], index: number, offset: -1 | 1): Promise<void> {
    const target = index + offset;
    if (target < 0 || target >= list.length) return;
    const group = [...list];
    [group[index], group[target]] = [group[target], group[index]];
    // The order names every rule of the scope; the other group keeps its order.
    const order = instance
      ? (list === enforced ? [...group, ...defaults] : [...enforced, ...group]).map((rule) => rule.rule_id)
      : group.map((rule) => rule.rule_id);
    busy = 'order';
    const generation = loadRequest;
    try {
      const reordered = await api.library.rules.reorder(scope, order);
      if (generation === loadRequest) rules = reordered;
    } catch (failure) {
      addToast(ruleErrorMessage(failure), 'error');
      await load();
    } finally {
      busy = '';
    }
  }

  async function remove(rule: LifecycleRule): Promise<void> {
    const confirmed = await confirmAction({
      title: `Delete “${rule.name}”?`,
      message: 'The rule and its run history are deleted. Content it already moved to Trash stays there.',
      confirmLabel: 'Delete rule',
      variant: 'danger',
    });
    if (!confirmed) return;
    try {
      await api.library.rules.remove(rule.rule_id, rule.revision);
      rules = rules.filter((item) => item.rule_id !== rule.rule_id);
      detail = null;
      addToast(`Rule “${rule.name}” deleted`, 'success');
    } catch (failure) {
      addToast(ruleErrorMessage(failure), 'error');
    }
  }

  function saved(rule: LifecycleRule): void {
    // A save for the other scope belongs to that list; it shows when that scope loads.
    if (rule.level !== scope) return;
    const known = rules.some((item) => item.rule_id === rule.rule_id);
    rules = known ? rules.map((item) => (item.rule_id === rule.rule_id ? rule : item)) : [...rules, rule];
    if (detail?.rule_id === rule.rule_id) detail = rule;
  }

  function switchesLine(values: Record<string, unknown>): string {
    if (!('content.lifecycle_enabled' in values)) return 'The instance switches for lifecycle rules could not be read.';
    if (values['content.lifecycle_enabled'] !== true) return 'Lifecycle rules are turned off for this instance: no rule runs, not even in monitor.';
    return `Lifecycle rules are on: they run every ${values['content.lifecycle_sweep_minutes']} minutes, move at most ${values['content.lifecycle_max_trash_per_sweep']} items per run, and Trash keeps items ${values['content.trash_retention_days']} days.`;
  }
</script>

{#snippet ownRow(rule: LifecycleRule, list: LifecycleRule[], index: number, editable: boolean)}
  {@const gate = activationGate(rule)}
  <li class="flex flex-col gap-2 px-3 py-3 sm:flex-row sm:items-start sm:justify-between" data-testid="lifecycle-rule">
    <div class="min-w-0 flex-1">
      <div class="flex flex-wrap items-center gap-2">
        <Button variant="link" size="inline" class="text-sm font-medium" onclick={() => openDetail(rule, 'runs')}>{rule.name}</Button>
        <StatusBadge status={ruleStatus(rule.state)} />
        {#if rule.mode}<Badge>{MODE_LABELS[rule.mode]}</Badge>{/if}
      </div>
      <p class="mt-1 text-xs text-secondary">{describeRule(rule)}</p>
      {#if rule.last_run}
        <p class="mt-1 text-xs text-secondary">
          Last run {formatWhen(rule.last_run.started_at)}: {runSummary(rule.last_run)}.
          {#if rule.trashed_this_month}{rule.trashed_this_month} moved this month.{/if}
        </p>
      {:else}
        <p class="mt-1 text-xs text-secondary">Not run yet.</p>
      {/if}
      {#if rule.state === 'monitor'}
        <p class="mt-1 text-xs {gate.open ? 'text-secondary' : 'text-warning'}">{monitorSummary(rule)} {gate.text}</p>
      {/if}
    </div>
    {#if editable}
      <div class="flex flex-wrap items-center gap-1">
        <SegmentedControl label={`State of ${rule.name}`} value={rule.state} disabled={busy === rule.rule_id}
          options={[
            { value: 'disabled', label: 'Off' },
            { value: 'monitor', label: 'Monitor' },
            { value: 'active', label: 'Active', disabled: !gate.open },
          ]}
          onchange={(state: RuleState) => setState(rule, state)} />
        <Button variant="ghost" size="icon" aria-label={`Move ${rule.name} up`} disabled={index === 0 || !!busy}
          onclick={() => move(list, index, -1)}><ArrowUp size={16} aria-hidden="true" /></Button>
        <Button variant="ghost" size="icon" aria-label={`Move ${rule.name} down`} disabled={index === list.length - 1 || !!busy}
          onclick={() => move(list, index, 1)}><ArrowDown size={16} aria-hidden="true" /></Button>
        <Button variant="secondary" size="sm" onclick={() => openEditor(rule)}>Edit</Button>
      </div>
    {/if}
  </li>
{/snippet}

{#snippet appliedRow(rule: LifecycleRule)}
  <li class="flex flex-col gap-2 bg-inset/60 px-3 py-3 sm:flex-row sm:items-start sm:justify-between" data-testid="applied-rule">
    <div class="min-w-0 flex-1">
      <div class="flex flex-wrap items-center gap-2 text-sm">
        <Lock size={14} class="shrink-0 text-quiet" aria-hidden="true" /><span class="sr-only">Set by your administrator:</span>
        <span class="font-medium text-secondary">{rule.name}</span>
        {#if rule.mode}<Badge>{MODE_LABELS[rule.mode]}</Badge>{/if}
        <StatusBadge status={ruleStatus(rule.state)} />
      </div>
      <p class="mt-1 text-xs text-secondary">{describeRule(rule)}</p>
    </div>
    <div class="flex flex-wrap items-center gap-1">
      <Button variant="secondary" size="sm" onclick={() => openDetail(rule, 'preview')}>Preview for my content</Button>
      {#if isAdmin}<Button variant="ghost" size="sm" onclick={() => onScope('instance')}>Edit in Instance</Button>{/if}
    </div>
  </li>
{/snippet}

<section class="flex flex-col gap-4" aria-label="Lifecycle rules" data-testid="lifecycle-rules">
  <div class="flex flex-wrap items-center justify-between gap-3">
    {#if isAdmin}
      <SegmentedControl label="Rules" value={scope} options={[{ value: 'user', label: 'Mine' }, { value: 'instance', label: 'Instance' }]}
        onchange={onScope} />
    {:else}
      <span></span>
    {/if}
    {#if canEdit}
      <Button size="sm" class="gap-2" onclick={() => openEditor(null)}><Plus size={16} aria-hidden="true" />{instance ? 'New rule for everyone' : 'New rule'}</Button>
    {/if}
  </div>

  {#if instance}
    <p class="text-sm text-secondary">
      Instance rules apply to everyone’s content. Enforced rules always apply; default rules apply only where a person has no matching rule. Rules never touch anything in use. What they move to Trash can be restored there; uploads that were never sent are removed for good.
    </p>
    {#if switches}
      <p class="text-xs text-secondary" data-testid="lifecycle-switches">
        {switchesLine(switches)} <a class="text-accent hover:underline" href="/settings?tab=system">Change in Settings</a>
      </p>
    {/if}
  {:else}
    <p class="text-sm text-secondary">
      Rules tidy your Library on their own: they move matching content to Trash or keep it. They apply top to bottom: rules your administrator enforces, then yours (the first match decides, so put “Keep” rules first), then your administrator’s defaults. Nothing in use is ever touched. What rules move to Trash can be restored there; uploads that were never sent are removed for good.
    </p>
  {/if}

  {#if error}
    <p class="text-sm text-danger" role="alert">{error} <Button variant="link" size="inline" onclick={load}>Try again</Button></p>
  {:else if loading && !rules.length && !applicable.length}
    <p class="text-sm text-secondary">Loading rules…</p>
  {:else if instance}
    <h3 class="text-sm font-medium">Enforced</h3>
    {#if enforced.length}
      <ol class="flex flex-col divide-y divide-border rounded-lg border border-border" aria-label="Enforced rules">
        {#each enforced as rule, index (rule.rule_id)}{@render ownRow(rule, enforced, index, canEdit)}{/each}
      </ol>
    {:else}<p class="text-sm text-secondary">No enforced rules.</p>{/if}
    <h3 class="text-sm font-medium">Default</h3>
    {#if defaults.length}
      <ol class="flex flex-col divide-y divide-border rounded-lg border border-border" aria-label="Default rules">
        {#each defaults as rule, index (rule.rule_id)}{@render ownRow(rule, defaults, index, canEdit)}{/each}
      </ol>
    {:else}<p class="text-sm text-secondary">No default rules.</p>{/if}
  {:else}
    {#if !rules.length}
      <p class="text-sm text-secondary">You have no rules yet. A new rule starts in monitor, so you can see what it would do before it does anything.</p>
    {/if}
    {#if rules.length || applicable.length}
      <ol class="flex flex-col divide-y divide-border overflow-hidden rounded-lg border border-border" aria-label="Rules in the order they apply">
        {#each appliedEnforced as rule (rule.rule_id)}{@render appliedRow(rule)}{/each}
        {#each rules as rule, index (rule.rule_id)}{@render ownRow(rule, rules, index, canEdit)}{/each}
        {#each appliedDefault as rule (rule.rule_id)}{@render appliedRow(rule)}{/each}
      </ol>
    {/if}
  {/if}
</section>

<RuleEditor bind:open={editorOpen} level={editorLevel} rule={editing} onsaved={saved} />

<Sheet open={!!detail} onClose={() => (detail = null)} side="right" label={detail?.name ?? 'Rule'}>
  {#snippet header()}
    <h2 class="text-lg font-semibold text-strong">{detail?.name}</h2>
    {#if detail}<p class="mt-1 text-sm text-muted">{describeRule(detail)}</p>{/if}
  {/snippet}
  {#snippet children()}
    {#if detail}
      <div class="flex flex-col gap-4 p-4" data-testid="rule-detail">
        {#if detailRuns}
          <SegmentedControl label="Show" value={detailTab} options={[{ value: 'runs', label: 'Run history' }, { value: 'preview', label: instance ? 'Preview for everyone' : 'Preview for my content' }]}
            onchange={(tab: 'runs' | 'preview') => { detailTab = tab; if (tab === 'preview' && !preview) void loadPreview(); }} />
        {/if}
        {#if detailTab === 'runs'}
          <RuleRuns ruleId={detail.rule_id} />
        {:else if previewError}
          <p class="text-sm text-danger" role="alert">{previewError}</p>
        {:else if preview}
          <RulePreview {preview} action={detail.action.type} />
        {:else}
          <p class="text-sm text-secondary">Previewing…</p>
        {/if}
        {#if detail.editable && !readOnly}
          <div class="flex justify-end border-t border-border pt-4">
            <Button variant="danger" size="sm" onclick={() => detail && remove(detail)}>Delete rule</Button>
          </div>
        {/if}
      </div>
    {/if}
  {/snippet}
</Sheet>
