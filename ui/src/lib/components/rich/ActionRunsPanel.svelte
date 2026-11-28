<script lang="ts">
  import '$lib/theme/primitives.css';
  import { onMount } from 'svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import Sheet from '$lib/components/ui/Sheet.svelte';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import DataTable from '$lib/components/ui/DataTable.svelte';
  import { actionInputLabel, getActionsContext, type ActionDefinition, type DocumentActionClient } from './actions';
  import { createActionsRuntime } from './actions-runtime';
  import { getLiveContext } from './live-data';
  import ActionRunFile from './ActionRunFile.svelte';
  import ActionControl from './ActionControl.svelte';
  import ActionConversationLink from './ActionConversationLink.svelte';
  import MessageSquare from 'lucide-svelte/icons/message-square';
  import type { ActionFileRef } from './actions';
  export let id: string;
  export let definitions: Record<string, ActionDefinition>;
  export let client: DocumentActionClient | null | undefined = undefined;
  const context = getActionsContext();
  const state = context?.state;
  const runtime = context ? createActionsRuntime(context.state, getLiveContext()) : null;
  if (context) context.runtime = runtime;
  $: runtime?.configure(id, definitions, client);
  onMount(() => {
    runtime?.start();
    return () => {
      runtime?.dispose();
      if (context?.runtime === runtime) context.runtime = null;
    };
  });
  $: selected = $state?.items.find(run => run.run_id === $state?.selected);
</script>

{#if context && $state}
  <Sheet open={$state.open} onClose={() => runtime?.open(false)} side="right" label="Actions">
    {#snippet header()}<h2 class="text-lg font-semibold">Actions</h2>{/snippet}
    <div class="flex flex-col gap-4">
      <div class="flex flex-wrap gap-2">
        {#if selected}<Button variant="secondary" onclick={() => runtime?.open(true)}>All runs</Button>{/if}
        <Button variant="secondary" onclick={() => runtime?.reload()}>Refresh</Button>
        <Button variant="ghost" onclick={() => runtime?.open(false)}>Close</Button>
      </div>
      {#if $state.error}<p class="text-sm text-danger" role="alert">{$state.error}</p>{/if}
      {#if !selected && $state.canAct}
        <section aria-label="Run an action" class="flex flex-col gap-3">
          {#each Object.entries($state.definitions) as [name, definition]}
            <details>
              <summary class="inline-flex cursor-pointer items-center gap-1.5 text-sm font-semibold">{#if definition.chat}<MessageSquare size={14} aria-hidden="true" />{/if}{definition.label}</summary>
              <ActionControl {name} />
            </details>
          {/each}
        </section>
      {/if}
      {#if selected}
        <section aria-label="Action run" class="flex flex-col gap-3">
          <h3 class="text-lg font-semibold">{$state.definitions[selected.action]?.label ?? selected.action}</h3>
          <StatusBadge status={selected.status} />
          <p class="text-sm text-secondary">{selected.guest_label ?? selected.triggered_by.replace(/^user:/, '')} · {selected.surface} · {new Date(selected.created_at).toLocaleString()}</p>
          {#if selected.owner_attention}<p class="text-sm text-warning" role="status">Waiting for the owner: {selected.owner_attention.replaceAll('_', ' ')}.</p>{/if}
          <dl class="grid grid-cols-1 gap-2 text-sm">
            {#each Object.entries(selected.inputs) as [name, value]}
              <div><dt class="text-muted">{actionInputLabel(name)}</dt><dd class="break-words">
                {#if Array.isArray(value) && value.length && value.every(item => item && typeof item === 'object' && 'artifact_id' in item)}
                  {#each value as file}<ActionRunFile run={selected.run_id} file={file as ActionFileRef} />{/each}
                {:else}{typeof value === 'string' ? value : JSON.stringify(value)}{/if}
              </dd></div>
            {/each}
          </dl>
          <ol class="flex flex-col gap-3" aria-label="Run steps">
            {#each selected.steps as step}
              <li class="flex flex-wrap items-center justify-between gap-2"><span class="text-sm">{step.name} · {step.type}</span><StatusBadge status={step.status} /></li>
            {/each}
          </ol>
          {#if selected.outcome_summary}<p class="text-sm">{selected.outcome_summary}</p>{/if}
          {#if selected.error}<p class="text-sm text-danger" role="alert">{selected.error}</p>{/if}
           {#if $state.canInspect && selected.task_id}
             <Button variant="link" onclick={() => window.location.assign(`/tasks/${encodeURIComponent(selected!.task_id!)}`)}>Inspect task</Button>
           {/if}
           {#if selected.conversation_id}<ActionConversationLink conversationId={selected.conversation_id} />{/if}
        </section>
      {:else if $state.items.length}
        <DataTable rows={$state.items} rowKey={run => run.run_id} label="Action runs"
          columns={[{ key: 'action', label: 'Action' }, { key: 'who', label: 'Who' }, { key: 'time', label: 'Time' }, { key: 'status', label: 'Status' }, { key: 'result', label: 'Result' }]}>
          {#snippet cell(run, column)}
            {#if column.key === 'action'}
              <Button variant="link" size="inline" onclick={() => runtime?.open(true, run.run_id)}>{$state.definitions[run.action]?.label ?? run.action}</Button>
            {:else if column.key === 'who'}
              <span class="text-xs">{run.guest_label ? `Guest ${run.guest_label}` : run.triggered_by.replace(/^user:/, '')} · {run.surface}{run.share_id ? ` ${run.share_id.slice(-4)}` : ''}</span>
            {:else if column.key === 'time'}<span class="text-xs">{new Date(run.created_at).toLocaleString()}</span>
            {:else if column.key === 'status'}<StatusBadge status={run.status} />
            {:else}<span class="flex flex-wrap items-center gap-2"><span class="text-xs">{run.error ?? run.outcome_summary ?? '—'}</span>{#if run.conversation_id}<ActionConversationLink conversationId={run.conversation_id} />{/if}</span>{/if}
          {/snippet}
        </DataTable>
      {:else}<p class="text-sm text-muted">No action runs yet.</p>{/if}
    </div>
  </Sheet>
{/if}
