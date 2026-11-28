<script lang="ts">
  import ChatReactiveFeedbackHarness from '$lib/components/feedback/ChatReactiveFeedbackHarness.svelte';
  import { provideSideThreads } from './context';
  import type { SideThreadHub } from './hub.svelte';

  let { hub, ...rest }: { hub: SideThreadHub } & Parameters<typeof ChatReactiveFeedbackHarness>[1] = $props();
  // svelte-ignore state_referenced_locally (the hub is fixed for the harness lifetime)
  provideSideThreads(hub);
</script>

<ChatReactiveFeedbackHarness {...rest} />
