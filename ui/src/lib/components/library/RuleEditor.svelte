<script lang="ts">
  import Button from '$lib/components/ui/Button.svelte';
  import Input from '$lib/components/ui/Input.svelte';
  import SegmentedControl from '$lib/components/ui/SegmentedControl.svelte';
  import Select from '$lib/components/ui/Select.svelte';
  import Sheet from '$lib/components/ui/Sheet.svelte';
  import ConditionGroupEditor from './ConditionGroupEditor.svelte';
  import RulePreview from './RulePreview.svelte';
  import { api } from '$lib/api/client';
  import { addToast } from '$lib/stores/toasts';
  import {
    ACTION_LABELS, DURATION_UNITS, STATE_OPTIONS, actionEffect, activationGate, browserTimeZone, defaultAction, editorTree,
    incompleteReason, newGroup, newLeaf, parseDuration, ruleErrorMessage, treeCondition,
    type ActionType, type DurationUnit, type EditorGroup, type LifecycleRule, type LifecycleRuleInput,
    type LifecycleRulePreview, type RuleAction, type RuleLevel, type RuleMode, type RuleState, type TrashRevisionsAction,
  } from '$lib/library-rules';

  /** Create or edit one lifecycle rule; ``rule`` null creates one at ``level``. */
  let { open = $bindable(false), level, rule = null, onsaved }: {
    open?: boolean;
    level: RuleLevel;
    rule?: LifecycleRule | null;
    onsaved: (rule: LifecycleRule) => void;
  } = $props();

  const instance = $derived(level === 'instance');
  const title = $derived(rule ? 'Edit rule' : instance ? 'New rule for everyone' : 'New rule');
  const ACTIONS = (Object.keys(ACTION_LABELS) as ActionType[]).map((value) => ({ value, label: ACTION_LABELS[value] }));
  const MODES: { value: RuleMode; label: string }[] = [
    { value: 'default', label: 'Default: applies when a person has no matching rule' },
    { value: 'enforced', label: 'Enforced: always applies; people cannot opt out' },
  ];

  let name = $state('');
  let mode = $state<RuleMode>('default');
  let ruleState = $state<RuleState>('monitor');
  let tree = $state<EditorGroup>(newGroup());
  let action = $state<RuleAction>({ type: 'trash_documents' });
  let preview = $state<LifecycleRulePreview | null>(null);
  // The action the shown preview was computed for; the draft's may have changed since.
  let previewAction = $state<ActionType>('trash_documents');
  let previewKey = $state('');
  let previewing = $state(false);
  let saving = $state(false);
  let error = $state('');
  // The saved rule, as stored and as the editor renders it, to tell whether the draft still matches it.
  let initialKeys = $state<string[]>([]);
  // Until the conditions are edited, a save sends the stored tree exactly as it is.
  let conditionsEdited = $state(false);
  // The draft last sent for preview and the newest request; older answers are dropped.
  let requestedKey = '';
  let sequence = 0;

  /** What a preview stands for: this rule (or a new one) at this level, with these conditions. */
  function keyOf(conditions: LifecycleRuleInput['conditions'], ruleAction: RuleAction, ruleMode: RuleMode | null): string {
    return JSON.stringify({ rule: rule?.rule_id ?? null, level, conditions, action: ruleAction, mode: ruleMode });
  }

  $effect(() => {
    if (!open) return;
    const nextTree = rule?.conditions ? editorTree(rule.conditions) : newGroup('all', [newLeaf('access_age')]);
    const nextAction: RuleAction = rule?.action ?? { type: 'trash_documents' };
    const nextMode: RuleMode = rule?.mode ?? 'default';
    name = rule?.name ?? '';
    mode = nextMode;
    ruleState = rule?.state ?? 'monitor';
    tree = nextTree;
    action = nextAction;
    const savedMode = instance ? nextMode : null;
    initialKeys = rule?.conditions
      ? [keyOf(rule.conditions, nextAction, savedMode), keyOf(treeCondition(nextTree), nextAction, savedMode)]
      : [];
    conditionsEdited = false;
    preview = null;
    previewKey = '';
    previewing = false;
    requestedKey = '';
    // A preview still on its way belongs to the editor's previous contents.
    sequence += 1;
    error = '';
  });

  const incomplete = $derived(incompleteReason(tree));
  const draft = $derived<LifecycleRuleInput | null>(incomplete ? null : {
    level, name: name.trim() || 'Untitled rule', mode: instance ? mode : null, state: ruleState,
    conditions: rule?.conditions && !conditionsEdited ? rule.conditions : treeCondition(tree), action,
  });
  const draftKey = $derived(draft ? keyOf(draft.conditions, draft.action, draft.mode) : '');
  const previewCurrent = $derived(!!preview && previewKey === draftKey);
  // A saved rule keeps its gate only while its conditions, action and mode stay the same.
  const unchanged = $derived(!!rule && !!draft && initialKeys.includes(draftKey));
  const gate = $derived(activationGate({
    level, action, state: unchanged && rule ? rule.state : 'disabled',
    activation_allowed_at: unchanged && rule ? rule.activation_allowed_at : null,
  }));
  const states = $derived(STATE_OPTIONS.map((option) => ({ ...option, disabled: option.value === 'active' && !gate.open })));

  // The preview follows the draft: shortly after each change it is asked for again, which also
  // reports an invalid pattern with its position while the person types.
  $effect(() => {
    const key = draftKey;
    if (!open || !key || key === requestedKey) return;
    const timer = setTimeout(() => void runPreview(), 500);
    return () => clearTimeout(timer);
  });

  function setAction(type: ActionType): void {
    action = defaultAction(type, instance ? null : browserTimeZone());
  }
  function setRevisions(changes: Partial<TrashRevisionsAction>): void {
    if (action.type !== 'trash_revisions') return;
    const next = { ...action, ...changes };
    const periods = next.daily_for || next.weekly_for || next.monthly_for;
    next.timezone = instance ? null : periods ? (next.timezone ?? browserTimeZone()) : next.timezone;
    action = next;
  }
  function durationPart(value: string | null, part: 'amount' | 'unit', fallback: DurationUnit = 'd'): string {
    const parsed = parseDuration(value);
    return part === 'amount' ? String(parsed?.amount ?? '') : (parsed?.unit ?? fallback);
  }
  function duration(amount: string, unit: string): string | null {
    const whole = Math.round(Number(amount));
    return whole >= 1 ? `${whole}${unit}` : null;
  }
  function count(value: string): number {
    const whole = Math.round(Number(value));
    return Number.isFinite(whole) && whole > 0 ? whole : 0;
  }

  async function runPreview(): Promise<void> {
    if (!draft) return;
    const key = draftKey;
    const previewed = draft.action.type;
    const request = ++sequence;
    requestedKey = key;
    previewing = true;
    error = '';
    try {
      const result = await api.library.rules.preview({
        rule: draft, rule_id: rule?.rule_id, scope: instance ? 'instance' : 'mine',
      });
      if (request !== sequence) return;
      preview = result;
      previewAction = previewed;
      previewKey = key;
    } catch (failure) {
      if (request === sequence) error = ruleErrorMessage(failure);
    } finally {
      if (request === sequence) previewing = false;
    }
  }

  async function save(): Promise<void> {
    if (!draft) return;
    saving = true;
    error = '';
    try {
      const saved = rule
        ? await api.library.rules.update(rule.rule_id, draft, rule.revision)
        : await api.library.rules.create(draft);
      addToast(rule ? `Rule “${saved.name}” saved` : `Rule “${saved.name}” added`, 'success');
      open = false;
      onsaved(saved);
    } catch (failure) {
      error = ruleErrorMessage(failure);
    } finally {
      saving = false;
    }
  }
</script>

<Sheet {open} onClose={() => (open = false)} side="right" label={title} dismissible={!saving}>
  {#snippet header()}
    <h2 class="text-lg font-semibold text-strong">{title}</h2>
  {/snippet}
  {#snippet children()}
  <form class="flex flex-col gap-5 p-4" onsubmit={(event) => { event.preventDefault(); void save(); }} data-testid="rule-editor">
    <label class="flex flex-col gap-1.5 text-sm text-secondary">Name
            <Input value={name} maxlength={120} placeholder="For example: Old chat images"
      oninput={(event) => (name = event.currentTarget.value)} /></label>

    {#if instance}
      <Select label="Applies" value={mode} options={MODES} onchange={(value: RuleMode) => (mode = value)} />
    {/if}

    <section class="flex flex-col gap-2" aria-labelledby="rule-conditions-title">
      <h3 id="rule-conditions-title" class="text-sm font-medium">Which content</h3>
      <p class="text-xs text-secondary">
        {instance ? 'Matches everyone’s content.' : 'Matches only your content.'}
        “Last opened” counts from when Cognis started recording it.
      </p>
      <ConditionGroupEditor group={tree} {instance} onchange={(next) => { tree = next; conditionsEdited = true; }} />
    </section>

    <section class="flex flex-col gap-3" aria-labelledby="rule-action-title">
      <h3 id="rule-action-title" class="text-sm font-medium">What happens</h3>
      <Select label="Action" value={action.type} options={ACTIONS} onchange={setAction} />
      {#if action.type === 'trash_revisions'}
        <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <label class="flex flex-col gap-1.5 text-sm text-secondary">Keep newest
            <Input type="number" min="1" value={String(action.keep_last)}
            oninput={(event) => setRevisions({ keep_last: Math.max(1, count(event.currentTarget.value)) })} /></label>
          <label class="flex flex-col gap-1.5 text-sm text-secondary">One a day for (days)
            <Input type="number" min="0" value={String(action.daily_for)}
            oninput={(event) => setRevisions({ daily_for: count(event.currentTarget.value) })} /></label>
          <label class="flex flex-col gap-1.5 text-sm text-secondary">One a week for (weeks)
            <Input type="number" min="0" value={String(action.weekly_for)}
            oninput={(event) => setRevisions({ weekly_for: count(event.currentTarget.value) })} /></label>
          <label class="flex flex-col gap-1.5 text-sm text-secondary">One a month for (months)
            <Input type="number" min="0" value={String(action.monthly_for)}
            oninput={(event) => setRevisions({ monthly_for: count(event.currentTarget.value) })} /></label>
        </div>
        <div class="flex flex-wrap items-end gap-2">
          <label class="flex flex-col gap-1.5 text-sm text-secondary">Keep everything from the last
            <Input type="number" min="1" class="w-24"
            value={durationPart(action.keep_all_younger_than, 'amount')}
            oninput={(event) => setRevisions({ keep_all_younger_than: duration(event.currentTarget.value, durationPart(action.type === 'trash_revisions' ? action.keep_all_younger_than : null, 'unit')) })} /></label>
          <Select label="Unit" value={durationPart(action.keep_all_younger_than, 'unit')} options={DURATION_UNITS}
            onchange={(unit) => setRevisions({ keep_all_younger_than: duration(durationPart(action.type === 'trash_revisions' ? action.keep_all_younger_than : null, 'amount'), unit) })} />
        </div>
        <p class="text-xs text-secondary">
          The current revision always stays.
          {#if action.timezone}Days, weeks and months count in {action.timezone}.{:else if instance}Days, weeks and months count in UTC.{/if}
        </p>
      {:else if action.type === 'expire_temporary'}
        <div class="flex flex-wrap items-end gap-2">
          <label class="flex flex-col gap-1.5 text-sm text-secondary">Remove after
            <Input type="number" min="1" class="w-24" value={durationPart(action.older_than, 'amount', 'h')}
            oninput={(event) => (action = { type: 'expire_temporary', older_than: duration(event.currentTarget.value, durationPart(action.type === 'expire_temporary' ? action.older_than : null, 'unit', 'h')) ?? '1h' })} /></label>
          <Select label="Unit" value={durationPart(action.older_than, 'unit', 'h')} options={DURATION_UNITS}
            onchange={(unit) => (action = { type: 'expire_temporary', older_than: duration(durationPart(action.type === 'expire_temporary' ? action.older_than : null, 'amount', 'h'), unit) ?? '1h' })} />
        </div>
        <p class="text-xs text-secondary">Only uploads that were never sent in a message, at least 1 hour old. They are removed for good, skipping Trash, and cannot be restored.</p>
      {:else if action.type === 'keep'}
        <p class="text-xs text-secondary">Matching content is exempt from later rules{instance && mode === 'enforced' ? ' and from every other rule' : ''}.</p>
      {:else}
        <p class="text-xs text-secondary">
          Moves whole documents and files to Trash. Anything in use or linked stays, and so do chat attachments unless the conditions require “Attached to a chat” and “Last opened”.
        </p>
      {/if}
    </section>

    <section class="flex flex-col gap-2" aria-labelledby="rule-state-title">
      <h3 id="rule-state-title" class="text-sm font-medium">State</h3>
      <SegmentedControl label="Rule state" value={ruleState} options={states} onchange={(value: RuleState) => (ruleState = value)} />
      <p class="text-xs text-secondary">
        {#if ruleState === 'monitor'}Monitor records on each run what the rule would do and changes nothing.
        {:else if ruleState === 'active'}Active {actionEffect(action)}.
        {:else}Off: the rule does nothing.{/if}
      </p>
      {#if gate.text}<p class="text-xs text-warning" data-testid="rule-gate">{gate.text}</p>{/if}
    </section>

    {#if incomplete}
      <p class="text-sm text-secondary">{incomplete}</p>
    {/if}
    {#if error}<p class="text-sm text-danger" role="alert">{error}</p>{/if}
    {#if preview}
      {#if !previewCurrent}<p class="text-xs text-secondary">The rule changed; this preview is for the earlier version.</p>{/if}
      <RulePreview {preview} action={previewAction} />
    {/if}

    <div class="flex flex-col items-end gap-2 border-t border-border pt-4">
      <div class="flex flex-wrap justify-end gap-2">
        <Button variant="ghost" onclick={() => (open = false)}>Cancel</Button>
        <Button variant="secondary" onclick={runPreview} disabled={!draft || previewing}>
          {previewing ? 'Previewing…' : 'Preview'}
        </Button>
        <Button type="submit" disabled={!previewCurrent || saving}>{saving ? 'Saving…' : 'Save'}</Button>
      </div>
      {#if draft && !previewCurrent}
        <p class="text-xs text-secondary" data-testid="rule-save-hint">You can save once the preview of this version has loaded.</p>
      {/if}
    </div>
  </form>
  {/snippet}
</Sheet>
