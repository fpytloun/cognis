<script lang="ts">
  import ScopedChatV2Timeline from '$lib/components/chat-v2/ScopedChatV2Timeline.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { untrack } from 'svelte';
  import { renderMarkdown } from '$lib/markdown';
  import { sideThreadErrorMessage } from '$lib/side-threads/errors';
  import { provideFlatTranscript } from '$lib/side-threads/context';
  import { sessionTimelineScope } from '$lib/chat-v2/types';
  import type { SideThreadStore } from '$lib/side-threads/store.svelte';
  import type { SideThread } from '$lib/side-threads/types';

  /**
   * Minimal chat over a side thread's child session: its transcript is the
   * session-scoped Chat v2 timeline, resynced on every side_thread_updated, the answer being written streams in below it
   * as side_thread_delta text, and follow-ups go to the side-thread route.
   * Shared by the Explain panel and the /btw card.
   */
  let { thread, store, transcriptClass = 'max-h-64', showHeadline = true }: {
    thread: SideThread;
    store: SideThreadStore;
    /** Height cap of the transcript; it is otherwise as tall as its content. */
    transcriptClass?: string;
    /** The /btw card already carries its question in its title. */
    showHeadline?: boolean;
  } = $props();
  provideFlatTranscript();
  /** Server cap on a follow-up (cognis/api/chat_v2/schemas.py), in code points. */
  const FOLLOW_UP_LIMIT = 8000;

  // Child turns are not scheduler-admitted, so the session scope has no live frames. The backend
  // streams the text as side_thread_delta, saves each segment, then announces it with side_thread_updated.
  const live = $derived(store.liveText(thread.thread_id));
  const liveHtml = $derived(live?.text ? renderMarkdown(live.text) : '');
  let liveEl = $state<HTMLElement>();
  $effect(() => {
    void live?.text;
    // Follow the growing text unless the reader scrolled up in it.
    const el = liveEl;
    if (el && el.scrollHeight - el.scrollTop - el.clientHeight < 48) el.scrollTop = el.scrollHeight;
  });
  let timeline = $state<{ refresh(): Promise<void> }>();
  let syncing = false, syncAgain = false;
  // Bursts of updates collapse into the running sync plus one more.
  async function syncTimeline() {
    if (syncing) { syncAgain = true; return; }
    syncing = true;
    try {
      do {
        syncAgain = false;
        // Everything streamed so far is saved: once the sync has brought it in, the live copy goes.
        const saved = store.savedLiveSeq(thread.thread_id);
        await timeline?.refresh();
        store.dropLive(thread.thread_id, saved);
      } while (syncAgain);
    } finally { syncing = false; }
  }
  let seenTick = untrack(() => store.updateTicks[thread.thread_id] ?? 0);
  $effect(() => {
    const tick = store.updateTicks[thread.thread_id] ?? 0;
    if (tick === seenTick || !timeline) return;
    seenTick = tick;
    void untrack(syncTimeline);
  });

  // No conversation id: messages of this transcript are not commentable or explainable.
  const scope = $derived(sessionTimelineScope(thread.thread_id));
  let draft = $state('');
  let sending = $state(false);
  let error = $state('');
  const running = $derived(thread.status === 'running');
  const blocked = $derived(running || !thread.follow_up_allowed);
  const hint = $derived(thread.status === 'failed' && !running ? 'The answer failed.'
    : !running && !thread.follow_up_allowed ? 'Follow-ups are unavailable after the conversation was compacted.' : '');

  // The server counts code points (Python len), not UTF-16 units, so neither textarea maxlength nor .length fits.
  const codePoints = $derived(Array.from(draft.trim()).length);
  const tooLong = $derived(codePoints > FOLLOW_UP_LIMIT);

  async function send() {
    const content = draft.trim();
    if (!content || sending || blocked || tooLong) return;
    sending = true; error = '';
    try {
      await store.sendFollowUp(thread.thread_id, content);
      draft = '';
    } catch (cause) {
      error = sideThreadErrorMessage(cause, 'The follow-up could not be sent. Try again.');
    } finally {
      sending = false;
    }
  }
  // The thread's first message is a controller prompt the backend leaves out; this header states what was asked.
  const headline = $derived(thread.kind === 'btw' ? thread.question : store.quotes[thread.thread_id] ?? '');
  function keydown(event: KeyboardEvent) {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); void send(); }
  }
</script>

<div class="flex min-h-0 flex-col gap-2" data-testid="side-thread-chat">
  {#if showHeadline && headline}
    <blockquote class="line-clamp-2 break-words border-l-2 border-accent pl-2 text-sm text-secondary" title={headline} data-testid="side-thread-headline">{headline}</blockquote>
  {/if}
  <!-- Plain prose on the surface that holds it; the timeline's own padding is dropped. -->
  <div class={`flex min-h-0 flex-col overflow-hidden [&_[data-testid=scoped-timeline-viewport]]:!p-0 [&_[data-timeline-row-key]]:!mb-2 ${transcriptClass}`}>
    <ScopedChatV2Timeline bind:this={timeline} {scope} compact showTodoDrawer={false} showQueuedMessages={false} showLiveIndicator={false}
      emptyLabel="" />
  </div>
  {#if live?.text}
    <div bind:this={liveEl} class="chat-markdown prose max-h-64 max-w-none overflow-y-auto break-words prose-pre:overflow-x-auto prose-code:text-accent prose-code:before:content-none prose-code:after:content-none"
      data-testid="side-thread-live">{@html liveHtml}</div>
  {:else if running}
    <p class="text-sm text-muted" role="status" data-testid="side-thread-thinking">Thinking…</p>
  {/if}
  {#if hint}<p class={`text-xs ${thread.status === 'failed' && !running ? 'text-danger' : 'text-muted'}`} role="status">{hint}</p>{/if}
  {#if error}<p class="text-xs text-danger" role="alert">{error}</p>{/if}
  {#if codePoints >= FOLLOW_UP_LIMIT * 0.9}
    <p class={`text-xs ${tooLong ? 'text-danger' : 'text-muted'}`} role={tooLong ? 'alert' : 'status'} data-testid="follow-up-count">{codePoints} / {FOLLOW_UP_LIMIT} characters{tooLong ? ' — shorten the follow-up to send it' : ''}</p>
  {/if}
  <form class="flex items-end gap-2" onsubmit={(event) => { event.preventDefault(); void send(); }}>
    <label class="min-w-0 flex-1">
      <span class="sr-only">Follow-up</span>
      <textarea bind:value={draft} rows="1" aria-invalid={tooLong} disabled={blocked || sending} onkeydown={keydown}
        placeholder="Ask a follow-up…"
        class="max-h-28 min-h-9 w-full resize-none rounded-lg border border-separator bg-canvas px-2.5 py-1.5 text-sm placeholder:text-muted focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/30 disabled:opacity-60"></textarea>
    </label>
    <Button type="submit" size="sm" disabled={blocked || sending || tooLong || !draft.trim()}>{sending ? 'Sending…' : 'Send'}</Button>
  </form>
</div>
