<script lang="ts">
  import { api } from '$lib/api/client';
  import { auth } from '$lib/stores/auth';
  import AgentAvatar from '$lib/components/AgentAvatar.svelte';
  import { userLabel } from '$lib/user-identity';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import AgentAccessPicker from './AgentAccessPicker.svelte';
  import Plus from 'lucide-svelte/icons/plus';
  import X from 'lucide-svelte/icons/x';
  import Link from 'lucide-svelte/icons/link';
  import type { DocumentAccess } from '$lib/artifact-authoring';
  import type { DocumentPersonGrant } from '$lib/document-people';
  import type { LibraryItem } from '$lib/library';
  import { userAvatarUrl } from '$lib/user-avatar';
  import { DOCUMENT_ACCESS_CHANGED } from '$lib/document-sharing-context';

  let { item, canManage }: { item: LibraryItem; canManage: boolean } = $props();
  let access = $state<DocumentAccess | null>(null);
  // Keyed by document so a summary loaded for one document never shows on the next.
  let peopleFor = $state<{ id: string; items: DocumentPersonGrant[] } | null>(null);
  let sharingFor = $state<{ id: string; value: LibraryItem['sharing'] } | null>(null);
  const people = $derived(peopleFor?.id === item.id ? peopleFor.items : []);
  let accessChanges = $state(0);
  let selected = $state<string[]>([]);
  let writers = $state<string[]>([]);
  let open = $state(false);
  let busy = $state(false);
  let error = $state('');
  let loading = $state(false);
  let retry = $state(0);
  const recipients = $derived(access?.agents.filter((a) => a.explicit || a.inherited || a.agent_id === access?.owner_agent_id) ?? []);
  const owner = $derived(access?.agents.find((a) => a.agent_id === access?.owner_agent_id));
  const others = $derived(recipients.filter((a) => a.agent_id !== access?.owner_agent_id));
  const linked = $derived((sharingFor?.id === item.id ? sharingFor.value : item.sharing)?.includes('link') ?? false);
  const humanName = $derived(item.owner_email === $auth.user?.email ? ($auth.user?.name || 'You') : (item.owner_email ? userLabel(item.owner_email, item.owner_disabled) : 'Document owner'));
  const dirty = $derived(!!access && (
    [...selected].sort().join('\0') !== access.agents.filter(a => a.explicit).map(a => a.agent_id).sort().join('\0')
    || writers.filter(id => selected.includes(id)).sort().join('\0') !== access.agents.filter(a => a.explicit_permission === 'write').map(a => a.agent_id).sort().join('\0')
  ));

  $effect(() => {
    const current = item;
    const permitted = canManage;
    void retry;
    let cancelled = false;
    access = null; error = ''; loading = permitted;
    if (permitted) void api.artifactDocuments.sharing(current.kind, current.id)
      .then((value) => {
        if (!Array.isArray(value.agents)) throw new Error('Could not load agent access. Please retry.');
        if (!cancelled) access = value;
      })
      .catch((caught) => { if (!cancelled) error = caught instanceof Error ? caught.message : 'Could not load agent access.'; })
      .finally(() => { if (!cancelled) loading = false; });
    return () => { cancelled = true; };
  });
  $effect(() => {
    const onChange = () => { accessChanges++; };
    window.addEventListener(DOCUMENT_ACCESS_CHANGED, onChange);
    return () => window.removeEventListener(DOCUMENT_ACCESS_CHANGED, onChange);
  });
  // People and public links are display-only summaries; failing to load them never blocks agent access.
  $effect(() => {
    const current = item;
    void accessChanges;
    let cancelled = false;
    if (!canManage || (current.kind !== 'artifact' && current.kind !== 'deliverable')) return;
    void api.artifactDocuments.people(current.kind, current.id)
      .then((value) => { if (!cancelled) peopleFor = { id: current.id, items: value.items.filter(person => !person.revoked) }; })
      .catch(() => undefined);
    // The passed item's sharing can predate links created while Details was closed.
    void api.library.item(current.kind, current.id)
      .then((value) => { if (!cancelled) sharingFor = { id: current.id, value: value.sharing ?? [] }; })
      .catch(() => undefined);
    return () => { cancelled = true; };
  });
  function show() {
    if (!access || loading) return;
    selected = access?.agents.filter(a => a.explicit).map(a => a.agent_id) ?? [];
    writers = access.agents.filter(a => a.explicit_permission === 'write').map(a => a.agent_id);
    open = true;
  }
  function close() {
    if (!busy && (!dirty || confirm('Discard agent access changes?'))) open = false;
  }
  async function save() {
    busy = true; error = '';
    try {
      access = await api.artifactDocuments.setSharing(item.kind, item.id, selected, writers.filter(id => selected.includes(id)));
      open = false;
    } catch (caught) { error = caught instanceof Error ? caught.message : 'Could not save agent access.'; }
    finally { busy = false; }
  }
</script>

<section aria-label="Access" class="space-y-3">
  <h3 class="text-xs font-medium text-muted">Access</h3>
  <div class="flex flex-wrap items-center gap-1.5" data-testid="document-access-avatars">
    {#if owner}
      <span title={`${owner.name} · Owner`} aria-label={`${owner.name} · Owner`}>
        <AgentAvatar name={owner.name} avatarUrl={owner.avatar_url} class="!h-9 !w-9" draggable={false} />
      </span>
    {:else}
      <span title={`${item.agent_name || humanName} · Owner`} aria-label={`${item.agent_name || humanName} · Owner`}>
        <AgentAvatar name={item.agent_name || humanName} avatarUrl={item.agent_name || !item.owner_email ? null : item.owner_email === $auth.user?.email ? $auth.user?.avatar_url : userAvatarUrl(item.owner_email)} class="!h-9 !w-9" draggable={false} />
      </span>
    {/if}
    {#each others as agent (agent.agent_id)}
      {@const source = [
        ...(agent.inherited ? [`${agent.inherited_sources?.includes('project') ? 'Project' : 'Inherited'}: ${agent.inherited_permission === 'write' ? 'read + write' : 'read'}`] : []),
        ...(agent.explicit ? [`Explicit: ${agent.explicit_permission === 'write' ? 'read + write' : 'read'}`] : []),
      ].join(' · ')}
      <span title={`${agent.name} · ${source}`} aria-label={`${agent.name} · ${source}`}>
        <AgentAvatar name={agent.name} avatarUrl={agent.avatar_url} class="!h-9 !w-9" draggable={false} />
      </span>
    {/each}
    {#each people as person (person.principal_email)}
      {@const label = `${person.principal_email} · ${person.allow_comments ? 'Can view and comment' : 'Can view'}`}
      <span title={label} aria-label={label} data-testid="document-access-person">
        <AgentAvatar name={person.principal_email} avatarUrl={userAvatarUrl(person.principal_email)} class="!h-9 !w-9" draggable={false} />
      </span>
    {/each}
    {#if linked}
      <span title="Active public link" aria-label="Active public link" data-testid="document-access-link"
        class="inline-flex h-9 w-9 items-center justify-center rounded-full border border-separator bg-surface text-secondary">
        <Link size={16} aria-hidden="true" />
      </span>
    {/if}
    {#if canManage}
      <Button variant="ghost" size="icon" aria-label="Manage agent access" title="Share with agents" onclick={show} disabled={loading || !access} class="document-icon-action">
        <Plus />
      </Button>
    {/if}
  </div>
  <p class="text-xs text-quiet">{owner?.name || access?.owner_agent_id || humanName} owns this document.</p>
  <p class="text-xs text-muted">Revision author: {item.author_agent_id ?? (item.author_email ? userLabel(item.author_email, item.author_disabled) : 'Unknown')}</p>
  {#if loading}<p role="status" class="text-xs text-quiet">Loading access…</p>{/if}
  {#if error && !open}<p role="alert" class="text-xs text-danger">{error}</p><Button variant="ghost" size="sm" onclick={() => retry++}>Retry</Button>{/if}
  {#if !canManage}<p class="text-xs text-quiet">Only the owner can manage agent access.</p>{/if}
</section>

{#if open}
  <BlockingDialog label="Share with agents" onClose={close} dismissible={!busy} backdropDismissible={!dirty} class="z-[2147483100]" panelClass="max-w-xl" bodyClass="space-y-4">
    {#snippet header()}
      <div class="flex items-start justify-between gap-3">
        <div class="min-w-0"><h2 class="text-lg font-semibold text-strong">Share with agents</h2><p class="mt-1 truncate text-sm text-muted">{item.title || 'Untitled document'}</p></div>
        <Button variant="ghost" size="icon" aria-label="Close agent access" disabled={busy} onclick={close}><X size={18} /></Button>
      </div>
    {/snippet}
    <p class="text-sm text-muted">Choose Read or Read + write for this document and its revisions. Project access remains inherited.</p>
    {#if access}<AgentAccessPicker agents={access.agents} bind:selected bind:writers permissions ownerId={access.owner_agent_id} disabled={busy} />
    {:else if loading}<p role="status" class="text-sm text-muted">Loading agents…</p>{/if}
    {#if error}<p role="alert" class="text-sm text-danger">{error}</p><Button size="sm" variant="ghost" onclick={() => retry++}>Retry loading</Button>{/if}
    {#snippet footer()}
      <div class="flex justify-end gap-2">
        <Button variant="ghost" onclick={close} disabled={busy}>Cancel</Button>
        <Button onclick={save} disabled={busy || !access || !dirty}>{busy ? 'Saving…' : 'Save agent access'}</Button>
      </div>
    {/snippet}
  </BlockingDialog>
{/if}
