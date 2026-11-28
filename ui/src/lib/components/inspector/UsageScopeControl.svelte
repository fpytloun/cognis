<script lang="ts">
  import type { UsageInclusion, UsageTarget } from './conversation-usage';

  // The Usage tab's scope switch. It renders with the tab, before the usage panel loads.
  let { target, inclusion = $bindable<UsageInclusion>('direct') }: {
    target: UsageTarget | null;
    inclusion?: UsageInclusion;
  } = $props();
</script>

<fieldset class="segmented" disabled={!target}
  title={target?.kind === 'conversation' ? 'Whole conversation history, including compaction rotations' : 'Selected execution and its continuation lane'}>
  <legend class="sr-only">Usage scope</legend>
  <label class:selected={inclusion === 'direct'} style:min-height="44px">
    <input class="sr-only" type="radio" bind:group={inclusion} value="direct" />
    {target?.kind === 'conversation' ? 'Conversation only' : 'Session only'}
  </label>
  <label class:selected={inclusion === 'inclusive'} style:min-height="44px">
    <input class="sr-only" type="radio" bind:group={inclusion} value="inclusive" />Including children
  </label>
</fieldset>

<style>
  .segmented { display: inline-flex; gap: 2px; padding: 2px; border-radius: 9999px; background: rgb(var(--color-raised)); border: 1px solid rgb(var(--color-separator)); }
  .segmented label { display: inline-flex; align-items: center; min-height: 32px; padding: 0 0.85rem; border-radius: 9999px; font-size: 0.8125rem; color: rgb(var(--color-secondary)); cursor: pointer; white-space: nowrap; }
  .segmented label.selected { background: rgb(var(--color-surface)); color: rgb(var(--color-foreground)); font-weight: 600; box-shadow: var(--shadow-card); }
  .segmented label:focus-within { outline: 2px solid rgb(var(--color-accent)); outline-offset: 1px; }
  @media (max-width: 767px), (pointer: coarse) {
    .segmented label { min-height: 44px; }
  }
</style>
