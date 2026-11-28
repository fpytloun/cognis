<script lang="ts">
  import { beforeNavigate } from '$app/navigation';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { formatClock } from '$lib/recordings';
  import {
    RECORDING_UPLOAD_TYPES, audioDurationMs, newClientRecordingId, recordingMimeType, uploadRecording,
    type UploadProgress,
  } from '$lib/recording-upload';
  import type { RecordingView } from '$lib/types/api';
  import X from 'lucide-svelte/icons/x';

  let { projectId, onClose, onUploaded }: {
    projectId?: string; onClose: () => void; onUploaded: (recording: RecordingView) => void;
  } = $props();

  let file = $state<File | null>(null);
  let durationMs = $state<number | null>(null);
  let title = $state('');
  let error = $state('');
  let busy = $state(false);
  let progress = $state<UploadProgress | null>(null);
  // One id per chosen file, so Retry reconciles with what the server already has.
  let clientRecordingId = $state('');
  let controller: AbortController | null = null;

  const percent = $derived(progress && progress.total ? Math.round((progress.done / progress.total) * 100) : 0);
  const phaseLabel = $derived(progress ? {
    reading: 'Reading the file…', hashing: 'Checking the file…', uploading: 'Uploading…', finishing: 'Finishing…',
  }[progress.phase] : '');

  beforeNavigate((navigation) => { if (busy) navigation.cancel(); });

  async function choose(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const chosen = input.files?.[0] ?? null;
    error = ''; durationMs = null; file = null;
    if (!chosen) return;
    if (!recordingMimeType(chosen)) { error = 'Choose an M4A, MP3, WAV, FLAC, Ogg or WebM audio file.'; return; }
    file = chosen;
    clientRecordingId = newClientRecordingId();
    title = chosen.name.replace(/\.[^.]+$/, '');
    try { durationMs = await audioDurationMs(chosen); } catch (caught) {
      error = caught instanceof Error ? caught.message : 'This audio file cannot be read.';
    }
  }

  async function upload() {
    if (!file || busy) return;
    busy = true; error = '';
    controller = new AbortController();
    try {
      const recording = await uploadRecording(file, {
        clientRecordingId, title, projectId, signal: controller.signal, onProgress: (value) => { progress = value; },
      });
      busy = false;
      onUploaded(recording);
    } catch (caught) {
      busy = false;
      error = controller.signal.aborted ? 'Upload stopped. Retry continues where it stopped.'
        : caught instanceof Error ? caught.message : 'Upload failed.';
    } finally { controller = null; }
  }

  function close() {
    if (busy) { controller?.abort(); return; }
    onClose();
  }
</script>

<BlockingDialog label="Upload recording" onClose={close} panelClass="max-w-lg" bodyClass="space-y-5" dismissible={!busy} backdropDismissible={!file}>
  {#snippet header()}
    <div class="flex items-center justify-between"><h2 class="text-lg font-semibold text-foreground">Upload recording</h2><Button variant="ghost" size="icon" aria-label="Close upload" onclick={close} disabled={busy}><X size={18} /></Button></div>
  {/snippet}
  <div class="space-y-5" data-testid="upload-recording-modal">
    <p class="text-sm text-secondary">Cognis transcribes the audio in the background. Transcription is billed by your speech-to-text provider.</p>
    <label class="block space-y-2 text-sm">
      <span class="font-medium text-strong">Audio file</span>
      <input type="file" accept={[...RECORDING_UPLOAD_TYPES, '.m4a', '.mp3', '.wav', '.flac', '.ogg', '.opus', '.webm'].join(',')}
        disabled={busy} onchange={(event) => void choose(event)} class="block w-full text-sm text-secondary" />
    </label>
    {#if file}
      <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt class="text-quiet">File</dt><dd class="truncate text-secondary">{file.name}</dd>
        <dt class="text-quiet">Size</dt><dd class="text-secondary">{(file.size / 1024 / 1024).toFixed(1)} MB</dd>
        <dt class="text-quiet">Length</dt><dd class="text-secondary">{durationMs === null ? '…' : formatClock(durationMs)}</dd>
      </dl>
      <label class="block space-y-2 text-sm">
        <span class="font-medium text-strong">Title</span>
        <input bind:value={title} maxlength="300" disabled={busy} placeholder="Generated after transcription"
          class="w-full rounded-lg border border-control-border bg-surface px-3 py-2 text-sm focus:border-accent focus:outline-none" />
      </label>
    {/if}
    {#if progress && (busy || error)}
      <div class="space-y-1" role="status">
        <div class="h-1.5 overflow-hidden rounded-full bg-surface-raised"><div class="h-full bg-accent transition-[width]" style:width={`${percent}%`}></div></div>
        <p class="text-xs text-muted">{phaseLabel} {percent}%</p>
      </div>
    {/if}
    {#if error}<p role="alert" class="text-sm text-danger">{error}</p>{/if}
    <div class="flex justify-end gap-2">
      <Button variant="ghost" onclick={close}>{busy ? 'Stop' : 'Cancel'}</Button>
      <Button disabled={!file || durationMs === null || busy} onclick={() => void upload()}>{error && progress ? 'Retry' : 'Upload'}</Button>
    </div>
  </div>
</BlockingDialog>
