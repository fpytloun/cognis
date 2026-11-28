<script lang="ts">
  import { onMount, untrack } from 'svelte';

  import { api, asApiError } from '$lib/api/client';
  import AgentAvatar from '$lib/components/AgentAvatar.svelte';
  import UserIdentity from '$lib/components/UserIdentity.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import Card from '$lib/components/ui/Card.svelte';
  import { addToast } from '$lib/stores/toasts';
  import { formatAbsoluteTime, formatRelativeTime } from '$lib/time';
  import { renderMarkdown } from '$lib/markdown';
  import type { TaskComment, TaskDetail } from '$lib/types/api';
  import { userAvatarUrl } from '$lib/user-avatar';

  type CommentIntent = 'record_only' | 'context_only' | 'answer_pause' | 'request_revision';

  interface StepOption {
    name: string;
    label: string;
  }

  let {
    task,
    stepOptions = [],
    initialTargetStep = '',
    initialIntent = 'record_only' as CommentIntent,
    notesOnly = false,
    onSubmitted = undefined as ((comment: TaskComment) => void | Promise<void>) | undefined
  } = $props<{
    task: TaskDetail | null;
    stepOptions?: StepOption[];
    initialTargetStep?: string;
    initialIntent?: CommentIntent;
    notesOnly?: boolean;
    onSubmitted?: (comment: TaskComment) => void | Promise<void>;
  }>();

  let comments = $state<TaskComment[]>([]);
  let loading = $state(true);
  let posting = $state(false);
  let body = $state('');
  let intent = $state<CommentIntent>('record_only');
  let targetStep = $state('');
  let lastTaskId = '';
  let initialDefaultsApplied = false;
  let lastSeenInitialTargetStep = '';
  let userPickedTargetStep = false;

  // Apply caller-provided defaults once on first render.
  $effect(() => {
    if (initialDefaultsApplied) return;
    initialDefaultsApplied = true;
    untrack(() => {
      if (initialIntent) intent = initialIntent;
      if (initialTargetStep) {
        targetStep = initialTargetStep;
        lastSeenInitialTargetStep = initialTargetStep;
      }
    });
  });

  // Track the externally provided target step. Update the form value whenever
  // the caller's initialTargetStep changes (e.g. user clicked another step in
  // the workflow), unless the user has manually picked a different target.
  $effect(() => {
    const next = initialTargetStep ?? '';
    if (next === lastSeenInitialTargetStep) return;
    lastSeenInitialTargetStep = next;
    untrack(() => {
      if (userPickedTargetStep) return;
      if (!next) return;
      if (!stepOptions.some((option: StepOption) => option.name === next)) return;
      targetStep = next;
    });
  });

  const taskId = $derived(task?.task_id ?? '');
  const taskStatus = $derived(task?.status ?? null);
  const pause = $derived(task?.pending_pause ?? null);
  const hasWorkflow = $derived(Boolean(task?.workflow_id));
  const isTerminal = $derived(['completed', 'failed', 'cancelled'].includes(taskStatus ?? ''));
  const canAnswerPause = $derived(
    pause !== null && (pause.pause_type === 'gate' || pause.pause_type === 'step_input')
  );
  const canRequestRevision = $derived(hasWorkflow && taskStatus !== 'cancelled');

  function disabledIntentReason(value: CommentIntent): string {
    if (value === 'answer_pause') return 'No question or approval is waiting for an answer.';
    if (value === 'request_revision') return hasWorkflow ? 'A cancelled task cannot be revised.' : 'Only workflow tasks can be revised.';
    return '';
  }
  const requiresTargetStep = $derived(intent === 'request_revision');
  const submittable = $derived.by(() => {
    if (posting) return false;
    if (!body.trim()) return false;
    if (intent === 'answer_pause' && !canAnswerPause) return false;
    if (intent === 'request_revision' && !canRequestRevision) return false;
    if (requiresTargetStep && !targetStep) return false;
    return true;
  });

  const intentDescription = $derived.by(() => {
    switch (intent) {
      case 'record_only':
        return 'Notes only. Stored on the task and visible to humans. Never injected into the agent.';
      case 'context_only':
        return 'Sent to the agent at the next model boundary. Does not change task state.';
      case 'answer_pause':
        return 'Resolves the current pause (gate or step question) with this body as the answer.';
      case 'request_revision':
        return 'Re-enters the workflow at the chosen step. Previous outputs for that step and downstream steps are superseded.';
    }
  });
  const revisionIntentLabel = $derived(isTerminal ? 'Revise result' : 'Request revision');

  const intentBadge: Record<string, { label: string; cls: string }> = {
    record_only: { label: 'Note', cls: 'border-control-border bg-surface/80 text-secondary' },
    context_only: { label: 'Context', cls: 'border-cyan-border bg-cyan-subtle text-cyan-tone' },
    answer_pause: { label: 'Answer', cls: 'border-warning-border bg-warning-subtle text-warning' },
    request_revision: { label: 'Revision', cls: 'border-violet-border bg-violet-subtle text-violet-tone' }
  };

  function intentLabel(value: string): string {
    return intentBadge[value]?.label ?? value;
  }

  function intentClass(value: string): string {
    return intentBadge[value]?.cls ?? 'border-control-border bg-surface/80 text-secondary';
  }

  function appliedRevisionAttempt(comment: TaskComment): number | null {
    const actionResult = comment.metadata?.action_result;
    if (
      actionResult
      && typeof actionResult === 'object'
      && !Array.isArray(actionResult)
      && typeof (actionResult as Record<string, unknown>).new_attempt === 'number'
    ) {
      return (actionResult as Record<string, unknown>).new_attempt as number;
    }
    return typeof comment.metadata?.new_attempt === 'number'
      ? comment.metadata.new_attempt
      : null;
  }

  function pickDefaultIntent(): CommentIntent {
    if (canAnswerPause) return 'answer_pause';
    return 'record_only';
  }

  function pickDefaultTargetStep(): string {
    if (initialTargetStep && stepOptions.some((option: StepOption) => option.name === initialTargetStep)) {
      return initialTargetStep;
    }
    const current = task?.workflow_run?.current_step_name ?? task?.pending_pause?.step_name ?? '';
    if (current && stepOptions.some((option: StepOption) => option.name === current)) {
      return current;
    }
    return stepOptions[0]?.name ?? '';
  }

  async function load(): Promise<void> {
    if (!taskId) {
      comments = [];
      loading = false;
      return;
    }
    loading = true;
    try {
      const next = await api.tasks.comments(taskId);
      comments = next;
    } catch (caughtError) {
      addToast(asApiError(caughtError).message, 'error');
    } finally {
      loading = false;
    }
  }

  $effect(() => {
    const nextTaskId = task?.task_id ?? '';
    if (nextTaskId === lastTaskId) return;
    lastTaskId = nextTaskId;
    untrack(() => {
      void load();
      intent = pickDefaultIntent();
      body = '';
      targetStep = pickDefaultTargetStep();
      userPickedTargetStep = false;
    });
  });

  // Reset target step when stepOptions change to something incompatible.
  $effect(() => {
    if (intent !== 'request_revision') return;
    if (!targetStep) {
      const next = pickDefaultTargetStep();
      if (next) untrack(() => { targetStep = next; });
      return;
    }
    if (!stepOptions.some((option: StepOption) => option.name === targetStep)) {
      const next = pickDefaultTargetStep();
      untrack(() => { targetStep = next; });
    }
  });

  export async function refresh(): Promise<void> {
    await load();
  }

  export function setRevisionTarget(stepName: string): void {
    if (!stepOptions.some((option: StepOption) => option.name === stepName)) return;
    intent = 'request_revision';
    targetStep = stepName;
    userPickedTargetStep = true;
  }

  function selectIntent(next: CommentIntent): void {
    if (next === 'answer_pause' && !canAnswerPause) return;
    if (next === 'request_revision' && !canRequestRevision) return;
    intent = next;
    if (next === 'request_revision' && !targetStep) {
      targetStep = pickDefaultTargetStep();
    }
  }

  const intentOrder: CommentIntent[] = ['record_only', 'context_only', 'answer_pause', 'request_revision'];

  function isIntentEnabled(value: CommentIntent): boolean {
    if (value === 'answer_pause') return canAnswerPause;
    if (value === 'request_revision') return canRequestRevision;
    return true;
  }

  function moveIntentFocus(delta: number): void {
    const enabled = intentOrder.filter(isIntentEnabled);
    if (enabled.length === 0) return;
    const index = enabled.indexOf(intent);
    const nextIndex = index === -1
      ? 0
      : (index + delta + enabled.length) % enabled.length;
    selectIntent(enabled[nextIndex]);
  }

  function handleIntentKeydown(event: KeyboardEvent): void {
    switch (event.key) {
      case 'ArrowRight':
      case 'ArrowDown':
        event.preventDefault();
        moveIntentFocus(1);
        break;
      case 'ArrowLeft':
      case 'ArrowUp':
        event.preventDefault();
        moveIntentFocus(-1);
        break;
      case 'Home': {
        const enabled = intentOrder.filter(isIntentEnabled);
        if (enabled.length > 0) {
          event.preventDefault();
          selectIntent(enabled[0]);
        }
        break;
      }
      case 'End': {
        const enabled = intentOrder.filter(isIntentEnabled);
        if (enabled.length > 0) {
          event.preventDefault();
          selectIntent(enabled[enabled.length - 1]);
        }
        break;
      }
    }
  }

  function noopForIntent(value: CommentIntent): boolean {
    return value === 'record_only';
  }

  function stateEffectLabel(value: CommentIntent): string {
    switch (value) {
      case 'record_only':
        return 'No task state change. This is a human-visible note only.';
      case 'context_only':
        return 'Adds context for future agent work without directly changing task status.';
      case 'answer_pause':
        return 'Changes task state by resolving the current pause.';
      case 'request_revision':
        return 'Changes task state by reopening the workflow from the selected step.';
    }
  }

  async function submit(): Promise<void> {
    if (!submittable || !task) return;
    posting = true;
    try {
      const payload: Record<string, unknown> = {
        body: body.trim(),
        intent,
        noop: noopForIntent(intent)
      };
      if (requiresTargetStep && targetStep) {
        payload.target_step = targetStep;
        payload.expected_attempt = task.attempt_number;
      }
      const created = await api.tasks.addComment(task.task_id, payload);
      comments = [created, ...comments];
      body = '';
      userPickedTargetStep = false;
      if (onSubmitted) await onSubmitted(created);
    } catch (caughtError) {
      addToast(asApiError(caughtError).message, 'error');
    } finally {
      posting = false;
    }
  }

  onMount(() => {
    void load();
  });
</script>

<Card class="p-4 sm:p-5">
  <div class="flex items-start justify-between gap-3">
    <div>
      <p class="text-xs uppercase tracking-[0.25em] text-quiet">{notesOnly ? 'Notes' : 'Collaboration'}</p>
      <h3 class="mt-1 text-base font-semibold text-strong">{notesOnly ? 'Add task context' : 'Guide the next cycle, answer, or revise'}</h3>
      <p class="mt-1 text-xs text-muted">{notesOnly ? 'Stored on the task for the team. This note does not resolve a decision.' : intentDescription}</p>
    </div>
  </div>

  {#if task}
    <div class="mt-4 space-y-3">
      {#if !notesOnly}
        <div
          role="radiogroup"
          aria-label="Comment intent"
          tabindex="-1"
          class="grid grid-cols-2 gap-2 sm:grid-cols-4"
          onkeydown={handleIntentKeydown}
        >
          {@render intentButton('record_only', 'Note', true)}
          {@render intentButton('context_only', 'Guide next agent cycle', true)}
          {@render intentButton('answer_pause', 'Answer pause', canAnswerPause)}
          {@render intentButton('request_revision', revisionIntentLabel, canRequestRevision)}
        </div>
      {/if}

      {#if intent === 'request_revision'}
        <label class="block space-y-1 text-sm font-medium text-foreground">
          <span>Target step</span>
          <select
            value={targetStep}
            onchange={(event) => { userPickedTargetStep = true; targetStep = (event.currentTarget as HTMLSelectElement).value; }}
            class="w-full rounded-xl border border-control-border bg-canvas/80 px-3 py-2 text-sm text-foreground"
          >
            <option value="">Select step…</option>
            {#each stepOptions as option}
              <option value={option.name}>{option.label}</option>
            {/each}
          </select>
          <span class="block text-xs text-quiet">Defaults to the step you have selected in the workflow above. The chosen step and every step after it will be reopened; prior outputs are kept as superseded history.</span>
        </label>
      {/if}

      <label class="block">
        <span class="sr-only">Comment body</span>
        <textarea
          bind:value={body}
          aria-label="Comment body"
          class="min-h-[100px] w-full rounded-2xl border border-control-border bg-canvas/80 px-4 py-3 text-sm text-foreground placeholder:text-quiet"
          placeholder={intent === 'answer_pause'
            ? 'Answer for the current pause…'
            : intent === 'request_revision'
              ? 'What needs to change at this step?'
              : intent === 'context_only'
                ? 'Context for the agent at the next model boundary…'
                : 'Note for the team…'}
        ></textarea>
      </label>

      <div class="flex flex-wrap items-center justify-between gap-3">
        <p class="text-xs text-muted">{stateEffectLabel(intent)}</p>
        <Button onclick={() => { if (notesOnly) intent = 'record_only'; void submit(); }} disabled={!submittable}>
          {posting ? 'Posting…' : notesOnly ? 'Add note' : intent === 'request_revision' ? (isTerminal ? 'Revise result' : 'Request revision') : intent === 'answer_pause' ? 'Submit answer' : intent === 'context_only' ? 'Guide next cycle' : 'Add note'}
        </Button>
      </div>

      {#if intent === 'request_revision' && isTerminal}
        <p class="rounded-xl border border-control-border/60 bg-surface/60 px-3 py-2 text-xs text-muted">Task is terminal. Submitting a revision reopens it from the selected step.</p>
      {/if}
    </div>

    <div class="mt-6 space-y-3 border-t border-separator/80 pt-4">
      {#if loading}
        <p class="text-sm text-muted">Loading comments…</p>
      {:else if comments.length === 0}
        <p class="text-sm text-muted">No comments yet.</p>
      {:else}
        {#each comments as comment (comment.comment_id)}
          {@const openedAttempt = appliedRevisionAttempt(comment)}
          <article class="rounded-2xl border border-separator bg-canvas/60 px-4 py-3">
            <header class="flex flex-wrap items-center gap-2 text-xs">
              <span class={`rounded-full border px-2 py-0.5 font-semibold uppercase tracking-wider ${intentClass(comment.intent)}`}>{intentLabel(comment.intent)}</span>
              {#if comment.applied}
                <span class="rounded-full border border-success-border bg-success-subtle px-2 py-0.5 text-success">applied</span>
              {:else if comment.intent === 'answer_pause' || comment.intent === 'request_revision'}
                <span class="rounded-full border border-warning-border bg-warning-subtle px-2 py-0.5 text-warning">pending</span>
              {/if}
              {#if comment.noop}
                <span class="rounded-full border border-control-border bg-surface/80 px-2 py-0.5 text-muted">noop</span>
              {/if}
              {#if comment.target_step}
                <span class="rounded-full border border-violet-border bg-violet-subtle px-2 py-0.5 text-violet-tone">→ {comment.target_step}</span>
              {/if}
              <span class="text-quiet">created during attempt #{comment.attempt_number}</span>
              {#if comment.applied && openedAttempt !== null}
                <span class="text-success">opened attempt #{openedAttempt}</span>
              {/if}
              <span class="ml-auto text-quiet" title={formatAbsoluteTime(comment.created_at)}>{formatRelativeTime(comment.created_at)}</span>
            </header>
            <p class="mt-1 flex items-center gap-1.5 text-xs text-quiet"><AgentAvatar name={comment.author_email} avatarUrl={userAvatarUrl(comment.author_email)} draggable={false} class="h-5 w-5 rounded-full text-xs" /><UserIdentity label={comment.author_email} disabled={comment.author_disabled} /></p>
            <div class="prose prose-sm prose-invert mt-2 max-w-none text-foreground">{@html renderMarkdown(comment.body)}</div>
          </article>
        {/each}
      {/if}
    </div>
  {/if}
</Card>

{#snippet intentButton(value: CommentIntent, label: string, enabled: boolean)}
  {@const active = intent === value}
  <button
    type="button"
    role="radio"
    aria-checked={active}
    tabindex={active ? 0 : -1}
    class={`rounded-xl border px-3 py-2 text-sm transition ${active ? 'border-accent bg-accent-subtle text-accent' : 'border-control-border bg-canvas/80 text-secondary hover:border-border-strong'} ${enabled ? '' : 'cursor-not-allowed opacity-40'}`}
    onclick={() => selectIntent(value)}
    disabled={!enabled}
    title={enabled ? undefined : disabledIntentReason(value)}
    aria-describedby={enabled ? undefined : `intent-reason-${value}`}
  >
    {label}
  </button>
  {#if !enabled}<span id={`intent-reason-${value}`} class="sr-only">{disabledIntentReason(value)}</span>{/if}
{/snippet}
