<script lang="ts">
  import { onDestroy, tick, untrack } from 'svelte';
  import { getDocumentChatV2 } from '$lib/document-sharing-context';
  import { renderMarkdown } from '$lib/markdown';
  import { shouldSendComposerMessage } from '$lib/chat-v2/composer-keyboard';
  import Button from '$lib/components/ui/Button.svelte';
  import type { Agent } from '$lib/types/api';
  import { DOCUMENT_CHAT_MESSAGE_MAX } from './document-chat';
  import type { DocumentChatView } from './document-chat-view.svelte';
  import type { DocumentChatTimeline } from './document-chat-v2.svelte';
  import './document-actions.css';
  /**
   * The embedded chat about a document: greeting, suggested prompts, the reader's
   * conversation and a composer pinned below its own scroll area. Hosts place it in
   * a sidebar tab or a sheet. In the app it renders with the Chat v2 components and
   * store; the standalone viewer, which loads no app stylesheet or API client, keeps
   * this self-styled transcript.
   */
  let { view, params, onClose, heading = true }: {
    view: DocumentChatView; params: () => Record<string, unknown>; onClose?: () => void; heading?: boolean;
  } = $props();
  let viewport = $state<HTMLDivElement | null>(null);
  const chat = $derived(view.state);
  const items = $derived(view.items);
  const agentName = $derived(chat?.agent_name || 'Assistant');
  const notice = $derived(
    chat?.reason === 'step_profile_unavailable'
      ? chat.message || 'This chat is unavailable: its step profile is no longer available.'
      : 'You can read this document, but chatting about it needs permission to run its actions.'
  );
  const coarse = typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches;

  const loadV2 = getDocumentChatV2();
  let v2 = $state<Awaited<ReturnType<NonNullable<typeof loadV2>>> | null>(null);
  let timeline = $state<DocumentChatTimeline | null>(null);
  // A renderer that fails to load leaves the light transcript in place.
  let v2Failed = $state(false);
  const v2Pending = $derived(!!loadV2 && !v2Failed && !timeline);
  if (loadV2) {
    void loadV2().catch(() => { v2Failed = true; return null; }).then((module) => {
      if (!module) return;
      if (destroyed) return;
      const created = new module.DocumentChatTimeline(module.documentChatHistoryClient, () => view.id);
      view.outgoingListener = {
        add: (id, content) => created.addOutgoing(id, content),
        fail: (id) => created.failOutgoing(id),
      };
      timeline = created;
      v2 = module;
    });
  }
  let destroyed = false;
  onDestroy(() => { destroyed = true; timeline?.dispose(); view.outgoingListener = null; });
  const agent = $derived({ agent_id: 'document-chat', name: agentName, display_name: agentName, avatar_url: chat?.agent_avatar_url ?? null } as unknown as Agent);
  const v2Items = $derived(timeline ? [...(chat?.greeting && v2 ? [v2.greetingItem(chat.greeting)] : []), ...timeline.items] : []);
  const hasMessages = $derived(timeline ? timeline.items.length > 0 : items.length > 0);

  // Every state refresh (the panel polls while a reply is pending) syncs the timeline.
  $effect(() => {
    const state = view.state;
    const current = timeline;
    if (!current || !state || !(state.items.length || state.pending)) return;
    untrack(() => void current.sync());
  });

  // Follow new messages while the reader is at the bottom; scrollback stays put.
  let pinned = true;
  $effect(() => {
    void (timeline ? v2Items.length : items.length);
    void view.waiting;
    if (!untrack(() => pinned)) return;
    void tick().then(() => { if (viewport) viewport.scrollTop = viewport.scrollHeight; });
  });

  async function scrolled(): Promise<void> {
    if (!viewport) return;
    pinned = viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight < 48;
    if (!timeline || viewport.scrollTop > 80 || !timeline.hasMoreBefore || timeline.loadingOlder) return;
    // Older pages load above the reader's position without moving it.
    const fromBottom = viewport.scrollHeight - viewport.scrollTop;
    await timeline.backfill();
    await tick();
    if (viewport) viewport.scrollTop = viewport.scrollHeight - fromBottom;
  }

  function send(text = view.draft): void { void view.send(text, params()); }

  function keydown(event: KeyboardEvent): void {
    // Enter sends on hardware keyboards; on touch screens the send button does.
    if (!shouldSendComposerMessage(event, { enterToSend: true, softwareKeyboardOpen: coarse })) return;
    event.preventDefault();
    send();
  }
</script>

<section class="document-chat" aria-label="Chat about this document" data-testid="document-chat-panel">
  {#if heading}
    <header class="document-chat-header">
      <h3>Chat{#if chat?.agent_name}<span>{` · ${chat.agent_name}`}</span>{/if}</h3>
      {#if onClose}
        <Button variant="ghost" size="icon" class="document-icon-action" aria-label="Close chat" title="Close chat" onclick={onClose}>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18" stroke-linecap="round" /></svg>
        </Button>
      {/if}
    </header>
  {/if}
  <div bind:this={viewport} class="document-chat-transcript" data-testid="document-chat-transcript" onscroll={() => void scrolled()}>
    {#if !chat || v2Pending}
      <!-- In the app the Chat v2 renderer replaces the light transcript: wait for it rather than flash both. -->
      <p class="document-chat-muted" role="status">{view.error || 'Loading chat…'}</p>
    {:else if v2 && timeline}
      {#if timeline.loadingOlder}<p class="document-chat-muted" role="status">Loading earlier messages…</p>{/if}
      {#if timeline.failed}
        <p class="document-chat-muted" role="status">Couldn't load the conversation.
          <Button variant="ghost" size="sm" onclick={() => void timeline?.sync()}>Retry</Button></p>
      {/if}
      <div class="document-chat-timeline" data-testid="document-chat-timeline">
        <v2.ChatV2TimelineList items={v2Items} cycleStates={timeline.store.cycleStates} compact {agent}
          scope={timeline.store.snapshot.scope ?? undefined} />
      </div>
      {#if view.waiting}<p class="document-chat-muted" role="status" data-testid="document-chat-waiting">{agentName} is replying…</p>{/if}
      {#if view.canSend && !hasMessages && chat.suggestions.length}
        <div class="document-chat-suggestions" role="group" aria-label="Suggested questions">
          {#each chat.suggestions as suggestion (suggestion)}
            <Button variant="secondary" size="sm" class="document-chat-suggestion" disabled={view.sending} onclick={() => send(suggestion)}>{suggestion}</Button>
          {/each}
        </div>
      {/if}
    {:else}
      <ol aria-label="Chat messages">
        {#if chat.greeting}
          <li class="assistant">
            <span class="document-chat-author">{agentName}</span>
            <div class="chat-markdown document-chat-text">{@html renderMarkdown(chat.greeting)}</div>
          </li>
        {/if}
        {#each items as item (item.id)}
          {#if item.kind === 'event'}
            <li class="event">
              <p class="document-chat-event" class:failed={item.status === 'failed'} data-testid="document-chat-event">
                {#if item.event === 'revised'}
                  {item.status === 'failed' ? 'Revision failed' : item.revision ? `Revised · revision ${item.revision}` : 'Revising…'}
                {:else if item.event === 'refused'}
                  {item.label || 'This message was not answered.'}
                {:else if item.event === 'source'}
                  {item.status === 'failed' ? `Could not update ${item.label ?? 'data'}` : item.revision ? `Updated ${item.label ?? 'data'} · revision ${item.revision}` : `Updating ${item.label ?? 'data'}…`}
                {:else}
                  {item.status === 'failed' ? 'Could not run' : item.status === 'running' ? 'Running' : 'Ran'} {item.label ?? 'action'}
                {/if}
              </p>
            </li>
          {:else if item.role === 'user'}
            <li class="user" data-testid="document-chat-message-item">
              <div class="chat-markdown document-chat-text document-chat-bubble">{@html renderMarkdown(item.content)}</div>
            </li>
          {:else}
            <li class="assistant" data-testid="document-chat-message-item">
              <span class="document-chat-author">{agentName}</span>
              <div class="chat-markdown document-chat-text">{@html renderMarkdown(item.content)}</div>
            </li>
          {/if}
        {/each}
      </ol>
      {#if view.waiting}<p class="document-chat-muted" role="status" data-testid="document-chat-waiting">{agentName} is replying…</p>{/if}
      {#if view.canSend && !items.length && chat.suggestions.length}
        <div class="document-chat-suggestions" role="group" aria-label="Suggested questions">
          {#each chat.suggestions as suggestion (suggestion)}
            <Button variant="secondary" size="sm" class="document-chat-suggestion" disabled={view.sending} onclick={() => send(suggestion)}>{suggestion}</Button>
          {/each}
        </div>
      {/if}
    {/if}
  </div>
  {#if view.error && chat}<p class="document-chat-error" role="alert">{view.error}</p>{/if}
  {#if chat}
    <footer class="document-chat-footer">
      {#if view.canSend && v2}
        <v2.ChatV2Composer bind:value={view.draft} compact showMic={false} allowQueue={false} allowSlashCommands={false}
          maxLength={DOCUMENT_CHAT_MESSAGE_MAX} placeholder={`Ask ${agentName}`} ariaLabel="Message about this document"
          textareaTestId="document-chat-message" sendAriaLabel="Send message" busy={view.sending} disabled={view.sending}
          onSend={() => send()} />
        {#if chat.reason === 'join_required'}<p class="document-chat-hint">Your first message joins this document as a guest.</p>{/if}
      {:else if view.canSend && v2Pending}
        <!-- The Chat v2 composer is still loading. -->
      {:else if view.canSend}
        <!-- No form: sandboxed document frames without allow-forms block submission. -->
        <div class="document-chat-composer">
          <textarea bind:value={view.draft} rows="2" placeholder={`Ask ${agentName}`} aria-label="Message about this document"
            data-testid="document-chat-message" onkeydown={keydown} disabled={view.sending}></textarea>
          <Button variant="ghost" size="icon" class="document-icon-action document-chat-send" aria-label="Send message" title="Send message"
            onclick={() => send()} disabled={view.sending || !view.draft.trim() || view.draft.length > DOCUMENT_CHAT_MESSAGE_MAX}>
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7" stroke-linecap="round" stroke-linejoin="round" /></svg>
          </Button>
        </div>
        {#if view.draft.length > DOCUMENT_CHAT_MESSAGE_MAX}<p role="alert" class="document-chat-error">Messages must be at most 4,000 characters.</p>{/if}
        {#if chat.reason === 'join_required'}<p class="document-chat-hint">Your first message joins this document as a guest.</p>{/if}
      {:else}
        <p class="document-chat-muted" role="status" data-testid="document-chat-notice">{notice}</p>
      {/if}
    </footer>
  {/if}
</section>

<style>
  .document-chat {
    display: flex; flex: 1 1 auto; flex-direction: column; min-height: 0;
    color: rgb(var(--color-foreground)); font-size: .875rem; line-height: 1.45;
  }
  .document-chat-header {
    display: flex; flex: none; align-items: center; gap: .5rem; padding: .5rem 1rem;
    border-bottom: 1px solid rgb(var(--color-separator));
  }
  .document-chat-header h3 { flex: 1; min-width: 0; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: .875rem; font-weight: 500; }
  .document-chat-header h3 span, .document-chat-muted, .document-chat-author, .document-chat-hint { color: rgb(var(--color-muted)); }
  .document-chat-transcript { flex: 1 1 auto; min-height: 0; overflow-y: auto; overscroll-behavior: contain; padding: 1rem .75rem; }
  .document-chat-timeline { display: flex; flex-direction: column; gap: .75rem; min-width: 0; }
  ol { display: flex; flex-direction: column; gap: 1rem; margin: 0; padding: 0; list-style: none; }
  li { display: flex; flex-direction: column; gap: .25rem; min-width: 0; }
  li.user { align-items: flex-end; }
  .document-chat-author { font-size: .75rem; font-weight: 500; }
  .document-chat-text { max-width: 100%; overflow-wrap: anywhere; }
  .document-chat-text :global(:first-child) { margin-top: 0; }
  .document-chat-text :global(:last-child) { margin-bottom: 0; }
  .document-chat-text :global(p) { margin: 0 0 .5rem; }
  /* Markdown lists inside replies keep their markers; the transcript list above does not. */
  .document-chat-text :global(ul), .document-chat-text :global(ol) { margin: 0 0 .5rem; padding-left: 1.25rem; }
  .document-chat-text :global(ul) { list-style: disc; }
  .document-chat-text :global(ol) { list-style: decimal; }
  .document-chat-text :global(li) { display: list-item; }
  /* The standard chat bubble pair, from the theme tokens. */
  .document-chat-bubble {
    max-width: 88%; padding: .5rem .75rem; border-radius: 1.1rem; border: 1px solid var(--message-user-border);
    background: var(--message-user-bg); color: var(--message-user-fg);
  }
  .document-chat-event {
    align-self: center; max-width: 100%; margin: 0; padding: .25rem .625rem; border-radius: 9999px;
    border: 1px solid rgb(var(--color-separator)); font-size: .75rem; line-height: 1rem; color: rgb(var(--color-muted));
  }
  .document-chat-event.failed, .document-chat-error { color: rgb(var(--color-danger)); }
  .document-chat-muted { margin: .75rem 0 0; }
  .document-chat-suggestions { display: flex; flex-wrap: wrap; gap: .5rem; margin-top: 1rem; }
  .document-chat-suggestions :global(.document-chat-suggestion) {
    min-height: 2.25rem; height: auto; padding: .375rem .75rem; border-radius: .75rem; border: 1px solid rgb(var(--color-control-border));
    background: rgb(var(--color-surface)); color: rgb(var(--color-foreground)); font: inherit; text-align: left; white-space: normal; cursor: pointer;
  }
  .document-chat-suggestions :global(.document-chat-suggestion:hover:not(:disabled)) { border-color: rgb(var(--color-accent) / .5); color: rgb(var(--color-accent)); }
  .document-chat-error { flex: none; margin: 0; padding: .5rem 1rem; }
  .document-chat-footer {
    flex: none; padding: .75rem .75rem max(.75rem, var(--app-bottom-control-inset, 0px));
    border-top: 1px solid rgb(var(--color-separator));
  }
  .document-chat-composer {
    display: flex; align-items: flex-end; gap: .25rem; padding: .25rem .25rem .25rem .75rem;
    border: 1px solid rgb(var(--color-control-border)); border-radius: 1rem; background: rgb(var(--color-surface));
  }
  .document-chat-composer:focus-within { border-color: rgb(var(--color-accent)); }
  textarea {
    flex: 1; min-width: 0; min-height: 2.5rem; max-height: 10rem; padding: .5rem 0; border: 0; outline: 0; resize: none;
    background: transparent; color: inherit; font: inherit; field-sizing: content;
  }
  .document-chat-hint { margin: .5rem 0 0; text-align: center; font-size: .75rem; }
  @media (pointer: coarse) {
    .document-chat-suggestions :global(.document-chat-suggestion) { min-height: 2.75rem; }
    /* 16px keeps iOS from zooming into the field. */
    textarea { font-size: 1rem; }
  }
</style>
