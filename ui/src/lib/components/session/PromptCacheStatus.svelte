<script lang="ts">
  import { onDestroy } from 'svelte';
  import type { ContextUsage } from '$lib/types/api';
  import { coldCacheConsequence, formatDuration, promptCacheView } from '$lib/contextThresholds';

  let { usage }: { usage: ContextUsage } = $props();

  // Elapsed time since this snapshot arrived moves the countdown; the server's
  // boundaries decide the state.
  let receivedAt = $state(Date.now());
  let now = $state(Date.now());
  $effect(() => {
    void usage.prompt_cache;
    receivedAt = Date.now();
    now = receivedAt;
  });
  const timer = setInterval(() => (now = Date.now()), 1_000);
  onDestroy(() => clearInterval(timer));

  const view = $derived(promptCacheView(usage.prompt_cache, (now - receivedAt) / 1_000));
  const consequence = $derived(coldCacheConsequence(usage));
  const stateLabel: Record<string, string> = {
    warm: 'Warm',
    expiring_soon: 'Expiring soon',
    cold: 'Cold',
    not_cached: 'Not cached',
    unknown: 'Unknown',
  };
  const stateClass: Record<string, string> = {
    warm: 'text-success',
    expiring_soon: 'text-warning',
    cold: 'text-danger',
    not_cached: 'text-muted',
    unknown: 'text-muted',
  };
  const ringClass: Record<string, string> = {
    warm: 'stroke-success',
    expiring_soon: 'stroke-warning',
    cold: 'stroke-danger',
    not_cached: 'stroke-muted',
    unknown: 'stroke-muted',
  };
  const RADIUS = 15;
  const CIRCUMFERENCE = 2 * Math.PI * RADIUS;

  function ttlLabel(seconds: number | null): string {
    if (seconds == null) return 'Unknown';
    return seconds >= 3_600 ? `${seconds / 3_600} h` : `${seconds / 60} min`;
  }
</script>

<div class="rounded-xl border border-separator/70 bg-canvas/40 px-2.5 py-2" data-testid="session-prompt-cache">
  <p class="text-xs font-semibold uppercase tracking-widest text-quiet">Prompt cache</p>
  {#if view.kind === 'unknown'}
    <p class="mt-1.5 text-xs text-quiet">Cache state appears after the next model call.</p>
  {:else if view.kind === 'provider_managed'}
    <p class="mt-1.5 text-xs text-foreground" data-testid="session-prompt-cache-state">Provider-managed cache</p>
    <p class="mt-0.5 text-xs text-quiet">The provider decides how long cached prompts live; there is no TTL to show.</p>
    <p class="mt-1 text-xs text-muted">Keepalive: <span class="text-foreground">{view.keepaliveActive ? 'active in this turn' : 'inactive'}</span></p>
  {:else}
    <div class="mt-2 flex items-center gap-3">
      <svg class="h-12 w-12 shrink-0 -rotate-90" viewBox="0 0 36 36" role="img"
        aria-label={view.remainingSeconds != null ? `Cache expires in ${formatDuration(view.remainingSeconds)}` : 'Cache expiry unknown'}
        data-testid="session-prompt-cache-ring">
        <circle cx="18" cy="18" r={RADIUS} fill="none" class="stroke-raised" stroke-width="3.5"></circle>
        <circle cx="18" cy="18" r={RADIUS} fill="none" stroke-width="3.5" stroke-linecap="round"
          class={`${ringClass[view.state]} transition-[stroke-dashoffset] duration-1000 ease-linear`}
          stroke-dasharray={CIRCUMFERENCE}
          stroke-dashoffset={CIRCUMFERENCE * (1 - (view.remainingFraction ?? 0))}></circle>
      </svg>
      <div class="min-w-0 text-xs">
        <p class={`font-semibold ${stateClass[view.state]}`} data-testid="session-prompt-cache-state">{stateLabel[view.state]}</p>
        {#if view.remainingSeconds != null && view.remainingSeconds > 0}
          <p class="tabular-nums text-foreground" data-testid="session-prompt-cache-countdown">Expires in {formatDuration(view.remainingSeconds)}</p>
        {:else if view.state === 'cold' && consequence}
          <p class="text-foreground" data-testid="session-prompt-cache-consequence">{consequence}</p>
        {/if}
      </div>
    </div>
    <dl class="mt-2 grid grid-cols-2 gap-x-3 gap-y-1.5 text-xs">
      <div><dt class="text-quiet">TTL</dt><dd class="mt-0.5 text-foreground">{ttlLabel(view.ttlSeconds)}</dd></div>
      <div><dt class="text-quiet">Keepalive</dt><dd class="mt-0.5 text-foreground">{view.keepaliveActive ? 'Active in this turn' : 'Inactive'}</dd></div>
      <div><dt class="text-quiet">Last confirmed</dt><dd class="mt-0.5 text-foreground">{view.confirmedAt != null ? new Date(view.confirmedAt * 1_000).toLocaleTimeString() : 'Unknown'}</dd></div>
      <div><dt class="text-quiet">Cold after</dt><dd class="mt-0.5 text-foreground">{view.coldAfter != null ? new Date(view.coldAfter * 1_000).toLocaleTimeString() : '—'}</dd></div>
      {#if view.state !== 'cold' && consequence}
        <div class="col-span-2"><dt class="text-quiet">When cold</dt><dd class="mt-0.5 text-foreground">{consequence}</dd></div>
      {/if}
    </dl>
  {/if}
</div>
