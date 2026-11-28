# Recordings

Recordings store captured or uploaded audio as a `recording` artifact with
independently playable segments and a timed, speaker-labelled transcript.
The contract models live in `cognis.models.recordings` (common package) and are
mirrored in `ui/src/lib/types/api.ts`. Times are integer milliseconds from the
start of the audio. All routes are under `/api/v1/recordings`.

## Data model

| Object | Owner | Notes |
|---|---|---|
| Recording artifact | `artifacts` row, kind `recording`, purpose `recording` | Temporary without `expires_at` until finalize, then an immutable JSON manifest (`application/vnd.cognis.recording+json`). Access, projects, sharing and lineage are the normal artifact rules. |
| Segment artifacts | kind `audio`, purpose `recording_segment` | One per capture session or uploaded file. Never concatenated server-side. |
| Playback copies | purpose `recording_playback` | Only for a segment a browser cannot play. |
| Transcript | purpose `recording_transcript`, own lineage | Speaker renames create a new revision; the recording row points to the newest. |
| Chunk results | purpose `recording_transcript_chunk` | Internal; served by no route. |
| `recordings` | 1:1 with the recording artifact | Status, title and `title_source`, bounded capture context, `uploader_key_id`, `last_activity_at`. |
| `recording_segments`, `recording_segment_parts` | Upload state | Upload generation, claim tokens, reserved part hashes. |
| `recording_transcriptions`, `recording_transcription_chunks` | One row per attempt and chunk | Provenance, progress and the dispatch ledger. |

No recording-family artifact has `expires_at`; the generic temporary-artifact
TTL and orphan paths skip the family. Derived artifacts are resolved only
through the parent recording after a current read check on it. Generic
artifact routes, Library, sharing, public links and `artifact_read` treat a
child id as not found. Public links are refused for the whole family.

## States

`awaiting_audio -> queued -> transcribing -> transcribed | failed | interrupted | cancelled`.
`awaiting_audio -> transcribed` with a client transcript. `failed` and
`interrupted` return to `queued` only through an explicit transcription request.
Title generation runs after `transcribed` under its own CAS and never changes
the status.

## Upload protocol

Reserve in the DB, then perform storage I/O, then settle with a fenced CAS. On
failure re-read the row before deleting anything. This is the
`BinaryTransferService` protocol; no DB transaction spans storage I/O.

- `POST /{id}/segments` inserts the segment `initiating` with a claim token,
  commits, creates the S3 multipart upload (`ChecksumAlgorithm=SHA256`) and then
  CASes it to `uploading`. A stale `initiating` claim is reclaimed with a new
  upload generation.
- `PUT /{id}/segments/{seg}/parts/{k}` carries `X-Cognis-Part-SHA256`. The part
  row (segment, generation, number) with the reserved hash is committed before
  any storage I/O. Same hash and stored: idempotent. Same hash and receiving with
  a fresh heartbeat: 409 `part_in_progress`. Different hash: 409
  `part_conflict`, the stored part stays. Parts are 8 MiB except the last.
- `POST /{id}/segments/{seg}/complete` claims `completing`, completes the
  multipart upload (or concatenates on the filesystem store), then verifies the
  object's length and whole-file SHA-256 regardless of what the completion call
  returned. A lost acknowledgment therefore still ends `completed`.
- Uploads idle for more than 24 hours are removed by the recording sweep, which
  rechecks activity under the recording row lock.

## Delete

`DELETE /{id}` is owner-only. One transaction cancels an active transcription
with the cancel CAS, tombstones every recording-family artifact and removes all
recording rows; the request does no storage I/O. Maintenance reclaims the bytes
and aborts multipart uploads on the next pass, keeps the tombstones, and
reclaims again once the tombstone is older than the 30 minute write-settle
period before removing it. Usage records stay.

## Transcription

The worker claims a job by CAS, stages segment files in a private scratch
directory and runs them through the bounded media path (allowlisted containers
and codecs, file-only protocol, duration, scratch, output and wall-time limits,
kill and reap). Rejected media fails with a `media_*` code before any provider
call. Speech regions per track are detected from RMS energy; overlapping
regions go to the louder track so sent intervals never overlap. Chunks are MP3
mono 16 kHz with an owned interval `[t0, t1)`.

Each chunk dispatch is reserved on the chunk row before the call: `dispatch_id`,
pinned provider and model, the measured duration of the encoded bytes
(`sent_audio_ms`) and their hash. The usage binding pre-reports that duration,
so failed attempts carry it. Outcomes are classified by evidence:

| Class | Signals | Action |
|---|---|---|
| `not_delivered` | No executor, admission refused, credentials missing, connect failure reported by the executor | Automatic retry (30 s, 2 min, 10 min) or route fallback |
| `refused` | HTTP 429 | Automatic retry on the same target |
| `rejected` | HTTP 400, 401, 403, 404, 413, 415, 422 | Fail, no retry |
| `uncertain` | 5xx, timeouts after connecting, executor disconnect, unparseable success, a chunk found mid-dispatch on resume | Stop with `dispatch_outcome_unknown` |

Uncertain chunks are never resent automatically. An explicit
`POST /{id}/transcriptions` resends them only with `resend_uncertain: true`;
otherwise it returns 409 `uncertain_dispatch_requires_confirmation`. Each
resend is a new dispatch with its own usage record. Stored chunk results are
reused across retries.

## Uploader credentials

The macOS app exchanges a live native session (native access token plus refresh
token) for a per-device API key with scope `recordings_upload`. The exchange
consumes the refresh token and revokes an earlier key of the same device in the
same transaction. The key may only create recordings, upload segments and
finalize, sees only recordings it created, and receives `RecordingUploadView`.
