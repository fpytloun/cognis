<script lang="ts">
  import { goto } from '$app/navigation';
  import { ApiError, api } from '$lib/api/client';
  import AudioPlaylist from '$lib/components/AudioPlaylist.svelte';
  import CompactHeaderActions from '$lib/components/CompactHeaderActions.svelte';
  import DocumentFavoriteButton from '$lib/components/DocumentFavoriteButton.svelte';
  import DocumentToolbar from '$lib/components/document/DocumentToolbar.svelte';
  import { getHostedWindow } from '$lib/components/document/hosted-window';
  import Button from '$lib/components/ui/Button.svelte';
  import Card from '$lib/components/ui/Card.svelte';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import type { LibraryItem } from '$lib/library';
  import { failureMessage, formatClock, isActiveRecording, speakerNames, uncertainChunks } from '$lib/recordings';
  import { confirmAction } from '$lib/stores/confirm';
  import type { RecordingTranscript, RecordingView } from '$lib/types/api';
  import { wsClient } from '$lib/ws/client';
  import Info from 'lucide-svelte/icons/info';
  import Trash2 from 'lucide-svelte/icons/trash-2';
  import X from 'lucide-svelte/icons/x';
  import MessageSquarePlus from 'lucide-svelte/icons/message-square-plus';
  import RecordingConversationDialog from './RecordingConversationDialog.svelte';
  import type { Snippet } from 'svelte';

  // In a workspace window the window's sidebar toggle replaces the menu's.
  const inWindow = !!getHostedWindow();

  let { item, canMutate, detailsOpen, onToggleDetails, onClose, actions }: {
    item: LibraryItem;
    canMutate: boolean;
    detailsOpen: boolean;
    onToggleDetails: () => void;
    onClose?: () => void;
    /** Extra toolbar actions owned by the caller. */
    actions?: Snippet<[RecordingView]>;
  } = $props();

  let view = $state<RecordingView | null>(null);
  let transcript = $state<RecordingTranscript | null>(null);
  let error = $state('');
  let busy = $state(false);
  let titleDraft = $state('');
  let editingTitle = $state(false);
  let positionMs = $state(0);
  let player = $state<{ seekTo: (ms: number) => void }>();
  let renaming = $state<string | null>(null);
  let speakerDraft = $state('');
  let discussing = $state(false);

  const names = $derived(speakerNames(transcript));
  const status = $derived(view?.status ?? item.recording?.status ?? 'queued');
  const parts = $derived((view?.segments ?? []).filter((s) => s.audio_url).map((s) => ({
    artifact_id: s.artifact_id, audio_url: s.audio_url as string, content_type: s.content_type, duration_seconds: s.duration_seconds,
  })));
  const offsets = $derived((view?.segments ?? []).filter((s) => s.audio_url).map((s) => s.offset_ms));
  const activeSegment = $derived(transcript?.segments.findLast((s) => s.start_ms <= positionMs)?.segment_id ?? null);
  const attendees = $derived((view?.calendar_event?.attendees ?? []).map((a) => a.name || a.email).filter(Boolean));
  const apps = $derived([...new Set((view?.app_activity ?? []).map((a) => a.app_name).filter(Boolean))]);

  async function load(id: string, signal?: AbortSignal) {
    const next = await api.recordings.get(id, { signal });
    // A transcript revision is immutable, so it is fetched only when the head changes.
    if (next.transcript_artifact_id && next.transcript_artifact_id !== view?.transcript_artifact_id) {
      transcript = await api.recordings.transcript(id, { signal });
    } else if (!next.transcript_artifact_id) transcript = null;
    view = next;
  }

  $effect(() => {
    const id = item.id;
    const controller = new AbortController();
    view = null; transcript = null; error = '';
    void load(id, controller.signal).catch((caught) => {
      if (!controller.signal.aborted) error = caught instanceof Error ? caught.message : 'Could not load the recording.';
    });
    const stop = wsClient.subscribe((event) => {
      if (event.type !== 'recording_updated' || event.recording_id !== id) return;
      if (event.deleted) { void leave(); return; }
      void load(id).catch(() => undefined);
    });
    return () => { controller.abort(); stop(); };
  });

  // Fallback while processing runs, in case a status event is missed (D12).
  $effect(() => {
    if (!isActiveRecording(status)) return;
    const id = item.id;
    const timer = window.setInterval(() => { void load(id).catch(() => undefined); }, 10_000);
    return () => window.clearInterval(timer);
  });

  // Playback URLs are short-lived; mint fresh ones shortly before they expire.
  $effect(() => {
    const expiries = (view?.segments ?? []).map((s) => Date.parse(s.url_expires_at ?? '')).filter(Number.isFinite);
    if (!expiries.length) return;
    const id = item.id;
    let timer = 0, stopped = false;
    // A successful load replaces the view and reschedules this effect; a failed
    // one retries on its own until it succeeds.
    const refresh = () => {
      void load(id).catch(() => { if (!stopped) timer = window.setTimeout(refresh, 10_000); });
    };
    timer = window.setTimeout(refresh, Math.max(5_000, Math.min(...expiries) - Date.now() - 30_000));
    return () => { stopped = true; window.clearTimeout(timer); };
  });

  async function leave() {
    if (onClose) onClose(); else await goto('/library');
  }

  async function run(action: () => Promise<RecordingView | void>, failure: string) {
    busy = true; error = '';
    try {
      const result = await action();
      if (result) view = result;
    } catch (caught) {
      error = caught instanceof Error ? caught.message : failure;
    } finally { busy = false; }
  }

  async function saveTitle() {
    editingTitle = false;
    const title = titleDraft.trim();
    if (!view || title === (view.title ?? '')) return;
    await run(() => api.recordings.patch(item.id, { title: title || null }), 'Could not rename the recording.');
  }

  async function saveSpeaker(speakerId: string) {
    const name = speakerDraft.trim();
    renaming = null;
    if (name === (names.get(speakerId) ?? '')) return;
    await run(async () => {
      const next = await api.recordings.patch(item.id, { speakers: [{ speaker_id: speakerId, display_name: name || null }] });
      transcript = await api.recordings.transcript(item.id);
      return next;
    }, 'Could not rename the speaker.');
  }

  async function retry() {
    if (!view) return;
    let shown: RecordingView = view;
    const ask = (current: RecordingView) => {
      const count = uncertainChunks(current);
      return count ? confirmResend(count, current.transcription?.uncertain_audio_ms ?? 0) : Promise.resolve(true);
    };
    if (!(await ask(shown))) return;
    await run(async () => {
      for (let round = 0; ; round++) {
        const count = uncertainChunks(shown);
        try {
          // The confirmation covers only the audio the dialog showed.
          return await api.recordings.transcribe(item.id, {
            idempotency_key: crypto.randomUUID(),
            resend_uncertain: count > 0,
            confirmed_audio_ms: count > 0 ? (shown.transcription?.uncertain_audio_ms ?? 0) : null,
          });
        } catch (caught) {
          // More audio is at risk than this view showed; reload it and ask once more.
          if (!(caught instanceof ApiError) || caught.code !== 'uncertain_dispatch_requires_confirmation' || round > 0) throw caught;
          await load(item.id);
          // Status events may replace the view while the dialog is open; the request
          // carries the amount the dialog showed.
          const reloaded = view as RecordingView | null;
          if (!reloaded || !uncertainChunks(reloaded) || !(await ask(reloaded))) return;
          shown = reloaded;
        }
      }
    }, 'Could not start transcription.');
  }

  function confirmResend(count: number | null, audioMs: number): Promise<boolean> {
    const what = count === 1 ? 'One part' : count ? `${count} parts` : 'Some parts';
    const amount = audioMs > 0 ? ` That is about ${formatClock(audioMs)} of audio.` : '';
    return confirmAction({
      title: 'Send audio again?',
      message: `${what} of this recording may already have been transcribed and billed. Sending them again can bill that audio twice.${amount}`,
      confirmLabel: 'Send again',
      variant: 'primary',
    });
  }

  async function cancel() {
    await run(() => api.recordings.cancel(item.id), 'Could not cancel transcription.');
  }

  async function remove() {
    const confirmed = await confirmAction({
      title: 'Delete recording?',
      message: 'The audio, the transcript and its history are deleted for you and everyone it is shared with. Conversations keep what they already quoted. This cannot be undone.',
      confirmLabel: 'Delete recording',
    });
    if (!confirmed) return;
    busy = true; error = '';
    try {
      try {
        await api.recordings.delete(item.id);
      } catch (caught) {
        // A retried delete whose first response was lost finds it gone (D18).
        if (!(caught instanceof ApiError) || caught.status !== 404) throw caught;
      }
      await leave();
    } catch (caught) {
      error = caught instanceof Error ? caught.message : 'Could not delete the recording.';
      busy = false;
    }
  }
</script>

<DocumentToolbar title={view?.title || item.title || 'Untitled recording'} titleReady={!!view} showProgress={false} hostable>
  {#if view}{@render actions?.(view)}{/if}
  {#if view?.can_delete && view.transcript_artifact_id}
    <Button size="sm" class="gap-2" aria-label="Start conversation" disabled={busy} onclick={() => { discussing = true; }}><MessageSquarePlus size={16} aria-hidden="true" /><span class="hidden md:inline">Start conversation</span></Button>
  {/if}
  <CompactHeaderActions menuOnly>
    {#snippet children()}
      <DocumentFavoriteButton kind={item.kind} id={item.id} initial={item} showLabel />
      {#if !inWindow}<span class="contents" data-menu-close><Button variant="ghost" size="inline" aria-pressed={detailsOpen} onclick={onToggleDetails}><Info size={18} />{detailsOpen ? 'Hide details' : 'Show details'}</Button></span>{/if}
      {#if view?.can_delete}
        <span class="contents" data-menu-close><Button variant="ghost" size="inline" class="text-danger" disabled={busy} onclick={() => void remove()}><Trash2 size={18} />Delete recording</Button></span>
      {/if}
    {/snippet}
  </CompactHeaderActions>
  {#if onClose}<Button variant="ghost" size="icon" class="document-icon-action" aria-label="Close resource" title="Close" disabled={busy} onclick={onClose}><X size={18} /></Button>{/if}
</DocumentToolbar>

<div class="recording mx-auto w-full max-w-3xl space-y-6 px-5 pb-16 pt-4" data-testid="recording-viewer" data-find-scope>
  {#if error}<p role="alert" class="text-sm text-danger">{error}</p>{/if}
  {#if !view}
    {#if !error}<p role="status" class="text-sm text-muted">Loading recording…</p>{/if}
  {:else}
    <header class="space-y-3">
      {#if editingTitle}
        <input aria-label="Recording title" bind:value={titleDraft} maxlength="200"
          class="w-full rounded-lg border border-control-border bg-surface px-3 py-2 text-xl font-semibold text-strong focus:border-accent focus:outline-none"
          onblur={() => void saveTitle()}
          onkeydown={(event) => { if (event.key === 'Enter') event.currentTarget.blur(); if (event.key === 'Escape') { titleDraft = view?.title ?? ''; editingTitle = false; } }} />
      {:else if canMutate}
        <Button variant="link" size="inline" class="text-xl font-semibold text-strong" title="Rename"
          onclick={() => { titleDraft = view?.title ?? ''; editingTitle = true; }}>{view.title || 'Untitled recording'}</Button>
      {:else}
        <h1 class="text-xl font-semibold text-strong">{view.title || 'Untitled recording'}</h1>
      {/if}
      <div class="flex flex-wrap items-center gap-x-3 gap-y-2 text-sm text-secondary">
        <StatusBadge status={view.status} />
        <span>{new Date(view.started_at).toLocaleString()}</span>
        <span aria-label="Duration">{formatClock(view.duration_ms)}</span>
        {#if view.transcription?.status === 'transcribing' && view.transcription.total_chunks}
          <span>{view.transcription.completed_chunks} of {view.transcription.total_chunks} parts</span>
        {/if}
      </div>
      {#if ['failed', 'interrupted', 'cancelled'].includes(view.status)}
        <div class="flex flex-wrap items-center gap-3 rounded-lg border border-separator bg-surface px-4 py-3 text-sm" role="status">
          <span class="flex-1 text-secondary">{failureMessage(view.error_code ?? view.status)}{#if uncertainChunks(view)}{' '}Some audio may already have been billed; retrying asks before sending it again.{/if}</span>
          {#if canMutate}<Button size="sm" disabled={busy} onclick={() => void retry()}>Retry</Button>{/if}
        </div>
      {:else if isActiveRecording(view.status) && canMutate}
        <div class="flex items-center gap-3 text-sm text-secondary">
          <span class="flex-1">{view.status === 'queued' ? 'Waiting to transcribe.' : 'Transcribing. You can leave this page.'}</span>
          <Button variant="ghost" size="sm" disabled={busy} onclick={() => void cancel()}>Cancel</Button>
        </div>
      {:else if view.status === 'transcribed' && canMutate}
        <div class="text-sm"><Button variant="ghost" size="sm" disabled={busy} onclick={() => void retry()}>Transcribe again</Button></div>
      {/if}
    </header>

    {#if parts.length}
      <Card class="p-3">
        <section aria-label="Recording audio">
          <AudioPlaylist bind:this={player} bind:positionMs {parts} {offsets} mono rich playbackKey={`recording:${item.id}`} />
        </section>
      </Card>
    {/if}

    {#if view.calendar_event || view.location || apps.length}
      <section aria-label="Context" class="space-y-1 text-sm text-secondary">
        {#if view.calendar_event?.title}<p><span class="text-quiet">Event</span> {view.calendar_event.title}</p>{/if}
        {#if attendees.length}<p><span class="text-quiet">Attendees</span> {attendees.join(', ')}</p>{/if}
        {#if view.location?.name}<p><span class="text-quiet">Location</span> {view.location.name}</p>{/if}
        {#if apps.length}<p><span class="text-quiet">Apps</span> {apps.join(', ')}</p>{/if}
      </section>
    {/if}

    {#if transcript}
      {#if transcript.speakers.length}
        <section aria-label="Speakers" class="flex flex-wrap gap-2 text-sm">
          {#each transcript.speakers as speaker (speaker.speaker_id)}
            {#if renaming === speaker.speaker_id}
              <input aria-label={`Name for ${speaker.label}`} bind:value={speakerDraft} maxlength="80"
                class="rounded-lg border border-control-border bg-surface px-3 py-1 text-sm focus:border-accent focus:outline-none"
                onblur={() => void saveSpeaker(speaker.speaker_id)}
                onkeydown={(event) => { if (event.key === 'Enter') event.currentTarget.blur(); if (event.key === 'Escape') renaming = null; }} />
            {:else}
              <Button variant="secondary" size="sm" disabled={!canMutate || busy} title={canMutate ? 'Rename speaker' : undefined}
                onclick={() => { speakerDraft = names.get(speaker.speaker_id) ?? ''; renaming = speaker.speaker_id; }}>{names.get(speaker.speaker_id)}</Button>
            {/if}
          {/each}
        </section>
      {/if}
      <section aria-label="Transcript">
        <ol class="space-y-3">
          {#each transcript.segments as segment (segment.segment_id)}
            <li class="grid grid-cols-[auto_1fr] gap-x-3 rounded-lg px-2 py-1" class:bg-accent-subtle={segment.segment_id === activeSegment}>
              <Button variant="link" size="inline" class="self-start pt-0.5 font-mono text-xs tabular-nums"
                aria-label={`Play from ${formatClock(segment.start_ms)}`} disabled={!parts.length}
                onclick={() => player?.seekTo(segment.start_ms)}>{formatClock(segment.start_ms)}</Button>
              <p class="text-sm leading-6 text-foreground"><span class="font-medium text-strong">{names.get(segment.speaker_id ?? '') ?? 'Speaker'}:</span> {segment.text}</p>
            </li>
          {/each}
        </ol>
        {#if !transcript.segments.length}<p class="text-sm text-muted">No speech was found in this recording.</p>{/if}
      </section>
    {:else if view.status === 'transcribed'}
      <p class="text-sm text-muted">The transcript is not available.</p>
    {/if}
  {/if}
</div>

{#if discussing && view}
  <RecordingConversationDialog recording={view} sizeBytes={item.size_bytes} onClose={() => { discussing = false; }} />
{/if}
