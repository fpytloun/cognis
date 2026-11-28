/** Presentation helpers for recordings. */
import type { RecordingTranscript, RecordingView } from '$lib/types/api';

export const ACTIVE_RECORDING_STATUSES = ['queued', 'transcribing'] as const;

export function isActiveRecording(status: string | null | undefined): boolean {
  return (ACTIVE_RECORDING_STATUSES as readonly string[]).includes(status ?? '');
}

/** `m:ss`, or `h:mm:ss` from one hour. */
export function formatClock(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(total / 3600), minutes = Math.floor((total % 3600) / 60), seconds = total % 60;
  const pad = (value: number) => value.toString().padStart(2, '0');
  return hours ? `${hours}:${pad(minutes)}:${pad(seconds)}` : `${minutes}:${pad(seconds)}`;
}

const failureMessages: Record<string, string> = {
  media_unsupported_container: 'This audio format is not supported.',
  media_unsupported_codec: 'This audio codec is not supported.',
  media_unsupported_streams: 'The file must contain only audio.',
  media_too_long: 'The recording is longer than the allowed maximum.',
  media_duration_mismatch: 'The audio is shorter or longer than declared.',
  media_decode_failed: 'The audio could not be decoded.',
  media_probe_failed: 'The audio could not be read.',
  media_missing: 'Part of the audio is missing.',
  media_timeout: 'Processing the audio took too long.',
  provider_rate_limited: 'The transcription provider is busy. Try again later.',
  route_changed: 'The transcription route changed. Retry to use the current one.',
  provider_unavailable: 'No transcription provider was reachable.',
  provider_access_denied: 'The transcription provider refused the credentials.',
  provider_request_rejected: 'The transcription provider rejected the audio.',
  provider_quota_exhausted: 'The transcription provider quota is used up.',
  executor_capability_missing: 'The executor that runs transcription needs an update.',
  dispatch_outcome_unknown: 'Transcription stopped without a confirmed result.',
  uncertain_dispatch_requires_confirmation: 'Transcription needs your confirmation to send audio again.',
  worker_lost: 'Transcription stopped when the server restarted.',
  cancelled: 'Transcription was cancelled.',
};

export function failureMessage(code: string | null | undefined): string {
  return (code && failureMessages[code]) || 'Transcription failed.';
}

/** Retry needs explicit consent when sending again may bill audio twice (Q5). */
export function uncertainChunks(view: Pick<RecordingView, 'transcription'>): number {
  return view.transcription?.uncertain_chunks ?? 0;
}

export function speakerNames(transcript: RecordingTranscript | null): Map<string, string> {
  return new Map((transcript?.speakers ?? []).map((speaker) => [speaker.speaker_id, speaker.display_name || speaker.label]));
}
