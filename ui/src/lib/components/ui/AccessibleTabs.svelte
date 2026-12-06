<script lang="ts">
  import type { Snippet } from 'svelte';
  export interface AccessibleTab {
    id: string;
    label: string;
    count?: number;
    suffix?: string;
  }

  let {
    tabs,
    activeId,
    idPrefix,
    ariaLabel,
    onChange,
    onReselect,
    sticky = false,
    edgeFade = true,
    divider = true,
    testIdPrefix = 'tab',
    tabLabel,
  } = $props<{
    tabs: AccessibleTab[];
    activeId: string;
    idPrefix: string;
    ariaLabel: string;
    onChange: (id: string) => void;
    onReselect?: (id: string) => void;
    sticky?: boolean;
    edgeFade?: boolean;
    divider?: boolean;
    testIdPrefix?: string;
    tabLabel?: Snippet<[AccessibleTab]>;
  }>();

  let scroller = $state<HTMLDivElement | null>(null);

  // On a narrow screen the row scrolls sideways: keep the selected tab in view
  // (this row only; the page itself does not move).
  $effect(() => {
    const active = scroller?.querySelector<HTMLElement>(`[aria-selected="true"]`);
    if (!scroller || !active || activeId === undefined) return;
    const left = active.offsetLeft;
    const right = left + active.offsetWidth;
    if (left < scroller.scrollLeft) scroller.scrollLeft = left;
    else if (right > scroller.scrollLeft + scroller.clientWidth) scroller.scrollLeft = right - scroller.clientWidth;
  });

  function selectAt(index: number): void {
    const tab = tabs[index];
    if (!tab) return;
    onChange(tab.id);
    requestAnimationFrame(() => document.getElementById(`${idPrefix}-tab-${tab.id}`)?.focus());
  }

  function onKeydown(event: KeyboardEvent, index: number): void {
    let next = index;
    if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
    else if (event.key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = tabs.length - 1;
    else return;
    event.preventDefault();
    selectAt(next);
  }
</script>

<div class={`${sticky ? 'sticky top-0 z-20 bg-chrome/95 material-chrome' : ''} relative ${divider ? 'border-b border-separator' : ''}`}>
  <div bind:this={scroller} class="tabs-scroll overflow-x-auto [scrollbar-width:none]" role="tablist" aria-label={ariaLabel}>
    <div class={`tabs-track flex min-w-max gap-1 ${edgeFade ? 'pr-8' : ''}`}>
      {#each tabs as tab, index (tab.id)}
        <button
          id={`${idPrefix}-tab-${tab.id}`}
          type="button"
          role="tab"
          aria-selected={activeId === tab.id}
          aria-controls={`${idPrefix}-panel-${tab.id}`}
          tabindex={activeId === tab.id ? 0 : -1}
          class={`inline-flex min-h-10 items-center gap-2 rounded-t-lg border-b-2 px-3 text-xs font-medium transition ${activeId === tab.id ? 'border-accent bg-accent-subtle text-accent' : 'border-transparent text-muted hover:bg-raised/60 hover:text-foreground'}`}
          onclick={() => activeId === tab.id && onReselect ? onReselect(tab.id) : onChange(tab.id)}
          onkeydown={(event) => onKeydown(event, index)}
          data-testid={`${testIdPrefix}-${tab.id}`}
        >
           {#if tabLabel}{@render tabLabel(tab)}{:else}{tab.label}{/if}
          {#if tab.count !== undefined}
            <span class="rounded-full bg-raised px-1.5 py-0.5 text-[10px] tabular-nums">{tab.count}</span>
          {/if}
          {#if tab.suffix}<span class="font-mono text-[10px]">{tab.suffix}</span>{/if}
        </button>
      {/each}
    </div>
  </div>
  {#if edgeFade}
    <div class="pointer-events-none absolute inset-y-0 right-0 w-8 bg-gradient-to-l from-chrome to-transparent" aria-hidden="true" data-testid="tabs-edge-fade"></div>
  {/if}
</div>

<style>
  .tabs-scroll::-webkit-scrollbar { display: none; width: 0; height: 0; }
</style>
