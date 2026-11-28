<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import AudioPlaylist from '$lib/components/AudioPlaylist.svelte';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { confirmAction } from '$lib/stores/confirm';
  import { formatClock } from '$lib/recordings';
  import { LibraryRecorder } from '$lib/recorder.svelte';
  import { recorderStore, type RecordingDraft } from '$lib/recorder-store';
  import { audioDurationMs, type UploadProgress } from '$lib/recording-upload';
  import { ScreenWakeLock } from '$lib/utils';
  import type { RecordingView, SpeechPart } from '$lib/types/api';
  import X from 'lucide-svelte/icons/x';

  let { account, projectId, draft, onClose, onUploaded }: {
    account: string; projectId?: string;
    /** An unfinished recording found on this device. */
    draft?: RecordingDraft;
    onClose: () => void; onUploaded: (recording: RecordingView) => void;
  } = $props();

  // AAC/M4A first: every supported browser plays it back; WebM is measured by the server.
  const RECORDING_MIME_CANDIDATES = ['audio/mp4', 'audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus'];

  const recorder = new LibraryRecorder({
    store: recorderStore(),
    // The dialog belongs to one account; Library unmounts it when that changes.
    account: untrack(() => account),
    // New recordings go where they were started; a recovered draft keeps its own destination.
    projectId: untrack(() => projectId),
    mimeType: RECORDING_MIME_CANDIDATES.find((type) => MediaRecorder.isTypeSupported(type)) ?? '',
    getUserMedia: () => navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: true } }),
    createRecorder: (stream, mimeType) => new MediaRecorder(stream, mimeType ? { mimeType } : undefined),
    wakeLock: new ScreenWakeLock(),
    measure: (blob) => audioDurationMs(blob).catch(() => null),
  });

  let now = $state(Date.now());
  let parts = $state<SpeechPart[]>([]);
  let offsets = $state<number[]>([]);
  let title = $state('');
  let progress = $state<UploadProgress | null>(null);
  let controller: AbortController | null = null;
  const timer = setInterval(() => { now = Date.now(); }, 250);

  const elapsed = $derived(formatClock(recorder.elapsedMs(now)));
  const percent = $derived(progress && progress.total ? Math.round((progress.done / progress.total) * 100) : 0);

  onMount(() => {
    if (draft) void recorder.recover(draft).then(() => { title = recorder.draft?.title ?? ''; });
  });

  // Leaving the Library or signing out ends capture and stops an upload; the
  // audio stays on this device.
  onDestroy(() => {
    clearInterval(timer);
    controller?.abort();
    void recorder.dispose();
    revoke();
  });

  function revoke() {
    for (const part of parts) URL.revokeObjectURL(part.audio_url as string);
    parts = [];
  }

  // The review playlist plays the stored sessions straight from this device.
  $effect(() => {
    if (recorder.state !== 'review') return;
    let cancelled = false;
    void recorder.segments().then((segments) => {
      if (cancelled) return;
      revoke();
      parts = segments.map((segment, index) => ({
        artifact_id: `local-${index}`, audio_url: URL.createObjectURL(segment.blob), content_type: segment.blob.type,
        duration_seconds: (segment.durationMs ?? segment.recordedMs) / 1000,
      }) as SpeechPart);
      offsets = segments.map((segment) => segment.offsetMs);
    });
    return () => { cancelled = true; };
  });

  async function upload() {
    // One upload at a time, with the one controller that Stop and unmount abort.
    if (controller) return;
    const own = new AbortController();
    controller = own;
    try {
      const view = await recorder.upload({ title, signal: own.signal, onProgress: (value) => { progress = value; } });
      if (view && !own.signal.aborted) onUploaded(view);
    } finally {
      if (controller === own) controller = null;
    }
  }

  async function discard() {
    const confirmed = await confirmAction({
      title: 'Discard recording?', message: 'The audio on this device is deleted. This cannot be undone.', confirmLabel: 'Discard',
    });
    if (!confirmed) return;
    await recorder.forget('idle');
    onClose();
  }

  async function close() {
    if (recorder.state === 'uploading') { controller?.abort(); return; }
    await recorder.dispose();
    onClose();
  }
</script>

<BlockingDialog label="Record audio" onClose={() => void close()} panelClass="max-w-lg" bodyClass="space-y-5" dismissible={recorder.state !== 'uploading'} backdropDismissible={false}>
  {#snippet header()}
    <div class="flex items-center justify-between"><h2 class="text-lg font-semibold text-foreground">Record audio</h2><Button variant="ghost" size="icon" aria-label="Close recorder" onclick={() => void close()} disabled={recorder.state === 'uploading'}><X size={18} /></Button></div>
  {/snippet}
  <div class="space-y-5" data-testid="record-audio-modal" data-state={recorder.state}>
    {#if recorder.recoveringDraft}
      <p role="status" class="text-sm text-muted">Opening the recording saved on this device…</p>
    {:else if recorder.state === 'idle' || recorder.state === 'error'}
      <p class="text-sm text-secondary">The audio stays on this device until you upload it. Transcription is billed by your speech-to-text provider.</p>
      {#if recorder.error}<p role="alert" class="text-sm text-danger">{recorder.error}</p>{/if}
      <div class="flex justify-end gap-2">
        <Button variant="ghost" onclick={onClose}>Cancel</Button>
        <Button onclick={() => void recorder.start()}>{recorder.error ? 'Try again' : 'Start recording'}</Button>
      </div>
    {:else if recorder.state === 'requesting_permission'}
      <p role="status" class="text-sm text-muted">Waiting for microphone access…</p>
    {:else if recorder.state === 'recording' || recorder.state === 'paused' || recorder.state === 'finalizing'}
      <div class="flex items-center gap-3" role="status">
        {#if recorder.state === 'recording'}<span class="h-3 w-3 animate-pulse rounded-full bg-danger" aria-hidden="true"></span>{/if}
        <span class="text-2xl font-semibold tabular-nums text-foreground" data-testid="record-elapsed">{elapsed}</span>
        <span class="text-sm text-muted">{recorder.state === 'recording' ? 'Recording' : recorder.state === 'paused' ? 'Paused' : 'Saving…'}</span>
      </div>
      <p class="text-xs text-muted">If the browser suspends this page, the last few seconds before that may be lost. Keep the screen on while you record.</p>
      <div class="flex justify-end gap-2">
        {#if recorder.state === 'paused'}<Button variant="secondary" onclick={() => void recorder.resume()}>Resume</Button>{/if}
        {#if recorder.state === 'recording'}<Button variant="secondary" onclick={() => void recorder.pause()}>Pause</Button>{/if}
        <Button disabled={recorder.state === 'finalizing'} onclick={() => void recorder.finish()}>Finish</Button>
      </div>
    {:else if recorder.state === 'interrupted'}
      <div class="space-y-1" role="alert">
        <p class="text-sm font-medium text-warning">Recording interrupted</p>
        <p class="text-sm text-secondary">The browser stopped capturing audio. Up to the last few seconds before that may be missing; everything before it is saved on this device.</p>
      </div>
      <p class="text-sm tabular-nums text-muted">Saved so far: {elapsed}</p>
      {#if recorder.error}<p class="text-sm text-danger">{recorder.error}</p>{/if}
      <div class="flex flex-wrap justify-end gap-2">
        <Button variant="ghost" onclick={() => void discard()}>Discard</Button>
        <Button variant="secondary" onclick={() => void recorder.finish()}>Review saved audio</Button>
        <Button onclick={() => void recorder.resume()}>Resume</Button>
      </div>
    {:else if recorder.state === 'review' || recorder.state === 'uploading'}
      {#if parts.length}
        <AudioPlaylist {parts} {offsets} rich mono playbackKey={`recording-draft:${recorder.draft?.draftId ?? ''}`} />
        <p class="text-sm tabular-nums text-muted">{formatClock(recorder.elapsedMs(now))} in {parts.length} {parts.length === 1 ? 'part' : 'parts'}</p>
      {:else}
        <p class="text-sm text-muted">No audio was saved.</p>
      {/if}
      <label class="block space-y-2 text-sm">
        <span class="font-medium text-strong">Title</span>
        <input bind:value={title} maxlength="300" disabled={recorder.state === 'uploading' || recorder.locked} placeholder="Generated after transcription"
          class="w-full rounded-lg border border-control-border bg-surface px-3 py-2 text-sm focus:border-accent focus:outline-none" />
      </label>
      {#if recorder.locked}<p class="text-xs text-muted">The upload has started, so this recording can no longer change.</p>{/if}
      {#if recorder.state === 'uploading' && progress}
        <div class="space-y-1" role="status">
          <div class="h-1.5 overflow-hidden rounded-full bg-surface-raised"><div class="h-full bg-accent transition-[width]" style:width={`${percent}%`}></div></div>
          <p class="text-xs text-muted">Uploading… {percent}%</p>
        </div>
      {/if}
      {#if recorder.error}<p role="alert" class="text-sm text-danger">{recorder.error}</p>{/if}
      <div class="flex flex-wrap justify-end gap-2">
        {#if recorder.state === 'uploading'}
          <Button variant="ghost" onclick={() => controller?.abort()}>Stop</Button>
        {:else}
          <Button variant="ghost" onclick={() => void discard()}>Discard</Button>
          {#if !recorder.locked}<Button variant="secondary" onclick={() => void recorder.resume()}>Record more</Button>{/if}
          <Button disabled={!parts.length} onclick={() => void upload()}>{recorder.error ? 'Retry upload' : 'Upload'}</Button>
        {/if}
      </div>
    {/if}
  </div>
</BlockingDialog>
