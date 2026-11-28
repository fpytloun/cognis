# Messaging channels

Channels include an agent's main Cognis app chat and external messaging platforms
such as Slack, Discord, Telegram, and Signal.

Each primary agent has a built-in **Cognis app** channel for its owner. It is
always enabled, needs no adapter or credentials, and cannot be added, duplicated,
deleted, stopped, or reassigned. **Messaging channels** groups accounts by platform;
choose **Edit** to open an account's settings in a modal. The app editor only
exposes the agent's preferred-channel setting, not external-adapter controls.
It resolves to the agent's main app chat, not a recently active topic.
The separate in-app notification inbox receives direct task outcomes.
One-shot app messages appear in the recipient's chat list.

## Contacting another Cognis user

The built-in app account also lets agents contact other active Cognis users,
using the same channel tools as external platforms. No adapter or additional
credentials are needed.

Use `search_channel_targets` with the recipient's exact email and the sender
agent's app account. This returns an opaque target reference without exposing
a browsable user directory. `send_channel_message` also accepts an explicit recipient
with `channel_type: "web"` and `address_kind: "cognis_user_email"`.

Prefer `agent_conversation_create_channel` when a reply is required or useful.
Cognis acts as the recipient's chat client:

- The exchange appears in the normal dashboard and chat list, including when
  the agent is not shared. Contact-only avatars have a channel indicator.
- The existing managed conversation remains sender-owned. Its objective,
  tool allowlist, expiry, lifecycle, and reach-back tools work as on external
  channels. Sharing the agent does not switch the execution owner.
- The recipient sees only delivered messages and their replies, not the
  sender's private session, tool calls, reasoning, or controller messages.
- Receiving a contact does not share the agent, start recipient-side
  execution, or permit unrelated conversations with an unshared agent.
- The recipient can end the exchange or block further app contact from the
  sender. Ending a contact does not delete its delivered messages.
- Reading the exchange keeps its chat and contact-only agent discoverable.
  The recipient uses the normal chat header, message bubbles, and composer;
  execution settings, work panels, attachment uploads, and commands are not offered
  where the return route does not support them.
- The initial recipient title is the supplied conversation title, never the
  private objective. The recipient can rename their own display conversation
  without changing the sender's workspace title.

The sender's dashboard, conversation list, and header identify the channel
and participant. Its history distinguishes assistant messages, named remote
participant messages, and **Private instruction · Not shared** messages.
Participant avatars use the available identity; no profile image is invented.
Owner execution controls are **Send instructions** and **Terminate conversation**,
also enforced by the managed-conversation API. Instructions can be sent when
idle or answering a controller wait. Termination fences the return route before
cancelling the turn and preserves both parties' visible history. An in-flight
delivery must settle before termination can complete; uncertain delivery is not
automatically retried.

Upgrading repairs recipient titles generated from private objectives by the
earlier app-contact implementation. Other recipient renames are preserved.

Use `send_channel_message` for a one-shot message with no managed return route.
If the recipient owns or directly shares the agent, the message is appended
to their main app chat without starting an agent turn. Otherwise it appears as
an unread contact conversation in the chat list, with the sender agent's avatar
and no reply option. This does not grant access to the sender's agent or workspace.
The delivery result and channel readback report `destination_mode` as
`main_chat` or `contact_chat` after publication (`unpublished` while not yet
published; older notification-only deliveries retain `inbox`).

Delivered messages use the normal message and attachment components, including
inline images, the image lightbox, file cards, and file previews. Recipients can
read the exact published attachments without sharing the agent. Receipt-only
access does not expose other file revisions, private document comments, editing,
favorites, or public-link creation. Normal chats keep their existing document
controls.

Contact history remains a projection of published deliveries and participant
replies, not the sender's execution transcript. Existing contact and legacy inbox
links retain their IDs; opening them does not create an execution session or
grant access to private sender messages.

A new one-shot send is refused while the same account/chat/thread route has
an attached managed conversation, on both the app channel and external channels.
Continue through the managed conversation instead; do not close or recover an
uncertain route merely to resend. Reusing an already accepted one-shot's
idempotency key only checks that delivery and does not submit another message.

The preferred channel is the agent's general messaging default, including task
outcomes, rather than a task-only preference. When an agent has no external
accounts, Cognis automatically selects its app channel. Existing external-channel
preferences are preserved. Deployed API clients continue to use the legacy field
name `preferred_for_task_delivery` for this single agent-level preference.

![Channel pairing and verified sender flow](../assets/images/cognis-channel-pairing-flow.svg)

## What a channel account does

A channel account binds:

- one platform connection
- one Cognis agent
- one adapter placement mode
- the credentials and settings needed for that platform

This lets a user talk to a Cognis agent through an external service while keeping the same conversation, session, and safety model.

## Current support notes

Channel support in Cognis is real, but not every adapter is documented to the same depth yet.

| Adapter group | Current documentation level |
|---|---|
| Signal | Most complete coverage in this guide, including executor-hosted direct mode |
| iMessage via BlueBubbles | Setup guidance included in this guide |
| Slack, Discord, Telegram, WhatsApp, Matrix, IRC, Google Chat | Adapter support and setup forms are present in the product, but operator guidance is lighter and should be validated in your environment before broad rollout |

For a first external integration, start with Signal or BlueBubbles if those fit your deployment.

## Model-stream recovery

Recoverable model-stream failures first use retries within the current turn.
After those retries, Cognis can continue from saved state in up to three successor turns.
Other automatic continuation reasons share this limit.
Long provider retry delays keep their durable delayed-retry behavior.

The scheduler delivers committed pending text from the logical request when it ends, including when the continuation limit is exhausted.
Intaris owns the text and source references.
The channel outbox owns terminal delivery and external-send reconciliation.
Physical predecessor completion does not deliver a terminal response.

Immediate partial sends record source ranges before the external send.
Sent or uncertain ranges are not automatically replayed.
If a source-reference append fails, Cognis blocks that send rather than guessing.
New turns require a tracking marker on every execution attempt.

Legacy predecessor turns without source tracking cannot distinguish delivered text from pending text.
Cognis excludes their text from crash reconstruction.
Legacy non-durable observers preserve only locally known pending text.
These safeguards do not guarantee exactly-once external delivery.

## Creating a channel account

Open `Channels` and start in the `Accounts` view. The page is organized around three workflows:

- `Accounts` for platform setup and lifecycle management
- `Pairing inbox` for pending remote-sender approvals
- `Verified senders` for manual trust overrides

When you add or edit an account, Cognis shows:

- a short platform description
- manual setup guidance
- credential fields
- adapter settings
- whether a public webhook URL is required

After the account is saved, Cognis uses the configured adapter to receive and send messages for that platform.

You can also mark one channel account per agent as the preferred task delivery channel. Task-board and API-created tasks that are not tied to an existing chat use this preferred channel by default; Cognis delivers to the account's default conversation when set, otherwise to that account's latest active channel conversation.

The platform-specific setup steps stay next to the editor so you can finish vendor-side configuration while filling in the Cognis settings.

## Controller vs executor placement

Each channel account can run on:

- `Controller` for webhook-based or cloud-hosted integrations
- `Executor` for adapters that need user-local services or network reachability

Use executor placement when the integration depends on something that should stay near the user, such as a local helper service.

## Pairing and trust

Channel accounts can require sender verification before unknown remote users are allowed to interact with an agent.

This pairing flow helps prevent an unverified external sender from immediately gaining access to a user-owned agent. The UI stores verified mappings between external contacts and Cognis users.

In practice, the pairing inbox becomes the operational view for pending verifications, while verified senders is the advanced list of remote contacts that have already been trusted.

## Platform-specific setup

Different adapters have different requirements. Examples include:

- bot tokens
- webhook verification secrets
- service account credentials
- local API URLs for helper services

The `Channels` page includes platform-specific manual setup steps next to the form so operators can complete the vendor-side configuration without leaving the app flow.

## Signal: end-to-end setup

Signal supports two transport modes:

- `rest_api` — Cognis talks to an already running `signal-cli-rest-api`
- `direct_jsonrpc` — Cognis starts `signal-cli` directly on the executor

Both modes require the Signal account to be linked or registered outside the Cognis UI first.

### Choose the right mode

Use `REST API` when:

- you already run `signal-cli-rest-api`
- you want a simpler, externally managed setup
- you may run the adapter on either the controller or an executor

Use `direct JSON-RPC` when:

- you want Cognis to manage the `signal-cli` process for you
- the Signal state should stay on the same machine as the executor
- you want executor-hosted Signal with typing, read receipts, profile sync, and attachments enabled by default

### Common prerequisites

Before creating the channel account in Cognis:

1. Install and prepare Signal on the target machine.
2. Link or register the Signal account with `signal-cli`.
3. Confirm you can send or receive messages with that account outside Cognis.
4. Decide whether Cognis should use `REST API` or `direct JSON-RPC`.

Important:

- Cognis does not yet provide Signal onboarding in the UI.
- The Signal account state stays on the machine that runs `signal-cli`.
- If you move a direct-mode account to another executor, you must migrate the `signal-cli` state directory yourself.

### REST API mode

REST mode uses an external [signal-cli-rest-api](https://github.com/bbernhard/signal-cli-rest-api) service.

#### 1. Prepare Signal

On the machine that will host Signal:

1. Install `signal-cli` and `signal-cli-rest-api`.
2. Link or register the Signal account.
3. Start the REST API service and make sure it can access the prepared `signal-cli` account state.
4. Verify the REST API is reachable, for example by checking its `about` endpoint.

#### 2. Create the Cognis account

In `Channels -> Accounts -> New account`:

1. Choose `Signal`.
2. Select the target agent.
3. Set `Transport` to `rest_api`.
4. Choose `Controller` or `Executor` placement.
5. If using executor placement, optionally choose a specific executor.
6. Fill in the non-secret connection fields:
   - `signal-cli REST API URL`
   - `Phone number` in E.164 format
7. Save the account.

#### 3. Start and verify

1. Start the account from the `Channels` page.
2. Send a test message to the Signal number.
3. Confirm the account reaches `connected` state and the agent replies.

### Direct JSON-RPC mode

Direct mode runs `signal-cli` as a managed subprocess on the executor using JSON-RPC over stdio.

#### 1. Prepare the executor machine

On the machine that runs the Cognis executor:

1. Install `signal-cli`.
2. Link or register the Signal account with `signal-cli` on that same machine.
3. Confirm the linked account works from the command line.
4. Keep the Signal state on that machine; direct mode expects local access to it.

#### 2. Configure the executor in Cognis

In `Settings -> Executors`, edit the target executor and set Signal support in the executor config.

Example config fragment:

```json
{
  "signal": {
    "direct_enabled": true,
    "command": "signal-cli"
  }
}
```

Notes:

- `direct_enabled` must be `true` or Cognis will reject direct-mode Signal accounts.
- `command` is optional. Use it when `signal-cli` is not on the default `PATH`.
- The command is executor-scoped and user-scoped through the executor config. It is not stored on individual channel accounts.
- You can configure these values directly in `Settings -> Executors -> Signal Direct Mode`; manual JSON editing is not required.

#### 3. Create the Cognis account

In `Channels -> Accounts -> New account`:

1. Choose `Signal`.
2. Select the target agent.
3. Set `Transport` to `direct_jsonrpc`.
4. Set `Adapter placement` to `Executor`.
5. Choose an explicit `executor_id`.
6. Fill in the Signal `Phone number` credential.
7. Save the account.

Cognis validates all of the following before saving:

- direct mode must use executor placement
- an explicit executor must be selected
- the executor must belong to the same user
- the executor config must enable direct Signal support

#### 4. Start and verify

1. Start the account from the `Channels` page.
2. Cognis asks the executor to spawn `signal-cli ... jsonRpc` for that account.
3. Verify the account reaches `connected` state.
4. Send a test Signal message and confirm the agent replies.

Background follow-ups now use the same channel binding as the original
conversation. That means wait=false delegation results, task completions,
and similar system-initiated follow-up turns are delivered back to the
same Signal chat instead of only appearing in the web UI.

If the channel adapter is temporarily unavailable, Cognis keeps a
metadata-only delivery record and retries later. When it cannot safely
reconstruct the full assistant reply after a restart, it falls back to a
generic recovery message that points the user back to the conversation.

Channel accounts also expose an `Assistant delivery mode` setting:

- `final` sends one consolidated assistant reply when the turn completes
- `immediate` queues committed assistant messages at tool-call boundaries for delivery while the turn is running, then sends any remaining tail on completion. It does not stream individual tokens or wait for transport acknowledgements before tools can run. Progress uses the durable channel outbox, so it also works when different controllers execute the turn and own the channel adapter. Retries do not include queued progress again in the final reply.

#### Default behavior in direct mode

Direct mode enables these features by default when supported by the installed `signal-cli` version:

- typing indicators
- read receipts
- agent profile sync
- inbound attachment download

If the local `signal-cli` does not support one of these operations, Cognis degrades that feature gracefully without breaking normal send/receive.

#### Operational notes for direct mode

- The adapter uses the normal reconnection loop with exponential backoff.
- If the managed `signal-cli` subprocess exits unexpectedly, the adapter will retry through that reconnect path.
- Direct mode does not currently provide UI-driven account linking or registration.
- Executor migration is manual because the Signal state is still local to the executor machine.

## iMessage via BlueBubbles

iMessage is supported through the [BlueBubbles](https://bluebubbles.app) server, which runs on macOS and bridges iMessage to external clients via REST API and webhooks.

### Prerequisites

1. A macOS machine (physical or VM) with an Apple ID signed into Messages.
2. BlueBubbles server installed and running on that Mac.
3. The BlueBubbles web API enabled with an API password set.
4. The BlueBubbles server reachable from Cognis (via Ngrok, Cloudflare tunnel, LAN, or similar).

### Setup

1. In `Channels -> Accounts -> New account`, choose `iMessage (BlueBubbles)`.
2. Select the target agent.
3. Fill in credentials:
   - `BlueBubbles server URL` — the URL where BlueBubbles is reachable (e.g., `http://192.168.1.100:1234` or `https://your-bb.ngrok.io`)
   - `API password` — the password configured in BlueBubbles server settings
4. Save the account. Cognis uses the API password as the webhook authentication secret and displays the webhook URL.
5. In BlueBubbles server settings, go to `Webhooks` and add a new webhook pointing to the Cognis webhook URL.
6. BlueBubbles will include the API password in webhook requests automatically. Cognis verifies it on every inbound webhook.
7. Start the account from the Channels page.

### Features

- Send and receive iMessages (DM and group)
- Typing indicators (enabled by default)
- Read receipts (enabled by default)
- Inbound attachment download
- Webhook-based inbound with duplicate message filtering

### Limitations

- Requires a macOS machine running BlueBubbles server.
- Advanced iMessage actions (tapbacks, edit, unsend, group management) are not yet supported.
- BlueBubbles must be reachable from the Cognis controller for webhook delivery.

## Operational notes

- One bot or channel identity should map to one agent unless the platform explicitly supports a different pattern.
- Webhook-based platforms need a reachable public URL.
- Executor-hosted adapters depend on the selected executor being connected and healthy.
