# Cognis: Deployment

## Deployment Modes

- **Local deployment** — single machine, SQLite, in-process executor. For
  personal use or development. Legitimate single-user setup, not just "dev mode."
- **Docker Compose** — containerized, PostgreSQL, staging/small production
- **Kubernetes** — full production, executor pods, horizontal scaling

## Local Deployment

### Quick Start

```bash
uvx mnemory                              # starts on :8050
uvx intaris                              # starts on :8060
uvx cognis-controller                    # starts on :8080
```

On first start, Cognis:
1. Creates `~/.cognis/` directory with auto-generated keys and SQLite DB.
2. Serves the bundled web UI on `:8080` when UI assets are present and `COGNIS_SERVE_UI=true`.
3. Prints a one-time setup URL (15 min TTL) to create the first admin user.
4. Probes Mnemory and Intaris and reports reachability in startup output.

After creating the admin user via the setup URL, open `http://localhost:8080`
and log in. Configure LLM providers through **Settings → Providers** in the
web UI (or via the API).

**Alternative: CLI bootstrap (headless)**
```bash
cognis-controller admin create-user admin@example.com --name "Admin"
```

### What Happens On First Start

Cognis auto-generates everything needed:

| File | Path | Purpose |
|------|------|---------|
| JWT private key | `~/.cognis/keys/private.pem` | Sign JWTs |
| JWT public key | `~/.cognis/keys/public.pem` | Share with Mnemory/Intaris |
| Secrets encryption key | `~/.cognis/secrets.key` | AES-256-GCM for secrets store |
| SQLite database | `~/.cognis/cognis.db` | Metadata, settings, agents |
| Default system settings | Seeded into DB | Sensible defaults for all app config |

### Environment Variables

There is **no configuration file**. Infrastructure config uses environment
variables. App-level config (LLM providers, model routing, session settings,
security policies) is stored in the database and managed via the UI/API.

#### Core (all have sensible defaults)

```bash
COGNIS_DATA_DIR=~/.cognis              # Data directory (default)
COGNIS_HOST=0.0.0.0                    # Bind address (default)
COGNIS_PORT=8080                       # Port (default)
COGNIS_MNEMORY_URL=http://localhost:8050  # Mnemory URL (default)
COGNIS_INTARIS_URL=http://localhost:8060  # Intaris URL (default)
COGNIS_MCP_OAUTH_REFRESH_TIMEOUT_SECONDS=30  # OAuth refresh wall-clock timeout (5-120s)
```

#### Keys (auto-generated if missing)

```bash
COGNIS_JWT_PRIVATE_KEY_PATH=~/.cognis/keys/private.pem
COGNIS_JWT_PUBLIC_KEY_PATH=~/.cognis/keys/public.pem
COGNIS_SECRETS_KEY_PATH=~/.cognis/secrets.key
COGNIS_REQUIRE_EXTERNAL_CRYPTO=false  # true = fail fast if keys missing
```

For production: provide your own keys and set
`COGNIS_REQUIRE_EXTERNAL_CRYPTO=true`. For local: auto-generation is fine.

#### Redis (session cache L2)

```bash
COGNIS_REDIS_URL=                      # empty = L1-only (default)
# COGNIS_REDIS_URL=redis://localhost:6379/0
```

When set, controllers use Redis for disposable acceleration: shared raw-event
cache and volatile Chat v2 runtime relay. PostgreSQL still owns durable
orchestration/leases/fencing and Intaris still owns canonical content. On Redis
failure, Cognis uses owner-local volatile detail, PostgreSQL-backed remote
active-turn state, and direct Intaris reads. Readiness and turn correctness are
unchanged; stale canonical cache entries are never served on error.

Redis is recommended for HA realtime UX and lower Intaris amplification. A
Redis-free HA profile remains supported. Remote Redis must use authentication,
least-privilege ACLs, TLS, network isolation, bounded memory, and monitored
eviction. Never publish credentialed URL examples.

#### Tool Output Storage

```bash
COGNIS_TOOL_OUTPUT_BACKEND=filesystem  # "filesystem" or "s3" (default: filesystem)
COGNIS_TOOL_OUTPUT_S3_ENDPOINT=http://localhost:9000
COGNIS_TOOL_OUTPUT_S3_ACCESS_KEY=
COGNIS_TOOL_OUTPUT_S3_SECRET_KEY=
COGNIS_TOOL_OUTPUT_S3_BUCKET=cognis-tool-outputs
COGNIS_TOOL_OUTPUT_S3_REGION=
```

Deprecated. Full tool outputs are saved as temporary artifacts in the artifact
store, with their anchors in the database, and expire after
`COGNIS_TOOL_OUTPUT_TTL_HOURS` (default 168). The settings above configure only
the read-only legacy store with outputs saved by earlier releases;
`COGNIS_TOOL_OUTPUT_MAX_SIZE_MB` caps only that legacy store. Its maintenance
expires the old objects by `LastModified`, so it empties itself within the TTL.
Once no `*.txt` or `*.anchors.json` objects remain directly under its
`tool-outputs/` prefix, a dedicated legacy bucket or
`{COGNIS_DATA_DIR}/tool-outputs` directory can be removed. Never delete a bucket
the artifact store also uses. Upgrade all controller replicas together: an old
replica cannot read outputs saved by a new one. The settings will be removed in
a later release.

#### Database (optional override)

```bash
DATABASE_URL=sqlite+aiosqlite:///~/.cognis/cognis.db  # default
# Production:
DATABASE_URL=postgresql+asyncpg://cognis:pw@localhost:5432/cognis
```

#### Container / CI Bootstrap

```bash
COGNIS_INITIAL_ADMIN_EMAIL=admin@example.com
COGNIS_INITIAL_ADMIN_PASSWORD=...
```

Creates the admin user on startup if the users table is empty.

#### Optional

```bash
COGNIS_LOG_LEVEL=info                  # Logging level
COGNIS_LOG_FORMAT=json                 # json or text
COGNIS_SERVE_UI=true                   # Serve bundled UI assets
COGNIS_CORS_ORIGINS=http://localhost:5173  # CORS allowlist
COGNIS_CHATGPT_PROMPT_CACHE_KEY_ENABLED=false  # Enable ChatGPT prompt-cache key support
# Comma-separated proxy CIDRs allowed to supply forwarded client and scheme data.
# Empty by default: forwarded addresses and schemes are not trusted.
COGNIS_TRUSTED_PROXY_CIDRS=
```

Only configure `COGNIS_TRUSTED_PROXY_CIDRS` for reverse proxies that sanitize
forwarded headers. The setting controls forwarded client addresses, forwarded
schemes, Secure session cookies, and WebSocket origin checks. Cognis ignores
forwarded headers from direct peers outside these CIDRs. A trusted proxy must
replace untrusted `X-Forwarded-Proto` values and safely append `X-Forwarded-For`.

### Mnemory/Intaris JWT Configuration

For local deployment, point Mnemory and Intaris at Cognis's public key:

```bash
# Mnemory
MNEMORY_JWT_PUBLIC_KEY=~/.cognis/keys/public.pem

# Intaris
INTARIS_JWT_PUBLIC_KEY=~/.cognis/keys/public.pem
```

For production, use the JWKS URL instead:
```bash
MNEMORY_JWKS_URL=https://cognis.example.com/.well-known/jwks.json
INTARIS_JWKS_URL=https://cognis.example.com/.well-known/jwks.json
```

## Docker Compose

The released controller image is `ghcr.io/cognisrun/cognis`. The released full executor image is `ghcr.io/cognisrun/cognis-executor`.

```yaml
services:
  cognis:
    image: ghcr.io/cognisrun/cognis:latest
    ports:
      - "8080:8080"
    environment:
      COGNIS_DATA_DIR: /data
      DATABASE_URL: "postgresql+asyncpg://cognis:${POSTGRES_PASSWORD}@postgres:5432/cognis"
      COGNIS_MNEMORY_URL: "http://mnemory:8050"
      COGNIS_INTARIS_URL: "http://intaris:8060"
    env_file: .env
    volumes:
      - cognis-data:/data
    secrets:
      - jwt_private_key
      - jwt_public_key
      - secrets_key
    depends_on:
      postgres: {condition: service_healthy}
      mnemory: {condition: service_started}
      intaris: {condition: service_started}

  postgres:
    image: postgres:16
    environment:
      POSTGRES_DB: cognis
      POSTGRES_USER: cognis
      POSTGRES_PASSWORD_FILE: /run/secrets/postgres_password
    secrets: [postgres_password]
    volumes: [pgdata:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U cognis"]
      interval: 5s
      retries: 5

  # Internal services - NOT exposed to host
  mnemory:
    image: ghcr.io/cognisrun/mnemory:latest
    # No host ports - only accessible within Docker network

  intaris:
    image: ghcr.io/cognisrun/intaris:latest
    # No host ports - only accessible within Docker network

  # Start after creating a WebSocket executor in Cognis and generating a token.
  # Local non-TLS WebSocket URLs must use localhost, so use host networking for
  # local Docker. For production, prefer wss:// through your ingress instead.
  executor:
    image: ghcr.io/cognisrun/cognis-executor:latest
    network_mode: host
    environment:
      COGNIS_CONTROLLER_URL: "ws://localhost:8080/api/executor/ws"
      COGNIS_EXECUTOR_TOKEN: "${COGNIS_EXECUTOR_TOKEN}"
    volumes:
      - cognis-executor-home:/home/cognis
    profiles: ["executor"]

volumes:
  pgdata:
  cognis-data:
  cognis-executor-home:

secrets:
  jwt_private_key: {file: ./keys/private.pem}
  jwt_public_key: {file: ./keys/public.pem}
  secrets_key: {file: ./keys/secrets.key}
  postgres_password: {file: ./keys/postgres.pw}
```

Note: Mnemory and Intaris are NOT exposed to the host. The bundled Cognis
image serves both the API and the UI on `:8080` by default. Set
`COGNIS_SERVE_UI=false` when running API-only pods behind a separate static
frontend deployment.

### Dockerfile

The release [`Dockerfile`](../../Dockerfile) uses separate Node UI-build,
common-wheel, controller-wheel, and slim-runtime stages. The UI is built in the
Node stage, then the controller build hook consumes those assets with
`COGNIS_SKIP_UI_BUILD=1`. The image bundles the docs media (guide screenshots
and diagrams). The PyPI controller release is built with
`COGNIS_BUNDLE_DOCS_MEDIA=0`, so its in-app docs show each image's alt text;
Cognis never loads these images from another host. Every other build keeps the
media by default. The runtime copies only the `cognis-common` and
`cognis-controller` wheels into a virtual environment; it does not contain the
source workspace, executor package, documentation, scripts, or UI build trees.
The runtime keeps `ffmpeg` for controller-side STT preprocessing and uses a
Python standard-library HTTP health check.

Production images never download at runtime. The controller image bundles the
tiktoken encodings, the LiteLLM cost map and the DuckDB SQLite extension and
disables dependency downloads with their own switches
(`LITELLM_LOCAL_MODEL_COST_MAP=True`, `HF_HUB_OFFLINE=1`, `TIKTOKEN_CACHE_DIR`);
`cognis.offline_runtime` applies the same defaults outside the image and makes
unbundled tiktoken encodings fail fast. Outbound traffic goes only to configured
services and to features whose purpose is a fetch (web search and fetch, skill
import, the Hugging Face model search, image-generation result URLs, Rich map
tiles). Executor images start and register offline; downloads they make for
their configuration (language servers, OfficeCLI, browsers, MCP packages, skill
and program dependencies) are each controlled by executor configuration. Both
Dockerfiles run `docker/check-offline-startup.py` with `RUN --network=none` as
the image's runtime user. It runs the controller lifespan against a scratch
SQLite database, and the executor runner until a loopback stand-in controller
has accepted its registration and received its first heartbeat. Python audit
hooks record name lookups and connections to non-loopback hosts in the process.
A loopback egress proxy, set as `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`, logs and
denies requests from child processes, including detached ones during a short
grace period. Any recorded attempt fails the build. A child that ignores proxy
settings is not observed; its download still fails without a network. See
[Network access of the production images](../guide/deployment.md#network-access-of-the-production-images)
for the exceptions, every override and the executor defaults.

This image is intentionally remote-WebSocket-only. Run a
`cognis-executor[full]` sidecar or external process for filesystem, shell,
browser, and other executor tools.

## Kubernetes

### Illustrative Single-Replica Deployment

The following fictional installation shows one possible topology, not an
inventory of a running system. All namespaces, addresses, node names, storage
choices and capacities are illustrative; configure them for the target cluster.
Cognis runs as a single replica alongside Mnemory and Intaris in this example.
The bundled image serves both the API and the UI on `:8080`.

```
Namespace: agent-platform (example, shared with Mnemory, Intaris)
  Deployment: cognis (replicas: 1, strategy: RollingUpdate)
  Service: cognis (ClusterIP, port 8080)
  Ingress: cognis.example.test (TLS via cert-manager)
  Certificate: cognis.example.test (letsencrypt-prod)
  Secret: cognis-secret (JWT keys, secrets key, DB URL, MinIO creds)
  PVC: cognis-data (2Gi, example storage class, for COGNIS_DATA_DIR)
```

#### Dependencies

| Dependency | Service URL | Purpose |
|------------|-------------|---------|
| PostgreSQL | `postgresql.data-services.svc.cluster.local:5432` | Cognis metadata DB |
| Redis (optional) | `redis.cache-services.svc.cluster.local:6379` | L2 session cache |
| MinIO | `http://minio.object-store.svc.cluster.local:9000` | Artifacts + tool outputs |
| Mnemory | `http://mnemory.agent-platform.svc.cluster.local:8050` | Memory provider |
| Intaris | `http://intaris.agent-platform.svc.cluster.local:8060` | Guardrails provider |

#### JWT/JWKS Integration

Cognis issues ES256 JWTs. Mnemory and Intaris validate them via JWKS:

```bash
# Mnemory
MNEMORY_JWKS_URL=http://cognis.agent-platform.svc.cluster.local:8080/.well-known/jwks.json

# Intaris
INTARIS_JWKS_URL=http://cognis.agent-platform.svc.cluster.local:8080/.well-known/jwks.json
```

Existing API key auth on Mnemory/Intaris is preserved for standalone
access. Cognis uses JWT bearer tokens exclusively.

#### Production Crypto

JWT private/public keys, secrets encryption key, and artifact signing
secret are mounted from a Kubernetes Secret into `/keys/`. Set
`COGNIS_REQUIRE_EXTERNAL_CRYPTO=true` to fail fast on startup if any
key file is missing (prevents auto-generation of divergent keys).

```yaml
volumes:
  - name: keys
    secret:
      secretName: cognis-secret
      items:
        - key: jwt-private.pem
          path: private.pem
        - key: jwt-public.pem
          path: public.pem
        - key: secrets.key
          path: secrets.key
```

#### Executor Policy

For multi-user production, disable local executor modes via the UI
Settings page (`Settings → Executors`):

- `executors.allow_in_process` → `false`
- `executors.allow_subprocess` → `false`

Only WebSocket (remote) executors are permitted. These settings are
DB-backed and persist across restarts. Default settings are seeded only
when missing (non-destructive), so manual changes are never overwritten.
Policy changes take effect for subsequent executor spawns. Existing local
runtimes are not terminated by a settings update.

#### WebSocket Executor Manifest Example

For a persistent browser-capable executor on Kubernetes, prefer a
`StatefulSet` with a PVC-backed home directory. This keeps browser
profiles, shell history, caches, and workspace files stable across restarts.

Use `enableServiceLinks: false` on the pod. Kubernetes service-link
environment variables can collide with Cognis env names such as
`COGNIS_PORT` and inject values like `tcp://192.0.2.20:8080`, which
break executor startup paths that parse those variables as integers.

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: cognis-executor-browser-secret
  namespace: agent-platform
type: Opaque
stringData:
  token: "<executor-jwt-token>"
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: cognis-executor-browser-home
  namespace: agent-platform
spec:
  accessModes:
    - ReadWriteOnce
  storageClassName: local-path
  resources:
    requests:
      storage: 20Gi
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: cognis-executor-browser
  namespace: agent-platform
spec:
  serviceName: cognis-executor-browser
  replicas: 1
  selector:
    matchLabels:
      app: cognis-executor-browser
  template:
    metadata:
      labels:
        app: cognis-executor-browser
    spec:
      enableServiceLinks: false
      nodeSelector:
        kubernetes.io/hostname: browser-demo-node
      securityContext:
        runAsNonRoot: true
        runAsUser: 1000
        runAsGroup: 1000
        fsGroup: 1000
        fsGroupChangePolicy: OnRootMismatch
      containers:
        - name: cognis-executor-browser
          image: ghcr.io/cognisrun/cognis-executor:latest
          imagePullPolicy: Always
          env:
            - name: COGNIS_PORT
              value: "8080"
            - name: COGNIS_CONTROLLER_URL
              value: "wss://cognis.example.com/api/executor/ws"
            - name: COGNIS_EXECUTOR_TOKEN
              valueFrom:
                secretKeyRef:
                  name: cognis-executor-browser-secret
                  key: token
            - name: COGNIS_DATA_DIR
              value: "/home/cognis/.cognis"
            - name: COGNIS_LOG_LEVEL
              value: "info"
            - name: COGNIS_LSP_AUTO_INSTALL
              value: "true"
          volumeMounts:
            - name: home
              mountPath: /home/cognis
      volumes:
        - name: home
          persistentVolumeClaim:
            claimName: cognis-executor-browser-home
```

This one-replica example uses a pre-created PVC. Executor pools must not scale
one token across replicas: every pod needs a distinct executor record and
token. See the current StatefulSet identity example in
[`../guide/high-availability.md`](../guide/high-availability.md).

#### Storage Backends

| Data | Backend | Config |
|------|---------|--------|
| Metadata (users, agents, settings) | PostgreSQL | `DATABASE_URL` |
| Artifacts (images, uploads) | MinIO/S3 | `COGNIS_ARTIFACT_BACKEND=s3` |
| Tool outputs (ephemeral) | Artifact store + PostgreSQL | `COGNIS_ARTIFACT_BACKEND=s3`; legacy read-only store: `COGNIS_TOOL_OUTPUT_BACKEND=s3` (deprecated) |
| Session cache (L2 shared) | Redis | `COGNIS_REDIS_URL` |
| Session cache (L1 hot) | In-process memory | Always active |

Tool outputs are temporary artifacts: the text is an artifact object and the
anchors are on its database row; they expire through artifact maintenance. The
`read_tool_output` and `search_tool_output` built-in tools load the full object
into memory for line-based read/search — acceptable for ephemeral tool outputs.

`COGNIS_ARTIFACT_COMPRESSION` (`none` by default, or `zstd`) sets the storage
encoding of new artifact writes. Objects of at least 4 KiB that are not in an
already-compressed format (by MIME type, or by the leading bytes of the content)
and that zstd shrinks by at least 20% are stored as
`{namespace}/{object_id}/{filename}~zst`; everything else stays raw. Readers
always resolve both forms and return the original bytes; recorded sizes,
digests and HTTP ranges refer to the original bytes. The operator command
`cognis-controller artifacts compress-backfill` converts existing raw objects
in place and can be interrupted and rerun. See the
[deployment guide](../guide/deployment.md#artifact-compression) for the rollout
order and the backfill. The tool-output store is not compressed.

#### Rollout Order

1. Deploy Cognis manifests. Wait for `/api/health` to return healthy.
2. Verify JWKS endpoint: `GET /cognis/.well-known/jwks.json`.
3. Bootstrap first admin via `COGNIS_INITIAL_ADMIN_*` env vars or setup URL.
4. Update Mnemory deployment with `MNEMORY_JWKS_URL`.
5. Update Intaris deployment with `INTARIS_JWKS_URL`.
6. Verify cross-service health at `/api/health/providers`.

Rollback: remove `*_JWKS_URL` env vars from Mnemory/Intaris to revert
to API-key-only auth. Cognis can be deleted independently.

### Multi-Replica Production

```
Namespace: cognis
  Deployment: cognis-controller (replicas: 2+, bundled API + UI)
  Service: cognis-controller (one public ClusterIP)
  Service: cognis-controller-internal (headless discovery)
  Ingress: cognis.example.com
  Job: cognis-controller-db-upgrade (Helm pre-install/pre-upgrade hook)
```

Multi-replica requires PostgreSQL, S3-compatible artifacts and tool outputs,
shared external crypto/signing material, and validation-only controller startup
after the dedicated migration Job. Redis remains optional. Durable ownership
covers turns, tasks, schedules, pauses, channels, workers, and executor
connections. Sticky ingress sessions are not required for correctness.

The same controller image runs scheduler and worker loops; do not split them
into microservices. See
[`../guide/high-availability.md`](../guide/high-availability.md) for the current
topology, rolling upgrades, executor failover, and operational limits.

Network policies: executor pods can reach cognis-controller only. They
cannot reach Mnemory or Intaris directly.

## Configuration Model

There is **no configuration file**. Configuration is split between
environment variables and database-stored settings.

### Environment Variables (Infrastructure)

Set before the process starts. See "Local Deployment > Environment
Variables" above for the full reference.

### Database Settings (Application)

Managed via the UI Settings page or `GET/PUT/DELETE /api/v1/settings`.
Settings are described by the backend registry and seeded with sensible
defaults on first start. `DELETE` resets a value to its registry default.
Exposed values apply without a process restart: either immediately in the
current worker or at the next request, turn, step, connection, or runtime
construction boundary declared by the API metadata.

### UI Environment Variables

The SvelteKit UI reads browser-visible environment variables:

| Variable | Purpose |
|----------|---------|
| `PUBLIC_COGNIS_API_URL` | Cognis API origin used by the browser. Leave empty for same-origin/proxied deployments or set an explicit public backend URL. |
| `PUBLIC_INTARIS_UI_URL` | Base URL used by the Settings page cross-service link to Intaris. |
| `PUBLIC_MNEMORY_UI_URL` | Base URL used by the Settings page cross-service link to Mnemory. |

| Category | Key | Default | Description |
|----------|-----|---------|-------------|
| session | `session.compaction_preserve_turns` | 10 | Maximum user turns to keep uncompacted; actual tail is also token-budgeted |
| session | `session.compaction_max_input_tokens` | 0 | Input budget of the `summarize_conversation` tool's text summary on the compaction route; `0` uses provider metadata. Session compaction uses the conversation's own request and ignores it |
| session | `session.compaction_llm_max_attempts` | 2 | Attempts for transient compaction LLM failures, including 429/5xx/timeouts |
| session | `session.compaction_max_recursion` | 2 | Maximum compact-and-retry depth before classified failure/cooldown |
| session | `session.compaction_fallback_enabled` | true | Enable last-resort mechanical compaction fallback |
| session | `session.long_lived_chat_idle_compaction_seconds` | 21600 | Idle age before ambient web direct/channel chats checkpoint into a fresh session; `0` disables |
| session | `session.long_lived_chat_idle_compaction_min_events` | 20 | Minimum uncompacted events before idle checkpoint compaction can run |
| session | `session.step_timeout_seconds` | 14400 | Default four-hour step timeout; explicit per-agent execution settings take precedence |
| session | `session.max_tool_calls_per_turn` | 500 | Default tool-call ceiling for normal turns; explicit per-agent execution settings take precedence and secondary delegated agents remain unlimited |
| session | `session.max_delegation_depth` | 5 | Max delegation chain depth |
| session | `session.max_active_turns_per_user` | 20 | Max active non-system turns per user |
| session | `session.max_queued_messages` | 20 | Max queued messages per session |
| session | `session.anthropic_cache_ttl` | "5m" | Anthropic prompt-cache TTL; set to "1h" only when the extended-cache TTL beta should be used for tools and cached prefix/project-context messages |
| session | `session.memory_instructions_max_tokens` | 2000 | Token cap for memory-instruction content in the immutable prefix |
| session | `session.core_memories_max_tokens` | 2000 | Token cap for core-memory content in the immutable prefix |
| session | `session.immutable_prefix_repair_cooldown_seconds` | 300 | Cooldown before another immutable-prefix repair attempt for the same session; `0` disables cooldown |
| session | `session.recall_ttl_seconds` | 86400 | TTL sent to managed Mnemory recall sessions |
| session | `session.optional_recall_timeout_seconds` | 5.0 | Total timeout for optional per-turn memory search; immutable core-memory bootstrap keeps its separate reliable loading policy |
| session | `session.cache_max_entries` | 200 | Maximum number of Intaris session cache entries kept in memory |
| session | `session.escalation_timeout_seconds` | 300 | 5 min escalation timeout |
| session | `session.step_request_questions_timeout_seconds` | 3600 | Default wait for workflow `step_request_questions` answers before returning a timeout tool result with prescribed next action |
| evaluator | `evaluator.timeout_ms` | 180000 | Step evaluator LLM timeout |
| goal | `goal.default_max_turns` | 5 | Turns a `/goal` may run before it stops as not met when the command has no `--max N` (1–200) |
| decision_engine | `decision_engine.inline_max_length` | 200 | Short messages → inline |
| security | `security.non_bypassable_tools` | ["shell","bash","write_file","delete_file"] | Always go through guardrails |
| security | `security.token_ttl_seconds` | 3600 | JWT TTL |
| security | `security.ws_auth_timeout_seconds` | 10 | Close unauthenticated WS connections after this timeout |

LLM providers and model routing are managed via their own API endpoints
(see [10-api-spec.md](10-api-spec.md)).

Legacy keys `session.idle_timeout_seconds`,
`session.max_session_age_seconds`, `session.stale_after_seconds`, and
`security.max_connections` remain stored for compatibility but are hidden
because they do not have restartless runtime semantics. The legacy
`web.backend` aggregate key is also hidden; use `web.search_backend` and
`web.fetch_backend`.

### Production Deployment Patterns

#### Reverse Proxy for Cross-Service UI Access

For production, use a reverse proxy or ingress to serve all three UIs
under one domain:

```
cognis.example.com/              → Cognis UI + API
cognis.example.com/intaris/      → Intaris UI + API
cognis.example.com/mnemory/      → Mnemory UI + API
```

This is an infrastructure concern — nginx, Traefik, or Kubernetes Ingress
handles the routing. Cognis does not proxy Intaris/Mnemory itself. A shared
JWT cookie across the domain enables seamless cross-service access.

## Monitoring

### Health
```
GET /api/health → 200 healthy | 503 degraded
GET /api/health/providers → detailed provider status
```

### Metrics (Prometheus)
```
cognis_turns_total{agent_id, status}
cognis_tool_calls_total{tool_name, decision}
cognis_delegations_total{mode, status}
cognis_llm_calls_total{model, status}
cognis_turn_duration_seconds{agent_id}
cognis_active_sessions{agent_id}
cognis_active_delegations
cognis_active_executors{type}
```

### Logging
JSON structured logs with correlation IDs (conversation_id, session_id).

### Graceful Shutdown

On SIGTERM / SIGINT the controller follows this sequence:

1. Stop accepting new WebSocket connections and HTTP requests (return 503).
2. Signal all active agent loops to finish current LLM call (do not start
   new tool calls).
3. Wait up to `shutdown_grace_seconds` (default: 15) for in-flight turns
   to finalize (record events to Intaris, update session cache).
4. For turns that did not finalize in time: attempt best-effort event
   flush to Intaris.
5. Flush Mnemory remember retry queue (bounded timeout: 10s).
6. Mark remaining active sessions as `idle` in Cognis DB.
7. Close executor WebSocket connections.
8. Emit `cognis_shutdown_completed` log event.
9. Exit.

See [03-session-model.md](03-session-model.md) "Session Recovery" for
how the controller handles sessions left in an inconsistent state after
an ungraceful shutdown (crash).

### Production HTTPS
All inter-service communication should use TLS in production. Docker Compose
and K8s examples use internal HTTP for simplicity; add a reverse proxy
(Traefik, nginx) for TLS termination.
