<script lang="ts">
  import LoaderCircle from 'lucide-svelte/icons/loader-circle';
  import CollapsibleNoticeCard from '$lib/components/chat-v2/CollapsibleNoticeCard.svelte';
  import SideThreadChat from './SideThreadChat.svelte';
  import { stripMarkdown } from '$lib/markdown';
  import type { SideThreadStore } from '$lib/side-threads/store.svelte';
  import type { SideThread } from '$lib/side-threads/types';

  /** `/btw` card in the timeline: one line when collapsed, the answer and follow-ups when expanded. */
  let { thread, store }: { thread: SideThread; store: SideThreadStore } = $props();
  const expanded = $derived(store.isCardOpen(thread.thread_id));
  const preview = $derived(stripMarkdown(thread.answer_preview ?? '').replace(/\s+/g, ' ').trim());
  // While the answer streams, the one line shows the newest words of it.
  const liveTail = $derived(stripMarkdown(store.liveText(thread.thread_id)?.text ?? '').replace(/\s+/g, ' ').trim().slice(-240));
  const summaryText = $derived(thread.status === 'failed' ? 'The answer failed.'
    : liveTail || preview || (thread.status === 'running' ? 'Thinking…' : 'No answer was available.'));
  const showTail = $derived(thread.status !== 'failed' && liveTail !== '');
</script>

<CollapsibleNoticeCard label="Side question" {expanded} ontoggle={() => store.toggleCard(thread.thread_id)}>
  {#snippet heading()}
    <strong title={thread.question}>{thread.question}</strong>
    <span class="card-meta text-muted">Side question</span>
  {/snippet}
  {#snippet status()}
    {#if thread.status === 'running'}
      <LoaderCircle class="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />Answering
    {:else if thread.status === 'failed'}
      <span class="text-danger">Failed</span>
    {/if}
  {/snippet}
  {#snippet summary()}{#if !expanded}{#if showTail}<span class="tail" data-testid="side-thread-preview-tail"><bdi>{summaryText}</bdi></span>{:else}{summaryText}{/if}{/if}{/snippet}
  {#snippet details()}
    <div class="mt-3"><SideThreadChat {thread} {store} showHeadline={false} transcriptClass="max-h-72" /></div>
  {/snippet}
</CollapsibleNoticeCard>

<style>
  /* Clip the start of the line, not the end, so the newest words stay visible. */
  .tail { display: block; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; direction: rtl; text-align: left; }
  .tail bdi { direction: ltr; unicode-bidi: isolate; }
</style>
