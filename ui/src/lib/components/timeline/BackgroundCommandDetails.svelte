<script module lang="ts">
  /** Output refresh interval while the command runs and its details are open. */
  export const COMMAND_DETAIL_POLL_MS = 3_000;
</script>

<script lang="ts">
  import { api } from '$lib/api/client';
  import type { BackgroundCommandDetail, BackgroundWorkItem } from '$lib/types/api';

  let { item, onViewSession } = $props<{
    item: BackgroundWorkItem;
    onViewSession?: (sessionId: string) => void;
  }>();
  let detail = $state<BackgroundCommandDetail | null>(null);
  let loading = $state(false);
  let error = $state('');
  let generation = 0;
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let inFlight: AbortController | null = null;

  const running = $derived(detail !== null && !detail.done && detail.status === 'running');

  function openSource(): void {
    if (item.session_id) onViewSession?.(item.session_id);
  }

  function clearPoll(): void {
    if (pollTimer !== null) clearTimeout(pollTimer);
    pollTimer = null;
  }

  function abortRead(): void {
    inFlight?.abort();
    inFlight = null;
  }

  $effect(() => {
    const conversationId = item.controller_conversation_id;
    const shellId = item.work_id;
    detail = null;
    void load(conversationId, shellId);
    // Collapsing the details or switching items abandons the open read.
    return () => {
      generation += 1;
      clearPoll();
      abortRead();
    };
  });

  async function load(conversationId: string, shellId: string): Promise<void> {
    const requestGeneration = ++generation;
    clearPoll();
    abortRead();
    const controller = new AbortController();
    inFlight = controller;
    loading = true;
    error = '';
    let keepPolling = false;
    try {
      const result = await api.conversations.backgroundCommand(conversationId, shellId, {
        signal: controller.signal,
      });
      if (requestGeneration !== generation) return;
      detail = result;
      keepPolling = !result.done && result.status === 'running';
    } catch (caught) {
      if (requestGeneration !== generation) return;
      error = caught instanceof Error ? caught.message : 'Could not load command details.';
    } finally {
      if (inFlight === controller) inFlight = null;
      if (requestGeneration === generation) loading = false;
    }
    // A failed read stops the refresh; the Refresh button retries it.
    if (keepPolling) {
      pollTimer = setTimeout(() => {
        pollTimer = null;
        void load(conversationId, shellId);
      }, COMMAND_DETAIL_POLL_MS);
    }
  }

  function formatDuration(seconds: number): string {
    const total = Math.max(0, Math.floor(seconds));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const rest = total % 60;
    if (hours > 0) return `${hours}h ${minutes}m`;
    if (minutes > 0) return `${minutes}m ${rest}s`;
    return `${rest}s`;
  }

  function statusText(value: BackgroundCommandDetail): string {
    if (value.status === 'killed') return 'Stopped';
    if (value.status === 'running') return 'Running';
    if (value.status === 'failed') return 'Failed';
    return 'Completed';
  }
</script>

<div class="mt-1 min-w-0 space-y-2 border-t border-separator pt-2 text-xs">
  <div class="flex flex-wrap items-center gap-2">
    <button type="button" class="min-h-10 rounded px-2 text-accent hover:text-accent-hover hover:bg-surface-hover disabled:opacity-50" disabled={loading} onclick={() => void load(item.controller_conversation_id, item.work_id)}>
      {loading ? 'Loading…' : 'Refresh details'}
    </button>
    {#if item.session_id && onViewSession}
      <button type="button" class="min-h-10 rounded px-2 text-accent hover:text-accent-hover hover:bg-surface-hover" onclick={openSource}>Open source session</button>
    {/if}
    {#if running}<span class="text-quiet" aria-live="off">Live · refreshes every {COMMAND_DETAIL_POLL_MS / 1000}s</span>{/if}
  </div>
  {#if error}<p role="alert" class="break-words text-danger">{error}</p>{/if}
  {#if detail}
    <pre class="max-w-full overflow-auto whitespace-pre-wrap break-words rounded bg-inset p-2 font-mono text-foreground" aria-label="Command">{detail.command}</pre>
    <dl class="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-muted">
      <dt>Status</dt>
      <dd>{statusText(detail)}{#if detail.exit_code !== null && detail.exit_code !== undefined}{` · exit ${detail.exit_code}`}{/if}</dd>
      <dt>Runtime</dt>
      <dd class="tabular-nums">{formatDuration(detail.runtime_seconds)}{#if running}{` · idle ${formatDuration(detail.idle_seconds)}`}{/if}</dd>
      <dt>Directory</dt><dd class="break-all font-mono">{detail.cwd ?? '—'}</dd>
      <dt>Executor</dt><dd class="break-all">{detail.executor_id}</dd>
      <dt>Process</dt><dd class="tabular-nums">{detail.pid ?? '—'}</dd>
      <dt>Shell</dt><dd class="break-all font-mono">{detail.shell_id}</dd>
    </dl>
    <p class="text-quiet">
      Latest output · {detail.output_chars.toLocaleString()} characters buffered{#if detail.trimmed_chars > 0}{' · earlier output trimmed'}{/if}
    </p>
    <pre class="max-h-48 max-w-full overflow-auto whitespace-pre-wrap break-words rounded bg-inset p-2 font-mono text-foreground" aria-label="Latest command output">{detail.output_tail || 'No output yet.'}</pre>
  {/if}
</div>
