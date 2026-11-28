# Stage 38: Side Threads (Explain and `/btw`)

## Status

Backend IMPLEMENTED; web and app UI in progress.

## Goal

Let the user ask short, private side questions about the current chat that
never enter the main conversation:

- **Explain**: the user selects text in an assistant message and asks for an
  explanation, optionally with a question.
- **`/btw <question>`**: a slash command whose answer appears as a card in the
  timeline after the current item, also while a main turn is running.

Both support cheap follow-ups as a minimal chat.

## Design

A side thread is a **forked internal child session** of the conversation's
current session (`core/forked_children.py`), forked at the source head, also
while a main turn runs. Its requests extend the main chat's request byte for
byte, so they read the main chat's hot prompt cache; cache breakpoints never
pass the fork boundary, so the side thread writes no cache for its own tail.

- **Read-only.** Every turn runs with `session_policy={"read_only_required":
  True}`. The tool router refuses mutating calls at dispatch; the tool list
  stays the source's (required for the cache). The first prompt says that
  changes will be refused.
- **Brevity.** The instructions after the fork boundary ask for a brief,
  direct answer. Explain explains the selected text in the context of the
  conversation; `/btw` answers the question.
- **No compaction, no memory.** The child runs with automatic compaction
  disabled and `auto_remember` off. A full context or a provider overflow ends
  the turn as `failed` with reason `context_full`.
- **Usage.** Requests carry the usage purpose `side_thread` (shown as "Side
  threads" in the Usage dashboard) and stay attributed to the conversation and
  the child session.

### Storage

No new table. The thread is the child `Session` row with
`delegation_mode = "side_thread"`:

| Key in `delegation_metadata` | Content | Lifetime |
|---|---|---|
| `side_thread` | `requester_email`, `kind`, `anchor` (locator only), `after_item_id`, `initial_turn_id`, `version` | Immutable |
| `side_thread_state` | `status`, `turn_count`, `turn_id`, `failure_reason`, `boundary_seq`, `delta_seal` | Changed under the row lock |
| `fork_origin` | Fork provenance (`forked_children.py`) | Immutable |

`delegation_task` is the fixed text "Side thread". Question, quote and answer
text live only in the child's Intaris stream. `question` is parsed from the
first user message after the fork boundary (`boundary_seq`; the prompt holds
the question as one JSON line after a fixed header) and `answer_preview` is a
280-character snippet of the newest assistant message after the boundary.
The create response (Explain and the first `/btw` command response) always
carries the submitted question; a replayed `/btw` receipt shows the current
view. Until the first turn has recorded its prompt, other reads fill `question` from
the submitted question held in memory for that running turn. Nothing is stored
durably.

`Session.status` is `active` exactly while a turn owns the thread and `idle`
otherwise.

### Execution ownership

`core/side_threads.py::SideThreadService` owns admission, execution and
recovery. Transports only adapt it.

- **Admission.** At most 3 running threads per conversation
  (`429 side_thread_limit`). Only the conversation author creates threads
  (same checks as Chat v2 mutations: owner, not a viewer, agent `use` access,
  conversation active and not managed). Create and follow-up admit under the
  conversation row lock (plus a per-replica lock), count the conversation's
  unexpired turn leases and acquire the new turn's lease in the same
  transaction. A create's lease reserves its slot while the fork is still
  provisioning and is renewed during the history copy. The turn task is spawned
  right after the admitting commit, with no await in between, so a request
  cancelled after the commit cannot leave a claimed turn without a worker.
- **Fence.** Each turn holds the lease
  `side-thread:<conversation_id>:<thread_id>` (`DatabaseLeaseStore`, TTL 30 s,
  renewed every 10 s) under an owner id unique to that claim, so recovery
  never takes over a live claim. `SideThreadExecutionFence` asserts the lease
  and the cancel event at every agent-loop checkpoint; a 5-minute deadline
  bounds the whole turn. Tool dispatch needs no journal: mutating calls are
  refused and interrupted turns are never resumed.
- **Serialization.** A follow-up acquires the lease and flips the state to
  `running` in one transaction under the conversation and child row locks,
  which also rechecks the fork source. A concurrent second request (two tabs)
  gets `409 side_thread_busy`. Two Explain creates produce two threads; the UI
  disables the button while creating.
- **Cancellation.** The generic `POST /api/v1/sessions/{id}/cancel` refuses
  side threads (`409 side_thread_not_cancellable`); only the service ends their
  turns.
- **Outcome.** A turn ends `completed`, or `failed` with `timeout`,
  `context_full`, `interrupted`, `incomplete` or the exception class. The
  terminal write is fenced by the lease and the turn id, so a stale owner never
  overwrites a recovered outcome.
- **Shutdown and restart.** `stop()` ends running turns as `failed` /
  `interrupted`, including turns cancelled before they started, and waits for
  terminal writes that cancelled turns left running. A reconciler (startup and every 60 s) and a lazy check on
  `GET` take over any `active` thread whose lease expired and mark it `failed` /
  `interrupted`. A running thread therefore always ends visibly.
- **Parent recovery.** `SessionManager._fail_active_descendants` skips
  side-thread children, as it skips hooks; the service owns their outcome.

### `follow_up_allowed`

True when the thread is not running, its last failure is not `interrupted`,
`context_full` or `provisioning_failed`, its fork boundary was recorded, the
conversation is neither deleted nor archived, and the
conversation's active session is still the fork's source. Compaction, `/new`,
undo and redo move the active session and make the thread stale
(`409 side_thread_stale`).

**Known limitation (SQLite only).** The staleness check relies on the
conversation row lock (`SELECT … FOR UPDATE`), which SQLite ignores. On SQLite,
`/undo` or another rotation that commits between a follow-up's read of the
active session and its admission write lets that follow-up run once more on
the old fork instead of returning `side_thread_stale`. The turn stays
read-only and private, and the next follow-up is refused. PostgreSQL, which
production uses, serializes both on the row lock. This is accepted and not
fixed.

### Privacy and projection

Only the requester sees and uses a thread, also in shared project
conversations:

- Side-thread routes return 404 for anyone else (no admin bypass).
- Chat v2 session-scoped REST routes and the WebSocket session scope reject
  everyone but the requester.
- `side_thread_updated` goes only to the requester's connections (locally
  through the event bus, across replicas through the `side_thread_changed`
  cluster signal keyed by the requester's owner token). The event carries ids;
  the WebSocket adapter loads the requester's current view.
- `side_thread_delta` (live answer text) goes only to the requester's
  connections: locally through the event bus, across replicas through the
  Redis channel `cognis:side-thread-delta:v1` (`core/side_thread_deltas.py`),
  whose receivers publish it on their own event bus marked `relayed`. Before
  sending a relayed delta the WebSocket adapter checks the stored thread itself
  (`SideThreadService.live_text_allowed`: same requester and conversation
  predicate as `get`, the delta's turn still running, and its seq above the
  turn's `delta_seal`), so a relayed delta never trusts the requester it names
  and never follows the turn's outcome or its own saved segment. Its text is
  never logged.
- While a side-thread turn runs, the event bus withholds every event that
  carries the parent conversation id except `side_thread_updated` and
  `side_thread_delta` (`private_session_events`), so recovery, pressure and other agent-loop
  notices never reach the parent conversation's subscribers.
- A side thread raises no interactive notification. Internal children run with
  `interaction_mode="none"`, so a guardrail escalation is denied as a tool
  error. The controller auth tools (`request_credential`,
  `request_auth_challenge`) are mutating and refused by `read_only_required`,
  and the router refuses an `$auth_challenge:` value reference from a side
  thread with a tool error that points to the main chat
  (`ToolRouter._resolve_auth_challenge_value_ref`). Hooks keep their behavior.

The main conversation's timeline never includes child sessions (root session
chain). Session lists, delegation and background-work queries, and
conversation search exclude both internal child modes (`hook`,
`side_thread`; `INTERNAL_CHILD_DELEGATION_MODES`). The Work graph does not
list side threads as delegates of the parent, although they inherit its
activity scope. `/btw` never creates the conversation's root session, so the
question cannot become the main session's intention.

### Live updates

Internal children run outside the turn scheduler, so no runtime overlay exists
for their scope. The service publishes `side_thread_updated` on every status
change and after each saved assistant segment; the UI then syncs the session
scope (`GET /api/v1/chat/v2/sessions/{thread_id}/sync`).

The answer streams through its own message instead. The turn's token callback
(`run_internal_child_session(on_token=…)`, text deltas only: no thinking, no
tool arguments) feeds `_AnswerStream`, which accumulates the text of each model
response (`cycle`, the turn cycle index) and publishes `side_thread_delta`
(`thread_id`, `conversation_id`, `turn_id`, `cycle`, the full `text` so far,
and `seq` = `turn_count * 10^9 + n`, so it grows per thread across turns and
replicas) at most once per 120 ms, with a trailing send for the newest text.
The agent loop inserts no paragraph break between a side thread's responses, so
each cycle's text is exactly what the model wrote. When the loop abandons a
response for a retry (a rejected tool call, a retryable stream failure), it
calls the fence's `discard_streamed_response`, which drops that response's
unsent text and lets the retry start over. When a segment is saved the fence
flushes the pending text before it publishes `side_thread_updated` (the one exception to the throttle),
so the requester sees deltas, then the saved segment. Before the turn's outcome
is published the stream closes: unsent text is dropped and a send in progress
is awaited, so no delta follows the outcome. A failed delta publish is logged
with ids and the exception type and never fails the turn. Delivery is best
effort: WebSocket connections treat `side_thread_delta` as droppable, so a
stalled tab never holds up the turn.

With Redis configured, `SideThreadDeltaRelay` also publishes each delta once on
`cognis:side-thread-delta:v1` (bounded queue, one publisher task, 0.5 s publish
timeout; a full queue drops, so the turn never waits). Every replica subscribes;
a received delta is re-published on that replica's event bus unless it carries
the receiver's own origin id, so the running replica's sockets get each delta
once, through the local bus. Nothing is stored (no latest-value key) and a lost
message only skips a frame. Redis and the PostgreSQL cluster signal are separate
channels, so a saved segment's `side_thread_changed`, or a later view that
already shows the segment, can overtake its last deltas. When a segment is
saved the turn therefore stores the seq of the last delta sent for it as
`delta_seal` in the thread state (under the lease and row lock) before it
publishes the segment's update, and `live_text_allowed` drops relayed deltas at
or below the stored seal. The check reads the seal when each relayed delta
arrives, so it covers every saved segment, not only the one a notification
named. The one remaining window is between the segment's Intaris append and the
seal commit: a view read in it can show the segment while a delta read in it
passes; the segment's own update follows right after. The running-turn check
drops deltas that arrive after the outcome. Without Redis, deltas reach only the replica running
the turn; a requester connected to another replica sees the answer when its
segment is saved (`side_thread_changed` cluster signal).

**Known v1 behaviour.** The publish on accepting a follow-up can precede the
turn's recording of the follow-up message, so the message may appear in the
thread only together with its answer. There is no publish after the user
message is recorded.

### Transcript boundary

The child stream starts with the copied parent history and then the
controller-built first prompt. Neither is part of the thread's transcript.
`event_store_refs._bind_ref` wraps every Chat v2 reader of a side-thread row in
`SideThreadTranscriptReader`, which hides events up to `boundary_seq` (all of
them while the boundary is unset) and the `user_message` whose `turn_id` is the
immutable `initial_turn_id`; the service passes its turn id to the agent loop,
so the turn's events carry it. Snapshot, sync, backfill and pairing hydration
all read through it, so paging cannot bring the hidden events back. While the
boundary is unset its high-water mark is empty, so no cursor or cached
projection can start past the thread's first events; backward pages that hold
only hidden events read further back until a visible event or the boundary. Intaris
history and the model input are unchanged, and hook sessions are not affected.
The UI shows the session scope as is.

The session scope's `conversation.has_message_history` describes the thread's
own projected timeline, not the parent chat: a snapshot reports it only when
it has items (or older history), so a thread before its first answer is a
valid empty history. A sync reports it (as `true`) only in a delta that adds
items; otherwise it sends no conversation update.

### `/btw` placement

`after_item_id` is the newest item at or before the fork point, projected from
the snapshot's event window (`SNAPSHOT_WINDOW_EVENT_LIMIT`) with the
conversation timeline's pairing hydration and lookback
(`sync.project_session_window`), so it is an id the main timeline shows: a
delegation whose tool call lies outside the window still folds into its
`tool:` item.

## API

```text
POST /api/v1/conversations/{conversation_id}/side-threads   → 202 SideThread
GET  /api/v1/conversations/{conversation_id}/side-threads   → { threads: SideThread[] } (caller's own, newest 50)
GET  /api/v1/side-threads/{thread_id}                       → SideThread
POST /api/v1/side-threads/{thread_id}/messages              → 202 SideThread (409 side_thread_busy / side_thread_stale)
```

`POST …/side-threads` takes `{ kind: 'explain', anchor, quote, context_before?,
context_after?, question? }`. The anchor uses UTF-16 offsets on canonical
transcript text, the locator model of feedback chat transcript targets; the
server checks that `end - start` equals the quote's UTF-16 length.

`/btw <question>` goes through the Chat v2 command route
(`PUT /api/v1/chat/v2/conversations/{id}/commands/{client_txn_id}`). The
response is `CommandV2Response` with `result_type: 'side_thread_started'` and
`data: { thread: SideThread }`. The command receipt stores only the thread id,
and replays return the current view. Bare `/btw` returns
`Usage: /btw <question>`. Other transports (legacy WebSocket commands,
external channels) return `/btw is available in the web and app chat.`

Pydantic models live in `cognis/api/chat_v2/schemas.py`, TypeScript types in
`ui/src/lib/chat-v2/types.ts`.

## Files

| Path | Role |
|---|---|
| `cognis/core/side_threads.py` | Service, fence, prompts, reconciler |
| `cognis/api/routes/side_threads.py` | HTTP adapters, `after_item_id` resolver |
| `cognis/core/commands.py` | `/btw` |
| `cognis/api/chat_v2/routes.py` | Command hydration, session-scope privacy |
| `cognis/api/websocket.py` | Scope privacy, `side_thread_updated` delivery |
| `cognis/core/agent_loop.py` | No compaction or memory, usage purpose |

## Tests

`tests/unit/test_side_threads.py` runs real forked-child turns through the
routes and the command with a scripted model: Explain and follow-up, the
cached prefix and read-only tool authority, privacy negatives (other user,
viewer, admin WebSocket scope), `/btw` beside a busy turn and receipt replay,
staleness after rotation, the running cap, restart and shutdown recovery,
forking through an unanswered main-turn tool call, and the usage purpose.
