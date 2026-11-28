# Historical tool content

`read_conversation_messages` returns user and assistant messages by default.
The optional `kinds` filter also accepts `tool_call` and `tool_result`.
These event kinds return compact metadata only: call ID, available tool name, event kind, session, sequence, reference, and available error state.
They never include arguments, results, or previews.

Pass the returned `reference` and `call_id` to `read_tool_output`.
Use `part="arguments"` with a `tool_call` reference.
Use `part="result"` with a `tool_result` reference.
The detail reader verifies ownership, session membership, sequence, kind, and call ID before output-store access.
References are locators, not access grants.

`offset` is a one-based line number. `limit` defaults to 200 lines.
Arguments are validated against the tool schema: `offset` and `limit` must be integers of at least 1 and `column` at least 0.
Other values, including `offset=0`, booleans, fractions and numeric strings, are rejected with an error the model can correct.
Valid values are still capped: a recorded event returns at most 2,000 lines per call, and every page stays within the context size limits.
The returned `next_offset` points to the next unconsumed line.
A page of a recorded event (no saved copy, or a persisted event preview) never cuts text: a line longer than one page continues with `[Line N continues; read with offset=N, column=C.]`, and every continuation hint names a `column`.
A call with `column` always reads the recorded event, even on a replica that has a saved copy, so the pages of one read come from one source.
When that event is no longer in the current session (for example after compaction), the call fails and points to the historical `reference` from `read_conversation_messages`, or to restarting at `offset=1` without `column`.
Saved outputs keep the output store's line truncation.

Arguments come from the persisted event, not the original exact request.
Persisted arguments can contain a bounded or redacted representation.
Object arguments use formatted JSON. JSON-string arguments retain their stored text.
Result reads use the verified recovery handle when full stored output is available.
Otherwise, the reader labels the persisted event preview or reports unavailable content.
A missing store entry can be missing or expired. The reader does not claim a known expiry.

Message-only cursors from earlier versions remain supported.
New cursors bind the conversation and event-kind filter.
The `around` anchor uses a sequence-number window, not a count of matching events.
Known history gaps appear in `history_gaps`; filtered sequence gaps alone do not prove retention loss.
Legacy output search and anchor tools remain unchanged.

## Image attachments

`artifact_read` can prepare an authorized image for a subsequent inference.
Successful preparation is not confirmation that the model received its pixels:
context budgets, authorization and provider materialization still apply.

An attachment-compacted notice means its visual block was omitted from model
context, not that its file was deleted. Use `artifact_read` with the exact
artifact ID to prepare the image again. `read_tool_output` recovers tool text;
it does not restore an omitted image block.
