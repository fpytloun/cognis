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

## Network access of the production images

The published images start, register and run without downloading anything.
Everything they need at runtime is built into the image. Every build checks this
without network access (`docker/check-offline-startup.py`). It starts the
controller application, including database bootstrap, and lets the executor
register with a local stand-in controller. The build fails if Python code in
the process resolves or connects to a remote host, or if any process sends a
request through the standard proxy variables, which the check points at a local
proxy that logs and refuses it. A program that ignores proxy variables is not
detected, but its download fails because the build has no network.

### Controller image

The controller contacts only the services you configure: its database, Redis,
Mnemory, Intaris, Qdrant, S3, LLM and embedding providers, MCP servers and
channels. Apart from those, it makes outbound requests only for features whose
purpose is to fetch something, and only when someone uses them:

- `web_search` and `web_fetch`;
- skill import from a URL;
- the Hugging Face model search for local model downloads;
- the result URL an image-generation provider returns;
- Rich map tiles: the tile server in `COGNIS_MAP_TILE_URL`. An empty value
  disables tiles. See the Rich map tiles section below.

The image bundles the web UI, the in-app docs and their media, the tiktoken
encodings, the LiteLLM model cost map, the DuckDB SQLite extension, fonts and
the Chromium that renders Mermaid diagrams. Dependencies that would otherwise
download data are switched off with their own settings. You can override them
with ordinary environment variables:

| Variable | Image default | Effect |
|---|---|---|
| `LITELLM_LOCAL_MODEL_COST_MAP` | `True` | LiteLLM uses its bundled model cost map. `False` fetches the current map from GitHub at startup. |
| `HF_HUB_OFFLINE` | `1` | Hugging Face libraries never contact the Hub. `0` allows it. |
| `TIKTOKEN_CACHE_DIR`, `CUSTOM_TIKTOKEN_CACHE_DIR` | the encodings bundled with LiteLLM | Where tiktoken reads encodings. Encodings missing from this directory fail instead of downloading. |
| `COGNIS_MAP_TILE_URL` | OpenStreetMap | Tile server for Rich maps; an empty value disables tiles. |
| `COGNIS_BUNDLE_DOCS_MEDIA` | `1` (build time) | Bundles the screenshots and diagrams of the in-app docs. `0` leaves them out of a UI build; the docs then show alt text and never load images from another host. |

`cognis-controller` applies the first three defaults itself, so a controller
installed with `pip` or `uv`, or run from a checkout, does not download them
either. Development installs still download packages, and building the image or
the UI downloads its dependencies.

### Executor images

Starting the executor and registering it with the controller does not download
anything in any image variant. Executors install what their configuration asks
for: language servers, OfficeCLI, browsers, MCP server packages and Python
dependencies of skills and programs. Each of these downloads has a setting.
Set it before the executor registers, in the container environment or in
**Settings → Executors**. When a download is off, the feature that needs it
fails with an error that says so; nothing falls back to downloading.

| Download | Setting | minimal | general | development | When off |
|---|---|---|---|---|---|
| Language servers (npm packages, release binaries) | `COGNIS_LSP_AUTO_INSTALL`, executor setting `lsp_auto_install` | off | off | on (servers preinstalled) | A server that is not installed does not start; diagnostics and `lsp` report it unavailable. |
| OfficeCLI binary | `COGNIS_OFFICECLI_AUTO_INSTALL`, executor setting `officecli.auto_install` | off | on (binary preinstalled) | on (binary preinstalled) | Office tools stay unavailable with "auto-install disabled". |
| OfficeCLI self-update | `OFFICECLI_SKIP_UPDATE` | not set | `1` | `1` | Cognis always skips the update check for its own OfficeCLI calls. The image default also covers `officecli` run from `bash`; `0` re-enables it there. |
| Browser binaries | executor setting `browser.auto_install` | off | off (Chrome preinstalled) | off (Chrome preinstalled) | The `chrome` channel never installs. A missing browser fails at launch. |
| MCP server packages started with `npx` or `uvx` | `npm_config_offline=true` or `UV_OFFLINE=1` in the server's `env` setting | not set (`uvx` only) | not set | not set | A package that is not cached fails to start; the server is left out and the executor is marked degraded. |
| Python dependencies of skills and programs (PEP 723) | `UV_OFFLINE=1` | not set | not set | not set | `skill_load` reports the failed preparation; a program fails with `program_environment_unavailable`. Scripts without dependencies and packages already in the uv cache still work. |

Stdio MCP servers do not inherit the executor's environment. They get only
`HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM`, `USER` and the variables in the
server's own `env` setting, so put the offline switch there. Setting it on the
executor container has no effect on MCP servers.

While a browser session is open, Chrome itself contacts Google services
(component updates, Safe Browsing, account checks). Patchright keeps this
behaviour because a browser without it looks automated. To stop it, add
Chrome's own switches to the executor setting `browser.extra_args`, for example
`--disable-background-networking` and `--disable-component-update`.

An executor installed with `pip` or `uv` outside the image does not set
`LITELLM_LOCAL_MODEL_COST_MAP`, so LiteLLM fetches its cost map when the
executor starts unless you set it. Where `uv` is not on `PATH`, skill and
program environments are built with `pip`, which has no offline mode:
`PIP_NO_INDEX=1` stops index lookups but not requirements that point to a URL.

## Rich map tiles

`COGNIS_MAP_TILE_URL` configures the controller's server-side raster tile URL
template. It defaults to `https://tile.openstreetmap.org/{z}/{x}/{y}.png`;
set it to an empty string to disable tiles. Restart the controller after changing
it. Each replica caches tiles in memory (up to 32 MiB) and makes at most two
upstream requests at once. The configured provider sees requested tile
coordinates and the controller's identifying User-Agent, not reader headers.
Operators using OpenStreetMap must comply with its tile usage policy.

## Knowledgebase vector storage

Knowledgebases are optional. They need `COGNIS_KNOWLEDGEBASE_VECTOR_BACKEND=qdrant`
and an `embedding` model route, and store their vectors in one of two ways:

- **Qdrant server** (default): set `COGNIS_KNOWLEDGEBASE_QDRANT_URL` and, if the
  server requires it, `COGNIS_KNOWLEDGEBASE_QDRANT_API_KEY`. Use this for
  Docker, Kubernetes, HA and any deployment with more than one controller
  process.
- **Embedded**: set `COGNIS_KNOWLEDGEBASE_QDRANT_PATH` to a directory, for
  example `$COGNIS_DATA_DIR/knowledgebase-qdrant`. The controller then runs
  qdrant-client's local mode and no Qdrant server is needed. Search is the same
  hybrid retrieval (dense plus sparse vectors fused with Reciprocal Rank
  Fusion, with the same payload filters). When the path is set, the URL and API
  key are ignored.

Embedded mode is meant for a single-machine install, such as the native
`uv` and Homebrew installs. Its limits:

- One controller process owns the directory, through an exclusive file lock.
  A second process on the same directory, such as another replica on a shared
  volume or a multi-worker server, makes the controller refuse to start with an
  error that names the path. The lock cannot detect replicas that each have
  their own disk; they would silently index into separate stores, so never run
  several replicas with this setting.
- It is not high availability. HA and multi-replica deployments need a Qdrant
  server.
- The store is loaded into memory when the controller starts, and search
  compares against every stored chunk. qdrant-client advises against it above
  about 20,000 chunks; use a server for larger knowledgebases.
- The directory is the only copy of the derived vectors. Back it up with the
  data directory, or reindex the knowledgebase if it is lost.

Switching between server and embedded mode does not move vectors. Reindex the
knowledgebases after a switch.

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
  ghcr.io/cognisrun/cognis:latest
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
  ghcr.io/cognisrun/cognis-executor:latest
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
artifact bytes are stored. It is `none` by default; `zstd` tries to compress
every new or rewritten object of at least 4 KiB that is not compressed already
and keeps the compressed form only when it saves at least 20%. That covers text,
JSON, Rich documents, databases (DuckDB, SQLite), tar archives, PDFs, WAV, BMP
and other binary data, including objects stored as `application/octet-stream`.
Formats that carry their own compression are stored as they are: images other
than BMP, TIFF, SVG and icons, audio other than WAV and AIFF, video, WOFF fonts,
zip, gzip, bzip2, xz, zstd, 7z, rar and brotli archives, office documents
(OOXML, ODF, iWork), Java and Android packages and Apple disk images. Content
whose first bytes identify such a format (for example a zip or gzip file stored
as `application/octet-stream`) is stored raw too, without spending CPU on it.
Recording uploads are always raw. Streamed writes choose the form from their
first 64 KiB. Existing objects are converted only by the backfill below.

Compression is transparent. Downloads, signed and public URLs, range requests,
`artifact_read`, deliverable rendering, knowledgebase indexing and executor
transfers all receive the original bytes, decoded by the controller; recorded
sizes and hashes remain those of the original bytes. A compressed object is
stored beside its logical name as `{namespace}/{object_id}/{filename}~zst`, so a
plain copy of the bucket or directory (for example an rclone backup) restores
it as-is. Turning compression off affects new writes only; compressed objects
stay readable. Full tool outputs are artifacts too (namespace `tool-outputs`)
and follow the same setting.

The `COGNIS_TOOL_OUTPUT_BACKEND`, `COGNIS_TOOL_OUTPUT_S3_*` and
`COGNIS_TOOL_OUTPUT_MAX_SIZE_MB` settings are deprecated. Tool outputs are saved
once, as temporary artifacts whose anchors are stored in the database, and
expire after `COGNIS_TOOL_OUTPUT_TTL_HOURS` (default 168). The old settings now
point only at the read-only legacy store with outputs saved by earlier releases,
which their maintenance empties within that TTL. Once no `*.txt` or
`*.anchors.json` objects remain directly under its `tool-outputs/` prefix, a
dedicated legacy bucket (default `cognis-tool-outputs`) or
`{COGNIS_DATA_DIR}/tool-outputs` directory can be deleted. Never delete a bucket
the artifact store also uses, and keep the settings until a release removes
them. Upgrade all controller replicas together: an old replica cannot read
outputs saved by a new one.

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

#### Compressing existing objects

Objects written before compression was enabled, or before this policy covered
binary data, stay raw until an operator runs the backfill. It reads candidates
from the `artifacts` and `deliverables` tables (live artifacts and
non-superseded deliverables; recordings and staged uploads that are not attached
yet are skipped), largest first, and needs `COGNIS_ARTIFACT_COMPRESSION=zstd`.
On S3, an object whose compressed form exceeds 5 GiB is left raw (`too_large`).
Run it inside a controller pod so it uses the same database and storage
settings:

```bash
# Report candidates, how many are still stored raw, and estimated savings.
kubectl exec -n <namespace> <controller-pod> -- cognis-controller artifacts compress-backfill --dry-run
# Compress, optionally limited.
kubectl exec -n <namespace> <controller-pod> -- cognis-controller artifacts compress-backfill \
  --min-size 1048576 --limit 500
```

Options: `--min-size` (bytes, default 4096), `--namespace` and `--purpose`
(repeatable; `--purpose deliverable` selects deliverable payloads), `--limit`
(largest N candidates), `--min-age-minutes` (default and minimum 60; skips
records updated more recently, because a record can be committed before its
bytes finish uploading) and, for the dry run, `--sample` (how many raw objects spread
over all sizes are compressed in memory for the estimate, default 20). The
command prints one line per object and totals at the end; it exits with 1 if
any object failed.

Each object is converted one at a time in a separate process, not on the
controller event loop, and uses the pod's CPU and temporary disk for the
compressed copy. The backfill creates the `~zst` form beside the raw one (it
never replaces an existing `~zst` object), decodes the stored copy and compares
its SHA-256 with the raw bytes, and only then deletes the raw form, provided it
has not changed meanwhile. If the raw form was rewritten during the conversion,
the backfill withdraws its own copy and reports `changed`; a different `~zst`
form that already exists is left alone (`conflict`); if the record was deleted
meanwhile, its copy is removed too (`deleted`). Readers find a valid form at
every step, so the command can be interrupted at any time and rerun: converted
objects report `already_encoded` and leftovers of an interrupted run are
completed. The backfill relies on stored files never being rewritten under the
same name once a record references them, which holds for artifacts and
deliverables (revisions and migrations use new names). If the process is killed
in the moment between publishing a copy and noticing that its record was just
deleted, that copy remains as an orphan object; no live data is lost. Recorded
sizes and hashes do not change. On S3 the backfill needs
conditional writes (`If-None-Match`), which AWS S3 and MinIO since late 2024
support. S3 presigned URLs issued for a raw object before its conversion stop
working; Cognis-signed URLs are unaffected.

### Storage inventory

Once per UTC day one controller (holding the `maintenance:storage-inventory`
lease; the others check every 15 minutes whether today's run is done) lists
the whole artifact bucket or directory and compares it with the database:

- It records each live artifact's and deliverable's stored bytes (all stored
  forms of its data files; metadata sidecars and render caches excluded) where
  they are not known yet or have changed, for example after
  `compress-backfill`. Content written since this release records its stored
  bytes at write time; streamed uploads are measured by the inventory.
- It writes the day's `storage_usage_daily` snapshot per instance, owner and
  project, which the Library's Analysis tab uses for the compression ratio
  coverage and **Stored over time**. A rerun on the same day replaces it.
- It reports, without deleting anything, **orphaned objects** (under a prefix
  that no artifact, deliverable, avatar, feedback payload, skill asset or
  deliverable preview owns) and **missing objects** (live records whose data
  file is absent; an earlier measurement of such a record is cleared). Objects
  and records younger than one hour are never reported, because an upload may
  write its bytes before or after its record.

The bucket must hold only Cognis artifacts, and the credentials need
`s3:ListBucket`. Listing runs in a worker thread and no database session stays
open while it runs. To run the inventory right away, for example after an
upgrade, run it inside a controller pod:

```bash
kubectl exec -n <namespace> <controller-pod> -- cognis-controller artifacts inventory
```

It prints the listed objects and bytes, how many rows it measured, and the
orphaned and missing objects per namespace. Only one inventory runs at a time
(lease `maintenance:storage-inventory:run`); while a controller's run is in
progress the command exits with status 1 and asks you to try again. Prometheus metrics are set by the
controller replica that ran the inventory:
`cognis_storage_stored_bytes{namespace,category}` (`head`, `older`,
`temporary`, `other`, `orphan`; namespaces nothing owns are labelled
`unknown`), `cognis_storage_orphan_bytes` and
`cognis_storage_inventory_completed_timestamp_seconds`. A replica keeps its
values after another replica takes over, so read the values of the replica with
the newest completion timestamp, and alert when the newest completion is older
than 48 hours. A run started with the CLI writes snapshots but sets no
controller metrics; they appear with the next day's run.

### Content Trash and the reference index

One controller (lease `maintenance:content-lifecycle`, every 5 minutes) purges
Trash entries whose period (`content.trash_retention_days`) has ended: it checks
again that nothing uses the content, turns the rows into tombstones, deletes
their outgoing references and dependent metadata, and leaves the bytes to the
artifact maintenance pass (lease `maintenance:artifacts`), which deletes each
tombstone's object prefix and then its row. Restored and purged entries are
listed for 90 days. Trashed content keeps its bytes, so the storage inventory
counts its objects as `other`, never as orphaned. The same pass tombstones step
drafts that a later write replaced (status `superseded`) once nothing uses them;
they keep their payload until then. Drafts replaced before this release already
lost their payload and are released on the first pass unless something uses
them.

Upload expiry (artifact maintenance) runs the same in-use check: an expired
temporary upload that a document, schedule, comment, workflow or job uses
becomes an attachment instead of being deleted. Expiry waits while any document
revision is not indexed yet. Controllers of an earlier release keep expiring
uploads and deleting replaced drafts the old way while they run, which can
remove content a document uses: stop them before controllers of this release
start (a recreate rollout), not during a rolling upgrade.

Deleting and purging need the **reference index**: the artifact and document
references stored inside each document revision's payload (`content_references`).
New revisions are indexed when they are written, and new video jobs record the
files they read. Revisions written before the upgrade, and video jobs still
running from before it, are indexed by the same maintenance pass; until all of them are
indexed, deleting answers `references_not_ready` (503), purging waits and so
does upload expiry. A release that changes what the index extracts indexes
every revision again the same way. To index right away after the upgrade, run
inside a controller pod:

```bash
kubectl exec -n <namespace> <controller-pod> -- cognis-controller artifacts references-backfill
```

It reads every document revision once (payload files from object storage, no
database session open while reading), prints how many revisions and references
it indexed, lists payloads that could not be read (they render nothing and are
indexed without references) and storage errors (retried on the next run, exit
status 1), and whether deleting is enabled. Reruns read only what is not indexed
yet.

Every chat that shows a file is recorded (`chat_attachments`): a message that
attaches it, and a fork whose copied history shows it. A file reused in another
chat is therefore in use there too. Attachments made before release 209 are
only in each chat's history in Intaris. On an installation that had chats
before the upgrade, deleting or purging any file answers `references_not_ready`
until the chat attachments backfill has completed once; so does deleting a
document with a chat copy or files of its own. New installations are marked
complete when they start. Run it once after every controller runs this release:

```bash
kubectl exec -n <namespace> <controller-pod> -- cognis-controller artifacts chat-attachments-backfill
```

It reads the user messages of every root session of every live conversation
from Intaris (`--concurrency` conversations at a time, default 4, one request
at a time each; no database session open while reading) and records each file
and chat once. It prints the conversations and sessions read, sessions Intaris
does not know, attachments found and newly recorded, and conversations it could
not read. A conversation counts as unread when Intaris reports a gap in one of
its histories or a stream disappears while it is read. A run with unread
conversations exits with status 1 and keeps its place: a rerun resumes after
the last conversation read without a failure. The first run that reads every
conversation enables deleting files.

Releases before migration 210 do not record the files a fork shows. Downgrading
the schema below 210 removes the completion marker, so after a later upgrade
the backfill runs again. A rollback that runs an earlier release on the current
schema (for example a binary-only rollback in `auto` schema mode) does not: in
that case, before upgrading again, delete the settings
`internal.chat_attachments_backfilled_at` and
`internal.chat_attachments_backfill_cursor`, then run the backfill once every
controller runs this release.

Metrics: `cognis_content_trash_total{kind,scope,actor_kind}`,
`cognis_content_restore_total{kind}`, `cognis_content_purge_total{kind,result}`
(`purged`, `in_use`, `deferred`), `cognis_content_purge_bytes_total`,
`cognis_content_in_use_blocks_total{actor_kind,ref_kind}` and
`cognis_content_references_backfill_rows{outcome}`. The invariant report
(`/system/invariants`) includes `content_trash_mirror_pairs`,
`content_trash_rows_without_entry` and `content_trash_entries_without_rows`.

Lifecycle rules run in one sweep at a time under the lease
`maintenance:content-lifecycle-rules`; the lease holder checks every 5 minutes
whether a sweep is due. Settings (admin, applied on the next sweep):
`content.lifecycle_enabled` (on by default, but an upgrade keeps a stored value;
rules and previews stay available while it is off), `content.lifecycle_sweep_minutes` (60, 5–1440),
`content.lifecycle_max_trash_per_sweep` (500, 1–10,000; the rest waits for
the next sweep). A sweep acts only while
the reference index is complete and the chat attachments backfill has finished;
until then each rule's run is recorded as `not_ready` and previews report
`ready: false`. Each rule's run is recorded as `running` before the sweep removes
anything, each removal's run item is written in the same transaction as the
removal, and the counts and other items are saved after every page; a run left
`running` by a stopped controller becomes `interrupted` on the next sweep, and
its items are then the complete record of what it removed. Sweeps read
candidates in pages of 2,000 documents, never hold a
database session while they plan or while Trash moves content, and every
removal goes through Trash with its in-use check, so a sweep that overlaps
another after a lease loss cannot remove anything twice. Metrics:
`cognis_lifecycle_sweep_seconds{outcome}`,
`cognis_lifecycle_rule_matches_total{level,mode,state,action}`,
`cognis_lifecycle_rule_trashed_total{level,mode,action}`,
`cognis_lifecycle_regex_timeouts_total` and `cognis_lifecycle_sweep_capped_total`.
Alert when one sweep trashes more than five times the median of the last 7
days, or when sweeps stay capped for a day. Logs carry rule, run and sweep IDs
and counts, never titles, file names, label values or patterns.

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
- Knowledgebase vector storage, such as the configured Qdrant collection or the
  embedded `COGNIS_KNOWLEDGEBASE_QDRANT_PATH` directory, if the optional
  Knowledgebase feature is enabled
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
