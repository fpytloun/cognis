<script lang="ts">
  import Wrench from 'lucide-svelte/icons/wrench';
  import { api, asApiError } from '$lib/api/client';
  import Button from '$lib/components/ui/Button.svelte';
  import Select from '$lib/components/ui/Select.svelte';
  import type { Conversation, StepProfileDefinition } from '$lib/types/api';

  /** Chat-level step profile: which tools the agent can use in this conversation. */
  let { conversation, busy = false, onchange }: {
    conversation: Conversation;
    busy?: boolean;
    onchange: (profileId: string | null) => void;
  } = $props();

  let editing = $state(false);
  let profiles = $state<StepProfileDefinition[] | null>(null);
  let loadError = $state('');

  const selected = $derived(conversation.step_profile_id ?? '');
  const readonly = $derived(Boolean(conversation.is_readonly_for_caller));
  const label = $derived(
    !selected
      ? 'Default tools'
      : profiles?.find((profile) => profile.profile_id === selected)?.name ?? selected
  );
  const options = $derived([
    { value: '', label: 'Default tools' },
    ...(profiles ?? []).map((profile) => ({
      value: profile.profile_id,
      label: `${profile.name}${profile.mode === 'hard' ? ' (hard)' : ''}`
    }))
  ]);

  async function open(): Promise<void> {
    editing = true;
    if (profiles !== null) return;
    try {
      profiles = await api.workflows.stepProfiles();
      loadError = '';
    } catch (caught) {
      loadError = asApiError(caught).message;
    }
  }

  function choose(value: string): void {
    editing = false;
    if (value === selected) return;
    onchange(value || null);
  }
</script>

<div class="flex min-w-0 max-w-full flex-wrap items-center gap-1.5" data-testid="conversation-step-profile-control">
  {#if editing && profiles !== null}
    <Select label="Tool profile for this chat" value={selected} {options} disabled={busy} onchange={choose} />
    <Button size="sm" variant="ghost" onclick={() => { editing = false; }}>Cancel</Button>
  {:else}
    <Button size="sm" variant="ghost" class="gap-1" disabled={readonly || busy}
      title="Tool profile for this chat" aria-label={`Tool profile: ${label}`} onclick={open}>
      <Wrench class="h-3 w-3" aria-hidden="true" />
      <span class="max-w-[12rem] truncate">{label}</span>
    </Button>
  {/if}
  {#if loadError}<span class="text-xs text-danger" role="alert">Unable to load tool profiles: {loadError}</span>{/if}
</div>
