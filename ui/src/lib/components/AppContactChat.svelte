<script lang="ts">
  import { api } from '$lib/api/client';
  import type { AppContactView } from '$lib/app-contacts';
  import type { Agent } from '$lib/types/api';
  import TimelineItemRenderer from '$lib/components/timeline/TimelineItemRenderer.svelte';
  import ChatV2Composer from '$lib/components/chat-v2/ChatV2Composer.svelte';
  import SessionLogHeader from '$lib/components/chat-v2/SessionLogHeader.svelte';
  import AgentAvatar from '$lib/components/AgentAvatar.svelte';
  import UserIdentity from '$lib/components/UserIdentity.svelte';
  import Menu from 'lucide-svelte/icons/menu';
  import ArrowLeft from 'lucide-svelte/icons/arrow-left';
  import ChatHeaderMenu from '$lib/components/chat/ChatHeaderMenu.svelte';
  import SessionDetailsButton from '$lib/components/session/SessionDetailsButton.svelte';
  import { requestOpenMobileNav } from '$lib/stores/mobileNav';
  import Button from '$lib/components/ui/Button.svelte';
  import { renderMarkdown } from '$lib/markdown';
  import { confirmAction } from '$lib/stores/confirm';
  import { tick } from 'svelte';

  let { contactId, standalone = false, agent = null, onOpenSidebar, onInitialLoaded }: {
    contactId: string; standalone?: boolean; agent?: Agent | null; onOpenSidebar?: () => void;
    onInitialLoaded?: () => void;
  } = $props();
  const infoId = $props.id();

  let contact = $state<AppContactView | null>(null);
  let error = $state('');
  let loadError = $state('');
  let draft = $state('');
  let busy = $state(false);
  let editingTitle = $state(false);
  let infoOpen = $state(false);
  let titleDraft = $state('');
  let viewport = $state<HTMLDivElement | null>(null);
  let readSequence = 0;
  let lastAttempt: { content: string; id: string } | null = null;

  $effect(() => {
    const id = contactId;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let initialLoaded = false;
    contact = null;
    draft = '';
    lastAttempt = null;
    error = '';
    loadError = '';
    editingTitle = false;
    infoOpen = false;
    busy = false;
    async function refresh(): Promise<void> {
      const sequence = ++readSequence;
      try {
        const next = await api.appContacts.get(id, { signal: abort.signal });
        if (!abort.signal.aborted && sequence === readSequence) {
          const following = !viewport || viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop < 72;
          const changed = next.messages.at(-1)?.id !== contact?.messages.at(-1)?.id;
          contact = next;
          loadError = '';
          if (!initialLoaded) {
            initialLoaded = true;
            onInitialLoaded?.();
          }
          await tick();
          if (!abort.signal.aborted && following && changed && viewport) viewport.scrollTop = viewport.scrollHeight;
        }
      } catch (cause) {
        if (!abort.signal.aborted && sequence === readSequence) loadError = cause instanceof Error ? cause.message : 'Could not load this conversation. Try refreshing.';
      } finally {
        if (!abort.signal.aborted) timer = setTimeout(() => void refresh(), 5000);
      }
    }
    void refresh();
    return () => { abort.abort(); clearTimeout(timer); };
  });

  async function send(): Promise<void> {
    if (busy || !contact?.can_reply || !draft.trim() || draft.length > 32000) return;
    const id = contactId;
    const content = draft;
    if (lastAttempt?.content !== content) lastAttempt = { content, id: crypto.randomUUID() };
    busy = true;
    readSequence++;
    error = '';
    try {
      await api.appContacts.reply(id, content, lastAttempt.id);
      if (id !== contactId) return;
      draft = '';
      lastAttempt = null;
      const sequence = ++readSequence;
      const next = await api.appContacts.get(id);
      if (id === contactId && sequence === readSequence) {
        contact = next;
        await tick();
        if (viewport) viewport.scrollTop = viewport.scrollHeight;
      }
    } catch (cause) {
      if (id === contactId) error = cause instanceof Error ? cause.message : 'Reply was not confirmed. Retry to check the same message safely.';
    } finally {
      if (id === contactId) busy = false;
    }
  }

  async function end(block: boolean): Promise<void> {
    if (busy) return;
    const id = contactId;
    if (!await confirmAction({
      title: block ? 'Block sender?' : 'End conversation?',
      message: block
        ? 'Stop this exchange and future contact from this sender across their agents. Your visible history is kept.'
        : 'Stop replies and agent activity for this exchange. Your visible history is kept.',
      confirmLabel: block ? 'Block sender' : 'End conversation',
    }) || id !== contactId) return;
    busy = true;
    error = '';
    try {
      await api.appContacts.end(id, block);
      const sequence = ++readSequence;
      const next = await api.appContacts.get(id);
      if (id === contactId && sequence === readSequence) contact = next;
    } catch (cause) {
      if (id === contactId) error = cause instanceof Error ? cause.message : 'Could not end this contact. Try again.';
    } finally {
      if (id === contactId) busy = false;
    }
  }

  async function rename(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    const conversationId = contact?.conversation_id;
    const title = titleDraft.trim();
    if (!conversationId || !title || busy) return;
    const id = contactId;
    busy = true;
    error = '';
    readSequence++;
    try {
      await api.conversations.update(conversationId, { title });
      if (id === contactId && contact) {
        readSequence++;
        contact = { ...contact, title };
        editingTitle = false;
      }
    } catch (cause) {
      if (id === contactId) error = cause instanceof Error ? cause.message : 'Could not rename this conversation.';
    } finally {
      if (id === contactId) busy = false;
    }
  }

</script>

<svelte:head><title>{contact?.title ?? 'Conversation'} · Cognis</title></svelte:head>
<div class="flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden" data-testid="app-contact-chat">
  <SessionLogHeader title={contact?.title ?? 'Conversation'} testId="app-contact-header" conversation>
    {#snippet leading()}
      {#if onOpenSidebar || standalone}
        <div class={standalone ? 'flex shrink-0 items-center gap-1.5' : 'flex shrink-0 items-center gap-1.5 lg:hidden'}>
          <Button variant="ghost" size="icon-mobile" class="w-10 shrink-0 lg:hidden" aria-label="Navigation" title="Navigation" onclick={requestOpenMobileNav}><Menu class="h-5 w-5" strokeWidth={1.6} /></Button>
          {#if onOpenSidebar}<Button variant="ghost" size="icon-mobile" class="w-10 shrink-0" aria-label="Open conversations" onclick={onOpenSidebar}><ArrowLeft class="h-4 w-4" /></Button>
          {:else}<a href="/notifications" aria-label="Back to inbox" class="flex h-11 w-10 shrink-0 items-center justify-center rounded-lg text-muted hover:bg-surface-hover hover:text-foreground"><ArrowLeft class="h-4 w-4" /></a>{/if}
        </div>
      {/if}
    {/snippet}
    {#snippet metadata()}
      {#if contact}
        <div class="flex min-w-0 items-center gap-1.5">
          <AgentAvatar name={contact.agent_name} avatarUrl={contact.agent_avatar_url} class="h-4 w-4 shrink-0" />
          <span class="truncate">{contact.agent_name}<span class="hidden sm:inline"> · On behalf of <UserIdentity label={contact.sender_email} disabled={contact.sender_disabled} /></span></span>
        </div>
      {/if}
    {/snippet}
    {#snippet actions()}
      {#if contact}
        <ChatHeaderMenu mobileOnly={false} items={[
          ...(contact.conversation_id ? [{ label: 'Rename conversation', icon: 'rename' as const, disabled: busy, run: () => { titleDraft = contact?.title ?? ''; editingTitle = true; } }] : []),
          ...(contact.can_reply ? [{ label: 'End conversation', icon: 'end' as const, disabled: busy, run: () => void end(false) }] : []),
          ...(!contact.blocked ? [{ label: 'Block sender', icon: 'block' as const, disabled: busy, run: () => void end(true) }] : []),
        ]} />
        <SessionDetailsButton compact open={infoOpen} ariaControls={infoId} testId="app-contact-info-toggle" onclick={() => infoOpen = !infoOpen} />
      {/if}
    {/snippet}
  </SessionLogHeader>
  {#if infoOpen && contact}
    <section id={infoId} aria-label="Conversation details" class="shrink-0 border-b border-separator px-4 py-3 text-sm text-muted">
      <p>{contact.agent_name} · On behalf of <UserIdentity label={contact.sender_email} disabled={contact.sender_disabled} /></p>
      <p>{contact.blocked ? 'Sender blocked' : contact.can_reply ? 'Accepting replies' : 'Not accepting replies'}</p>
    </section>
  {/if}
  {#if editingTitle}
    <form class="flex shrink-0 flex-wrap items-center gap-2 border-b border-separator p-3" onsubmit={rename}>
      <label class="sr-only" for="app-contact-title">Conversation title</label>
      <input id="app-contact-title" aria-label="Conversation title" bind:value={titleDraft} maxlength="200" disabled={busy} class="min-h-11 min-w-0 flex-1 rounded-lg border border-control-border bg-surface px-3" />
      <button type="submit" disabled={busy || !titleDraft.trim()} class="min-h-11 rounded-lg px-3 text-accent">Save</button>
      <button type="button" onclick={() => { editingTitle = false; }} class="min-h-11 rounded-lg px-3 text-muted">Cancel</button>
    </form>
  {/if}
  {#if error || loadError}<p class="shrink-0 px-4 py-2 text-sm text-danger" role="alert">{error || loadError}</p>{/if}
  <div bind:this={viewport} class="min-h-0 flex-1 overflow-y-auto overscroll-contain px-3 py-4 sm:px-4" data-testid="app-contact-transcript">
  {#if contact}
    <ol class="mx-auto w-full max-w-4xl space-y-5" aria-label="Conversation messages">
      {#each contact.messages as message (message.id)}
        <li>
          <TimelineItemRenderer {agent} avatarUrl={contact.agent_avatar_url} item={{
            id: message.id, kind: 'message', role: message.direction === 'outgoing' ? 'user' : 'assistant',
            content: message.content, html: renderMarkdown(message.content), seq: null,
            timestamp: message.occurred_at, runtime: { agent_name: contact.agent_name },
            attachments: message.attachments,
          }} />
          {#each message.deliverables as sent (sent.deliverable_id)}
            <div class="mt-3">
              <TimelineItemRenderer {agent} avatarUrl={contact.agent_avatar_url} item={{
                id: `assistant-deliverable:${message.id}:${sent.deliverable_id}`, kind: 'assistant_deliverable',
                deliverableId: sent.deliverable_id, lineageId: sent.lineage_id,
                revision: sent.revision, format: sent.format, title: sent.title,
              }} />
            </div>
          {/each}
        </li>
      {/each}
    </ol>
  {:else if !loadError}
    <p class="text-sm text-muted" role="status">Loading conversation…</p>
  {/if}
  </div>
  {#if contact}
    <footer class="shrink-0 border-t border-separator px-3 pt-3 sm:px-4" style="padding-bottom: max(0.75rem, var(--app-bottom-control-inset, 0px));">
      <div class="mx-auto w-full max-w-4xl">
        {#if contact.can_reply}
          <ChatV2Composer bind:value={draft} {busy} maxLength={32000} placeholder={`Message ${contact.agent_name}`} ariaLabel="Message" textareaTestId="app-contact-message" showMic={false} allowQueue={false} allowSlashCommands={false} onSend={send} />
          {#if draft.length > 32000}<p role="alert" class="mt-1 text-xs text-danger">Messages must be at most 32,000 characters.</p>{/if}
        {:else}
          <p class="py-2 text-sm text-muted" role="status">{contact.expires_at ? `This exchange is ${contact.blocked ? 'blocked' : 'not accepting replies'}.` : 'One-way message. This message has no return route.'}</p>
        {/if}
        <p class="mt-2 text-center text-xs text-muted">Sender’s workspace · Only messages sent here are shared.</p>
      </div>
    </footer>
  {/if}
</div>
