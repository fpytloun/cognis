<script lang="ts">
  import ChatV2TimelineList from '$lib/components/chat-v2/ChatV2TimelineList.svelte';
  import { provideSideThreads } from './context';
  import type { SideThreadHub } from './hub.svelte';
  import type { TimelineItem, TimelineScope } from '$lib/chat-v2/types';

  let { hub, items, loadedItems, scope }: {
    hub: SideThreadHub; items: TimelineItem[]; loadedItems?: TimelineItem[]; scope: TimelineScope;
  } = $props();
  // svelte-ignore state_referenced_locally (the hub is fixed for the harness lifetime)
  provideSideThreads(hub);
</script>

<ChatV2TimelineList {items} {loadedItems} {scope} />
