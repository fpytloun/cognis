<script lang="ts">
  import ChatMessage from '$lib/components/ChatMessage.svelte';
  import { provideFlatTranscript } from '$lib/side-threads/context';
  import type { MessageTimelineItem } from '$lib/timeline-render-model';

  let { item, flat }: { item: MessageTimelineItem; flat: boolean } = $props();
  // svelte-ignore state_referenced_locally (fixed for the harness lifetime)
  if (flat) provideFlatTranscript();
</script>

<ChatMessage {item} compact />
