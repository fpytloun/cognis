<script lang="ts">
  import { actionIcon } from './action-icons';
  import { getLiveContext } from './live-data';
  import { getActionsContext, rowActionValues, rowActionVisible, type RowAction, type TableRowAction } from './actions';

  /** Row actions of one table row: the legacy keyed `row_action` and declared `row_actions`. */
  export let row: Record<string, unknown>;
  export let rowKey: string;
  export let rowAction: RowAction | undefined = undefined;
  export let rowActions: TableRowAction[] = [];
  export let iconOnly = false;

  const state = getActionsContext()?.state;
  const live = getLiveContext()?.state;
  $: rowLabel = String(row[rowKey]);
  $: shown = rowActions.filter(action => rowActionVisible(action, row));
</script>

<div class="row-actions">
  {#await import('./ActionControl.svelte') then module}
    {#if rowAction}
      <svelte:component this={module.default} name={rowAction.run} fixedInputs={{ [rowAction.input]: row[rowKey] }}
        rowValues={row} {rowLabel} compact {iconOnly} />
    {/if}
    {#each shown as action, index (index)}
      {#await actionIcon(action.icon) then icon}
        <svelte:component this={module.default} name={action.run} rowValues={rowActionValues($state?.definitions[action.run], action, row, $live?.result?.action_options?.[action.run])}
          {rowLabel} compact iconOnly icon={icon.default} triggerLabel={action.label ?? ''} />
      {/await}
    {/each}
  {/await}
</div>

<style>
  .row-actions { display: inline-flex; align-items: center; gap: .25rem; }
</style>
