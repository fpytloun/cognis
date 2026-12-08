# Showcase

Open real Cognis exports in the [live demos](#live-demos), then see how the app
works in the [product tour](#product-tour). Both use fictional data. The tour
follows Lumen, a fictional lighting company, in the Porcelain Light appearance.
Its conversations, code changes and costs are seeded; replies that stream live
come from a local mock model.

## Live demos

Agents built these dashboards and micro apps in Cognis. The files are unmodified
exports: you can open them in your browser without a Cognis server or account.

<!-- showcase-gallery -->

### Snapshot or live app

Cognis exports a document in two forms:

- **Snapshot** (Download → Single HTML): a small static file showing the document as it was at export time. You can switch pages, sort tables and open row details. The filter line shows what the snapshot contains.
- **Live app** (Download → Live app): the complete document with its data and a DuckDB engine running in your browser. Pages, filters, search, charts, the map, the calendar and the family tree work as in Cognis, even offline. Size is 20–25 MB. Exporting a live app needs edit access to the document, because the file contains all of its data.

Neither form includes comments, actions or document chat, which need a running Cognis.

## Product tour

### Start from the dashboard

The dashboard shows your agents, upcoming schedules, recently finished tasks
and the conversations waiting for you.

![Dashboard with agents, schedules, tasks and conversations](../assets/screenshots/dashboard.webp)

Press **Ctrl+K** (or **⌘K**) to search tasks, schedules, conversations and
documents from anywhere.

![Command palette search results](../assets/screenshots/command-palette.webp)

### Use workspace windows

Open conversations and documents as windows on the dashboard and switch
between them from the dock.

![Opening and switching dashboard windows](../assets/screenshots/dashboard-windows.gif)

![Dashboard conversation in a managed window](../assets/screenshots/desktop-window-activity.webp)

![Dashboard conversation and Rich document in managed windows](../assets/screenshots/desktop-window-deliverable.webp)

### Keep agents one click away

Pin a conversation and its agent stays at the right edge of every page. Click
the avatars to spread them, pick an agent and continue in a compact chat. Each
agent keeps its main conversation and pinned topics as tabs. See
[Pinned conversations](../guide/projects.md#pinned-conversations).

![Pinned agent avatars and a compact chat over the Library](../assets/screenshots/pinned-chats.webp)

![Opening pinned agents from any page and switching between them](../assets/screenshots/pinned-chats.gif)

The [macOS app](../guide/macos-companion.md) shows the same pins as floating agent
icons on the desktop, over any application and with the main window closed.

### Review results

Open a deliverable to inspect its metrics, figure and chart. A separate HTML
artifact can provide an interactive preview.

![Rich launch plan](../assets/screenshots/rich-overview.png)

![Interactive HTML launch planner](../assets/screenshots/interactive-html.png)

Select any part of a result, comment on it and send the feedback to the agent.
Comments stay attached to the revision they refer to.

![Commenting on a figure and sending the feedback](../assets/screenshots/work-feedback.gif)

![Source-bound comment and agent reply](../assets/screenshots/document-comments.png)

![Document revision picker](../assets/screenshots/document-revisions.png)

### Work in projects

A project collects its agents, conversations, tasks, schedules, resources and
knowledge.

![Project dashboard](../assets/screenshots/project-dashboard.webp)

Project members work together, and document owners can grant named people
comment access.

![Project members](../assets/screenshots/project-members.png)

![Named-person document sharing](../assets/screenshots/document-sharing.png)

### Inspect work

The conversation timeline reports exploration, file edits, commands,
delegation and system notices as they occur. The activity sidebar connects
those events to the complete work graph.

![Conversation with its activity overview](../assets/screenshots/desktop-workspace.webp)

The **Work** view groups files, commands, mutations, artifacts and
deliverables. Each command keeps its description, status, duration and output.

![Changed-file navigation and statistics](../assets/screenshots/work-file-navigation.png)

![Command history and output](../assets/screenshots/desktop-work-commands.webp)

Changed files remain inspectable beside the conversation. You can review the
exact diff without leaving the workspace.

![Conversation beside a Work source diff](../assets/screenshots/desktop-work-diff.webp)

![Expanded source diff](../assets/screenshots/work-expanded-diff.png)

### Track usage and cost

Usage shows cost and tokens by day, provider, model, agent, project and
conversation.

![Usage overview](../assets/screenshots/usage-overview.webp)

The cost flow follows spend from a project to its agents and the
conversations and tasks behind it. Click a day to drill into it, then click a
node to filter.

![Cost flow by project, agent and conversation](../assets/screenshots/usage-flow.webp)

![Drilling from an expensive day into the cost flow](../assets/screenshots/usage-drilldown.gif)

[Compare the appearance families](../guide/appearance.md#appearance-gallery).

### Continue from mobile

The installable mobile app shows active work directly in conversation history.

<p align="center">
  <img src="../assets/screenshots/mobile-conversations.webp" alt="Mobile conversation list with an agent working" width="32%" />
  <img src="../assets/screenshots/mobile-ongoing-work.webp" alt="Mobile overview with a running session" width="32%" />
</p>

Open the activity overview to see the focused session, context use, changed
files, command count, execution sessions and recent activity.

<p align="center">
  <img src="../assets/screenshots/mobile-activity-overview.webp" alt="Mobile activity overview with context use, changed files and commands" width="32%" />
  <img src="../assets/screenshots/mobile-work-files.webp" alt="Mobile Work view listing changed files" width="32%" />
</p>

The same overview can be scrolled to recent activity:

![Mobile recent activity with commands and changed files](../assets/screenshots/mobile-activity-recent.png)

<p align="center">
  <img src="../assets/screenshots/mobile-command-output.webp" alt="Mobile Work view with a source diff" width="32%" />
  <img src="../assets/screenshots/mobile-work-diff.webp" alt="Mobile Work view with a source diff" width="32%" />
</p>

### Configure the workspace

Executors bring tools close to the systems that they operate. Configure
browser automation, shell access, language servers, MCP servers and skills
for each environment.

<p align="center">
  <img src="../assets/screenshots/executor-browser-tools.webp" alt="Executor browser automation settings" width="49%" />
  <img src="../assets/screenshots/tools-skills.webp" alt="Tools and skills registry" width="49%" />
</p>

The executor's tools and runtime capabilities are shown in a separate tab:

![Executor tools and runtime capabilities](../assets/screenshots/executor-tools.png)
