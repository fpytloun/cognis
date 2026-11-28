import { expect, test, type Page } from '@playwright/test';
import { installLibraryFixture, installLibraryRoutes, libraryCatalog, menuItem } from './library-fixture';
import type { LibraryItem } from '../src/lib/library';
import type { RecordingTranscript, RecordingView } from '../src/lib/types/api';

// Every API call is intercepted: these runs check the UI, not the controller.
const ID = 'art_0a1b2c3d4e5f60718293a4b5c6d7e8f9';
const NOW = '2026-11-25T09:30:00Z';

/** A 6 s, 8 kHz mono WAV of quiet tones, so playback and seeking have real media. */
function wav(seconds = 6, rate = 8000): Buffer {
  const samples = seconds * rate, data = Buffer.alloc(samples * 2);
  for (let i = 0; i < samples; i++) data.writeInt16LE(Math.round(Math.sin((2 * Math.PI * 440 * i) / rate) * 2000), i * 2);
  const header = Buffer.alloc(44);
  header.write('RIFF', 0); header.writeUInt32LE(36 + data.length, 4); header.write('WAVEfmt ', 8);
  header.writeUInt32LE(16, 16); header.writeUInt16LE(1, 20); header.writeUInt16LE(1, 22);
  header.writeUInt32LE(rate, 24); header.writeUInt32LE(rate * 2, 28); header.writeUInt16LE(2, 32); header.writeUInt16LE(16, 34);
  header.write('data', 36); header.writeUInt32LE(data.length, 40);
  return Buffer.concat([header, data]);
}

const item: LibraryItem = {
  id: ID, kind: 'artifact', title: 'Weekly sync with the museum team', format: 'application/vnd.cognis.recording+json',
  owner_email: 'owner@cognis.test', agent_id: null, agent_name: null, project_id: null, project_name: null,
  conversation_id: null, conversation_title: null, task_id: null, task_title: null, lineage_id: ID, revision: 1,
  created_at: NOW, updated_at: NOW, size_bytes: 2048, status: 'attached', origin: 'user', is_readonly: false,
  recording: { status: 'transcribed', duration_ms: 6_000, started_at: '2026-11-25T09:00:00Z', source_client: 'upload', title_source: 'cognis' },
};

function view(overrides: Partial<RecordingView> = {}): RecordingView {
  return {
    recording_id: ID, client_recording_id: 'weekly0001', status: 'transcribed', title: item.title, title_source: 'cognis',
    source_client: 'upload', started_at: '2026-11-25T09:00:00Z', ended_at: '2026-11-25T09:00:06Z', duration_ms: 6_000,
    timezone: 'Europe/Prague', language_hint: null, tracks: [{ track_id: 'file', kind: 'file' }], gaps: [], app_activity: [],
    calendar_event: { title: 'Museum weekly', attendees: [{ name: 'Jana Nováková' }, { name: 'Petr Svoboda' }] },
    location: { name: 'Prague office' },
    segments: [{ artifact_id: 'seg', audio_url: '/media/weekly.wav', content_type: 'audio/wav', duration_seconds: 6, sequence: 0, offset_ms: 0, url_expires_at: null }],
    uploads: [], transcript_artifact_id: 'art_transcript1', transcription: null, error_code: null, can_delete: true,
    created_at: NOW, updated_at: NOW, ...overrides,
  };
}

const transcript: RecordingTranscript = {
  provenance: { producer: 'cognis', created_at: NOW },
  speakers: [{ speaker_id: 'me', label: 'Me', is_local_user: true }, { speaker_id: 's1', label: 'Speaker 1' }],
  segments: [
    { segment_id: 'a', start_ms: 0, end_ms: 1800, speaker_id: 'me', text: 'Good morning. Let us start with the exhibit sensors.' },
    { segment_id: 'b', start_ms: 1900, end_ms: 3900, speaker_id: 's1', text: 'Two of the hall sensors dropped out overnight; we replaced the batteries.' },
    { segment_id: 'c', start_ms: 4000, end_ms: 6000, speaker_id: 'me', text: 'Good. Then the reopening stays on Friday.' },
  ],
};

async function installRecording(page: Page, current: () => RecordingView) {
  await installLibraryFixture(page);
  await installLibraryRoutes(page, [item, ...libraryCatalog]);
  const audio = wav();
  // Serve byte ranges like the artifact content route; Chromium seeks only in range-capable media.
  await page.route('**/media/weekly.wav', (route) => {
    const range = /bytes=(\d+)-(\d*)/.exec(route.request().headers().range ?? '');
    if (!range) return route.fulfill({ status: 200, contentType: 'audio/wav', headers: { 'Accept-Ranges': 'bytes' }, body: audio });
    const start = Number(range[1]), end = range[2] ? Number(range[2]) : audio.length - 1;
    return route.fulfill({ status: 206, contentType: 'audio/wav', body: audio.subarray(start, end + 1), headers: {
      'Accept-Ranges': 'bytes', 'Content-Range': `bytes ${start}-${end}/${audio.length}`,
    } });
  });
  await page.route(`**/api/v1/recordings/${ID}`, (route) => route.request().method() === 'DELETE'
    ? route.fulfill({ status: 204, body: '' }) : route.fulfill({ json: current() }));
  await page.route(`**/api/v1/recordings/${ID}/transcript`, (route) => route.fulfill({ json: transcript }));
}

async function openRecording(page: Page) {
  await page.goto(`/library?lib_kind=artifact&lib_item=${ID}&lib_item_kind=artifact`);
  await expect(page.getByTestId('recording-viewer')).toBeVisible({ timeout: 30_000 });
}

test('a transcribed recording plays from a transcript line', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await installRecording(page, () => view());
  await openRecording(page);
  await expect(page.getByText('Two of the hall sensors')).toBeVisible();
  await expect(page.getByTestId('recording-viewer').getByText(/^\W*Transcribed$/)).toBeVisible();
  await page.getByRole('button', { name: 'Play from 0:01' }).click();
  await expect.poll(() => page.locator('audio').evaluate((node: HTMLAudioElement) => node.currentTime)).toBeGreaterThan(1.5);
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
  await page.screenshot({ path: test.info().outputPath('recording-transcribed.png'), fullPage: true });
  expect(errors).toEqual([]);
});

test('a recording that is transcribing shows progress', async ({ page }) => {
  await installRecording(page, () => view({
    status: 'transcribing', transcript_artifact_id: null,
    transcription: { transcription_id: 't1', status: 'transcribing', total_chunks: 4, completed_chunks: 1, uncertain_chunks: 0, uncertain_audio_ms: 0, created_at: NOW },
  }));
  await openRecording(page);
  await expect(page.getByText('1 of 4 parts')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Cancel' })).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('recording-transcribing.png'), fullPage: true });
});

test('a failed recording asks before sending audio that may be billed twice', async ({ page }) => {
  await installRecording(page, () => view({
    status: 'interrupted', error_code: 'dispatch_outcome_unknown', transcript_artifact_id: null,
    transcription: { transcription_id: 't1', status: 'interrupted', total_chunks: 4, completed_chunks: 2, uncertain_chunks: 1, uncertain_audio_ms: 95_000, created_at: NOW },
  }));
  const retries: unknown[] = [];
  await page.route(`**/api/v1/recordings/${ID}/transcriptions`, (route) => {
    retries.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: view({ status: 'queued', transcript_artifact_id: null }) });
  });
  await openRecording(page);
  await expect(page.getByText('Transcription stopped without a confirmed result.')).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('recording-failed.png'), fullPage: true });
  await page.getByRole('button', { name: 'Retry' }).click();
  const dialog = page.getByRole('dialog', { name: 'Send audio again?' });
  await expect(dialog).toContainText('bill that audio twice');
  await expect(dialog).toContainText('about 1:35 of audio');
  await page.screenshot({ path: test.info().outputPath('recording-retry-confirm.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Send again' }).click();
  await expect.poll(() => retries).toEqual([expect.objectContaining({ resend_uncertain: true, confirmed_audio_ms: 95_000 })]);
});

test('deleting a recording asks first', async ({ page }) => {
  await installRecording(page, () => view());
  const deletes: string[] = [];
  page.on('request', (request) => { if (request.method() === 'DELETE') deletes.push(request.url()); });
  await openRecording(page);
  await (await menuItem(page.getByTestId('document-toolbar'), 'Delete recording')).click();
  const dialog = page.getByRole('dialog', { name: 'Delete recording?' });
  await expect(dialog).toContainText('cannot be undone');
  await page.screenshot({ path: test.info().outputPath('recording-delete-confirm.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Delete recording' }).click();
  await expect(page.getByTestId('recording-viewer')).toHaveCount(0);
  expect(deletes).toHaveLength(1);
});

test('uploading an audio file creates a recording and opens it', async ({ page }) => {
  let current = view({ status: 'queued', title: 'Weekly sync', transcript_artifact_id: null });
  await installRecording(page, () => current);
  const calls: string[] = [];
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => { release = resolve; });
  await page.route('**/api/v1/recordings', (route) => {
    calls.push('create');
    return route.fulfill({ status: 201, json: view({ status: 'awaiting_audio', transcript_artifact_id: null }) });
  });
  const session = (received: number[]) => ({ segment_id: 'seg', sequence: 0, state: 'uploading', part_size: 8 * 1024 * 1024, part_count: 1, received_parts: received });
  await page.route(`**/api/v1/recordings/${ID}/segments`, (route) => { calls.push('segment'); return route.fulfill({ json: session([]) }); });
  await page.route(`**/api/v1/recordings/${ID}/segments/seg/parts/1`, async (route) => {
    calls.push(`part:${route.request().headers()['x-cognis-part-sha256']?.length}`);
    await held; // Keep the dialog on the progress state for the screenshot.
    return route.fulfill({ json: session([1]) });
  });
  await page.route(`**/api/v1/recordings/${ID}/segments/seg/complete`, (route) => { calls.push('complete'); return route.fulfill({ json: { ...session([1]), state: 'complete' } }); });
  await page.route(`**/api/v1/recordings/${ID}/finalize`, (route) => { calls.push('finalize'); return route.fulfill({ json: current }); });

  await page.goto('/library?lib_kind=artifact');
  await page.getByRole('button', { name: 'Upload recording' }).click();
  const dialog = page.getByRole('dialog', { name: 'Upload recording' });
  await dialog.getByLabel('Audio file').setInputFiles({ name: 'Weekly sync.wav', mimeType: 'audio/wav', buffer: wav() });
  await expect(dialog.getByText('0:06')).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('recording-upload-review.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect(dialog.getByText(/Uploading/)).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('recording-upload-progress.png'), fullPage: true });
  release();
  await expect(page.getByTestId('recording-viewer')).toBeVisible();
  await expect(page.getByText('Waiting to transcribe.')).toBeVisible();
  expect(calls).toEqual(['create', 'segment', 'part:64', 'complete', 'finalize']);
  await page.screenshot({ path: test.info().outputPath('recording-upload-queued.png'), fullPage: true });
});

/**
 * The browser's own MediaRecorder records a Web Audio tone instead of a
 * microphone, and the screen wake lock is observed instead of requested.
 */
async function installMicrophone(page: Page) {
  await page.addInitScript(() => {
    const tracks: MediaStreamTrack[] = [];
    const wake: string[] = [];
    Object.defineProperty(window, '__tracks', { value: tracks });
    Object.defineProperty(window, '__wake', { value: wake });
    // WebKit ignores a plain assignment to the platform method.
    Object.defineProperty(MediaDevices.prototype, 'getUserMedia', { configurable: true, value: async () => {
      const context = new AudioContext();
      const output = context.createMediaStreamDestination();
      const oscillator = context.createOscillator();
      oscillator.connect(output);
      oscillator.start();
      await context.resume();
      tracks.push(...output.stream.getAudioTracks());
      return output.stream;
    } });
    Object.defineProperty(navigator, 'wakeLock', { configurable: true, value: {
      request: async () => {
        wake.push('acquire');
        const sentinel = { released: false, release: async () => { sentinel.released = true; wake.push('release'); }, addEventListener: () => undefined };
        return sentinel;
      },
    } });
  });
}

const wakeLog = (page: Page) => page.evaluate(() => (window as unknown as { __wake: string[] }).__wake.slice());

/** Drafts on this device, read straight from IndexedDB. */
const localDrafts = (page: Page) => page.evaluate(() => new Promise<number>((resolve, reject) => {
  const request = indexedDB.open('cognis-recordings', 1);
  request.onerror = () => reject(request.error);
  request.onsuccess = () => {
    const count = request.result.transaction('drafts').objectStore('drafts').count();
    count.onsuccess = () => resolve(count.result);
  };
}));

test('recording in the browser pauses, resumes and uploads one segment per session', async ({ page }) => {
  test.setTimeout(90_000);
  await installMicrophone(page);
  let current = view({ status: 'queued', title: 'Standup', source_client: 'pwa', transcript_artifact_id: null });
  await installRecording(page, () => current);
  const declared: Array<{ sequence: number; offset_ms: number; duration_ms: number | null; mime_type: string; size_bytes: number }> = [];
  const received: number[] = [];
  await page.route('**/api/v1/recordings', (route) => route.fulfill({ status: 201, json: view({ status: 'awaiting_audio', transcript_artifact_id: null }) }));
  await page.route(`**/api/v1/recordings/${ID}/segments`, (route) => {
    const body = route.request().postDataJSON();
    declared.push(body);
    return route.fulfill({ json: { segment_id: `seg${body.sequence}`, sequence: body.sequence, state: 'uploading', part_size: 8 * 1024 * 1024, part_count: 1, received_parts: [] } });
  });
  await page.route(`**/api/v1/recordings/${ID}/segments/*/parts/1`, (route) => {
    received.push(route.request().postDataBuffer()?.length ?? 0);
    return route.fulfill({ json: { segment_id: 'seg', sequence: 0, state: 'uploading', part_size: 8 * 1024 * 1024, part_count: 1, received_parts: [1] } });
  });
  await page.route(`**/api/v1/recordings/${ID}/segments/*/complete`, (route) => route.fulfill({ json: { segment_id: 'seg', sequence: 0, state: 'completed', part_size: 8 * 1024 * 1024, part_count: 1, received_parts: [1] } }));
  await page.route(`**/api/v1/recordings/${ID}/finalize`, (route) => route.fulfill({ json: current }));

  await page.goto('/library?lib_kind=artifact');
  await page.getByRole('button', { name: 'Record audio' }).click();
  const dialog = page.getByRole('dialog', { name: 'Record audio' });
  await page.screenshot({ path: test.info().outputPath('recorder-idle.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Start recording' }).click();
  await expect(dialog.getByText('Recording', { exact: true })).toBeVisible();
  await expect.poll(() => wakeLog(page)).toEqual(['acquire']);
  // Past one 5 s chunk, so audio is on the device before the first pause.
  await page.waitForTimeout(6_000);
  await expect(dialog.getByTestId('record-elapsed')).toHaveText(/0:0[6-9]/);
  await page.screenshot({ path: test.info().outputPath('recorder-recording.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Pause' }).click();
  await expect(dialog.getByText('Paused', { exact: true })).toBeVisible();
  // Released while paused: the screen may sleep.
  await expect.poll(() => wakeLog(page)).toEqual(['acquire', 'release']);
  await page.screenshot({ path: test.info().outputPath('recorder-paused.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Resume' }).click();
  await expect(dialog.getByText('Recording', { exact: true })).toBeVisible();
  await page.waitForTimeout(2_000);
  await dialog.getByRole('button', { name: 'Finish' }).click();
  await expect(dialog.getByText(/in 2 parts/)).toBeVisible();
  await expect.poll(() => wakeLog(page)).toEqual(['acquire', 'release', 'acquire', 'release']);
  await dialog.getByLabel('Title').fill('Standup');
  await page.screenshot({ path: test.info().outputPath('recorder-review.png'), fullPage: true });
  expect(await localDrafts(page)).toBe(1);

  await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
  await expect(page.getByTestId('recording-viewer')).toBeVisible();
  expect(declared.map((d) => d.sequence)).toEqual([0, 1]);
  expect(new Set(declared.map((d) => d.mime_type)).size).toBe(1);
  expect(['audio/mp4', 'audio/webm']).toContain(declared[0].mime_type);
  // The second session starts after the first one and the pause.
  expect(declared[1].offset_ms).toBeGreaterThan(declared[0].offset_ms + 5_000);
  expect(received).toHaveLength(declared.length);
  // Playwright's WebKit does not expose Blob request bodies.
  if (received.some((size) => size > 0)) expect(received).toEqual(declared.map((d) => d.size_bytes));
  expect(declared.every((d) => d.size_bytes > 0)).toBe(true);
  // Uploaded and confirmed: nothing stays on the device.
  expect(await localDrafts(page)).toBe(0);
  current = view({ status: 'queued', title: 'Standup', source_client: 'pwa', transcript_artifact_id: null });
});

test('an interrupted recording keeps its audio and is offered again after a reload', async ({ page }) => {
  test.setTimeout(90_000);
  await installMicrophone(page);
  await installRecording(page, () => view());
  await page.goto('/library?lib_kind=artifact');
  await page.getByRole('button', { name: 'Record audio' }).click();
  const dialog = page.getByRole('dialog', { name: 'Record audio' });
  await dialog.getByRole('button', { name: 'Start recording' }).click();
  await expect(dialog.getByText('Recording', { exact: true })).toBeVisible();
  await page.waitForTimeout(6_000);
  // The system took the microphone away (an incoming call, a locked phone).
  await page.evaluate(() => {
    const [track] = (window as unknown as { __tracks: MediaStreamTrack[] }).__tracks;
    track.stop();
    track.dispatchEvent(new Event('ended'));
  });
  await expect(dialog.getByText('Recording interrupted')).toBeVisible();
  await expect(dialog.getByText(/last few seconds before that may be missing/)).toBeVisible();
  await expect.poll(() => wakeLog(page)).toEqual(['acquire', 'release']);
  await page.screenshot({ path: test.info().outputPath('recorder-interrupted.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Resume' }).click();
  await expect(dialog.getByText('Recording', { exact: true })).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('recorder-resumed.png'), fullPage: true });
  await page.waitForTimeout(6_000);

  // The tab is closed or reloaded without finishing.
  await page.reload();
  const draft = page.getByTestId('recording-draft');
  await expect(draft).toContainText('Recording not uploaded');
  await page.screenshot({ path: test.info().outputPath('recorder-draft-recovery.png'), fullPage: true });
  await draft.getByRole('button', { name: 'Review' }).click();
  await expect(dialog.getByText(/in 2 parts/)).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('recorder-recovered-review.png'), fullPage: true });
  await dialog.getByRole('button', { name: 'Discard' }).click();
  await page.getByRole('dialog', { name: 'Discard recording?' }).getByRole('button', { name: 'Discard' }).click();
  await expect(draft).toHaveCount(0);
  expect(await localDrafts(page)).toBe(0);
});

for (const message of ['', 'List the decisions and who owns them.']) {
  test(`starting a conversation ${message ? 'with' : 'without'} a message opens the chat`, async ({ page }) => {
    await installRecording(page, () => view());
    const sent: Array<Record<string, unknown>> = [];
    await page.route('**/api/v1/conversations', (route) => route.request().method() === 'POST'
      ? route.fulfill({ status: 201, json: {
        conversation_id: 'conv-task-chat', agent_id: 'agent-stage39', title: null, title_source: 'unset',
        context: { type: 'web', ref: null, platform_data: {}, memory_labels: {} }, created_at: NOW, updated_at: NOW,
      } })
      : route.fallback());
    page.on('request', (request) => {
      if (request.method() === 'PUT' && /\/chat\/v2\/conversations\/conv-task-chat\/messages\//.test(request.url())) sent.push(request.postDataJSON());
    });
    await openRecording(page);
    await page.getByRole('button', { name: 'Start conversation' }).click();
    const dialog = page.getByRole('dialog', { name: 'Discuss this recording' });
    await expect(dialog.getByRole('combobox', { name: /Primary agent/ })).toHaveValue('agent-stage39');
    if (message) await dialog.getByLabel(/Message/).fill(message);
    await page.screenshot({ path: test.info().outputPath(`recording-start-${message ? 'message' : 'draft'}-dialog.png`), fullPage: true });
    await dialog.getByRole('button', { name: message ? 'Start and send' : 'Start conversation' }).click();
    await expect(page).toHaveURL(/\/chat\/conv-task-chat/);
    if (message) {
      await expect.poll(() => sent.length, { timeout: 15_000 }).toBe(1);
      expect(sent[0]).toMatchObject({ content: message, attachments: [expect.objectContaining({ artifact_id: ID, kind: 'recording' })] });
    } else {
      await expect(page.getByText(item.title!).first()).toBeVisible({ timeout: 15_000 });
      expect(sent).toEqual([]);
    }
    await page.screenshot({ path: test.info().outputPath(`recording-start-${message ? 'message' : 'draft'}-chat.png`), fullPage: true });
  });
}
