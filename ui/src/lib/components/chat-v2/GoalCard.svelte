<script lang="ts">
  import type { GoalNoticeDetails } from '$lib/chat-v2/types';
  import { renderMarkdown, stripMarkdown } from '$lib/markdown';
  import CollapsibleNoticeCard from './CollapsibleNoticeCard.svelte';

  /** A goal notice: a goal turn starting with the evaluator's feedback, or a goal outcome. */
  let { goal, text }: { goal: GoalNoticeDetails; text: string } = $props();
  let expanded = $state(false);

  const turnStart = $derived(goal.status === 'active');
  const statusLabel = $derived(
    turnStart ? (goal.feedback ? 'Not met yet' : 'Continuing')
    : goal.status === 'set' ? 'Set'
    : goal.status === 'met' ? 'Met'
    : goal.status === 'paused' ? 'Paused'
    : goal.status === 'exhausted' ? 'Turn limit reached'
    : goal.status === 'impossible' ? 'Cannot be met'
    : goal.status.replaceAll('_', ' ')
  );
  const turnLabel = $derived(goal.turn != null && goal.max_turns != null && goal.status !== 'set'
    ? `turn ${goal.turn}/${goal.max_turns}` : null);
  // A goal turn leads with what the evaluator asked for; an outcome with what happened.
  const summaryText = $derived(stripMarkdown(turnStart && goal.feedback ? goal.feedback : text)
    .replace(/\s+/g, ' ').trim());
</script>

<CollapsibleNoticeCard label="Goal" {expanded} ontoggle={() => expanded = !expanded}>
  {#snippet heading()}
    <strong>Goal</strong>
    {#if turnLabel}<span class="card-meta text-muted">{turnLabel}</span>{/if}
  {/snippet}
  {#snippet status()}{statusLabel}{/snippet}
  {#snippet summary()}{summaryText}{/snippet}
  {#snippet details()}
    {#if !turnStart}
      <p class="mt-2 whitespace-pre-wrap break-words text-sm">{text}</p>
    {/if}
    {#if goal.feedback && (turnStart || !text.includes(goal.feedback))}
      <h4 class="section-title text-muted">{turnStart ? 'Evaluator feedback' : 'Last evaluator feedback'}</h4>
      <div class="chat-markdown prose prose-sm max-h-72 max-w-none overflow-y-auto break-words">
        {@html renderMarkdown(goal.feedback)}
      </div>
    {/if}
    <h4 class="section-title text-muted">Condition</h4>
    <p class="whitespace-pre-wrap break-words text-sm">{goal.condition}</p>
  {/snippet}
</CollapsibleNoticeCard>

<style>
  .section-title { margin-top: 0.75rem; margin-bottom: 0.25rem; font-size: 0.7rem; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; }
</style>
