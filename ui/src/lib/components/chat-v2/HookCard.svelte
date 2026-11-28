<script lang="ts">
  import type { NoticeTimelineItem } from '$lib/chat-v2/types';
  import { renderMarkdown, stripMarkdown } from '$lib/markdown';
  import LoaderCircle from 'lucide-svelte/icons/loader-circle';
  import CollapsibleNoticeCard from './CollapsibleNoticeCard.svelte';
  let { item, onViewSession } = $props<{
    item: NoticeTimelineItem;
    onViewSession?: (sessionId: string) => void | Promise<void>;
  }>();
  const hook = $derived(item.hook);
  let expanded = $state(false);
  const hookType = $derived(hook?.trigger === 'conversation_idle' ? 'Idle hook'
    : hook?.trigger === 'turn_completed' ? 'Turn-completed hook'
    : hook?.trigger ? `${hook.trigger.replaceAll('_', ' ')} hook` : 'Background hook');
  const active = $derived(['preparing', 'pending', 'dispatching', 'running', 'retrying'].includes(hook?.status ?? ''));
  // Also protect old events written before server-side marker stripping.
  const outcome = $derived((hook?.outcome ?? '')
    .replace(/<!--\s*hook-handoff:\s*(?:replace|retain)\s*-->/g, '').trim());
  const summaryText = $derived(stripMarkdown(outcome).replace(/\s+/g, ' ').trim()
    || (hook?.status === 'retrying' ? 'Continuing the unfinished session shortly…'
      : hook?.status === 'blocked' ? 'Execution stopped. Later eligible hooks can run normally.'
      : active ? 'Execution in progress…' : 'No final response was available.'));
</script>

{#if hook}
  <CollapsibleNoticeCard label="Background hook" {expanded} ontoggle={() => expanded = !expanded}>
    {#snippet heading()}
      <strong title={item.title}>{item.title}</strong>
      <span class="card-meta text-muted" title={hookType}>{hookType}</span>
    {/snippet}
    {#snippet status()}
      {#if active}<LoaderCircle class="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />{/if}
      {hook.status === 'dispatching' ? 'Starting' : hook.status.replaceAll('_', ' ')}
    {/snippet}
    {#snippet summary()}{hook.outcome_partial ? 'Partial: ' : ''}{summaryText}{/snippet}
    {#snippet actions()}
      {#if hook.child_session_id && onViewSession}
        <button type="button" class="legacy-hook-link text-accent underline hover:text-accent-hover"
          onclick={() => onViewSession?.(hook.child_session_id!)}>Open session</button>
      {/if}
    {/snippet}
    {#snippet details()}
      <div class="details text-muted">
        {#if hook.task_id}
          <a class="legacy-hook-link text-accent hover:text-accent-hover" href="/tasks/{encodeURIComponent(hook.task_id)}">Open task</a>
        {/if}
      </div>
      {#if hook.outcome_partial}
        <p class="mt-3 text-xs text-warning">Partial outcome — processing was not completed.</p>
      {/if}
      {#if outcome}
        {#if hook.result_truncated}
          <p class="mt-3 text-xs text-muted">
            Result shortened using the delegate result limit.
          </p>
        {/if}
        <div class="chat-markdown prose prose-sm mt-3 max-h-72 max-w-none overflow-y-auto break-words">
          {@html renderMarkdown(outcome)}
        </div>
      {:else if hook.outcome_available === false}
        <p class="mt-3 text-sm text-muted">No final response was available.</p>
      {/if}
    {/snippet}
  </CollapsibleNoticeCard>
{/if}

<style>
  .details { display: flex; align-items: center; gap: 0.5rem; margin-top: 0.5rem; flex-wrap: wrap; font-size: 0.8rem; line-height: 1.25rem; }
  a { text-decoration: underline; }
</style>
