---
title: Cognis
hide:
  - navigation
---

<p align="center">
  <img class="off-glb" src="brand/cognis-mark-color.svg" alt="" width="96" height="96" />
</p>

# Cognis

**Cloud-native Agent OS for self-hosted AI agents.** Cognis is not only a place
to chat with agents. It is a workspace where agents perform, coordinate, and
expose real work. Use it at your desk, at home, or from your phone.

[Get started](guide/getting-started.md){ .md-button .md-button--primary }
[See live demos](showcase/index.md){ .md-button }
[GitHub](https://github.com/fpytloun/cognis){ .md-button }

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

Cognis works with companion services for memory and guardrails:

- [Intaris](https://github.com/fpytloun/intaris) for guardrails, audit, and session content
- [Mnemory](https://github.com/fpytloun/mnemory) for persistent memory and recall

## Why Cognis

- **Agent work should not block chat.** Research, coding, browser sessions, and
  multi-step tasks can run in background workflows while the main conversation
  stays responsive.
- **Tools should run near the thing they touch.** A cloud controller can
  orchestrate an executor in your home lab, a customer VPC, a CI runner, or a
  disposable container.
- **Browser use should be real.** Executors can drive Playwright/Patchright
  browsers, keep persistent local profiles, inspect pages, click, type, submit
  forms, save screenshots, and behave closer to a human using a site than a
  simple HTTP scraper.
- **Memory and safety should be first-class.** Cognis integrates Mnemory for
  long-term recall and Intaris for guardrails, approvals, audit, and session
  history.
- **Work should be structured.** Tasks, workflows, gates, deliverables,
  revisions, schedules, and project context make agents useful for repeatable
  operations instead of one-off prompts.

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
[license](https://github.com/fpytloun/cognis/blob/main/LICENSE) for the full terms.
