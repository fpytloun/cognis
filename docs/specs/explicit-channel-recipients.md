# Explicit channel recipients

Outbound channel tools accept exactly one of:

- an existing opaque `target_ref`; or
- a `recipient` containing a channel type, normalized address, optional account
  reference, address kind, chat kind, and explicit resolution/creation gates.

Recipient addresses are validated centrally. Control characters, URI-like
values, malformed provider IDs, and address/chat-kind mismatches are rejected.
Raw provider addresses and chat IDs are not returned in tool results or errors.

Contactable target records represent routes that Cognis observed inbound or
successfully contacted outbound. An admitted recipient and a zero-receipt
delivery create no target record. The first durable outbound chunk receipt
promotes the resolved route transactionally. Promotion preserves an existing
display name and converges with concurrent inbound observation. Delivery
inspection returns an opaque `target_ref` only after that promotion.

An idempotency key identifies one exact one-shot payload. Reuse the same key
after an interrupted one-shot result or uncertain one-shot send. Cognis returns
the existing delivery without another provider send. A different payload with
the same key fails. A new key can create a duplicate when the provider outcome
is uncertain.

Resolution intents are durable and account-owned. They bind the normalized
recipient, account, payload fingerprint, and ordered authorized artifacts.
Resolution occurs outside the database transaction through a generation-fenced
adapter view. Account ownership, enablement, capability gates, and active
managed-route binding are rechecked before an outbox row is created and before
provider send. Managed bindings always win and block the explicit send.

Failed or uncertain managed deliveries keep exclusive route ownership until
the configured expiry boundary. Cognis does not retry uncertain deliveries.
At expiry, maintenance releases the route and preserves the delivery evidence.
It does not replay held participant messages.

A one-shot idempotency key cannot deduplicate an uncertain managed final.
Reconcile the managed outcome externally before any resend.

An authorized agent can call `agent_conversation_recover_channel` after expiry.
The action requires the current owner epoch and an audit reason. It only
releases the route. It does not transfer ownership, retry delivery, or replay
held messages.

An uncertain one-shot delivery also keeps its route reserved. A conflicting
managed-channel creation returns `blocker_type`, `blocker_id`, `blocker_status`,
and `recovery_tool`. First reconcile the provider outcome outside Cognis. Then
call `agent_conversation_recover_channel` with that `delivery_id` and an audit
reason. Do not include `conversation_id` or `expected_owner_epoch` for this
form. The release keeps the delivery status `uncertain`, its original error,
attempt count, source ID, and idempotency protection. It never sends the
delivery again. Repeating the release returns the stored audit result.

`route_reserved` reports aggregate occupancy at the locked transaction snapshot.
It does not describe only the selected delivery. `remaining_blockers` identifies
a managed binding and the next blocking one-shot delivery, when present.
A repeated release can report a new managed binding without changing its ownership.

Managed-channel creation adds `agent_conversation_send_controller` and
`agent_conversation_complete` automatically. These fixed controls can appear
in `allowed_tools`. No other tool bypasses normal availability and
authorization checks.

The creator grants tools with `allowed_tools`, `step_profile_id`, or both; the
grant is their union. A grantable tool is an inventory tool that both the
creating turn (its agent permissions and hard profile scope) and the target
agent may call (its permissions and its own tool selection, including disabled
and builtin-allowlist rules), or `write_deliverable` / `attach_artifact` when the creating
turn exposes them. An explicit entry outside that set, or a memory tool other
than search, fails the whole creation. A profile's tool rules select from the
same set, and memory tools other than search are dropped. The result is
resolved once into the immutable stable-ID allowlist; `step_profile_id` is kept
in the snapshot as provenance only, so later profile edits or deletion never
change an existing channel. Every granted tool is exposed directly to the
channel agent, which has no discovery tools. Filesystem tools are granted
whole: path limits belong in the objective, executor workspace, or Intaris
policy, not in the allowlist. `expires_at` must be timezone-aware, in the future, and
no more than 30 days away.

The two fixed controls and the grantable execution-contract tools are decided
by the channel grant alone, at exposure and at dispatch: a hard profile of
the target agent cannot remove the controls, and an ungranted
`write_deliverable` or `attach_artifact` call is rejected before its handler.

Documents a channel writes stay managed outputs (fenced from project readers,
Library sharing, explicit sends and other conversations) with one exception:
the managed final delivery of a Cognis app channel sends the channel's own
document to that binding's participant. The participant then receives it as a
shared document (the turn's own message beside it, and a person read grant like
Library sharing, which the owner can revoke); only that participant's grant
opens channel revisions, so a lineage grant the owner later gives anyone else
does not. The grant covers the lineage, so while it stays active the
participant can also open later revisions the channel writes before they are
delivered. External channels receive the deliverable's channel projection, as
for a regular channel turn. The owner cannot share a channel output with anyone
new until a regular chat publishes it.
