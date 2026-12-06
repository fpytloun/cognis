<script lang="ts">
  import { onMount } from 'svelte';
  import Pencil from 'lucide-svelte/icons/pencil';
  import Trash2 from 'lucide-svelte/icons/trash-2';
  import { api } from '$lib/api/client';
  import {
    defaultRecovery, routeTargetAccess, routeTargetAccessLabel,
    type InferenceRoute, type InferenceRouteConfig, type InferenceRouteScope
  } from '$lib/inference-routes';
  import type { LLMProvider } from '$lib/types/api';
  import { confirmAction } from '$lib/stores/confirm';
  import Badge from '$lib/components/ui/Badge.svelte';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import Card from '$lib/components/ui/Card.svelte';
  import Input from '$lib/components/ui/Input.svelte';
  import SegmentedControl from '$lib/components/ui/SegmentedControl.svelte';
  import RouteTargetPicker from './RouteTargetPicker.svelte';
  import { useSectionConnectivity } from '$lib/connectivity-section.svelte';

  let { providers, canManageGlobal = false, readOnly = false, onchange = () => {} }: {
    providers: LLMProvider[];
    /** Administrators manage global routes; everyone manages their private ones. */
    canManageGlobal?: boolean;
    /** Viewer accounts only read routes. */
    readOnly?: boolean;
    onchange?: (routes: InferenceRoute[]) => void;
  } = $props();
  const manageable = (route: InferenceRoute) =>
    !readOnly && (canManageGlobal || route.owner_scope === 'user');
  let routes = $state<InferenceRoute[]>([]);
  let editing = $state<InferenceRoute | null>(null);
  let draft = $state<InferenceRouteConfig | null>(null);
  let draftScope = $state<InferenceRouteScope>('user');
  let draftBaseline = $state('');
  let busy = $state(false);
  let error = $state('');
  let formError = $state('');
  // A failed route load is hidden while the global connection banner applies
  // and reloads when the connection is restored. Save/delete errors always show.
  let loadFailed = $state(false);
  const net = useSectionConnectivity({ hasError: () => loadFailed, retry: () => load() });
  const options = $derived(providers.flatMap(provider =>
    [...new Set([
      ...provider.models.map(model => model.model_id),
      ...(typeof provider.config?.default_model === 'string' ? [provider.config.default_model] : [])
    ])].map(modelId => ({
      value: `${provider.provider_id}/${modelId}`, modelId,
      providerId: provider.provider_id, label: `${provider.display_name} · ${modelId}`,
      access: routeTargetAccessLabel[routeTargetAccess(provider.provider_id, providers)]
    }))
  ));
  const scopeOptions: { value: InferenceRouteScope; label: string }[] = [
    { value: 'user', label: 'Private' },
    { value: 'global', label: 'Global' }
  ];
  const draftAccess = $derived(draft?.targets.map(target =>
    target.provider_id ? routeTargetAccess(target.provider_id, providers) : null
  ) ?? []);
  function draftState() { return JSON.stringify({ draft, draftScope }); }

  // Only the latest list request may replace the routes.
  let loadRequest = 0;
  async function load() {
    const request = ++loadRequest;
    try {
      const next = (await api.inferenceRoutes.list()).routes;
      if (request !== loadRequest) return;
      routes = next;
      onchange(routes);
      loadFailed = false;
    } catch (e) {
      if (request !== loadRequest) return;
      loadFailed = true;
      error = e instanceof Error ? e.message : 'Unable to load routes';
    }
  }
  onMount(load);
  function edit(route: InferenceRoute | null) {
    editing = route;
    const next: InferenceRouteConfig = route ? structuredClone($state.snapshot(route.config)) : {
      name: '', targets: [{ provider_id: '', model: '', priority: 0 }],
      recovery: {...defaultRecovery}
    };
    next.recovery ??= {...defaultRecovery};
    draft = next;
    draftScope = route?.owner_scope ?? 'user';
    draftBaseline = draftState();
    formError = '';
  }
  function close() {
    draft = null;
    editing = null;
  }
  async function save() {
    if (!draft) return;
    if (draft.targets.some(target => !target.provider_id || !target.model)) {
      formError = 'Choose a model for every target.';
      return;
    }
    if (draftScope === 'global' && !draftAccess.includes('shared')) {
      formError = 'A global route needs at least one shared provider target.';
      return;
    }
    busy = true; formError = '';
    try {
      if (editing) await api.inferenceRoutes.update(editing, draft, draftScope);
      else await api.inferenceRoutes.create(draft, draftScope);
    } catch (e) {
      formError = e instanceof Error ? e.message : 'Unable to save route';
      return;
    } finally { busy = false; }
    close();
    await load();
  }
  async function remove(route: InferenceRoute) {
    if (!await confirmAction({
      title: `Delete ${route.reference}?`,
      message: 'Agents and system roles referencing this route will stop working until reconfigured.',
      confirmLabel: 'Delete route'
    })) return;
    error = '';
    try { await api.inferenceRoutes.remove(route); await load(); }
    catch (e) { error = e instanceof Error ? e.message : 'Unable to delete route'; }
  }
  function targetSummary(route: InferenceRoute): string {
    return [...route.config.targets]
      .sort((a, b) => a.priority - b.priority)
      .map(target => {
        const access = routeTargetAccess(target.provider_id, providers);
        const suffix = access === 'shared' ? '' : ` (${routeTargetAccessLabel[access].toLowerCase()})`;
        return `${target.provider_id}/${target.model}${suffix}`;
      })
      .join(' → ');
  }
</script>

<Card class="p-5 space-y-4">
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div><h2 class="text-lg font-semibold text-strong">Named inference routes</h2>
      <p class="text-sm text-muted">Sticky LLM sessions with provider fallback. Use <code>cognis/name</code> in agents, system roles, or proxy clients.</p>
    </div>
    {#if !readOnly}<Button size="sm" onclick={() => edit(null)} disabled={busy}>Add route</Button>{/if}
  </div>
  {#if error && !(loadFailed && net.hideErrors)}<p role="alert" class="text-sm text-danger">{error}</p>{/if}
  {#if routes.length === 0 && !loadFailed}
    <p class="rounded-2xl border border-dashed border-separator px-4 py-6 text-center text-sm text-muted">No named routes yet.</p>
  {:else}
    <ul class="space-y-2">
      {#each routes as route (route.route_id)}
        <li class="flex items-center justify-between gap-3 rounded-2xl border border-separator bg-canvas/70 px-4 py-3">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <p class="font-mono text-sm text-strong">{route.reference}</p>
              <Badge>{route.owner_scope === 'user' ? 'Private' : 'Global'}</Badge>
            </div>
            <p class="mt-1 truncate text-xs text-muted" title={targetSummary(route)}>{targetSummary(route)}</p>
          </div>
          {#if manageable(route)}
          <div class="flex shrink-0 gap-2">
            <Button size="icon" variant="secondary" title="Edit route" aria-label={`Edit ${route.reference}`} onclick={() => edit(route)}>
              <Pencil class="h-4 w-4" aria-hidden="true" />
            </Button>
            <Button size="icon" variant="danger" title="Delete route" aria-label={`Delete ${route.reference}`} onclick={() => remove(route)}>
              <Trash2 class="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
          {/if}
        </li>
      {/each}
    </ul>
  {/if}
</Card>

{#if draft}
  {@const title = editing ? `Edit ${editing.reference}` : 'New inference route'}
  {#snippet header()}
    <h2 class="text-lg font-semibold text-strong">{title}</h2>
    {#if editing}<p class="mt-1 text-xs text-quiet">Revision {editing.revision}</p>{/if}
  {/snippet}
  {#snippet footer()}
    <div class="flex justify-end gap-2">
      <Button variant="secondary" size="sm" type="button" onclick={close} disabled={busy}>Cancel</Button>
      <Button size="sm" type="submit" form="inference-route-form" disabled={busy}>{busy ? 'Saving…' : 'Save route'}</Button>
    </div>
  {/snippet}
  <BlockingDialog label={title} panelClass="max-w-2xl" onClose={close} dismissible={!busy}
    backdropDismissible={draftState() === draftBaseline} {header} {footer}>
    <form id="inference-route-form" onsubmit={(e) => {e.preventDefault(); void save();}} class="space-y-4">
      <label class="block space-y-1 text-sm text-foreground"><span>Route name</span>
        <Input required pattern={'[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}'} bind:value={draft.name} />
      </label>
      <div class="space-y-2">
        {#if canManageGlobal}
          <SegmentedControl label="Route visibility" options={scopeOptions} value={draftScope} disabled={busy}
            onchange={(value) => { draftScope = value; }} />
        {/if}
        <p class="text-xs text-muted">
          {draftScope === 'global'
            ? 'Every user can use this route. Each user is served only by the targets they may use: shared targets for everyone, private targets for their owner only.'
            : 'Only you can use this route.'}
        </p>
      </div>
      <p class="text-xs text-muted">Lower priority runs first. Equal priorities balance new sessions; established sessions keep their target.</p>
      {#each draft.targets as target, index}
        {@const access = draftAccess[index]}
        <div class="grid grid-cols-[1fr_6rem_auto] items-end gap-2">
          <RouteTargetPicker {options} value={`${target.provider_id}/${target.model}`} label={`Target ${index + 1}`} disabled={busy}
              onchange={(value) => {
                const selected = options.find(o => o.value === value);
                if (selected) {
                  target.provider_id = selected.providerId; target.model = selected.modelId;
                  if (draft && index === 0 && !draft.name.trim()) {
                    draft.name = selected.modelId.replace(/[^a-zA-Z0-9._-]+/g, '-').replace(/^[^a-zA-Z0-9]+/, '').slice(0, 128);
                  }
                }
              }}
          />
          <label class="text-sm">Priority<Input type="number" min="0" max="1000" required bind:value={target.priority} class="mt-1" /></label>
          <Button type="button" variant="secondary" disabled={draft.targets.length === 1} onclick={() => {if (draft) draft.targets.splice(index, 1);}}>Remove</Button>
        </div>
        {#if access}
          <p class="-mt-2 text-xs text-muted" data-testid="route-target-access">
            <Badge>{routeTargetAccessLabel[access]}</Badge>
            {access === 'shared' ? 'Available to every user.'
              : access === 'private' ? (draftScope === 'global' ? 'Used only for you; other users skip it.' : 'Your personal provider.')
              : 'Used only for its owner; you and other users skip it.'}
          </p>
        {/if}
      {/each}
      <Button type="button" variant="secondary" size="sm" disabled={draft.targets.length >= 16} onclick={() => draft?.targets.push({provider_id:'', model:'', priority:1})}>Add target</Button>
      {#if draft.recovery}
        <details><summary class="cursor-pointer text-sm text-foreground">Advanced recovery</summary>
          <div class="mt-3 grid gap-3 sm:grid-cols-2">
            {#each Object.keys(defaultRecovery) as rawKey}
              {@const key = rawKey as keyof typeof defaultRecovery}
              <label class="text-xs text-foreground">{key.replaceAll('_', ' ')}
                <Input type="number" min={key.startsWith('max_') ? 0 : 1} required bind:value={draft.recovery[key]} class="mt-1" />
              </label>
            {/each}
          </div>
        </details>
      {/if}
      {#if formError}<p role="alert" class="text-sm text-danger">{formError}</p>{/if}
    </form>
  </BlockingDialog>
{/if}
