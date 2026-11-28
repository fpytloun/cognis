<script lang="ts">
  import { readable } from 'svelte/store';
  import { getHostedWindow } from '../document/hosted-window';
  import { getLiveContext } from './live-data';

  /**
   * Reports a document's live-data state to the workspace window that hosts it, so the window's one sidebar
   * toggle carries the same badge the Details toggle shows elsewhere (amber when stale, red on an error). It
   * renders nothing; loaded with the viewer header.
   */
  let { onLive }: { onLive: () => void } = $props();
  const hosted = getHostedWindow();
  const live = getLiveContext();
  const liveState = live?.state ?? readable(null);
  const blocks = $derived(Object.values($liveState?.result?.blocks ?? {}));
  const badge = $derived(!$liveState || (!$liveState.result && !$liveState.error) ? null
    : $liveState.error || blocks.some(block => block.status === 'failed' || block.status === 'unavailable') ? 'error' as const
    : blocks.some(block => block.status === 'stale') ? 'stale' as const : null);

  $effect(() => {
    const target = hosted;
    if (!target) return;
    const state = badge;
    target.badge.set(state);
    target.openLive.set(state ? onLive : null);
    return () => { target.badge.set(null); target.openLive.set(null); };
  });
</script>
