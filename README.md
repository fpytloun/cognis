<p align="center">
  <img src="ui/static/brand/cognis-mark-color.svg" alt="Cognis" width="128" height="128" />
</p>

# Cognis

**AI agents that do real work, on your own infrastructure.** A self-hosted
alternative to Claude Cowork and ChatGPT Work. Agents research, write code, use
a real browser, run scheduled workflows and build small apps from your data,
with the models you choose, cloud or local. You review the results from your
desk or your phone.

<p align="center">
  <a href="https://cognis.run/">
    <img src="docs/assets/images/cognis-landing-hero.webp" alt="Cognis: an agent turns a request into a daily workflow that runs without a model until it needs judgment, then updates a document" width="960" />
  </a>
</p>

[Website](https://cognis.run/) ·
[Live demos](https://docs.cognis.run/showcase/) ·
[2-minute video](https://youtu.be/fjPwNEow7h4) ·
[Docs](https://docs.cognis.run/) ·
source-available (BSL 1.1, Apache 2.0 from 2030)

## What makes it different

- **Agents build apps, not only answers.** Results are versioned documents:
  reports, dashboards and micro apps on top of data in object storage and
  DuckDB, with revisions and comments you send back to the agent. I run my
  family finance, a car service book, coffee ratings and a family tree this
  way. Documents export to one HTML file: a static snapshot, or a live app
  with its data and DuckDB running in the browser. [Open the demos](https://docs.cognis.run/showcase/).
- **Workflows that do not waste tokens.** Steps can be deterministic tool
  calls, Python programs and conditions. Agent steps run only where a step
  needs judgment, so an unchanged scheduled check finishes without starting
  an agent.
- **Open loops do not get lost.** An optional journal tracks commitments,
  reminders, things you wait for and watches. The agent that owns an item picks
  it up when it is due.
- **A crew, not a chatbot.** Agents have their own identity, memory, skills and
  tool boundaries. They delegate to each other in visible conversations.
  Projects share agents, documents and knowledge with other people.
- **Tools run where the work is.** The controller decides, executors do.
  Executors run shell, a real browser, LSP, MCP servers and optional local
  inference on your laptop, in a home lab or in a throwaway container. Skills
  and tools move between them. Agents get references rather than raw secrets,
  and authorized tools resolve them only when needed.
- **Your models, costs under control.** OpenAI, Anthropic,
  OpenAI-compatible APIs, LiteLLM or Ollama, with routing and failover.
  Cognis also works as an OpenAI-compatible proxy and shows cost down to each
  task and conversation.
- **A Python kernel for agents.** Agents run Python with nested tool calls to
  process large data and many tool results without pushing all of it through
  the model.
- **Chat where you are.** Installable web app, a macOS app, and channels such
  as Signal and iMessage via BlueBubbles. Send long work to background tasks
  and keep chatting.

Guardrails and memory are separate services: [Intaris](https://github.com/cognisrun/intaris)
checks tool calls against what you asked for (on by default), asks for approval
on risky actions and keeps an audit trail. [Mnemory](https://github.com/cognisrun/mnemory)
gives agents long-term memory.

Cognis is not a minimal single-binary tool. It runs as a few services and is
built to scale from one person to a team.

## Compared with Claude Cowork and ChatGPT Work

They are polished hosted products. Cognis is for people and teams who want
their data, their models and their infrastructure.

| | Cognis | Claude Cowork | ChatGPT Work |
|---|---|---|---|
| Where it runs | Your server, home lab or cloud account. Executors on any machine you connect. | Anthropic cloud. Team and Enterprise can run sessions in a local VM. | OpenAI cloud. The desktop app can use local files and apps. |
| Where data lives | Your databases and object storage. Model calls go to the provider you configure. | Your Claude account in Anthropic's cloud. Local folders stay local. | Your ChatGPT workspace in OpenAI's cloud. Data residency on Business and up. |
| Models | OpenAI, Anthropic, OpenAI-compatible APIs, LiteLLM or Ollama, with routing and failover. | Claude models. | OpenAI GPT models. |
| Price model | Free to self-host for internal use (BSL 1.1). You pay your model provider, or nothing with local models. | Subscription from $20 a month, Team per seat, usage limits. | Subscription from $20 a month, Business per seat, usage credits. |
| Setup | You run a few services with Docker Compose and keep them updated. | Nothing to run. Sign in. | Nothing to run. Sign in. |

Vendor facts from their own documentation and pricing pages, checked 9 December
2026. Plans change; check the vendor before you decide.

<p align="center">
  <a href="https://youtu.be/fjPwNEow7h4">
    <img src="docs/assets/images/cognis-video-poster.webp" alt="Watch the Cognis overview video (2 minutes)" width="960" />
  </a>
  <br />
  <sub><a href="https://youtu.be/fjPwNEow7h4">Watch the 2-minute overview on YouTube</a></sub>
</p>

## Quick start

Start a fresh local installation with Git and Docker Compose. Compose pulls
the release in `COGNIS_IMAGE_TAG` from `.env.local`.

```bash
git clone https://github.com/cognisrun/cognis.git && cd cognis
cp .env.local.example .env.local
docker compose --env-file .env.local -f compose.local.yml -f compose.published.yml up -d --no-build --pull always --wait cognis mnemory intaris qdrant
docker compose --env-file .env.local -f compose.local.yml logs cognis
```

Open the one-time setup URL from the logs to create your admin account, then follow [Getting Started](docs/guide/getting-started.md) to configure a provider, connect an executor and create your first agent.

To build from source instead (requires BuildKit), replace the `up` command with `docker compose --env-file .env.local -f compose.local.yml up -d --build --wait cognis mnemory intaris qdrant`.

## Screenshots

The screenshots use Lumen, a fictional lighting company with a crew of four
agents: Atlas coordinates, Forge writes code, Iris writes and researches, and
Vela runs operations.

### Results you can review

Agents deliver structured documents with metrics, charts and figures. Select
any part of a result, comment on it, and send the feedback straight back to the
agent.

<p align="center">
  <img src="docs/assets/screenshots/rich-overview.png" alt="Rich launch plan with audience metrics and an autumn illustration" />
</p>

![Selecting a figure in a document, commenting on it and sending the feedback to the agent](docs/assets/screenshots/work-feedback.gif)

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

[See the complete product showcase](https://docs.cognis.run/showcase/) and the
[documentation site](https://docs.cognis.run/). Compare the
[appearance families in Light and Dark](docs/guide/appearance.md#appearance-gallery).

## Architecture

Cognis separates the **controller** from **executors**. The controller is the brain: it owns users, agents, conversations, workflows, memory context, guardrails, routing, and the UI. Executors are the hands: they run tools, browsers, shells, LSPs, MCP servers, and optional local inference wherever the work should happen: on your laptop, in a private network, or in the cloud.

<p align="center">
  <img src="docs/assets/images/cognis-cloud-native-agent-os.svg" alt="Cognis cloud-native Agent OS architecture" />
</p>

![Cognis ecosystem overview](docs/assets/images/cognis-ecosystem-overview.svg)

| Data | Owner | Storage |
|------|-------|---------|
| Users, agents, projects, tasks, workflows, secrets, settings | **Cognis** | Cognis DB |
| Conversation and session metadata | **Cognis** | Cognis DB |
| Session content, tool-call audit, guardrails decisions | **Intaris** | Intaris DB + event store |
| Long-term memories and recall artifacts | **Mnemory** | Mnemory stores |
| Tool execution state, browser profiles, local workspaces | **Executor** | Executor host, optional persistent volume |

The important rule is simple: **the controller decides, executors do**. Even local development uses the same conceptual boundary. This is what lets Cognis run as a cloud-native controller while moving risky, stateful, or network-local work to executors.

## Other installs

- **Python (3.12+):** Run `pip install cognis-controller "cognis-executor[full]"`, or use `uvx cognis-controller` and `uvx --from 'cognis-executor[full]' cognis-executor`. See [Deployment](docs/guide/deployment.md) for companion services and [Executors](docs/guide/executors.md) for connection options.
- **Published Docker images:** `ghcr.io/cognisrun/cognis` ships the controller and UI; `ghcr.io/cognisrun/cognis-executor` runs as a separate executor. See [Deployment](docs/guide/deployment.md) and [High Availability](docs/guide/high-availability.md).
- **macOS executor:** Run `brew install cognisrun/tap/cognis-executor`, `cognis-executor configure` and `cognis-executor start`. The executor uses system Google Chrome and runs as a per-user launchd service; see the [macOS executor guide](docs/guide/macos-executor.md).

## Features

- **Streaming chat:** Live replies, tool activity, todos, approvals, delegation and search.
- **Agent identity:** Instructions, avatars, model overrides, skills and scoped tool access.
- **Projects:** Shared agents, knowledgebases, documents and read-only conversation history.
- **Library:** Artifacts, versioned deliverables and access-controlled sharing.
- **Hooks:** Reusable reminders and background actions tied to agent lifecycle events.
- **Tasks and workflows:** Dependencies, priorities, step runs, gates, reruns and schedules.
- **Executors:** In-process, subprocess and WebSocket execution with optional persistent workspaces.
- **Browser and web:** Search, fetch or crawl pages, or drive a real browser with saved profiles.
- **Tools:** Built-in shell, LSP, artifact and document tools plus MCP integrations.
- **Skills:** Versioned instructions, assets and tool bundles loaded on demand.
- **Memory and knowledgebases:** Mnemory recall and optional Qdrant hybrid search over artifacts.
- **Guardrails and credentials:** Intaris evaluation and audit, approvals and encrypted secrets.
- **Channels:** Signal, iMessage via BlueBubbles, and other messaging integrations.
- **Mobile:** Installable web app with offline caching, queued uploads and compact chat windows.
- **Inference:** Authenticated OpenAI-compatible API, routing, recovery and provider health.
- **Notifications:** In-app inbox with approval, task-failure and provider-recovery actions.
- **Operations:** Setup diagnostics, executor tokens, metrics, admin CLI and systemd templates.

[Read the release history](CHANGELOG.md). In the app, open **Docs → What's new**
to compare versions and review upgrade notes. Contributors maintain release
fragments as described in [changelog.d](changelog.d/README.md).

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
`embedding` route. Qdrant runs as a server (`COGNIS_KNOWLEDGEBASE_QDRANT_URL`)
or embedded in a single controller process (`COGNIS_KNOWLEDGEBASE_QDRANT_PATH`).
See [`docs/specs/knowledgebase.md`](docs/specs/knowledgebase.md)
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
[docs.cognis.run](https://docs.cognis.run/), including
[live demos](https://docs.cognis.run/showcase/) of documents built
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

## License

Business Source License 1.1.

- Free for your own internal business operations, including internal deployment
- Modifications and redistribution allowed when not used commercially
- Converts to Apache License 2.0 on 2030-03-15

See [`LICENSE`](LICENSE) for the full terms.
