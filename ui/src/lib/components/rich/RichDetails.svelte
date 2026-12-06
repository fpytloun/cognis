<script lang="ts">
  import '$lib/theme/primitives.css';
  import { onMount } from 'svelte';
  import ChevronDown from 'lucide-svelte/icons/chevron-down';
  import Button from '../ui/Button.svelte';
  import StatusBadge from '../ui/StatusBadge.svelte';
  import type { RichDetails, ArtifactDetail } from './details';
  import type { LiveContext, DocumentDataClient } from './live-data';
  import type { createActionsContext } from './actions';
  import { request } from '$lib/feedback/transport';
  import { formatAbsoluteTime } from '$lib/time';

  let { id, endpoint, live, actions, client, payload, onOpenRun, openLive = false, accessorConversationId = '' }: {
    id: string; endpoint: string; live: LiveContext;
    /** The reader's conversation, which a managed child's unpublished output needs. */
    accessorConversationId?: string;
    actions: ReturnType<typeof createActionsContext>; client?: DocumentDataClient;
    payload: unknown;
    onOpenRun?: () => void;
    /** Opens the Live status section, for the header's status dot. */
    openLive?: boolean;
  } = $props();
  const liveState = $derived(live.state);
  const actionState = $derived(actions.state);
  let loadedIdentity = '';
  let details = $state<RichDetails | null>(null);
  let error = $state('');
  let copied = $state(false);
  let mounted = $state(false);
  let reload = $state(0);
  let sourceOpen = $state(false);
  const failures = $derived(Object.entries($liveState.result?.blocks ?? {}).filter(([, block]) => !!block.error));
  const sources = $derived((payload as { data_sources?: Record<string, unknown> } | null)?.data_sources);
  const hasLiveData = $derived(Boolean(sources && Object.keys(sources).length));
  const firstPage = $derived((payload as { pages?: { id?: string }[] } | null)?.pages?.[0]?.id);
  onMount(() => { mounted = true; return () => { mounted = false; }; });
  $effect(() => {
    void id; void reload; void $liveState.result?.evaluated_at;
    if (!mounted) return;
    let active = true;
    const identity = `${endpoint}:${id}`;
    if (loadedIdentity !== identity) {
      details = null; sourceOpen = false; copied = false; loadedIdentity = identity;
    }
    // Details evaluates the bindings of one page for its errors: it waits until the viewer
    // has evaluated the shown page and then reuses that result. A share link's details
    // evaluate nothing.
    if (!client && hasLiveData && !$liveState.result && !$liveState.error) return;
    error = '';
    const params = new URLSearchParams({
      params: JSON.stringify($liveState.result?.params ?? {}), include_source: String(sourceOpen),
    });
    // Never every page: without a shown page (the viewer failed to start) the first one.
    const page = $liveState.page ?? firstPage;
    if (page) params.set('page', page);
    if (accessorConversationId) params.set('accessor_conversation_id', accessorConversationId);
    (client ? client.details?.() : request<RichDetails>(`${endpoint}/details?${params}`))?.then(value => {
      if (active) {
        if (!value.can_view_source) sourceOpen = false;
        details = value;
      }
    }).catch(caught => {
      if (active) {
        details = null;
        error = caught instanceof Error ? caught.message : 'Could not load details.';
      }
    });
    return () => { active = false; };
  });
  function titleAt(address: string): string {
    const keys = address.replace(/^\$\./, '').replace(/\[(\d+)\]/g, '.$1').split('.');
    let value = payload as Record<string, unknown> | undefined;
    for (const key of keys) value = value?.[key] as typeof value;
    return typeof value?.title === 'string' ? value.title : typeof value?.label === 'string' ? value.label : 'Untitled block';
  }
  async function refresh() { await live.refresh?.(); await actions.runtime?.reload(); reload++; }
  function viewSource() { sourceOpen = true; }
  async function copy() {
    try { await navigator.clipboard.writeText(details?.source ?? ''); copied = true; }
    catch { error = 'Could not copy source. Check clipboard permissions.'; }
  }
  const time = (value: string | null | undefined) => value ? formatAbsoluteTime(value) : 'Not evaluated';
</script>

<section aria-label="How this works" class="rich-details min-w-0 text-sm">
  {#if error}<p role="alert" class="text-danger">{error}</p><Button variant="ghost" size="sm" onclick={() => reload++}>Retry details</Button>{/if}
  {#if details}
    <p class="text-xs text-muted">Rich payload · {new Intl.NumberFormat().format(details.size_bytes)} bytes</p>
    <details>
      <summary>Data ({details.data.length})<ChevronDown aria-hidden="true" /></summary>
      <ul class="space-y-4">{#each details.data as entry}<li>{@render dependency(entry)}</li>{/each}</ul>
      {#if !details.data.length}<p class="text-muted">No declared data sources.</p>{/if}
      <h4 class="mt-4 font-medium">Linked artifacts</h4>
      <ul class="mt-3 space-y-4">{#each details.media as entry}<li>{@render dependency(entry)}</li>{/each}</ul>
      {#if !details.media.length}<p class="text-muted">No linked images.</p>{/if}
    </details>
  {/if}
  <details>
    <summary>Actions ({Object.keys($actionState.definitions).length})<ChevronDown aria-hidden="true" /></summary>
    <ul class="space-y-4">
      {#each Object.entries($actionState.definitions) as [name, action]}
        {@const last = $actionState.items.find(run => run.action === name)}
        <li class="space-y-1 break-words">
          <p class="font-medium">{action.label}</p>
          <p class="text-xs text-muted">Inputs: {Object.keys(action.inputs ?? {}).join(', ') || 'None'}</p>
          {#if last}
            <Button variant="link" size="inline" onclick={() => { onOpenRun?.(); actions.runtime?.open(true, last.run_id); }}>
              <span class="run-link"><StatusBadge status={last.status} /><span>{time(last.created_at)}</span></span>
            </Button>
          {:else}<p class="text-xs text-muted">No visible runs</p>{/if}
        </li>
      {/each}
    </ul>
    {#if $actionState.error}<p role="alert">{$actionState.error}</p>{/if}
  </details>
  <details open={failures.length > 0 || !!$liveState.error || openLive}>
    <summary>Live status{failures.length ? ` (${failures.length} ${failures.length === 1 ? 'error' : 'errors'})` : ''}<ChevronDown aria-hidden="true" /></summary>
    <p class="text-xs text-muted">Last evaluated: {time($liveState.result?.evaluated_at)}</p>
    {#if $liveState.error}<p role="alert" class="mt-2 break-words text-danger">{$liveState.error}</p>{/if}
    <ul class="mt-3 space-y-3">
      {#each failures as [address, block]}
        <li class="min-w-0 space-y-1">
          <p class="font-medium">{titleAt(address)}</p>
          <p class="break-all font-mono text-xs text-muted">{address}</p>
          <p class="whitespace-pre-wrap break-words text-xs text-danger">{details?.errors[address] ?? block.error}</p>
        </li>
      {/each}
    </ul>
    <Button variant="ghost" size="sm" class="mt-3" disabled={$liveState.loading} onclick={refresh}>{$liveState.loading ? 'Refreshing…' : 'Refresh now'}</Button>
  </details>
  {#if details?.can_view_source}
    <details>
      <summary>Source<ChevronDown aria-hidden="true" /></summary>
      <Button variant="ghost" size="sm" onclick={viewSource}>View source</Button>
      {#if sourceOpen && details.source !== null}
        <Button variant="ghost" size="sm" onclick={copy}>{copied ? 'Copied' : 'Copy JSON'}</Button>
        <pre aria-label="Rich payload JSON" class="mt-3 max-h-96 overflow-auto whitespace-pre-wrap break-all font-mono text-xs">{details.source}</pre>
      {/if}
    </details>
  {/if}
</section>

<style>
  .rich-details { display: grid; gap: 1.25rem; min-width: 0; font-size: .875rem; }
  /* Disclosure rows: a labelled row with a chevron, like the other detail panels. */
  .rich-details summary {
    display: flex; align-items: center; justify-content: space-between; gap: .5rem; min-height: 2.75rem; box-sizing: border-box;
    cursor: pointer; list-style: none; padding: .5rem .25rem; font-weight: 600; border-bottom: 1px solid rgb(var(--color-separator));
  }
  .rich-details summary::-webkit-details-marker { display: none; }
  .rich-details summary:focus-visible { outline: 2px solid rgb(var(--color-accent)); outline-offset: 2px; border-radius: .375rem; }
  .rich-details summary :global(svg) { width: 1rem; height: 1rem; flex: none; color: rgb(var(--color-muted)); transition: transform 150ms; }
  .rich-details details[open] > summary :global(svg) { transform: rotate(180deg); }
  @media (prefers-reduced-motion: reduce) { .rich-details summary :global(svg) { transition: none; } }
  .rich-details ul { margin: .75rem 0 0; padding: 0; list-style: none; }
  .rich-details li + li { margin-top: 1rem; }
  .rich-details :is(p, li, a, pre) { overflow-wrap: anywhere; }
  .rich-details p { margin: .5rem 0; }
  .rich-details :global(li > div), .rich-details p { font-size: .75rem; color: rgb(var(--color-muted)); }
  .rich-details :global(li > .font-medium) { font-size: .875rem; font-weight: 500; color: rgb(var(--color-foreground)); }
  .rich-details .text-danger { color: rgb(var(--color-danger)); }
  .rich-details .run-link { display: inline-flex; flex-wrap: wrap; align-items: center; gap: .5rem; }
  .rich-details pre { max-height: 24rem; overflow: auto; white-space: pre-wrap; font-size: .75rem; }
</style>

{#snippet dependency(entry: ArtifactDetail)}
  <p class="break-words font-medium">{entry.name}</p>
  <p class="break-words text-xs text-muted">{entry.format}</p>
  {#if entry.artifact_id}
    <p class="break-words text-xs">{entry.filename} · Revision {entry.revision}</p>
    <p class="text-xs text-muted">Changed {time(entry.changed_at)}</p>
    {#if entry.pinned !== null}<p class="text-xs text-muted">{entry.pinned ? 'Pinned' : 'Following latest'}</p>{/if}
    <a class="inline-block min-h-11 py-3 text-accent hover:underline" href={`/library/artifact/${encodeURIComponent(entry.artifact_id)}`}>Open artifact</a>
  {/if}
{/snippet}
