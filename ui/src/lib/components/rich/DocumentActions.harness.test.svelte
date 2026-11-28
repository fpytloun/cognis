<script lang="ts">
  import DocumentActions from './DocumentActions.svelte';
  import { createActionsContext, type ActionDefinition, type ActionRun } from './actions';

  export let definitions: Record<string, ActionDefinition> = {};
  export let items: ActionRun[] = [];
  export let canInspect = false;
  const context = createActionsContext();
  $: context.state.update(value => ({ ...value, definitions, items, canInspect }));
</script>

<DocumentActions onSearch={() => {}} />
