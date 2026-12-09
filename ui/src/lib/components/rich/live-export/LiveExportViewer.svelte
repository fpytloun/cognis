<script lang="ts">
  import { onMount, setContext, type ComponentProps } from 'svelte';
  import RichDeliverable from '../RichDeliverable.svelte';
  import { DOCUMENT_DATA_CLIENT, type DocumentDataClient } from '../live-data';
  import { DOCUMENT_ACTION_CLIENT } from '../actions';
  import { DOCUMENT_CHAT_CLIENT } from '../document-chat';
  import { installSelectionCopy } from '$lib/selection-copy';
  import { installFind } from '$lib/find';

  let { viewerProps, client }: { viewerProps: ComponentProps<typeof RichDeliverable>; client: DocumentDataClient } = $props();
  setContext(DOCUMENT_DATA_CLIENT, client);
  // Without Cognis there are no actions to run and no document chat.
  setContext(DOCUMENT_ACTION_CLIENT, null);
  setContext(DOCUMENT_CHAT_CLIENT, null);
  onMount(() => installSelectionCopy());
  onMount(() => installFind());
</script>

<RichDeliverable {...viewerProps} audioEnabled={false} />
