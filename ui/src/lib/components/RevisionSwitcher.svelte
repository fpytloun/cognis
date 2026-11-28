<script lang="ts" module>
  export interface RevisionOption {
    id: string;
    revision: number;
    title?: string | null;
    note?: string | null;
    created_at: string | null;
    is_latest: boolean;
    author_email?: string | null;
    author_disabled?: boolean;
    author_agent_id?: string | null;
    /** Each revision may declare its own document icon. */
    icon?: import('$lib/types/api').DeliverableIcon | null;
  }
</script>
<script lang="ts">
  import { anchoredMenu } from '$lib/actions/anchored-menu';
  import { userLabel } from '$lib/user-identity';
  import Check from 'lucide-svelte/icons/check';
  import History from 'lucide-svelte/icons/history';
  import Newspaper from 'lucide-svelte/icons/newspaper';
  import DeliverableIcon from './DeliverableIcon.svelte';

  /**
   * The one revision switcher for artifacts and deliverables. Inline it is a chip that opens the
   * revision list in the top layer; inside a ⋯ menu (`menu`) it is a row that expands the list in
   * place. History loads lazily on first open.
   */
  let { label, currentId, load, onSelect, menu = false, testid = 'revision', accessorConversationId = '' }: {
    label: string;
    currentId: string;
    load: () => Promise<RevisionOption[]>;
    onSelect: (revision: RevisionOption) => void;
    menu?: boolean;
    testid?: string;
    accessorConversationId?: string;
  } = $props();

  let open = $state(false);
  let loading = $state(false);
  let error = $state('');
  let revisions = $state<RevisionOption[] | null>(null);
  let details = $state<HTMLDetailsElement>();

  async function ensureLoaded() {
    if (revisions || loading) return;
    loading = true; error = '';
    try { revisions = await load(); }
    catch (caught) { error = caught instanceof Error ? caught.message : 'Could not load revisions'; }
    finally { loading = false; }
  }
  function toggleRow() { open = !open; if (open) void ensureLoaded(); }
  function choose(revision: RevisionOption) {
    open = false;
    if (details) details.open = false;
    if (revision.id !== currentId) onSelect(revision);
  }
  function formatDate(value: string | null): string {
    if (!value) return '';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? '' : date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
  }
  const meta = (revision: RevisionOption) =>
    [
      revision.author_agent_id ?? (revision.author_email ? userLabel(revision.author_email, revision.author_disabled) : null),
      revision.note
    ].filter(Boolean).join(' · ');
  function dismiss(event: PointerEvent) {
    if (details?.open && event.target instanceof Node && !details.contains(event.target)) details.open = false;
  }
  function escape(event: KeyboardEvent) {
    if (event.key !== 'Escape' || !details?.open) return;
    event.stopPropagation();
    details.open = false;
    details.querySelector('summary')?.focus();
  }
</script>

<svelte:window onpointerdown={dismiss} />
{#snippet list()}
  <div class="revision-list" role="listbox" aria-label="Revisions" data-testid={`${testid}-list`}>
    {#if loading}<p class="revision-status">Loading revisions…</p>
    {:else if error}<p class="revision-status text-danger">{error}</p>
    {:else if revisions}
      {#each revisions as revision (revision.id)}
        <button type="button" role="option" aria-selected={revision.id === currentId} class="revision-option" class:current={revision.id === currentId}
          data-testid={`${testid}-option`} data-revision-id={revision.id}
          data-deliverable-id={testid === 'deliverable-revision' ? revision.id : undefined} data-menu-close onkeydown={escape} onclick={() => choose(revision)}>
          <span class="revision-head">
            {#if revision.icon}
              <DeliverableIcon icon={{ ...revision.icon, alt: '' }} {accessorConversationId}>
                {#snippet fallback()}<Newspaper size={14} aria-hidden="true" />{/snippet}
              </DeliverableIcon>
            {/if}
            <span class="revision-name">Revision {revision.revision}</span>
            {#if revision.is_latest}<span class="revision-latest">Latest</span>{/if}
            {#if revision.id === currentId}<Check class="revision-check" aria-hidden="true" />{/if}
            <time class="revision-time" datetime={revision.created_at ?? undefined}>{formatDate(revision.created_at)}</time>
          </span>
          {#if revision.title}<span class="revision-title">{revision.title}</span>{/if}
          {#if meta(revision)}<span class="revision-meta">{meta(revision)}</span>{/if}
        </button>
      {/each}
    {/if}
  </div>
{/snippet}

{#if menu}
  <button type="button" aria-expanded={open} data-testid={`${testid}-toggle`} onclick={toggleRow}>
    <History aria-hidden="true" /><span>{label}</span>
  </button>
  {#if open}{@render list()}{/if}
{:else}
  <details class="revision-switcher" bind:this={details} ontoggle={() => { if (details?.open) void ensureLoaded(); }}>
    <summary class="revision-chip" aria-haspopup="listbox" data-testid={`${testid}-toggle`}
      onkeydown={escape} onclick={() => void ensureLoaded()}>{label}<span aria-hidden="true" class="text-quiet">▾</span></summary>
    <div class="revision-panel" use:anchoredMenu={{ preferredSide: 'below' }}>{@render list()}</div>
  </details>
{/if}

<style>
  .revision-switcher { position: relative; flex: none; }
  summary { list-style: none; }
  summary::-webkit-details-marker { display: none; }
  .revision-chip {
    display: inline-flex; align-items: center; gap: .25rem; min-height: var(--rich-action-size, 2rem); padding: 0 .65rem;
    border: 1px solid var(--rich-line, rgb(var(--color-control-border))); border-radius: 999px; background: var(--rich-control-bg, rgb(var(--color-surface) / .8));
    color: var(--rich-text, rgb(var(--color-foreground))); font-size: 12px; font-weight: 500; cursor: pointer; white-space: nowrap;
  }
  @media (hover: hover) { .revision-chip:hover { border-color: rgb(var(--color-accent)); } }
  .revision-panel {
    position: absolute; right: 0; top: calc(100% + .4rem); z-index: 40; width: max-content; min-width: 16rem; max-width: calc(100vw - 2rem);
    padding: .25rem; border: 1px solid var(--rich-line, rgb(var(--color-control-border))); border-radius: .75rem;
    background: var(--rich-surface-raised, rgb(var(--color-elevated))); color: var(--rich-text, rgb(var(--color-foreground))); box-shadow: 0 8px 24px #0003;
  }
  .revision-list { display: flex; flex-direction: column; max-height: min(60vh, 24rem); overflow-y: auto; }
  .revision-status { padding: .5rem .75rem; font-size: 12px; color: rgb(var(--color-muted)); }
  .revision-list .revision-option {
    display: flex; flex-direction: column; align-items: stretch; justify-content: flex-start; flex: none; gap: .125rem; width: 100%; min-height: 2.25rem;
    padding: .4rem .6rem; border: 0; border-radius: .5rem; background: transparent; color: inherit;
    font-size: 12px; text-align: left;
  }
  .revision-head { display: flex; align-items: center; gap: .4rem; min-width: 0; }
  .revision-name { font-weight: 600; white-space: nowrap; }
  .current .revision-name { color: var(--rich-accent, rgb(var(--color-accent))); }
  .revision-latest { padding: 0 .4rem; border-radius: 999px; background: rgb(var(--color-info-subtle)); color: rgb(var(--color-info)); white-space: nowrap; }
  .revision-head :global(.revision-check) { width: 14px; height: 14px; flex: none; color: var(--rich-accent, rgb(var(--color-accent))); }
  .revision-time { margin-left: auto; white-space: nowrap; color: rgb(var(--color-muted)); font-variant-numeric: tabular-nums; }
  .revision-title { display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; color: rgb(var(--color-secondary)); }
  .revision-meta { color: rgb(var(--color-muted)); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  @media (hover: hover) { .revision-list .revision-option:hover { background: var(--rich-control-active, rgb(var(--color-surface-hover))); } }
  .revision-chip:focus-visible, .revision-option:focus-visible { outline: 2px solid var(--rich-accent, rgb(var(--color-accent))); outline-offset: 2px; }
  @media (pointer: coarse) { .revision-chip, .revision-list .revision-option { min-height: 44px; } }
</style>
