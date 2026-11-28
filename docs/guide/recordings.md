# Recordings

Recordings keep meeting, call and note audio in Library together with a
transcript that has timestamps and speaker labels. Agents can read the
transcript, and you can start a conversation from a recording.

## Create a recording

In Library choose **Upload recording** and pick an audio file. M4A/AAC, MP3,
WAV, FLAC, Ogg/Opus and WebM/Opus files are accepted.

Uploads resume after a network interruption. Unfinished uploads are removed
after 24 hours of inactivity.

## Record in the browser

In Library choose **Record**. Cognis records from the microphone and saves the
audio on this device every few seconds, so a reload or a closed tab does not
lose it. Nothing is sent until you choose **Upload**.

- **Pause** and **Resume** continue the same recording. Each stretch between
  pauses becomes one part; the parts play one after another.
- If you switch to another tab or app, the phone locks the screen, another app
  takes the microphone or you leave the page, the recording becomes
  **interrupted**: it pauses and records again only when you choose
  **Resume**. Everything saved up to then is kept. The last few
  seconds before the interruption may be missing, because the browser had not
  handed them over yet. Choose **Resume**, **Review saved audio** or
  **Discard**.
- The screen stays on while you record, where the browser allows it. Keep
  Cognis in the foreground while you record.
- A recording started in a project's Resources goes to that project, wherever
  you review it later. If the project no longer accepts it, Cognis tells you
  and the next upload saves it to your own Library.
- A recording can be open in one tab at a time. Once an upload has started,
  its title and parts are fixed, so a retry sends exactly the same recording.
- **Finish** opens a review where you play the parts, set a title and upload.
  The audio on this device is deleted only after Cognis confirmed the upload.
  A failed upload keeps it, and **Retry upload** continues where it stopped.
- A recording that was not uploaded appears at the top of Library the next
  time you open it with the same account. Choose **Review** to upload or
  discard it.

## Record on a Mac

The Cognis Mac app records from the menu bar, also when the Cognis window is
closed. Choose **Start Recording** in the Cognis menu bar menu; the menu bar
shows the elapsed time while it records. You need to be signed in to Cognis in
the app, and recordings belong to that account.

- The recording has two tracks: your microphone and the audio the Mac plays,
  such as the other people in a call. They are uploaded as one stereo file,
  so the transcript can tell you apart from the others. The microphone uses
  echo cancellation, so speakers without headphones are fine.
- The first recording asks for **Microphone** and **System Audio Recording**
  access. If one is denied, Cognis tells you and you can continue with the
  other track.
- **Pause Recording** and **Resume Recording** continue the same recording.
  When the Mac sleeps, the recording pauses and continues on wake. Paused time
  is left out of the audio and is listed with the recording.
- The audio is saved to disk every few seconds. If the app quits or the Mac
  restarts during a recording, the saved audio is kept and the recording shows
  as interrupted in **Recordings…**.
- **Stop Recording…** opens a review window: play it, set a title (or leave it
  empty and Cognis suggests one), choose which context to send, then **Send**
  or **Discard**.
- **Recordings…** lists this Mac's recordings for the server and account
  signed in to the app (recordings of another account keep uploading in the
  background and appear when you sign in to it) with their upload state,
  **Retry** for a failed upload and **Open in Library** for sent ones. Sent
  recordings stay on the Mac for 7 days, then the local copy is removed.
  Recordings that were not sent are never removed automatically.
- Uploads continue in the background and after network loss, sleep or a
  restart, and resume where they stopped.

Context: Cognis records which app was in the foreground during the recording.
In **Recordings…** you can also turn on the current calendar event with its
attendees and your approximate location (about 1 km). Each needs its own macOS
permission, which Cognis asks for only when you turn it on. Review shows the
context and lets you leave each part out.

## Uploader keys

The Mac app sends recordings with its own key, not with your web session. When
you sign in to recordings in the app, it exchanges that sign-in for a key that
belongs to this Mac. The key appears in **Settings → Account → API keys** as
**Recording uploader: <Mac name>**; delete it there to stop that Mac from
uploading. Signing in again on the same Mac replaces its earlier key.
Deleting the key also stops recordings whose upload had already started from
that Mac: they show as failed in **Recordings…** and their audio stays on the
Mac.

The key can only create recordings and upload their audio. It cannot read
transcripts, titles or context, change or delete recordings, or reach any other
part of Cognis, and it sees only the recordings it created.

## Transcription

Transcription uses the **Recording transcription** route in Settings →
Routing and falls back to **Speech to text**. Only detected speech is sent to the
provider, so the billed audio is close to the recording length even with two
tracks. The route can point to an executor.

If a provider call ends without a clear answer (for example a timeout or a
server error), Cognis stops instead of resending, because the provider may
already have billed it. **Retry** then asks before sending those parts again
and says that they may be billed twice.

Parts that are already transcribed are reused on a retry. If the transcription
route or its limits changed so that the audio has to be split differently,
Cognis notices this only while it prepares the new split. The retry is
accepted, and the recording then stops with "Transcription needs your
confirmation to send audio again" before any audio is sent or billed, and **Retry** asks the same way, with the amount of
audio that would be sent again. It asks again if more audio is at
risk than you confirmed. After the route changes back, one more confirmation
may be asked even when nothing would be resent.

Provider calls appear in the Usage dashboard with the recording, the model and
the duration of the audio sent, including calls that failed or whose answer was
lost. A call can be missing there if the controller stops within seconds of
sending it. If usage capture is turned off, recordings still transcribe and no
usage records are written for them.

## Viewer

The recording viewer plays all segments as one playlist, highlights the
transcript while playing and seeks when you click a line. You can edit the
title and name speakers; calendar attendees are offered as suggestions.
Playback links expire after a few minutes and are refreshed automatically.

Recordings can be shared with projects, people and agents like other Library
items. Public links are not available for recordings.

**Start conversation** opens a new chat with the recording attached. If the
connection drops while the chat is being created and you try again, an extra
empty chat can remain; your message is still sent only once.

## Delete

Only the owner can delete a recording. Deleting removes the audio, every
transcript revision and all derived files; previously shared playback links
stop working immediately.

## Limits

| Variable | Default | Meaning |
|---|---|---|
| `COGNIS_RECORDING_SEGMENT_MAX_SIZE_MB` | 2048 | Largest accepted segment |
| `COGNIS_RECORDING_MAX_SEGMENTS` | 500 | Segments per recording |
| `COGNIS_RECORDING_MAX_DURATION_HOURS` | 12 | Longest accepted segment |
| `COGNIS_RECORDING_MAX_TOTAL_DURATION_HOURS` | 8 | Longest recording, all segments together; longer recordings fail before any audio is sent |
| `COGNIS_RECORDING_SCRATCH_MAX_MB` | 2048 | Controller scratch space per transcription; one segment is processed at a time |
