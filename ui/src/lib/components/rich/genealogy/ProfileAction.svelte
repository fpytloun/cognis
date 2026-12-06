<script lang="ts">
  import { getActionsContext, rowActionValues, rowActionVisible, type TableRowAction } from '../actions';
  import { actionIcon } from '../action-icons';
  import { getLiveContext } from '../live-data';

  /**
   * One declared action of a person profile, prefilled from a row: the person row for header and
   * section buttons (a labelled launcher), a section row for row buttons (a compact icon).
   */
  let { action, row, label = '', launcher = false }: {
    action: TableRowAction; row: Record<string, unknown>; label?: string; launcher?: boolean;
  } = $props();
  const actionState = getActionsContext()?.state;
  const live = getLiveContext()?.state;
  const values = $derived(rowActionValues($actionState?.definitions[action.run], action, row, $live?.result?.action_options?.[action.run]));
</script>

{#if rowActionVisible(action, row)}
  {#await Promise.all([import('../ActionControl.svelte'), actionIcon(action.icon)]) then [module, icon]}
    {#if launcher}
      <module.default name={action.run} rowValues={values} launcher icon={icon.default}
        triggerLabel={action.label ?? $actionState?.definitions[action.run]?.label ?? action.run} />
    {:else}
      <module.default name={action.run} rowValues={values} rowLabel={label} compact iconOnly icon={icon.default}
        triggerLabel={action.label ?? ''} />
    {/if}
  {/await}
{/if}
