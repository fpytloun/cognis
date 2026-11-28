<script lang="ts">
  let { scope }: { scope: { key: string } } = $props();
  let refreshes = $state(0);
  // Slow enough that bursts of updates overlap a running sync.
  export async function refresh(): Promise<void> {
    refreshes += 1;
    await new Promise((resolve) => setTimeout(resolve, 30));
  }
</script>

<div data-testid="timeline-stub" data-refreshes={refreshes}>{scope.key}</div>
