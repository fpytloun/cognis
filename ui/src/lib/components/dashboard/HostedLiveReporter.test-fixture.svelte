<script lang="ts">
  import { getHostedWindow } from '$lib/components/document/hosted-window';

  // Stands in for a Rich document that reports stale data to the window hosting it.
  let { badge, onLive } = $props<{ badge: 'stale' | 'error' | null; onLive: () => void }>();
  const hosted = getHostedWindow();
  $effect(() => {
    hosted?.badge.set(badge);
    hosted?.openLive.set(badge ? onLive : null);
  });
</script>
