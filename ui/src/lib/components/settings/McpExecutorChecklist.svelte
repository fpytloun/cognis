<script lang="ts">
  import Badge from '$lib/components/ui/Badge.svelte';
  import type { ExecutorConfig } from '$lib/types/api';

  let {
    executors,
    selected = $bindable([]),
    blocker,
    disabled = false
  } = $props<{
    executors: ExecutorConfig[];
    selected?: string[];
    /** Why the executor's assignment cannot change, or null when it can. */
    blocker: (executor: ExecutorConfig) => string | null;
    disabled?: boolean;
  }>();

  function toggle(executorId: string, checked: boolean): void {
    selected = checked
      ? [...new Set([...selected, executorId])]
      : selected.filter((id: string) => id !== executorId);
  }
</script>

{#if executors.length === 0}
  <p class="text-sm text-muted">No executors available.</p>
{:else}
  <ul class="space-y-2" data-testid="mcp-executor-checklist">
    {#each executors as executor (executor.executor_id)}
      {@const blockedReason = blocker(executor)}
      {@const editable = blockedReason === null}
      <li>
        <label class="flex items-center gap-3 rounded-xl border border-separator bg-canvas/60 px-3 py-2 text-sm text-foreground {editable && !disabled ? 'cursor-pointer hover:bg-surface-hover' : 'opacity-70'}">
          <input
            type="checkbox"
            class="h-4 w-4 rounded border-control-border bg-canvas text-accent focus:ring-accent"
            checked={selected.includes(executor.executor_id)}
            disabled={!editable || disabled}
            onchange={(event) => toggle(executor.executor_id, event.currentTarget.checked)}
          />
          <span class="min-w-0 flex-1">
            <span class="block truncate font-medium">{executor.name || executor.executor_id}</span>
            <span class="block truncate text-xs text-quiet">{executor.executor_type} · {executor.shared ? 'Shared' : 'Private'}</span>
          </span>
          {#if executor.status !== 'active'}<Badge>{executor.status}</Badge>{/if}
          {#if blockedReason}<span class="max-w-[45%] text-right text-xs text-quiet">{blockedReason}</span>{/if}
        </label>
      </li>
    {/each}
  </ul>
{/if}
