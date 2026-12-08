<p align="center">
  <img src="ui/static/brand/cognis-mark-color.svg" alt="Cognis" width="128" height="128" />
</p>

# cognis

**Cloud-native Agent OS for self-hosted AI agents.** Cognis is not only a place to chat with agents. It is a workspace where agents perform, coordinate, and expose real work. Use it at your desk, at home, or from your phone.

<p align="center">
  <a href="https://youtu.be/fjPwNEow7h4">
    <img src="docs/assets/images/cognis-video-poster.webp" alt="Watch the Cognis overview video (2 minutes)" width="960" />
  </a>
  <br />
  <sub><a href="https://youtu.be/fjPwNEow7h4">Watch the 2-minute overview on YouTube</a></sub>
</p>

Cognis separates the **controller** from **executors**. The controller is the brain: it owns users, agents, conversations, workflows, memory context, guardrails, routing, and the UI. Executors are the hands: they run tools, browsers, shells, LSPs, MCP servers, and optional local inference wherever the work should happen: on your laptop, in a private network, or in the cloud.

<p align="center">
  <img src="docs/assets/images/cognis-cloud-native-agent-os.svg" alt="Cognis cloud-native Agent OS architecture" />
</p>

Cognis works with companion services for memory and guardrails:

- [Intaris](https://github.com/fpytloun/intaris) for guardrails, audit, and session content
- [Mnemory](https://github.com/fpytloun/mnemory) for persistent memory and recall

## Why Cognis

- **Agent work should not block chat.** Research, coding, browser sessions, and multi-step tasks can run in background workflows while the main conversation stays responsive.
- **Tools should run near the thing they touch.** A cloud controller can orchestrate an executor in your home lab, a customer VPC, a CI runner, or a disposable container.
- **Browser use should be real.** Executors can drive Playwright/Patchright browsers, keep persistent local profiles, inspect pages, click, type, submit forms, save screenshots, and behave closer to a human using a site than a simple HTTP scraper.
- **Memory and safety should be first-class.** Cognis integrates Mnemory for long-term recall and Intaris for guardrails, approvals, audit, and session history.
- **Work should be structured.** Tasks, workflows, gates, deliverables, revisions, schedules, and project context make agents useful for repeatable operations instead of one-off prompts.

## What You Can Build

- A personal agent workspace with chat, web research, browser automation, task queues, and scheduled workflows.
- A team controller with remote executors in different networks, each exposing only the tools it should run.
- Agents that monitor channels, ask for approval, perform browser tasks, and deliver results back to conversations.
- Project-aware coding or research workflows that know which repository, source, task, or workflow they belong to.
- Skill-backed agents that can load reusable operating procedures and tool bundles only when needed.

## Screenshots

The screenshots use Lumen, a fictional lighting company with a crew of four
agents: Atlas coordinates, Forge writes code, Iris writes and researches, and
Vela runs operations.

![Cognis dashboard with agents, upcoming schedules, finished tasks and conversations waiting for review](docs/assets/screenshots/dashboard.webp)

### Work in windows

Open conversations and documents as windows on the dashboard, find anything
with the command palette, and switch between them from the dock.

![Opening a conversation and a document as dashboard windows and switching between them](docs/assets/screenshots/dashboard-windows.gif)

### Agents one click away

Pin a chat and its agent stays at the edge of the screen on every page. Click
an avatar to open a compact chat, switch between agents, and get back to work.
In the [macOS app](docs/guide/macos-companion.md), pinned agents float on the
desktop itself, so they are available over any application, even with the
Cognis window closed.

![Opening pinned agent chats from the Library and switching between agents](docs/assets/screenshots/pinned-chats.gif)

### Results you can review

Agents deliver structured documents with metrics, charts and figures. Select
any part of a result, comment on it, and send the feedback straight back to the
agent.

<p align="center">
  <img src="docs/assets/screenshots/rich-overview.png" alt="Rich launch plan with audience metrics and an autumn illustration" />
</p>

![Selecting a figure in a document, commenting on it and sending the feedback to the agent](docs/assets/screenshots/work-feedback.gif)

### Projects

Each project brings its agents, conversations, tasks, schedules and resources
together, and can be shared with a team.

![Project dashboard with assigned agents and conversations waiting for review](docs/assets/screenshots/project-dashboard.webp)

### Know what it costs

Usage shows spend by day, provider, model, agent, project and conversation.
Drill into an expensive day and follow the cost flow down to the tasks and
chats behind it.

![Drilling from the most expensive day into the cost flow by project, agent and conversation](docs/assets/screenshots/usage-drilldown.gif)

### See what agents are doing

The Work view groups files, commands, mutations, artifacts and deliverables
for the current work. Inspect changed files, expand a diff, and read command
output.

<p align="center">
  <img src="docs/assets/screenshots/work-file-navigation.png" alt="Changed-file tree with the new cart tests selected" width="49%" />
  <img src="docs/assets/screenshots/desktop-work-diff.webp" alt="Conversation beside the saved-carts source diff" width="49%" />
</p>

![Work command history with git diff output](docs/assets/screenshots/desktop-work-commands.webp)

### Keep working from mobile

Follow running sessions, check activity and review changes from the
installable mobile app.

<p align="center">
  <img src="docs/assets/screenshots/mobile-conversations.webp" alt="Mobile conversation list with an agent working" width="32%" />
  <img src="docs/assets/screenshots/mobile-ongoing-work.webp" alt="Mobile overview with a running session" width="32%" />
  <img src="docs/assets/screenshots/pwa-chat.webp" alt="Mobile chat with file edits and command activity" width="32%" />
</p>

[See the complete product showcase](https://fpytloun.github.io/cognis/showcase/) and the
[documentation site](https://fpytloun.github.io/cognis/). Compare the
[appearance families in Light and Dark](docs/guide/appearance.md#appearance-gallery).

## Features

- **Streaming chat workspace**: WebSocket chat with token streaming, tool activity, todos, approvals, delegation cards, reconnect handling, search, timestamps, and mobile-friendly navigation.
- **Agent identity**: Agents have names, descriptions, personality, behavioral guidance, model/provider overrides, skills, avatars, sharing rules, and executor/tool boundaries.
- **Projects and collaboration**: Share project agents, knowledgebases, documents, and read-only conversation history through explicit membership and access grants.
- **Library and revisions**: Browse artifacts and deliverables, author versioned documents, inspect revision history, and manage public links and agent access.
- **Agent hooks**: Attach reusable reminders and background actions to lifecycle events, including idle skill learning. Manage definitions in Tools and inspect outcomes in chat.
- **Tasks and workflows**: Durable task board, dependencies, priorities, step runs, gates, deliverables, comments, reruns, revisions, schedules, and reusable workflow templates.
- **Remote executors**: In-process, subprocess, and WebSocket executors. Use stateless cloud executors for ephemeral work or persistent executor homes for browser profiles, workspaces, caches, and local identity.
- **Browser and web tools**: Web search/fetch/crawl/map/research plus executor-native browser sessions, snapshots, queries, clicks, typing, forms, console/network inspection, screenshots, and saved auth state.
- **MCP and native tools**: Built-in filesystem, shell, search, LSP, artifact, image, date/time, memory, browser, web, Office document, workflow, and system tools, plus MCP tools from controller-managed or executor-attached servers.
- **Skills**: Versioned instruction, asset, and tool bundles. Agents discover compact skill metadata, load full instructions on demand, and can expose linked or bundled tools through the executor boundary.
- **Memory**: Mnemory-backed recall and remember for user facts, agent personality, episodic memory, and artifacts.
- **Knowledgebases**: Optional artifact-backed retrieval over Qdrant native dense+sparse hybrid search, with built-in agent tools for create/attach/index/search/source-context workflows.
- **Guardrails and approvals**: Intaris evaluates tool calls, escalates sensitive actions, records session content, and keeps an audit trail.
- **Credentials without prompt leakage**: Secrets are encrypted at rest and referenced through value refs. Agents and LLMs receive references, not raw secret values; executors resolve values only at execution time.
- **Channels**: Connect agents to external platforms through channel accounts, verified contacts, webhook/gateway adapters, and pairing flows. Signal and iMessage via BlueBubbles have the most complete setup paths today.
- **PWA and mobile UX**: Installable web app with offline workspace caching, queued attachment uploads, resilient reconnects, iOS/Android safe-area layout, and compact chat windows.
- **Inference API and routes**: Serve authenticated OpenAI-compatible inference, configure reusable routes with recovery and executor-aware targets, and monitor provider health and model capacity.
- **Notifications**: Persistent in-app inbox with targeted approval, task-failure, and provider-recovery actions.
- **Admin and operations**: Setup flow, diagnostics, provider presets, model routing, secrets, executor tokens, system health, metrics, reconciliation, CLI admin commands, Docker images, and systemd templates.

[Read the release history](CHANGELOG.md). In the app, open **Docs → What's new**
to compare versions and review upgrade notes. Contributors maintain release
fragments as described in [changelog.d](changelog.d/README.md).

## Architecture

![Cognis ecosystem overview](docs/assets/images/cognis-ecosystem-overview.svg)

| Data | Owner | Storage |
|------|-------|---------|
| Users, agents, projects, tasks, workflows, secrets, settings | **Cognis** | Cognis DB |
| Conversation and session metadata | **Cognis** | Cognis DB |
| Session content, tool-call audit, guardrails decisions | **Intaris** | Intaris DB + event store |
| Long-term memories and recall artifacts | **Mnemory** | Mnemory stores |
| Tool execution state, browser profiles, local workspaces | **Executor** | Executor host, optional persistent volume |

The important rule is simple: **the controller decides, executors do**. Even local development uses the same conceptual boundary. This is what lets Cognis run as a cloud-native controller while moving risky, stateful, or network-local work to executors.

## Quick Start

### Python package split

`cognis-controller` is the control plane. A plain installation is
remote-WebSocket-only: it does not install the local executor, its tools, or
its runtime dependencies.

```bash
pip install cognis-controller
```

For local in-process or subprocess execution, install the executor package too.
The `full` extra is the normal full-capability installation:

```bash
pip install "cognis-controller" "cognis-executor[full]"
```

There is no `local-executors` extra. The official controller Docker image is
intentionally remote-only; connect an external or sidecar
`cognis-executor[full]` executor when the controller needs tool execution.

### Prerequisites

- Python 3.12+
- One LLM option: OpenAI, Anthropic, OpenAI-compatible API, LiteLLM proxy, or local Ollama
- Mnemory and Intaris for memory and guardrails

Start Cognis once so it creates local state and a setup URL:

```bash
uvx cognis-controller
```

On first start Cognis creates `~/.cognis/` with ES256 JWT keys, a secrets encryption key, and a SQLite database. It serves the bundled UI on `http://localhost:8080` when assets are available.

Start the companion services with Cognis's public key:

```bash
MNEMORY_JWT_PUBLIC_KEY=~/.cognis/keys/public.pem uvx mnemory
INTARIS_JWT_PUBLIC_KEY=~/.cognis/keys/public.pem uvx intaris
```

Restart Cognis with an LLM credential if needed:

```bash
OPENAI_API_KEY=sk-... uvx cognis-controller
```

Then open the printed setup URL, create the first admin user, and use the in-app **Getting started** checklist to configure:

1. Provider and model routing
2. Executor/tool access
3. First agent
4. First chat or task

For headless setup:

```bash
cognis-controller admin create-user admin@example.com --name "Admin"
```

### macOS executor

Homebrew is the recommended way to install an executor on macOS:

```bash
brew tap fpytloun/tap
brew install cognis-executor
cognis-executor configure
cognis-executor start
```

The formula uses Google Chrome from the system and runs as a per-user launchd
service. See the
[macOS executor guide](docs/guide/macos-executor.md) for configuration,
diagnostics, logs, upgrades, and source development installs.

## Docker

Cognis publishes two images:

- `ghcr.io/fpytloun/cognis` for the remote-only controller and bundled UI
- `ghcr.io/fpytloun/cognis-executor` for WebSocket executors with browser, shell, coding, search, and LSP tooling

The controller image cannot execute host tools. It must connect an external or
sidecar executor. Local executor rows persisted in the controller database
remain unavailable until a compatible executor package/process is installed
and connected.

Run the controller with persistent state:

```bash
docker run -d \
  --name cognis \
  --add-host=host.docker.internal:host-gateway \
  -p 8080:8080 \
  -v cognis-data:/data \
  -e COGNIS_DATA_DIR=/data \
  -e COGNIS_MNEMORY_URL=http://host.docker.internal:8050 \
  -e COGNIS_INTARIS_URL=http://host.docker.internal:8060 \
  -e OPENAI_API_KEY=sk-... \
  ghcr.io/fpytloun/cognis:latest
```

Create a WebSocket executor in **Settings -> Executors**, generate a token, then run an executor:

```bash
docker run -d \
  --name cognis-executor \
  -v cognis-executor-home:/home/cognis \
  -e COGNIS_CONTROLLER_URL=wss://cognis.example.com/api/executor/ws \
  -e COGNIS_EXECUTOR_TOKEN=eyJ... \
  ghcr.io/fpytloun/cognis-executor:latest
```

`latest` is the recommended general executor image. It includes browser,
document, MCP, Git, `uvx`, and `npx` support. Use the `minimal` tag only when
you intentionally need a reduced system tool set. Use `development` when you
also need preinstalled language servers.

For a local non-TLS controller, use `ws://localhost:8080/api/executor/ws` only with local networking. Remote executors should use `wss://`.

See [Deployment](docs/guide/deployment.md) for production notes, and
[High Availability](docs/guide/high-availability.md) for Helm topology,
rolling upgrades, failure semantics, and the operator checklist.

## Configuration

Cognis has **no config file**. Infrastructure settings use environment variables; application settings live in the database and are managed through the UI/API.

Common variables:

| Variable | Default | Description |
|---|---|---|
| `COGNIS_DATA_DIR` | `~/.cognis` | Data directory for keys, DB, secrets, artifacts |
| `COGNIS_HOST` | `0.0.0.0` | Bind address |
| `COGNIS_PORT` | `8080` | HTTP port |
| `COGNIS_MNEMORY_URL` | `http://localhost:8050` | Mnemory URL |
| `COGNIS_INTARIS_URL` | `http://localhost:8060` | Intaris URL |
| `DATABASE_URL` | SQLite under `COGNIS_DATA_DIR` | SQLAlchemy database URL |
| `COGNIS_LOG_LEVEL` | `info` | Logging level |

Optional Knowledgebases can index Cognis artifacts into a vector backend. They
remain hidden/unavailable unless both `COGNIS_KNOWLEDGEBASE_VECTOR_BACKEND` is
set to a supported backend such as `qdrant` and model routing has an
`embedding` route. See [`docs/specs/knowledgebase.md`](docs/specs/knowledgebase.md)
for the current API/configuration notes.

Auto-generated unless overridden:

- `COGNIS_JWT_PRIVATE_KEY_PATH`
- `COGNIS_JWT_PUBLIC_KEY_PATH`
- `COGNIS_SECRETS_KEY_PATH`

## CLI

```bash
cognis-controller serve
cognis-controller admin create-user <email>
cognis-controller admin reset-password <email>
cognis-controller admin api-key create <email>
cognis-controller status
cognis-controller config init
```

Remote executor:

```bash
cognis-executor \
  --controller-url wss://cognis.example.com/api/executor/ws \
  --token <jwt-token>
```

Environment variables are preferred for long-running executors so tokens do not appear in command history:

```bash
export COGNIS_CONTROLLER_URL=wss://cognis.example.com/api/executor/ws
export COGNIS_EXECUTOR_TOKEN=<jwt-token>
export COGNIS_EXECUTOR_WORKDIR=~
cognis-executor
```

## Executor package

Install a normal remote executor with the complete component set:

```bash
pip install "cognis-executor[full]==0.17.1"
uvx --from 'cognis-executor[full]' cognis-executor
```

Use bare `cognis-executor` for a minimal filesystem/shell/search executor, or
select the `browser`, `mcp`, `web`, `documents`, `inference`, and `channels`
extras as needed.

## Development

```bash
uv pip install -e ".[dev]"
uv run cognis-controller serve

uv run pytest tests/unit/ -v
uv run pytest tests/contract/ -v
uv run pytest tests/integration/ -v

cd ui && npm install && npm run check && npm run test && npm run build

ruff check cognis/ tests/
ruff format cognis/ tests/
mypy cognis/
```

## Status

Available today:

- Chat, agents, projects, tasks, workflows, schedules, channels, tools, skills, and bundled web UI
- In-process, subprocess, and remote WebSocket executors
- Executor-routed inference and executor-native browser automation
- Mnemory and Intaris integrations
- MCP tools, encrypted secrets, credential references, setup diagnostics, admin CLI, Docker images, and systemd templates

Still ahead:

- Docker and Kubernetes executor backends managed directly by the controller
- Federation and cryptographic agent identity
- Broader multi-replica and multi-user production hardening

## Documentation

Read the documentation online at
[fpytloun.github.io/cognis](https://fpytloun.github.io/cognis/), including
[live demos](https://fpytloun.github.io/cognis/showcase/) of documents built
in Cognis. The same guides live in this repository:

- [Documentation Index](docs/README.md)
- [Getting Started](docs/guide/getting-started.md)
- [Architecture](docs/guide/architecture.md)
- [Projects](docs/guide/projects.md)
- [Configuring Providers](docs/guide/configuring-providers.md)
- [Creating Agents](docs/guide/creating-agents.md)
- [Using Chat](docs/guide/using-chat.md)
- [Managing Tasks](docs/guide/managing-tasks.md)
- [Work Feedback](docs/guide/work-feedback.md)
- [Schedules](docs/guide/schedules.md)
- [Workflows](docs/guide/workflows.md)
- [Tools and Skills](docs/guide/tools-and-skills.md)
- [Channels](docs/guide/channels.md)
- [Executors](docs/guide/executors.md)
- [Deployment](docs/guide/deployment.md)
- [High Availability](docs/guide/high-availability.md)
- [Security and Privacy](docs/guide/security-and-privacy.md)
- [Troubleshooting](docs/guide/troubleshooting.md)
- [Internal Design Specs](docs/specs/README.md)
- [OfficeCLI Executor-Native Office Tools](docs/specs/officecli-tools.md)

## License

Business Source License 1.1, same licensing model as Intaris.

- Free for your own internal business operations, including internal deployment
- Modifications and redistribution allowed when not used commercially
- Converts to Apache License 2.0 on 2030-03-15

See [`LICENSE`](LICENSE) for the full terms.
