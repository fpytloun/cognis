<script lang="ts">
  import { tick } from 'svelte';
  import Check from 'lucide-svelte/icons/check';
  import FolderTree from 'lucide-svelte/icons/folder-tree';
  import Layers from 'lucide-svelte/icons/layers';
  import List from 'lucide-svelte/icons/list';
  import MessagesSquare from 'lucide-svelte/icons/messages-square';
  import { anchoredMenu } from '$lib/actions/anchored-menu';
  import Button from '$lib/components/ui/Button.svelte';
  import type { LibraryGrouping } from '$lib/library';

  /** Icon-button menu for the Library view mode; the trigger icon shows the current mode. */
  let { value, scoped = false, onchange }: { value: LibraryGrouping; scoped?: boolean; onchange: (value: LibraryGrouping) => void } = $props();
  const modes = $derived([
    { value: 'none', label: 'List', icon: List },
    ...(scoped ? [] : [{ value: 'project', label: 'By project', icon: Layers }]),
    { value: 'conversation', label: 'By conversation / task', icon: MessagesSquare },
    ...(scoped ? [] : [{ value: 'project_conversation', label: 'Project / conversation / task tree', icon: FolderTree }]),
  ] as { value: LibraryGrouping; label: string; icon: typeof List }[]);
  const current = $derived(modes.find((mode) => mode.value === value) ?? modes[0]);
  const Current = $derived(current.icon);
  let menu = $state<HTMLDetailsElement>();
  let open = $state(false);

  function close() {
    open = false;
    if (menu) menu.open = false;
    void tick().then(() => menu?.querySelector('summary')?.focus());
  }
  function choose(next: LibraryGrouping) {
    if (next !== value) onchange(next);
    close();
  }
  async function opened() {
    if (!menu?.open) return;
    await tick();
    menu.querySelector<HTMLElement>('[aria-checked="true"]')?.focus();
  }
  function keydown(event: KeyboardEvent) {
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(); return; }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    const items = [...(menu?.querySelectorAll<HTMLElement>('[role="menuitemradio"]') ?? [])];
    event.preventDefault();
    const index = items.indexOf(document.activeElement as HTMLElement);
    items[(index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]?.focus();
  }
  // Tabbing away closes the menu; focus stays on the control the user moved to.
  function focusout(event: FocusEvent) {
    const next = event.relatedTarget;
    if (menu?.open && next instanceof Node && !menu.contains(next)) { open = false; menu.open = false; }
  }
  function outside(event: PointerEvent) {
    if (menu?.open && event.target instanceof Node && !menu.contains(event.target)) { open = false; menu.open = false; }
  }
</script>

<svelte:window onpointerdown={outside} />

<details bind:this={menu} bind:open ontoggle={opened} onfocusout={focusout} class="relative shrink-0">
  <summary aria-label={`View: ${current.label}`} title={`View: ${current.label}`} aria-haspopup="menu" data-testid="library-view-menu"
    class="trigger primitive-button primitive-secondary" class:active={value !== 'none'}>
    <Current size={18} aria-hidden="true" />
  </summary>
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <div use:anchoredMenu={{ align: 'end' }} onkeydown={keydown} role="menu" tabindex="-1" aria-label="View" class="panel">
    {#each modes as mode (mode.value)}
      {@const Icon = mode.icon}
      <Button variant="ghost" size="sm" role="menuitemradio" aria-checked={mode.value === value} class="w-full justify-start gap-2 text-left text-foreground" onclick={() => choose(mode.value)}>
        <Icon size={16} aria-hidden="true" /><span class="flex-1">{mode.label}</span>{#if mode.value === value}<Check size={14} aria-hidden="true" />{/if}
      </Button>
    {/each}
  </div>
</details>

<style>
  /* Same box as the secondary icon Button: 40px on touch, 36px from md. */
  .trigger { display: inline-flex; align-items: center; justify-content: center; width: 2.5rem; height: 2.5rem; border: 1px solid rgb(var(--color-control-border)); border-radius: 0.75rem; background: rgb(var(--color-surface)); color: rgb(var(--color-foreground)); cursor: pointer; list-style: none; transition: border-color 0.15s; }
  .trigger::-webkit-details-marker { display: none; }
  .trigger:hover { border-color: rgb(var(--color-border-strong)); }
  .trigger.active { border-color: color-mix(in srgb, rgb(var(--color-accent)) 50%, transparent); color: rgb(var(--color-accent)); }
  .trigger:focus-visible { outline: 2px solid rgb(var(--color-accent)); outline-offset: 2px; }
  .panel { min-width: 14rem; padding: 0.25rem; border: 1px solid rgb(var(--color-control-border)); border-radius: 0.75rem; background: rgb(var(--color-elevated, var(--color-surface))); box-shadow: var(--shadow-overlay); }
  @media (min-width: 768px) { .trigger { width: 2.25rem; height: 2.25rem; } }
</style>
