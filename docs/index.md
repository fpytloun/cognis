---
title: Cognis
hide:
  - navigation
---

<p align="center">
  <img class="off-glb" src="brand/cognis-mark-color.svg" alt="" width="96" height="96" />
</p>

# Cognis

**A self-hosted workspace where AI agents do real work.** Think of a private
ChatGPT or Claude workspace that runs on your own infrastructure with the
models you choose. Agents research, write code, use a real browser,
run scheduled workflows and build small apps from your data. You review the
results from your desk or your phone.

[Live demos](showcase/index.md) ·
[2-minute video](https://youtu.be/fjPwNEow7h4) ·
source-available (BSL 1.1, Apache 2.0 from 2030)

<div class="home-actions" markdown="1">

[Get started](guide/getting-started.md){ .md-button .md-button--primary }
[See live demos](showcase/index.md){ .md-button }
<a href="https://github.com/cognisrun/cognis" class="md-button home-actions__github" aria-label="Cognis on GitHub">
  <svg aria-hidden="true" focusable="false" viewBox="0 0 24 24">
    <path d="M12 2A10 10 0 0 0 2 12c0 4.42 2.87 8.17 6.84 9.5.5.08.66-.23.66-.5v-1.69c-2.77.6-3.36-1.34-3.36-1.34-.46-1.16-1.11-1.47-1.11-1.47-.91-.62.07-.6.07-.6 1 .07 1.53 1.03 1.53 1.03.87 1.52 2.34 1.07 2.91.83.09-.65.35-1.09.63-1.34-2.22-.25-4.55-1.11-4.55-4.92 0-1.11.38-2 1.03-2.71-.1-.25-.45-1.29.1-2.64 0 0 .84-.27 2.75 1.02.79-.22 1.65-.33 2.5-.33s1.71.11 2.5.33c1.91-1.29 2.75-1.02 2.75-1.02.55 1.35.2 2.39.1 2.64.65.71 1.03 1.6 1.03 2.71 0 3.82-2.34 4.66-4.57 4.91.36.31.69.92.69 1.85V21c0 .27.16.59.67.5C19.14 20.16 22 16.42 22 12A10 10 0 0 0 12 2"/>
  </svg>
</a>

</div>

<div class="promo-video">
  <a class="promo-video__play" href="https://youtu.be/fjPwNEow7h4" aria-label="Play the Cognis overview (2 minutes)">
    <img class="off-glb" src="assets/images/cognis-video-poster.webp" alt="" width="1280" height="720" />
    <span aria-hidden="true">▶</span>
  </a>
</div>
<p align="center"><sub><a href="https://youtu.be/fjPwNEow7h4">Watch the 2-minute overview on YouTube</a></sub></p>

Cognis separates the **controller** from **executors**. The controller is the
brain: it owns users, agents, conversations, workflows, memory context,
guardrails, routing, and the UI. Executors are the hands: they run tools,
browsers, shells, LSPs, MCP servers, and optional local inference wherever the
work should happen: on your laptop, in a private network, or in the cloud.

![Cognis cloud-native Agent OS architecture](assets/images/cognis-cloud-native-agent-os.svg)

## What makes it different

- **Agents build apps, not only answers.** Results are versioned documents:
  reports, dashboards and micro apps on top of data in object storage and
  DuckDB, with revisions and comments you send back to the agent. I run my
  family finance, a car service book, coffee ratings and a family tree this
  way. Documents export to one HTML file: a static snapshot, or a live app
  with its data and DuckDB running in the browser. [Open the demos](showcase/index.md).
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

## A look inside

The screenshots use Lumen, a fictional lighting company with a crew of four
agents. Explore the workspace in the [product tour](showcase/index.md#product-tour),
or open real Cognis exports in the [live demos](showcase/index.md).

![Cognis dashboard with agents, upcoming schedules, finished tasks and conversations waiting for review](assets/screenshots/dashboard.webp)

Agents deliver structured documents with metrics, charts and figures. Select
any part of a result, comment on it, and send the feedback straight back to the
agent.

![Selecting a figure in a document, commenting on it and sending the feedback to the agent](assets/screenshots/work-feedback.gif)

Follow running sessions, check activity and review changes from the
installable mobile app.

<p align="center">
  <img src="assets/screenshots/mobile-conversations.webp" alt="Mobile conversation list with an agent working" width="32%" />
  <img src="assets/screenshots/mobile-ongoing-work.webp" alt="Mobile overview with a running session" width="32%" />
  <img src="assets/screenshots/pwa-chat.webp" alt="Mobile chat with file edits and command activity" width="32%" />
</p>

## Where to go next

| Guide | What it covers |
|---|---|
| [Getting Started](guide/getting-started.md) | First-run setup for Mnemory, Intaris, Cognis, a provider, an executor, and your first agent |
| [Local Compose Deployment](guide/local-compose.md) | Single-instance local deployment with every companion service |
| [Architecture](guide/architecture.md) | The cloud-native controller/executor split and companion services |
| [Using Chat](guide/using-chat.md) | Streaming chat, tool calls, escalations, delegation, todos, and recovery |
| [Managing Tasks](guide/managing-tasks.md) | Task board, workflow runs, approvals, deliverables, and revisions |
| [Rich Deliverables](guide/rich-deliverables.md) | Structured durable outputs: reports, dashboards and micro apps |
| [Executors](guide/executors.md) | Choose where tools run, configure browser automation, and route tools safely |
| [Deployment](guide/deployment.md) | Docker, systemd, remote executors, TLS, backups, and production hardening |

Cognis is source-available under the Business Source License 1.1 and converts
to the Apache License 2.0 on 2030-03-15. See the
[license](https://github.com/cognisrun/cognis/blob/main/LICENSE) for the full terms.
