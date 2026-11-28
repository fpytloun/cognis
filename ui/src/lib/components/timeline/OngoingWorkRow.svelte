<script lang="ts">
  import { tick } from 'svelte';
  import { chatNavigation, followConversationLink } from '$lib/chat-v2/navigation';
  import ChevronDown from 'lucide-svelte/icons/chevron-down';
  import ChevronRight from 'lucide-svelte/icons/chevron-right';
  import LoaderCircle from 'lucide-svelte/icons/loader-circle';
  import Play from 'lucide-svelte/icons/play';
  import Square from 'lucide-svelte/icons/square';
  import Button from '$lib/components/ui/Button.svelte';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import TodoProgressPopover from '$lib/components/TodoProgressPopover.svelte';
  import BackgroundCommandDetails from './BackgroundCommandDetails.svelte';
  import { api } from '$lib/api/client';
  import { statusPresentation } from '$lib/status';
  import { refreshBackgroundWork } from '$lib/stores/backgroundWork';
  import { now } from '$lib/stores/now';
  import { formatRelativeTime } from '$lib/time';
  import type { BackgroundWorkAction, BackgroundWorkActionResult, BackgroundWorkItem } from '$lib/types/api';

  const navigation = chatNavigation();

  let {
    item,
    expanded = false,
    onToggleExpanded,
    onViewSession,
    onActionApplied,
  }: {
    item: BackgroundWorkItem;
    expanded?: boolean;
    onToggleExpanded?: () => void;
    onViewSession?: (sessionId: string) => void;
    onActionApplied?: (item: BackgroundWorkItem, result: BackgroundWorkActionResult) => void;
  } = $props();

  const stopLabels: Record<BackgroundWorkItem['kind'], string> = {
    task: 'Stop this task?',
    managed_conversation: 'Stop the running turn?',
    delegated_session: 'Stop this session?',
    background_command: 'Stop this command?',
    loop: 'Stop this loop?',
    goal: 'Stop this goal?',
  };

  let row = $state<HTMLElement | null>(null);
  let confirming = $state(false);
  let pending = $state<BackgroundWorkAction | null>(null);
  let error = $state('');

  const canStop = $derived(item.actions.includes('stop'));
  const canRunNow = $derived(item.actions.includes('run_now'));
  const isCommand = $derived(item.kind === 'background_command');
  const isScheduled = $derived(item.kind === 'loop' || item.kind === 'goal');
  const isExpandable = $derived(isCommand || isScheduled);
  // Tasks report "ready" while waiting for a worker; that is queued, not done.
  const status = $derived(statusPresentation(item.status === 'ready' ? 'queued' : item.status));
  const detailLine = $derived(
    item.subtitle || `${item.agent_id}${item.agent_profile_id ? ` · ${item.agent_profile_id}` : ''}`,
  );
  const nextRun = $derived(item.next_run_at ? relativeNextRun(item.next_run_at, $now) : null);
  const nextRunAt = $derived(item.next_run_at ? formatTime(item.next_run_at) : null);
  const expiresAt = $derived(item.expires_at ? formatTime(item.expires_at) : null);

  function relativeNextRun(value: string, nowMs: number): string | null {
    const due = Date.parse(value);
    if (!Number.isFinite(due)) return null;
    // A due run waits for the conversation to be idle; it is not in the past.
    return due <= nowMs ? 'due now' : formatRelativeTime(value, new Date(nowMs));
  }

  function formatTime(value: string): string | null {
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return null;
    return parsed.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
  }

  function focusIn(selector: string): void {
    row?.querySelector<HTMLElement>(selector)?.focus();
  }

  async function askStop(): Promise<void> {
    error = '';
    confirming = true;
    await tick();
    focusIn('[data-confirm-stop]');
  }

  async function cancelStop(): Promise<void> {
    confirming = false;
    await tick();
    focusIn('[data-stop]');
  }

  async function perform(action: BackgroundWorkAction): Promise<void> {
    if (pending) return;
    pending = action;
    error = '';
    try {
      const result = await api.conversations.backgroundWorkAction(
        item.controller_conversation_id,
        item.kind,
        item.work_id,
        action,
      );
      confirming = false;
      onActionApplied?.(item, result);
      refreshBackgroundWork();
      await tick();
      // The control that had focus is gone once the item has no actions left.
      if (row?.isConnected && !row.contains(document.activeElement)) focusIn('a, button');
    } catch (caught) {
      error = caught instanceof Error && caught.message
        ? caught.message
        : `Could not ${action === 'stop' ? 'stop' : 'run'} ${item.title}.`;
      await tick();
      focusIn(action === 'stop' ? (confirming ? '[data-confirm-stop]' : '[data-stop]') : '[data-run-now]');
    } finally {
      pending = null;
    }
  }

  function viewSession(): void {
    if (item.session_id) onViewSession?.(item.session_id);
  }
</script>

<article
  bind:this={row}
  class="w-full max-w-full min-w-0 overflow-hidden rounded-lg border border-separator bg-inset/35 px-3 py-1.5"
  aria-label={item.title}
>
  <div class="flex min-h-10 min-w-0 items-center gap-2">
    <div class="min-w-0 flex-1">
      {#if isExpandable}
        <Button
          variant="link"
          size="inline"
          class="w-full min-w-0 gap-1 font-medium"
          aria-expanded={expanded}
          onclick={() => onToggleExpanded?.()}
        >
          {#if expanded}
            <ChevronDown class="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          {:else}
            <ChevronRight class="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          {/if}
          <span class="scrollbar-hidden-x block min-w-0" title={item.title}>{item.title}</span>
        </Button>
      {:else if item.kind === 'task' && item.task_id}
        <a class="block min-w-0 text-sm font-medium text-accent hover:text-accent-hover" href={`/tasks/${item.task_id}`}>
          <span class="scrollbar-hidden-x block min-w-0" title={item.title}>{item.title}</span>
        </a>
      {:else if item.kind === 'managed_conversation' && item.target_conversation_id}
        <a
          class="block min-w-0 text-sm font-medium text-accent hover:text-accent-hover"
          href={`/chat/${item.target_conversation_id}`}
          onclick={(event) => followConversationLink(event, item.target_conversation_id!, navigation)}
        >
          <span class="scrollbar-hidden-x block min-w-0" title={item.title}>{item.title}</span>
        </a>
      {:else if item.session_id && onViewSession}
        <Button variant="link" size="inline" class="w-full min-w-0 font-medium" onclick={viewSession}>
          <span class="scrollbar-hidden-x block min-w-0" title={item.title}>{item.title}</span>
        </Button>
      {:else}
        <p class="min-w-0 text-sm font-medium text-foreground">
          <span class="scrollbar-hidden-x block min-w-0" title={item.title}>{item.title}</span>
        </p>
      {/if}
      <div class="flex min-w-0 items-center gap-2">
        {#if item.kind === 'managed_conversation' || item.kind === 'delegated_session'}
          <TodoProgressPopover todos={item.todos} size="sm" class="shrink-0 text-success" label={`${item.title} todo progress`} />
        {/if}
        <p class="scrollbar-hidden-x min-w-0 flex-1 text-xs text-quiet" title={detailLine}>
          {[detailLine, nextRun && `next ${nextRun}`].filter(Boolean).join(' · ')}
        </p>
      </div>
    </div>
    <span class="shrink-0"><StatusBadge status={item.status} presentation={status} /></span>
    {#if canRunNow}
      <Button
        variant="ghost"
        size="icon"
        class="shrink-0"
        data-run-now
        aria-label={`Run ${item.title} now`}
        title="Run now"
        disabled={pending !== null}
        onclick={() => void perform('run_now')}
      >
        {#if pending === 'run_now'}
          <LoaderCircle class="h-4 w-4 animate-spin" aria-hidden="true" />
        {:else}
          <Play class="h-4 w-4" aria-hidden="true" />
        {/if}
      </Button>
    {/if}
    {#if canStop && !confirming}
      <Button
        variant="ghost"
        size="icon"
        class="shrink-0 hover:text-danger"
        data-stop
        aria-label={`Stop ${item.title}`}
        title="Stop"
        disabled={pending !== null}
        onclick={() => void askStop()}
      >
        <Square class="h-4 w-4" aria-hidden="true" />
      </Button>
    {/if}
  </div>

  {#if canStop && confirming}
    <div class="flex min-w-0 flex-wrap items-center justify-end gap-2 border-t border-separator py-1.5" role="group" aria-label={`Confirm stopping ${item.title}`}>
      <p class="min-w-0 flex-1 text-xs text-secondary">{stopLabels[item.kind]}</p>
      <Button variant="ghost" disabled={pending !== null} onclick={() => void cancelStop()}>Keep running</Button>
      <Button variant="danger" data-confirm-stop disabled={pending !== null} onclick={() => void perform('stop')}>
        {#if pending === 'stop'}
          <LoaderCircle class="mr-1 h-3.5 w-3.5 animate-spin" aria-hidden="true" />Stopping…
        {:else}
          Stop
        {/if}
      </Button>
    </div>
  {/if}
  {#if error}<p role="alert" class="break-words pb-1 text-xs text-danger">{error}</p>{/if}

  {#if isCommand && expanded}
    <BackgroundCommandDetails {item} {onViewSession} />
  {:else if isScheduled && expanded}
    <dl class="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-0.5 border-t border-separator py-1.5 text-xs">
      {#if nextRunAt}
        <dt class="text-quiet">Next run</dt>
        <dd class="min-w-0 text-secondary">{nextRunAt}</dd>
      {/if}
      {#if expiresAt}
        <dt class="text-quiet">Expires</dt>
        <dd class="min-w-0 text-secondary">{expiresAt}</dd>
      {/if}
      {#if item.status === 'failed'}
        <dt class="text-quiet">Failed</dt>
        <dd class="min-w-0 text-danger">Stopped after failed iterations. Run it to resume.</dd>
      {/if}
    </dl>
  {/if}
</article>
