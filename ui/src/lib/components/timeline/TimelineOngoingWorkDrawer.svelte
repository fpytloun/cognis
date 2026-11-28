<script module lang="ts">
  type DrawerBody = typeof import('./OngoingWorkDrawerBody.svelte').default;

  // The expanded body (rows, details, controls) loads on first open so only
  // the summary line stays on the chat critical path. Once loaded, every
  // drawer renders it synchronously.
  let loadedBody: DrawerBody | null = null;

  export async function loadOngoingWorkDrawerBody(): Promise<DrawerBody> {
    loadedBody ??= (await import('./OngoingWorkDrawerBody.svelte')).default;
    return loadedBody;
  }
</script>

<script lang="ts">
  import { tick } from 'svelte';
  import ChevronDown from 'lucide-svelte/icons/chevron-down';
  import ChevronUp from 'lucide-svelte/icons/chevron-up';
  import LoaderCircle from 'lucide-svelte/icons/loader-circle';
  import { backgroundWorkItemIsRunning, groupBackgroundWork } from '$lib/ongoing-work';
  import type { TodoSnapshotItem } from '$lib/todos';
  import type { BackgroundWorkActionResult, BackgroundWorkItem } from '$lib/types/api';

  let {
    todos,
    work,
    truncated = false,
    open = $bindable(false),
    onViewSession,
  } = $props<{
    todos: TodoSnapshotItem[];
    work: BackgroundWorkItem[];
    truncated?: boolean;
    open?: boolean;
    onViewSession?: (sessionId: string) => void;
  }>();

  const finishedStatuses = new Set(['cancelled', 'killed', 'completed', 'failed', 'stopped']);

  // A successful control applies to the exact item object it was taken on.
  // The next projection read replaces that object, so its state wins again.
  let applied = $state(new Map<string, { source: BackgroundWorkItem; status: string; hidden: boolean }>());
  let expandedCommandId = $state<string | null>(null);
  let toggleButton = $state<HTMLButtonElement | null>(null);
  // Expanded content must not contribute to the panel's minimum height.
  let summaryHeight = $state<number | undefined>(undefined);
  let Body = $state<DrawerBody | null>(loadedBody);

  $effect(() => {
    if (open && !Body) void loadOngoingWorkDrawerBody().then((component) => { Body = component; });
  });

  const visibleWork = $derived(work.flatMap((item: BackgroundWorkItem) => {
    const override = applied.get(item.work_id);
    if (!override || override.source !== item) return [item];
    if (override.hidden) return [];
    return [{ ...item, status: override.status, actions: [] }];
  }));
  const activeTodos = $derived(todos.filter((todo: TodoSnapshotItem) => !['completed', 'cancelled'].includes(todo.status)));
  const groups = $derived(groupBackgroundWork(visibleWork));
  const runningCount = $derived(visibleWork.filter(backgroundWorkItemIsRunning).length);
  // A failed loop no longer fires; keep it visible in the collapsed summary.
  const failedLoopCount = $derived(
    visibleWork.filter((item: BackgroundWorkItem) => item.kind === 'loop' && item.status === 'failed').length,
  );
  const summaryParts = $derived([
    ...(runningCount > 0 ? [`${runningCount} running`] : []),
    ...(failedLoopCount > 0 ? [`${failedLoopCount} failed`] : []),
    ...groups.map((group) => `${group.items.length} ${summaryNoun(group.id, group.items.length)}`),
    ...(activeTodos.length > 0 ? [`${activeTodos.length} open todo${activeTodos.length === 1 ? '' : 's'}`] : []),
  ]);

  function summaryNoun(id: string, count: number): string {
    const singular = { scheduled: 'loop or goal', tasks: 'task', sessions: 'session', commands: 'command' }[id] ?? 'item';
    if (count === 1) return singular;
    return id === 'scheduled' ? 'loops and goals' : `${singular}s`;
  }

  function onActionApplied(item: BackgroundWorkItem, result: BackgroundWorkActionResult): void {
    const next = new Map(applied);
    next.set(item.work_id, {
      source: item,
      status: result.status,
      hidden: result.action === 'stop' && finishedStatuses.has(result.status),
    });
    applied = next;
    if (next.get(item.work_id)?.hidden) {
      if (expandedCommandId === item.work_id) expandedCommandId = null;
      // The focused control left with its row.
      void tick().then(() => toggleButton?.focus());
    }
  }
</script>

{#if todos.length > 0 || work.length > 0}
  <section class="grid grid-cols-[minmax(0,1fr)] grid-rows-[auto_minmax(0,1fr)] overflow-hidden rounded-xl border border-separator bg-surface/40"
    style:min-height={summaryHeight === undefined ? 'auto' : `${summaryHeight + 2}px`}>
    <button
      bind:this={toggleButton}
      bind:clientHeight={summaryHeight}
      class="flex min-h-10 w-full items-center justify-between gap-3 px-3 py-2 text-left text-sm transition hover:bg-surface-hover"
      type="button"
      aria-expanded={open}
      onclick={() => { open = !open; }}
    >
      <span class="scrollbar-hidden-x min-w-0 text-secondary">
        <span class="font-medium text-foreground">Ongoing work</span>
        {#if summaryParts.length > 0}<span class="text-quiet tabular-nums"> · {summaryParts.join(' · ')}</span>{/if}
      </span>
      <span class="flex shrink-0 items-center gap-2">
        {#if runningCount > 0}
          <LoaderCircle class="h-3.5 w-3.5 animate-spin text-info" aria-label="Background work active" />
        {/if}
        {#if open}
          <ChevronUp class="h-3.5 w-3.5 text-quiet" aria-hidden="true" />
        {:else}
          <ChevronDown class="h-3.5 w-3.5 text-quiet" aria-hidden="true" />
        {/if}
      </span>
    </button>

    {#if open && Body}
      <Body
        {todos}
        hasWork={work.length > 0}
        {groups}
        {truncated}
        {expandedCommandId}
        onToggleExpanded={(workId: string) => { expandedCommandId = expandedCommandId === workId ? null : workId; }}
        {onViewSession}
        {onActionApplied}
      />
    {/if}
  </section>
{/if}
