<script lang="ts">
  import Button from '$lib/components/ui/Button.svelte';
  import Select from '$lib/components/ui/Select.svelte';
  import ConditionGroupEditor from './ConditionGroupEditor.svelte';
  import ConditionLeafEditor from './ConditionLeafEditor.svelte';
  import { newGroup, newLeaf, type EditorGroup, type EditorNode } from '$lib/library-rules';

  /** A group of conditions (all or any), nested up to four levels. */
  let { group, depth = 0, instance = false, onchange, onremove }: {
    group: EditorGroup;
    depth?: number;
    instance?: boolean;
    onchange: (group: EditorGroup) => void;
    onremove?: () => void;
  } = $props();

  const MATCH: { value: 'all' | 'any'; label: string }[] = [
    { value: 'all', label: 'all of these' },
    { value: 'any', label: 'any of these' },
  ];

  function replace(index: number, node: EditorNode): void {
    onchange({ ...group, children: group.children.map((child, at) => (at === index ? node : child)) });
  }
  function remove(index: number): void {
    onchange({ ...group, children: group.children.filter((_, at) => at !== index) });
  }
  function add(node: EditorNode): void {
    onchange({ ...group, children: [...group.children, node] });
  }
</script>

<fieldset class="flex flex-col gap-2 {depth ? 'rounded-md border border-border p-3' : ''}" data-testid="rule-condition-group">
  <legend class="sr-only">Condition group</legend>
  <div class="flex flex-wrap items-center gap-2 text-sm">
    {#if depth}
      <label class="inline-flex min-h-[40px] items-center gap-1.5 text-xs text-secondary md:min-h-[30px]">
        <input type="checkbox" checked={group.negate} onchange={(event) => onchange({ ...group, negate: event.currentTarget.checked })} />
        Not
      </label>
    {/if}
    <span class="text-secondary">Match</span>
    <Select label="Match" value={group.match} options={MATCH} onchange={(match: 'all' | 'any') => onchange({ ...group, match })} />
    {#if onremove}
      <Button variant="ghost" size="sm" onclick={onremove}>Remove group</Button>
    {/if}
  </div>
  {#each group.children as child, index (child.id)}
    {#if child.type === 'group'}
      <ConditionGroupEditor group={child} depth={depth + 1} {instance}
        onchange={(node) => replace(index, node)} onremove={() => remove(index)} />
    {:else}
      <ConditionLeafEditor leaf={child} {instance} onchange={(node) => replace(index, node)} onremove={() => remove(index)} />
    {/if}
  {/each}
  <div class="flex flex-wrap gap-2">
    <Button variant="secondary" size="sm" onclick={() => add(newLeaf())}>Add condition</Button>
    {#if depth < 3}
      <Button variant="ghost" size="sm" onclick={() => add(newGroup(group.match === 'all' ? 'any' : 'all'))}>Add group</Button>
    {/if}
  </div>
</fieldset>
