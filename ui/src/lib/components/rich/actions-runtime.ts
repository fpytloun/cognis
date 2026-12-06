import { get, type Writable } from 'svelte/store';
import { request } from '$lib/feedback/transport';
import type { ActionDefinition, ActionRun, ActionState, DocumentActionClient, PendingAction } from './actions';
import type { LiveContext } from './live-data';

const FAILED_RUN = new Set(['failed', 'cancelled', 'rejected', 'denied', 'error']);
const POLL_MS = 1500, SAVED_MS = 2500;
const REFRESH_HINT = 'Refresh the data and try again.';

function privateActionClient(): DocumentActionClient {
  return {
    list: id => request(`/api/v1/deliverables/${encodeURIComponent(id)}/action-runs`),
    run: (id, action, input) => request(`/api/v1/deliverables/${encodeURIComponent(id)}/actions/${encodeURIComponent(action)}/runs`,
      { method: 'POST', body: JSON.stringify(input) }),
    upload: async (id, action, input, key, slot, file, progress) => {
      const { uploadActionFile } = await import('./action-upload');
      return uploadActionFile(`/api/v1/deliverables/${encodeURIComponent(id)}/actions/${encodeURIComponent(action)}/uploads/${encodeURIComponent(input)}?${new URLSearchParams({ idempotency_key: key, filename: file.name, slot: String(slot) })}`, file, progress);
    },
    file: (id, run, artifact) => request(`/api/v1/deliverables/${encodeURIComponent(id)}/action-runs/${encodeURIComponent(run)}/files/${encodeURIComponent(artifact)}`),
  };
}

export function createActionsRuntime(state: Writable<ActionState>, live?: LiveContext) {
  let client: DocumentActionClient | null = null, privateClient: DocumentActionClient | undefined;
  let id = '', identity = '', mounted = false, generation = 0;
  let stopLive = () => {}, poll: ReturnType<typeof setInterval> | undefined;
  const savedTimers = new Map<string, ReturnType<typeof setTimeout>>();
  function patch(pendingId: string, change: Partial<PendingAction>) {
    state.update(value => ({ ...value, pending: value.pending.map(item => item.id === pendingId ? { ...item, ...change } : item) }));
  }
  function drop(pendingId: string) {
    clearTimeout(savedTimers.get(pendingId)); savedTimers.delete(pendingId);
    state.update(value => ({ ...value, pending: value.pending.filter(item => item.id !== pendingId) }));
  }
  function saved(pendingId: string) {
    patch(pendingId, { phase: 'saved' });
    savedTimers.set(pendingId, setTimeout(() => drop(pendingId), SAVED_MS));
  }
  function failure(run: ActionRun): string {
    // The document's own check explains itself; refreshing would not change its answer.
    if (run.error_source === 'document' && run.error) return run.error;
    return `${run.error || 'The run did not complete.'} ${REFRESH_HINT}`;
  }
  // A completed run is only shown as saved once a data load that started after the completion was applied.
  function settle() {
    for (const item of get(state).pending) {
      if (item.phase !== 'running' || !item.runId) continue;
      const run = get(state).items.find(value => value.run_id === item.runId);
      if (!run) continue;
      if (FAILED_RUN.has(run.status)) patch(item.id, { phase: 'failed', error: failure(run) });
      else if (run.status !== 'completed') continue;
      else if (!live) saved(item.id);
      else {
        patch(item.id, { phase: 'syncing', mark: get(live.state).requested ?? 0 });
        void live.refresh?.();
      }
    }
    watchRuns();
  }
  function watchRuns() {
    const waiting = get(state).pending.some(item => item.phase === 'running');
    if (waiting && !poll && mounted) poll = setInterval(() => void reload(), POLL_MS);
    else if (!waiting && poll) { clearInterval(poll); poll = undefined; }
  }
  function syncData(data: { applied?: number; degraded?: number; requested?: number; loading: boolean; error: string }) {
    for (const item of get(state).pending) {
      if (item.phase !== 'syncing') continue;
      if ((data.applied ?? 0) > item.mark) saved(item.id);
      else if (!data.loading && (data.error ? (data.requested ?? 0) : (data.degraded ?? 0)) > item.mark) {
        patch(item.id, { phase: 'failed', error: `The run completed, but the data could not be reloaded. ${REFRESH_HINT}` });
      }
    }
  }
  async function reload() {
    if (!client || !id || !mounted) return;
    const epoch = generation;
    try {
      const result = await client.list(id);
      if (epoch !== generation) return;
      state.update(value => ({ ...value, items: result.items, canAct: result.can_act, canInspect: result.can_inspect, agentName: result.agent_name ?? null, error: '' }));
      settle();
    } catch (error) {
      if (epoch !== generation) return;
      state.update(value => ({ ...value, items: [], selected: null, canAct: false, error: error instanceof Error ? error.message : 'Could not load actions.' }));
    }
  }
  return {
    reload,
    configure(nextId: string, definitions: Record<string, ActionDefinition>, nextClient: DocumentActionClient | null | undefined) {
      const effectiveClient = nextClient === undefined ? (privateClient ??= privateActionClient()) : nextClient;
      const nextIdentity = JSON.stringify(definitions);
      if (identity === nextIdentity && client === effectiveClient) {
        // Following a newer revision of the same document keeps its runs and pending submissions;
        // the run list is shared by every revision of the document.
        if (id !== nextId) { id = nextId; void reload(); }
        return;
      }
      identity = nextIdentity; id = nextId; client = effectiveClient; generation++;
      state.update(value => ({ ...value, definitions, interactive: !!client, items: [], pending: [], canAct: false, error: '' }));
      void reload();
    },
    start() {
      mounted = true; void reload();
      stopLive = live ? live.state.subscribe(syncData) : () => {};
    },
    dispose() {
      mounted = false; generation++;
      stopLive(); stopLive = () => {};
      clearInterval(poll); poll = undefined;
      for (const timer of savedTimers.values()) clearTimeout(timer);
      savedTimers.clear();
      state.update(value => ({ ...value, definitions: {}, items: [], pending: [], interactive: false, canAct: false, open: false, selected: null }));
    },
    /** Shows a submitted action as pending at once, replacing an earlier attempt on the same target. */
    begin(action: string, fixed: Record<string, unknown>, values: Record<string, unknown>): string {
      const pendingId = crypto.randomUUID();
      const definition = get(state).definitions[action];
      const editable = Object.entries(definition?.inputs ?? {})
        .filter(([key, input]) => input.type !== 'file' && !Object.hasOwn(fixed, key)).map(([key]) => key);
      const target = JSON.stringify([action, fixed]);
      for (const stale of get(state).pending) if (JSON.stringify([stale.action, stale.fixed]) === target) drop(stale.id);
      state.update(value => ({ ...value, pending: [...value.pending, {
        id: pendingId, action, fixed, phase: 'submitting', runId: null, mark: 0, error: '',
        inputs: Object.fromEntries(editable.filter(key => key in values).map(key => [key, values[key]])),
        verb: editable.length ? 'Saving…' : 'Running…', done: editable.length ? 'Saved' : 'Done',
      }] }));
      return pendingId;
    },
    /** Reverts an attempt that was never admitted; the caller shows the error. */
    discard: drop,
    open(open: boolean, selected: string | null = null) {
      state.update(value => ({ ...value, open, selected }));
      if (open) void reload();
    },
    async upload(action: string, input: string, key: string, slot: number, file: File, progress: (value: number) => void) {
      if (!client || !get(state).canAct) throw new Error('Uploading is not permitted.');
      return client.upload(id, action, input, key, slot, file, progress);
    },
    async file(run: string, artifact: string) {
      if (!client) throw new Error('Action files are unavailable.');
      return client.file(id, run, artifact);
    },
    async run(action: string, inputs: Record<string, unknown>, params: Record<string, unknown>, idempotencyKey: string, pendingId?: string) {
      if (!client || !get(state).canAct) throw new Error('Running actions is not permitted.');
      const epoch = generation;
      const result = await client.run(id, action, { inputs, params, idempotency_key: idempotencyKey });
      if (epoch === generation) {
        state.update(value => ({ ...value, items: [result, ...value.items.filter(run => run.run_id !== result.run_id)] }));
        if (pendingId) { patch(pendingId, { phase: 'running', runId: result.run_id }); settle(); }
      }
      return result;
    },
  };
}
