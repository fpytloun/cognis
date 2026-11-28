<script lang="ts">
  import type { ContextUsage } from '$lib/types/api';
  import Button from '$lib/components/ui/Button.svelte';
  import Tooltip from '$lib/components/ui/Tooltip.svelte';
  import { contextThresholds, describeThreshold } from '$lib/contextThresholds';

  let {
    usage,
    fillClass = 'bg-info',
    testId = 'context-usage-bar',
  }: { usage: ContextUsage; fillClass?: string; testId?: string } = $props();

  const percent = $derived(
    usage.max_context_tokens > 0 ? Math.min(100, Math.max(0, (usage.prompt_tokens / usage.max_context_tokens) * 100)) : 0,
  );
  const thresholds = $derived(contextThresholds(usage));
</script>

<div data-testid={`${testId}-scale`}>
  <div class="relative">
    <div
      aria-label={`Context usage: ${percent.toFixed(0)}%`}
      aria-valuemax="100"
      aria-valuemin="0"
      aria-valuenow={percent}
      class="h-2 overflow-hidden rounded-full bg-raised"
      data-testid={testId}
      role="progressbar"
    >
      <div class={`h-full rounded-full transition-[width] ${fillClass}`} style:width={`${percent}%`}></div>
    </div>
    <!-- Ticks stay thin and secondary to the fill; each hit area is at least
         24 px wide so a tap lands without enlarging the visible tick. A range
         (the compaction point) is a faint band between two ticks. -->
    {#each thresholds as threshold (threshold.id)}
      {@const width = threshold.endPercent == null ? 0 : threshold.endPercent - threshold.percent}
      {@const text = describeThreshold(threshold, usage.prompt_tokens)}
      <div
        class="absolute -top-2 -bottom-2"
        style:left={`calc(${threshold.percent}% - 12px)`}
        style:width={`calc(${width}% + 24px)`}
      >
        <Tooltip {text} placement="bottom" class="h-full w-full">
          <Button
            variant="ghost"
            size="inline"
            class="group/tick relative h-full w-full rounded-none p-0 hover:bg-transparent"
            aria-label={text.replaceAll('\n', '. ')}
            data-testid={`${testId}-marker-${threshold.id}`}
          >
            <span
              class={`pointer-events-none absolute inset-y-1.5 left-3 border-foreground/30 group-hover/tick:border-foreground/70 group-focus-visible/tick:border-foreground/70 ${width > 0 ? 'right-3 border-x bg-foreground/10 group-hover/tick:bg-foreground/20 group-focus-visible/tick:bg-foreground/20' : 'border-l'}`}
            ></span>
          </Button>
        </Tooltip>
      </div>
    {/each}
  </div>
  {#if !thresholds.length}
    <p class="mt-1.5 text-xs text-quiet" data-testid={`${testId}-thresholds-pending`}>Projection thresholds not yet known.</p>
  {/if}
</div>
