<script lang="ts">
  import { readable } from 'svelte/store';
  import DocumentDetailsToggle from '../document/DocumentDetailsToggle.svelte';
  import { getLiveContext } from './live-data';

  /**
   * The Details toggle of a Rich document, badged from its live data: amber when stale, red on an evaluation or
   * source error, none when fresh. With a badge a press opens Details on Live status. Loaded with the viewer
   * header, so the chat's critical path never carries it.
   */
  let { open, onToggle, onLive }: { open: boolean; onToggle: () => void; onLive: () => void } = $props();
  const live = getLiveContext();
  const liveState = live?.state ?? readable(null);
  const blocks = $derived(Object.values($liveState?.result?.blocks ?? {}));
  const badge = $derived(!$liveState || (!$liveState.result && !$liveState.error) ? null
    : $liveState.error || blocks.some(block => block.status === 'failed' || block.status === 'unavailable') ? 'error' as const
    : blocks.some(block => block.status === 'stale') ? 'stale' as const : null);
</script>

<DocumentDetailsToggle {open} {badge} onToggle={() => (badge ? onLive() : onToggle())} />
