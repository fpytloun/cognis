# Deployment

## Unified companion inference

Intaris and Mnemory can use Cognis's OpenAI-compatible `/v1` endpoint instead of
separately configured upstream keys. The [Inference API guide](inference-api.md)
describes global admin routing, service JWT mounts, rotation, startup ordering,
metrics and embedding migration. The [local Compose stack](local-compose.md)
wires the endpoint and isolated credentials automatically. Use compatible
companion releases; older direct-provider installations remain supported.

Cognis is designed as a cloud-native controller with one or more executors. The controller can run in a stable server environment while executors run wherever tools, browsers, credentials, files, or network access should live.

## Deployment model

S3 tool-output retention uses a temporary disk-backed metadata inventory with
a 1 MiB SQLite page cache rather than retaining the whole bucket listing in
Python memory. Provide writable temporary storage (`TMPDIR`, or the system
default) with enough disk space for keys, timestamps, sizes and their index.
Do not use a memory-backed temporary volume when reducing container memory is
the goal. Incomplete inventories never initiate deletion; failed maintenance
is retried by the normal maintenance loop. Temporary files are removed on
normal completion, errors and cooperative cancellation. Abrupt process death
can leave scratch directories until the container's temporary storage is recycled.

For opt-in, bounded controller CPU and memory attribution, see the repository
guide `docs/development/controller-allocation-pressure.md`.
`COGNIS_RESOURCE_PROFILING` is disabled by default and independent of the
more expensive allocation-tracing flag `COGNIS_MEMORY_PROFILING`.

The controller owns:

- users, agents, projects, tasks, workflows, schedules, settings, and secrets metadata
- chat and task orchestration
- model routing and provider configuration
- Mnemory and Intaris integration
- the bundled web UI

Executors own runtime work:

- filesystem, shell, search, and LSP tools
- browser automation and persistent browser profiles
- MCP servers attached to the executor
- optional executor-routed LLM inference
- local workspace state and caches

For ephemeral jobs, a WebSocket executor can be mostly stateless. For browser profiles, local identity, code workspaces, and LSP caches, mount a persistent executor home directory.

## Database connections

Each PostgreSQL controller process lazily opens and retains up to 15 database
connections, with no temporary overflow. This preserves the previous maximum of
15 simultaneous connections, but no longer discards connections above five after
each burst. Reuse avoids repeated driver authentication that can block the
controller's event loop. Connection health checks, rollback on return, and
shutdown disposal remain enabled. SQLite continues to use `NullPool`.

Budget PostgreSQL capacity for every controller process, overlapping processes
during rollout, other database clients, and reserved administrative connections.
More connections can remain idle between bursts; the per-process maximum has
not increased. Compare `cognis_db_pool_connections_total` and
`cognis_db_pool_connections_closed_total` rates after warm-up with
`cognis_db_pool_checked_out`, event-loop lag, request latency, and workload.
Persistent reconnects or invalidations still require investigation.

## Trusted internal MCP OAuth destinations

OAuth HTTP requests reject private and link-local destinations by default.
An infrastructure administrator can permit an internal HTTPS origin through the
controller environment:

```bash
COGNIS_MCP_OAUTH_TRUSTED_DESTINATIONS='{"oauth-gateway.example.test:443":["10.73.5.19/32"]}'
```

The hostname and address above are fictional; configure your own exact origin
and permitted host address. Restart the controller after a change.
This policy is not an MCP server setting,
tool argument, or OAuth metadata field. It grants network access, not user access.

Keys must be exact lowercase DNS hostnames with explicit ports. Wildcards, URLs,
IP-literal keys, duplicate keys, and empty CIDR lists are invalid.
Values must be canonical RFC1918 IPv4 subnets of `/24` or narrower, or ULA IPv6
subnets of `/120` or narrower. Host routes (`/32` or `/128`) are preferred.
At most 64 origins and 16 CIDRs per origin are permitted.
Invalid configuration fails closed.

Every DNS result for a configured origin must belong to its permitted CIDRs.
A mixed answer that includes an unrelated private or public address is rejected.
The exception does not permit link-local, loopback, multicast, or public networks.
Unconfigured origins retain the default restrictions, including localhost
development support.

Discovery, registration, device authorization, token exchange, and refresh use
the same destination guard. Metadata redirects receive a fresh check per hop.
Credential-bearing requests do not follow redirects.
Each HTTP request connects to a checked numeric IP and retains the original
HTTP Host header, TLS SNI, and certificate hostname validation.
Connection pools are separate for each origin and destination.
OAuth HTTP clients do not use environment proxies or environment CA overrides.
Private certificate authorities must be present in the controller's default
certificate trust store.
This policy does not change executor MCP connections, issuer/resource checks,
or PKCE.

## Local development

The simplest local run uses `uvx`:

```bash
uvx cognis-controller
MNEMORY_JWT_PUBLIC_KEY=~/.cognis/keys/public.pem uvx mnemory
INTARIS_JWT_PUBLIC_KEY=~/.cognis/keys/public.pem uvx intaris
```

For development from a checkout:

```bash
uv pip install -e ".[dev]"
uv run cognis-controller serve
```

The published `cognis-controller` package is remote-WebSocket-only. If the
controller must run local in-process or subprocess tools, install the executor
package as well:

```bash
pip install "cognis-controller" "cognis-executor[full]"
```

There is no `local-executors` extra. The official controller image intentionally
contains no local executor runtime, so it must connect an external or sidecar
executor. Persisted local executor rows are shown as unavailable until that
package/process is installed and connected.

## Docker controller

Run the remote-only controller with a persistent data volume:

```bash
docker run -d \
  --name cognis \
  --add-host=host.docker.internal:host-gateway \
  -p 8080:8080 \
  -v cognis-data:/data \
  -e COGNIS_DATA_DIR=/data \
  -e COGNIS_MNEMORY_URL=http://host.docker.internal:8050 \
  -e COGNIS_INTARIS_URL=http://host.docker.internal:8060 \
  ghcr.io/fpytloun/cognis:latest
```

On Linux, `--add-host=host.docker.internal:host-gateway` lets the container reach services running on the Docker host.

## Local Compose deployment

For local personal use, demos, development, and implementation-test feedback
loops, Cognis also ships a single-instance Local Compose deployment:

```bash
cp .env.local.example .env.local
# Fill COGNIS_LOCAL_LLM_BASE_URL and COGNIS_LOCAL_LLM_API_KEY.
set -a
source .env.local
set +a
make local-compose-build
make local-compose-up
make local-compose-wait
make local-compose-seed
make local-compose-executor-up
```

This starts local Qdrant, published Mnemory/Intaris images, a Cognis controller
built from the checkout, and a WebSocket executor built from the checkout. The
seed step configures a single-user Cognis instance with an env-authenticated
OpenAI-compatible provider and a dummy local agent.

Local Compose uses local SQLite/data volumes and is intentionally not a
production high-availability topology. Use `make local-compose-reset` only when
you intend to destroy all local users, secrets, conversations, memory, Intaris
events, Qdrant vectors, and executor browser profiles.

See [Local Compose Deployment](local-compose.md) for the full environment
contract and executor options.

## WebSocket executors

Create a WebSocket executor in `Settings -> Executors`, generate a token, and run the executor image:

```bash
docker run -d \
  --name cognis-executor \
  -v cognis-executor-home:/home/cognis \
  -e COGNIS_CONTROLLER_URL=wss://cognis.example.com/api/executor/ws \
  -e COGNIS_EXECUTOR_TOKEN=eyJ... \
  ghcr.io/fpytloun/cognis-executor:latest
```

Use `wss://` for remote executors. Plain `ws://` is only appropriate for localhost or trusted local development networks.

## Stateless versus stateful executors

Use a stateless executor when:

- the work is ephemeral
- no browser login state is needed
- files can be fetched or generated per task
- the executor can be replaced at any time

Use a persistent executor home when:

- browser profiles should survive restarts
- code workspaces or generated files should persist
- LSP, package, or build caches matter
- a channel adapter needs local identity or helper service state

The published executor image uses `/home/cognis` as its persistent home.

## Reverse proxy and TLS

Put Cognis behind a reverse proxy for public deployments. The proxy should support:

- HTTPS for the web UI and REST API
- WebSocket upgrade for chat and executor connections
- request body limits appropriate for artifacts and uploads
- long-lived WebSocket timeouts

Set `COGNIS_TRUSTED_PROXY_CIDRS` to the comma-separated CIDRs of the immediate
reverse proxies. Cognis uses this setting for forwarded schemes, Secure cookies,
and WebSocket origin checks. Trusted proxies must replace untrusted
`X-Forwarded-Proto` values and sanitize all forwarded headers.

Remote executors should connect to `wss://<host>/api/executor/ws`.

### Native binary transfers

Upgraded executors transfer file bodies over ordinary streaming HTTP rather than
embedding base64 in WebSocket RPC. Executors must reach the controller's
advertised public URL at `/api/v1/transfers` and the authorized artifact download
URLs. No inbound executor port is needed. Upgrade both peers for large-file
support; older peers keep their existing compatibility transport.

Do not buffer entire upload requests at the reverse proxy or configure an
artifact-size ceiling on the transfer and artifact-upload routes. Allow streamed
responses and suitable inactivity timeouts. Parser, rendering, tool-execution,
disk-capacity, and provider limits remain independent constraints.

Multiple controllers must share artifact storage (S3 or a shared filesystem);
load-balancer affinity cannot make controller-local files shared. Use shared
signing material so authorized downloads remain valid across replicas.

Native S3 writes use multipart uploads. In addition to the existing object
read/write/delete permissions, allow multipart abort and
`s3:ListBucketMultipartUploads` for abandoned-upload cleanup. Configure a bucket
lifecycle rule to abort incomplete multipart uploads as a further safeguard.
These IAM and ingress changes are deployment work, not automatic consequences
of upgrading application code.

### Artifact compression

`COGNIS_ARTIFACT_COMPRESSION` (Helm: `artifacts.compression`) controls how new
artifact bytes are stored. It is `none` by default; `zstd` compresses new and
rewritten text-like objects (text, JSON, Markdown, Rich documents, XML, SVG,
CSV, YAML and similar) of at least 4 KiB when compression saves at least 20%.
Images, PDFs, audio, video, archives and recording uploads are always stored as
they are. Existing objects are not converted.

Compression is transparent. Downloads, signed and public URLs, range requests,
`artifact_read`, deliverable rendering, knowledgebase indexing and executor
transfers all receive the original bytes, decoded by the controller; recorded
sizes and hashes remain those of the original bytes. A compressed object is
stored beside its logical name as `{namespace}/{object_id}/{filename}~zst`, so a
plain copy of the bucket or directory (for example an rclone backup) restores
it as-is. Turning compression off affects new writes only; compressed objects
stay readable. The separate tool-output store (`COGNIS_TOOL_OUTPUT_*`) is not
compressed.

Readers look up the original name first and fall back to the `~zst` name, so
on S3 the controller credentials need `s3:ListBucket` on the artifact bucket:
without it S3 answers a missing key with `403 AccessDenied` instead of `404`,
and compressed objects cannot be reached. MinIO root or bucket-owner
credentials already have it. Each write also removes the other form of the
same file, which adds one delete request per write even with compression off.

Enable it in two steps:

1. Deploy a release that contains this option with `none` and wait until every
   controller replica runs it. Every replica of that release can read compressed
   objects.
2. Set `zstd` and restart the controllers. During a mixed rollout an older
   replica cannot read objects that a newer replica wrote compressed, so never
   enable it in the same rollout that introduces the release.

Watch `cognis_artifact_compression_writes_total{outcome}` and
`cognis_artifact_compression_bytes_total{kind="original"|"stored"}` to see the
effect. To roll back, set `none`. Do not downgrade the controller below this
release after enabling compression: older releases cannot read `~zst` objects.
If a downgrade is unavoidable, first decompress each `*~zst` object to its
name without the suffix (for example with `zstd -d`) and remove the `~zst`
copy.

## Kubernetes and high availability

The Helm chart at [`deploy/helm/cognis`](../../deploy/helm/cognis/) supports the
same image in simple, production single-replica, and HA configurations. HA uses
two or more controllers behind one public Service and Ingress; a headless
Service exists only for controller discovery.

HA requires PostgreSQL, S3-compatible artifact and tool-output storage, shared
external crypto/signing material, and a successful migration Job. Redis remains
optional and is configured only through `COGNIS_REDIS_URL`. It is recommended
for full realtime multi-controller UX and lower Intaris read amplification, but
is not part of readiness or correctness. The supported Redis-free profile shows
remote durable progress and recovers final canonical content from Intaris; the
Redis-enabled profile additionally relays volatile runtime detail and shares the
raw event cache. See [High availability](high-availability.md).

Canonical event-cache retention and compression are configurable independently
of the Redis URL. Defaults keep hot conversations warm for one sliding hour and
compress JSON values of at least 64 KiB before applying the 2 MiB stored-value
limit:

```text
COGNIS_EVENT_CACHE_TTL_SECONDS=3600
COGNIS_EVENT_CACHE_SLIDING_TTL=true
COGNIS_EVENT_CACHE_COMPRESSION_ENABLED=true
COGNIS_EVENT_CACHE_COMPRESSION_THRESHOLD_BYTES=65536
COGNIS_EVENT_CACHE_MAX_VALUE_BYTES=2097152
```

Compression uses a bounded versioned wire format and a hard 16 MiB
decompressed-value limit. Disabling Redis retains the configured local L1
policy; Redis and codec failures remain cache misses rather than readiness or
request failures.

### Chat attachment size

`COGNIS_ATTACHMENT_UPLOAD_MAX_SIZE_MB` (default `200`) is the largest file a
chat attachment upload accepts. Clients read it from
`GET /api/v1/artifacts/upload/limits` and reject larger files before uploading.
The controller rejects a request whose declared `Content-Length` is too large
before reading it. A streamed or under-declared body is cut off once it passes
the limit (plus 1 MiB for multipart framing), so at most that much reaches the
pod's temporary disk before the 413. Each file is one request, so a
proxy read timeout (Traefik defaults to 60 seconds) also limits how large a file
can be on a slow link.

### Trusted Mnemory evidence rollout

Trusted evidence is disabled by default. Enable it only after Cognis and
Mnemory contract versions are deployed together:

```text
COGNIS_TRUSTED_EVIDENCE_ENABLED=false
COGNIS_TRUSTED_EVIDENCE_OWNER_ALLOWLIST=
COGNIS_TRUSTED_EVIDENCE_MAX_ATTEMPTS=8
COGNIS_TRUSTED_EVIDENCE_MAX_AGE_SECONDS=3600
```

Evidence requires both `COGNIS_TRUSTED_EVIDENCE_ENABLED=true` and an effective
agent owner in `COGNIS_TRUSTED_EVIDENCE_OWNER_ALLOWLIST`. The allowlist is a
comma-separated list of owner email identifiers. Cognis trims and lowercases
each entry; an empty list selects nobody, and an empty entry between commas is
invalid. This list selects agent owners, not authenticated users. For example:

```text
# Initial rollout: no evidence markers, rows, or JWTs.
COGNIS_TRUSTED_EVIDENCE_ENABLED=false
COGNIS_TRUSTED_EVIDENCE_OWNER_ALLOWLIST=

# Canary one owner after both service contracts are deployed.
COGNIS_TRUSTED_EVIDENCE_ENABLED=true
COGNIS_TRUSTED_EVIDENCE_OWNER_ALLOWLIST=owner@example.com
```

The feature flag and owner allowlist control new evidence admission only.
Cognis stores each admission decision with the durable direct turn. The first
request for an idempotency key owns this decision.

A positive decision is also stored in the Intaris event marker and evidence
queue row. A queue worker uses this frozen decision after an authoritative
event reread. Its current feature flag and allowlist do not revoke the row.
Missing, malformed, negative, or unsupported admission data never creates
evidence.

Removing an owner stops new evidence admission for that owner. New-code workers
can still complete previously admitted rows. They reread the exact event and
make sure that the session, conversation, agent, user, owner, marker, and hashes
still match. A policy-fingerprint difference creates a warning and metric. It
does not change readiness or reject a valid admitted row.

Use two rolling updates for the first activation:

1. Deploy the rolling-safe Cognis binary to all replicas with evidence disabled.
2. Make sure that all old binaries are gone.
3. Add the optional allowlist Secret reference and enable one canary owner.
4. Roll the two controller replicas one at a time.
5. Make sure that one ready Service endpoint remains during the complete update.
6. Make sure that both replicas report no active policy mismatch after the update.

Do not mix an old binary with active evidence admission. An old worker does not
understand the frozen admission decision. For configuration rollback, disable
new admission with another rolling update. Keep the rolling-safe binary until
all admitted rows are terminal.

For Helm deployments, configure the optional Secret reference without putting
owner identifiers in values files:

```yaml
trustedEvidence:
  enabled: true
  ownerAllowlistSecret: cognis-policy
  ownerAllowlistSecretKey: trusted-evidence-owner-allowlist
  maxAttempts: 8
  maxAgeSeconds: 3600
```

The referenced Secret must contain one comma-separated owner allowlist value.
The empty default selects no owners.

The controller writes only a versioned marker to the durable user event. The
remember queue rereads the exact Intaris event, derives a fresh 60-second
evidence JWT, and sends it only to `/api/evidence/remember/v1`. Queue payloads
contain assertions and hashes, not message content or tokens.

The copied Mnemory golden contract fixture is from
`mnemory/tests/contract/fixtures/evidence_remember_v1.json` at server commit
`3dda2c0494783b7e9a36e15094460513b150b343`; its SHA-256 is
`5e734a5597c40c0b7116b98253525774ef55d283c2cf9412896977ad3be8e407`.

Retry is bounded by both maximum attempts and maximum age. Accepted, replayed,
recovered, skipped, rejected, conflict, abandoned, and unavailable outcomes
are terminal for evidence. Ordinary user and assistant memory rows run only
after evidence reaches a terminal state, including abandoned or unavailable.
Evidence dispatch lease expiry returns to pending; ordinary ambiguous remember
behavior is unchanged.

The lifecycle is append → marker → deterministic evidence row → exact reread →
fresh JWT dispatch → retained terminal ledger → dependent ordinary rows. The
agent loop coordinates this sequence; marker, hash, reconstruction, and queue
policy live in focused core modules.

Roll out Mnemory first. Then roll out the rolling-safe Cognis binary with the
flag disabled. Enable the canary only after all Cognis replicas use this binary.

### External rolling-update watchdog

Internal image promotion discovers the currently present
`cognis/executor-<name>.yml` manifests in the GitOps repository. Each must contain
exactly one Cognis executor image and define the corresponding
`cognis-executor-<name>` StatefulSet. Controller and migration manifests remain
required. A not-yet-created executor manifest is not required by promotion.
CI checks every discovered executor image and its desired/ready replica count;
the expected executor pod total is their sum, not a fixed number of executors.
Promotion can change a subset when other manifests already have the target tag.

Run the watchdog on an independent management host with the approved cluster
access. Do not run it in a Cognis controller pod. Start it before the Argo sync
that changes the controller configuration:

```bash
python3 scripts/watch_statefulset_rollout.py \
  --namespace "$NAMESPACE" \
  --statefulset "$STATEFULSET" \
  --service "$SERVICE" \
  --health-url "$HEALTH_URL" \
  --target-image "$TARGET_IMAGE" \
  --application "$ARGO_APPLICATION" \
  --rollback-revision "$ROLLBACK_REVISION"
```

Set each variable from the approved deployment revision. Set
`ROLLBACK_REVISION` to the immutable previous healthy Git revision. The
watchdog passes these values as separate `kubectl` arguments.

The watchdog rolls back after three consecutive unsafe samples. Unsafe samples
include more than one unavailable controller, no ready Service endpoint, HTTP
503, another non-success status, and read failures. It also rolls back on
timeout. After rollback, make sure that one endpoint stayed ready and both
controller replicas are ready.

The HA chart uses two replicas, a StatefulSet rolling update, and a PDB with
`minAvailable: 1`. The StatefulSet controller replaces one ordinal at a time.
The external watchdog verifies availability during the update because the PDB
does not control normal StatefulSet replacement order.

## Multi-user hardening

For shared deployments, prefer WebSocket executors and disable local executor modes:

```text
executors.allow_in_process=false
executors.allow_subprocess=false
```

This keeps tool execution outside the controller process and makes executor trust boundaries easier to reason about.

## Backups

Back up:

- `COGNIS_DATA_DIR`, including JWT keys, secrets key, SQLite database, and artifacts
- PostgreSQL database if using PostgreSQL instead of SQLite
- Knowledgebase vector storage, such as the configured Qdrant collection, if
  the optional Knowledgebase feature is enabled
- Mnemory storage and vector data
- Intaris database and event store
- persistent executor homes if browser profiles or workspaces matter

The secrets encryption key is required to decrypt stored secrets. Losing it makes encrypted secrets unrecoverable.

## Upgrades

Simple mode runs schema bootstrap on startup. Production can instead run
`cognis-controller db upgrade` before starting with
`COGNIS_SCHEMA_MODE=validate`. HA requires that migration/validation split.

Revision `110_conversation_lineage` is additive. It backfills only canonical
top-level fork/task provenance and adds owner-scoped lookup indexes. Apply it
before controllers aggregate transitive Work evidence.

Before upgrading production:

- back up Cognis, Mnemory, and Intaris data
- review release notes for schema or executor changes
- restart executors after controller upgrades when tool schemas or browser settings changed

### Preparing for 0.18.0

Review the upcoming notes in **Docs → What's new** before upgrading. Changes
since 0.17.1 include project collaboration and knowledgebase grants, document
revisions and access, notification inbox, inference routes, and persistent hooks.
Production/HA deployments must migrate and validate the database before admitting
work to the upgraded fleet. Backups must include artifact storage as well as
database state.

Upgrade Intaris alongside Cognis for the [planning-intent policy](chat-modes.md):
plan mode is not itself a strict read-only sandbox. Keep explicit read-only
restrictions where required. Upgrade executors for the current skill asset and
background-shell contracts. Follow the [hook rollout constraints](agent-hooks.md)
before mixing controller versions or attempting a downgrade. A Helm rollback
alone does not undo schema changes or reconcile active hook work.

Helm rollback does not reverse a completed database migration. Use
expand-contract migrations so old and new controllers can overlap safely.

## Systemd

Systemd unit templates for the controller and executors live in [`deploy/systemd/`](../../deploy/systemd/). Use these when you want long-running services without Docker.
