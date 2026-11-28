import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { LibraryItem } from '$lib/library';
import type { RecordingTranscript, RecordingView } from '$lib/types/api';
import RecordingViewer from './RecordingViewer.svelte';

const mocks = vi.hoisted(() => ({
  get: vi.fn(), transcript: vi.fn(), patch: vi.fn(), transcribe: vi.fn(), cancel: vi.fn(), remove: vi.fn(),
  confirm: vi.fn(), goto: vi.fn(), listeners: [] as ((event: unknown) => void)[], startSeeded: vi.fn(),
}));
vi.mock('$lib/chat/start-conversation', () => ({
  newStartAttempt: () => ({ conversationId: null, clientTxnId: 'txn', clientMessageId: 'msg' }),
  startSeededConversation: mocks.startSeeded,
}));
vi.mock('$app/navigation', () => ({ goto: mocks.goto, beforeNavigate: vi.fn() }));
vi.mock('$lib/stores/confirm', () => ({ confirmAction: mocks.confirm }));
vi.mock('$lib/ws/client', () => ({ wsClient: { subscribe: (listener: (event: unknown) => void) => {
  mocks.listeners.push(listener); return () => undefined;
} } }));
vi.mock('$lib/api/client', async (importOriginal) => {
  const original = await importOriginal<typeof import('$lib/api/client')>();
  return { ApiError: original.ApiError, api: {
    recordings: { get: mocks.get, transcript: mocks.transcript, patch: mocks.patch, transcribe: mocks.transcribe, cancel: mocks.cancel, delete: mocks.remove },
    library: { favorite: vi.fn() },
    agents: { listAll: async () => [{ agent_id: 'agent-a', name: 'Riker', agent_type: 'primary', status: 'active' }] },
    projects: { list: async () => [] },
  } };
});

const ID = 'art_00000000000000000000000000000001';
const item: LibraryItem = {
  id: ID, kind: 'artifact', title: 'Weekly sync', format: 'application/vnd.cognis.recording+json',
  owner_email: 'owner@test.local', agent_id: null, agent_name: null, project_id: null, project_name: null,
  conversation_id: null, conversation_title: null, task_id: null, task_title: null, lineage_id: null,
  revision: 1, created_at: '2026-11-25T09:00:00Z', updated_at: '2026-11-25T09:00:00Z', size_bytes: 10,
  status: 'attached', origin: 'user', is_readonly: false,
  recording: { status: 'transcribed', duration_ms: 65_000, started_at: '2026-11-25T09:00:00Z', source_client: 'upload', title_source: 'cognis' },
};

function view(overrides: Partial<RecordingView> = {}): RecordingView {
  return {
    recording_id: ID, client_recording_id: 'c1', status: 'transcribed', title: 'Weekly sync', title_source: 'cognis',
    source_client: 'upload', started_at: '2026-11-25T09:00:00Z', ended_at: null, duration_ms: 65_000, timezone: null,
    language_hint: null, tracks: [], gaps: [], app_activity: [], calendar_event: null, location: null,
    segments: [{ artifact_id: 'seg', audio_url: '/a.mp3', content_type: 'audio/mpeg', sequence: 0, offset_ms: 0, url_expires_at: null }],
    uploads: [], transcript_artifact_id: 'art_t1', transcription: null, error_code: null, can_delete: true,
    created_at: '2026-11-25T09:00:00Z', updated_at: '2026-11-25T09:00:00Z', ...overrides,
  };
}

const transcript: RecordingTranscript = {
  provenance: { producer: 'cognis', created_at: '2026-11-25T09:01:00Z' },
  speakers: [{ speaker_id: 'me', label: 'Me', is_local_user: true }, { speaker_id: 's1', label: 'Speaker 1' }],
  segments: [
    { segment_id: 'a', start_ms: 0, end_ms: 4000, speaker_id: 'me', text: 'Good morning.' },
    { segment_id: 'b', start_ms: 62_000, end_ms: 64_000, speaker_id: 's1', text: 'See you.' },
  ],
};

function renderViewer(props: Partial<{ canMutate: boolean; onClose: () => void }> = {}) {
  return render(RecordingViewer, { item, canMutate: true, detailsOpen: false, onToggleDetails: vi.fn(), ...props });
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.listeners.length = 0;
  mocks.transcript.mockResolvedValue(transcript);
});
afterEach(() => vi.useRealTimers());

describe('recording viewer', () => {
  it('shows the transcript with speakers and seeks the audio from a line', async () => {
    mocks.get.mockResolvedValue(view());
    renderViewer();
    expect(await screen.findByText('Good morning.')).toBeInTheDocument();
    expect(screen.getByText('Transcribed')).toBeInTheDocument();
    expect(screen.getByLabelText('Duration')).toHaveTextContent('1:05');
    const audio = document.querySelector('audio')!;
    Object.defineProperty(audio, 'duration', { configurable: true, value: 65 });
    await fireEvent.loadedMetadata(audio);
    await fireEvent.click(screen.getByRole('button', { name: 'Play from 1:02' }));
    expect(audio.currentTime).toBe(62);
  });

  it('renames a speaker and shows the new transcript revision', async () => {
    mocks.get.mockResolvedValue(view());
    mocks.patch.mockResolvedValue(view({ transcript_artifact_id: 'art_t2' }));
    renderViewer();
    await fireEvent.click(await screen.findByRole('button', { name: 'Speaker 1' }));
    const input = screen.getByLabelText('Name for Speaker 1');
    await fireEvent.input(input, { target: { value: 'Jana' } });
    mocks.transcript.mockResolvedValue({ ...transcript, speakers: [transcript.speakers[0], { ...transcript.speakers[1], display_name: 'Jana' }] });
    await fireEvent.blur(input);
    expect(mocks.patch).toHaveBeenCalledWith(ID, { speakers: [{ speaker_id: 's1', display_name: 'Jana' }] });
    expect(await screen.findByText('Jana:')).toBeInTheDocument();
  });

  it('asks before resending audio that may already have been billed', async () => {
    mocks.get.mockResolvedValue(view({
      status: 'interrupted', error_code: 'dispatch_outcome_unknown', transcript_artifact_id: null,
      transcription: { transcription_id: 't', status: 'interrupted', total_chunks: 3, completed_chunks: 1, uncertain_chunks: 1, uncertain_audio_ms: 80_400, created_at: '2026-11-25T09:00:00Z' },
    }));
    mocks.confirm.mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    mocks.transcribe.mockResolvedValue(view({ status: 'queued', transcript_artifact_id: null }));
    renderViewer();
    await fireEvent.click(await screen.findByRole('button', { name: 'Retry' }));
    expect(mocks.confirm.mock.calls[0][0].message).toContain('bill that audio twice');
    expect(mocks.confirm.mock.calls[0][0].message).toContain('about 1:20 of audio');
    expect(mocks.transcribe).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(mocks.transcribe).toHaveBeenCalledWith(ID, expect.objectContaining({ resend_uncertain: true, confirmed_audio_ms: 80_400 })));
  });

  it('retries a plain failure without asking', async () => {
    mocks.get.mockResolvedValue(view({ status: 'failed', error_code: 'provider_unavailable', transcript_artifact_id: null }));
    mocks.transcribe.mockResolvedValue(view({ status: 'queued', transcript_artifact_id: null }));
    renderViewer();
    expect(await screen.findByText('No transcription provider was reachable.')).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(mocks.confirm).not.toHaveBeenCalled();
    expect(mocks.transcribe).toHaveBeenCalledWith(ID, expect.objectContaining({ resend_uncertain: false }));
    expect(await screen.findByText('Queued')).toBeInTheDocument();
  });

  it('asks again with the new amount when a confirmation no longer covers the audio at risk', async () => {
    const { ApiError } = await import('$lib/api/client');
    mocks.get.mockResolvedValueOnce(view({ status: 'failed', error_code: 'provider_unavailable', transcript_artifact_id: null }));
    mocks.get.mockResolvedValue(view({
      status: 'failed', error_code: 'uncertain_dispatch_requires_confirmation', transcript_artifact_id: null,
      transcription: { transcription_id: 't', status: 'failed', total_chunks: 3, completed_chunks: 0, uncertain_chunks: 2, uncertain_audio_ms: 90_000, created_at: '2026-11-25T09:00:00Z' },
    }));
    mocks.transcribe
      .mockRejectedValueOnce(new ApiError('Confirm', { code: 'uncertain_dispatch_requires_confirmation', status: 409 }))
      .mockResolvedValue(view({ status: 'queued', transcript_artifact_id: null }));
    // While the dialog is open another tab raises the amount; the answer covers what it showed.
    mocks.confirm.mockImplementation(async () => {
      mocks.get.mockResolvedValue(view({
        status: 'failed', error_code: 'uncertain_dispatch_requires_confirmation', transcript_artifact_id: null,
        transcription: { transcription_id: 't2', status: 'failed', total_chunks: 4, completed_chunks: 0, uncertain_chunks: 3, uncertain_audio_ms: 120_000, created_at: '2026-11-25T09:05:00Z' },
      }));
      mocks.listeners.forEach((listener) => listener({ type: 'recording_updated', recording_id: ID }));
      await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(3));
      await new Promise((resolve) => setTimeout(resolve, 0));
      return true;
    });
    renderViewer();
    await fireEvent.click(await screen.findByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(mocks.transcribe).toHaveBeenLastCalledWith(ID, expect.objectContaining({ resend_uncertain: true, confirmed_audio_ms: 90_000 })));
    expect(mocks.confirm.mock.calls[0][0].message).toContain('2 parts');
    expect(mocks.confirm.mock.calls[0][0].message).toContain('about 1:30 of audio');
  });

  it('follows status events and polls while transcribing', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocks.get.mockResolvedValueOnce(view({ status: 'transcribing', transcript_artifact_id: null }));
    renderViewer();
    expect(await screen.findByText('Transcribing')).toBeInTheDocument();
    mocks.get.mockResolvedValue(view());
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await screen.findByText('Good morning.')).toBeInTheDocument();
    mocks.listeners.forEach((listener) => listener({ type: 'recording_updated', recording_id: ID, deleted: true }));
    await waitFor(() => expect(mocks.goto).toHaveBeenCalledWith('/library'));
  });

  it('deletes only after confirmation and leaves the viewer', async () => {
    mocks.get.mockResolvedValue(view());
    mocks.remove.mockResolvedValue(undefined);
    mocks.confirm.mockResolvedValue(true);
    const onClose = vi.fn();
    renderViewer({ onClose });
    await screen.findByText('Good morning.');
    await fireEvent.click(screen.getByRole('button', { name: /Delete recording/ }));
    expect(mocks.confirm.mock.calls[0][0].title).toBe('Delete recording?');
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(mocks.remove).toHaveBeenCalledWith(ID);
  });

  it('treats a repeated delete that finds the recording gone as deleted', async () => {
    const { ApiError } = await import('$lib/api/client');
    mocks.get.mockResolvedValue(view());
    mocks.remove.mockRejectedValue(new ApiError('Not found', { code: 'not_found', status: 404 }));
    mocks.confirm.mockResolvedValue(true);
    const onClose = vi.fn();
    renderViewer({ onClose });
    await screen.findByText('Good morning.');
    await fireEvent.click(screen.getByRole('button', { name: /Delete recording/ }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(screen.queryByText('Not found')).toBeNull();
  });

  it('starts a conversation about the recording and opens it', async () => {
    mocks.get.mockResolvedValue(view());
    mocks.startSeeded.mockResolvedValue('conv-9');
    renderViewer();
    await screen.findByText('Good morning.');
    await fireEvent.click(screen.getByRole('button', { name: 'Start conversation' }));
    await waitFor(() => expect(screen.getByRole('combobox', { name: /Primary agent/ })).toHaveValue('agent-a'));
    await fireEvent.input(screen.getByLabelText(/Message/), { target: { value: 'List the decisions' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Start and send' }));
    await waitFor(() => expect(mocks.goto).toHaveBeenCalledWith('/chat/conv-9'));
    expect(mocks.startSeeded).toHaveBeenCalledWith(
      expect.objectContaining({ agentId: 'agent-a' }),
      { message: 'List the decisions', attachments: [expect.objectContaining({ artifact_id: ID, kind: 'recording' })] },
      expect.objectContaining({ clientTxnId: 'txn' }),
    );
  });

  it('offers no delete or edits to a reader', async () => {
    mocks.get.mockResolvedValue(view({ can_delete: false }));
    renderViewer({ canMutate: false });
    await screen.findByText('Good morning.');
    expect(screen.queryByRole('button', { name: /Delete recording/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Transcribe again' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Start conversation' })).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Weekly sync' })).toBeInTheDocument();
  });
});
