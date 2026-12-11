# Changelog

All notable changes to this project will be documented in this file.

<!-- towncrier release notes start -->

## [0.23.0] - 2026-12-11

### Added

- Custom blocks can reference published images and WOFF2 fonts with `assets: {name: artifact_id}` instead of inlining them; the view gets them as `cognis.assets[name]`, a `--cognis-asset-<name>` CSS property and a font family, authorized like the document's data sources.
- Custom views can run low-risk actions with one click: an action with `confirm_in_view: false` skips the viewer's confirmation dialog for everyone who may act. Identical requests join a queued, running, or just-started run rather than starting a duplicate.

### Fixed

- One-click Rich actions run again after the five-second debounce unless the workflow action declares `idempotent: true`. This lets repeat actions such as toggles work normally. Opted-in actions reuse a completed result only if the workflow definition still matches the one that ran. Identical queued or running requests still join.
## [0.22.3] - 2026-12-11

### Added

- Agents can run a Rich document's declared actions with `deliverable_action_run` and follow the run with `deliverable_action_get`. A run needs write access to the document, uses its latest revision, is evaluated by Intaris first and is recorded in the document's action history as the person's own run.
- Agents can preview a published document's custom block with `deliverable_custom_preview`: it writes a private standalone HTML page with the block's runtime, evaluated data, libraries and source that the executor browser can open, click and screenshot. Requests the view makes are recorded instead of run.
- `artifact_write` with `draft=true`, an `art_`/`dlv_` `supersedes` and `patch` or `edits` starts a private draft from that published revision with the changes applied, without saving and re-uploading the document.
- Knowledgebase vector search now works without a Qdrant server. Set `COGNIS_KNOWLEDGEBASE_QDRANT_PATH` to a directory and the controller keeps the vectors in an embedded Qdrant store with the same hybrid retrieval. This suits single-machine installs; one controller process owns the directory, and a second process on it makes the controller refuse to start. High-availability and multi-replica deployments still need a Qdrant server, which remains the default.
- Custom Rich blocks can open external links: `cognis.openLink(url)` opens an http(s) page in a new tab after a click inside the view, limited to the hosts the block declares in `links`.
- Rich deliverables have a `video` block that embeds a YouTube (privacy-enhanced) or Vimeo player from a video ID or URL. The video and its caption can follow a document param through a binding, an empty value shows a quiet empty state, and exports show a thumbnail and a link instead of the player.
### Changed

- The controller and executor packages now require LiteLLM `>=1.82.6,<1.83`, the version the container image has always shipped. Native installs from PyPI previously resolved the newest LiteLLM (1.113.1), which Cognis has not been qualified against. A native install now runs the same LiteLLM as the image; raising the range is a deliberate, tested change.
- When an agent keeps reading, searching or listing files through `bash` (`cat`, `sed -n`, `grep`, `find`, `ls`) while the file tools are available, it now gets a short hint pointing to `read`, `grep`, `glob` and `list_directory`. The hint appears after three such calls and at most once every 25 cycles. It never blocks a command.
### Fixed

- A custom block with a transparent background no longer shows a white (or dark) rectangle behind its content in the Cognis apps. The block frame and the viewer iframe around it now declare the same colour scheme in every client, so the block sits on the document surface in light and dark.
- A custom block no longer shows a dark square rectangle behind its rounded cards in dark mode. The view's page is now transparent by default in light and dark, so the block sits on the document surface like a native block; a view that wants an opaque background sets `html { background: var(--cognis-surface) }` itself.
- A deterministic `tool_call` step in a task no longer fails with "Deterministic tool execution timed out." when its executor already accepted the call. The task now waits for the executor's stored result, for example after a brief executor disconnect, and that result decides the step: it succeeds if the command succeeded. A call that timed out before it reached an executor still fails as timed out.
- WebSocket executors no longer write every tool result to their receipt journal. They record only a small acceptance marker per call and keep a result on disk only when its delivery may have failed, until the controller acknowledges it or 24 hours pass, within a 256 MiB cap. This removes the database lock contention, lost results and keepalive disconnects that a large journal caused.
- The OpenAI-compatible `/v1/embeddings` and `/v1/chat/completions` endpoints now treat an explicit `null` for `encoding_format`, `stream` and `n` as omitted instead of rejecting the request. Clients such as LiteLLM send these nulls, so one Cognis instance can now use another as an embeddings or chat provider. Other unsupported values are still rejected.
- The OpenAI-compatible `/v1/embeddings` and `/v1/chat/completions` endpoints now accept the standard `user` field and ignore it. It is not forwarded to the model provider and not recorded, so clients that always send it no longer fail.
- Knowledgebase indexing no longer needs a controller restart after you configure the embedding model. The indexer starts whenever the vector backend is healthy and checks for the embedding route on every poll, so documents added before the route existed stay queued and are indexed once it is set.
- Rich dashboards whose working area is a custom block are valid micro apps without the metric and table minimums or dashboard slot hints, and a `data_table` counts as a dashboard data block. Bindings over an empty selection (`first`/`last` of nothing is null) leave their block empty instead of failing the write, an empty bound markdown block renders nothing, `data_table.rows` may bind a JSON array of objects with extra fields, and a failed binding now names the block and the cause.
### Upgrade notes

- Stop the old executor before upgrading. On first start, the new executor copies acceptance markers and unacknowledged completed results from `calls.sqlite3` to `dead_letters.sqlite3`. Allow room for both files during the copy. Imported results stay recoverable for 24 hours or until acknowledged. Remove `COGNIS_EXECUTOR_RECEIPT_MAX_BYTES` and `COGNIS_EXECUTOR_RECEIPT_MAX_CALLS` from executor service environments; they no longer have any effect.
## [0.22.2] - 2026-12-10

### Added

- Executors have a new `browser.extra_args` setting (Settings, Executors, browser options) that adds Chrome switches to every browser launch on that executor, for example to enable GPU-accelerated WebGL on a host with a supported graphics driver.
- Browser agents can handle security checks and archive image viewers. `browser_open` waits for a Cloudflare check to clear and, when it asks for the checkbox, returns the widget position for the new `browser_pointer` tool, which moves, clicks, scrolls the wheel and drags with human-like movement at viewport, element or frame coordinates, including cross-origin frames. `browser_click` and other selector targets now reach plain icon elements, `browser_snapshot` lists frames and pointer-cursor controls, and `browser_screenshot` can capture an element or region and save it as a file instead of attaching it. Sites listed in the executor's new `browser.site_pacing` setting are browsed at a human pace with one session per site, an image byte budget, a local image cache and automatic cooldowns after HTTP 403, 429 or 503 responses and overload notices.
### Changed

- The `cognis-controller` source distribution now contains the Python sources and the built web UI instead of the `ui/` and `docs/` sources, keeping it under the PyPI file size limit; releases check every distribution against that limit before uploading.
- Chat goals (`/goal`) now stop pushing an agent that keeps reporting it is blocked. The evaluator sees its own last five verdicts on the goal, with the reply each one judged, so it no longer asks again for steps the agent has already reported as blocked. It accepts a stop rule written into the condition, such as "until you are blocked", and when nothing more can be done without the user it pauses the goal with what is needed instead of ending it, so `/goal resume` continues once that is supplied. The default turn limit (`goal.default_max_turns`) is now 5 instead of 20 for new installations; existing installations keep their stored value until it is changed in Settings. Each goal turn and goal outcome now appears in the chat as a Goal card that shows the turn count and the evaluator's full feedback.
- Decision buttons on Cognis Journal notice cards now record the choice in the journal directly instead of starting a follow-up conversation. The journal guard accepts a decision only from a person and only when it changes the choice, its time, the owner, `next_at` and the state; the new revision wakes the item's handler right away (in quiet hours for that decision only), and the handler carries out a choice made by the journal owner as an explicit instruction for that option. Re-run `journal_setup` on an existing journal to install the new guard and handler instructions.
- Cognis, Intaris, and Mnemory installation examples now use the public images under `ghcr.io/cognisrun`. Previously published images remain available at their existing addresses.
- `python_execute` and workflow program steps without an explicit limit now run up to 300 seconds by default, and accepts `limits.wall_seconds` up to 3600 seconds, the same as a foreground `bash` command; the limit is documented in the tool schema and a timeout error names the limit and how to raise it. Skill tool files may also declare up to 3600 seconds. Executors need the update for the new limits.
- Shared links are shorter and easier to pass around. Every public link now starts with `/s/` (comment links carry a short token instead of `/feedback#…`), and "Copy link" gives a private `/d/<id>` link that opens the newest revision of the document (`?rev=N` opens a specific one). A signed-in person who opens a public link of a document they can already read lands in their own view of it. Existing links keep working.
- The `cognis-controller` package on PyPI is much smaller. It no longer bundles the documentation screenshots and diagrams, so its in-app docs show each image's description instead; the Docker image still includes them, and Cognis never fetches them from another host. The UI also ships each compressed asset once (Brotli), and browsers without Brotli, such as those on plain-HTTP LAN installs, still get gzip responses.
- Executor code intelligence for TypeScript and JavaScript now uses TypeScript 7's native language server, and `.vue` files use Vue language tools 3 together with a TypeScript plugin server, giving template and script hover and definitions. A `tsc` older than the pinned version on PATH is no longer started; the executor uses its pinned install instead.
### Fixed

- Background shell output preserves lines split across reads when moving a running command to the background, without withholding live progress that has no newline.
- Native refresh-token rotation preserves the account, session family, and authentication version when it creates a successor session.
- Conversations with another user's agent now show when the agent is working, like any other chat: the composer and avatar spin, the running turn shows its tool groups without their contents, and replies sent meanwhile wait in the normal queue, where they can be deleted. Updates arrive live instead of being polled every five seconds.
- Headed browser sessions in persistent site profiles now pass Cloudflare security checks instead of reloading the challenge forever. The browser locale and Accept-Language are applied as Chrome language settings rather than per-page emulation, and the browser keeps the host time zone unless one is configured. The bundled Patchright runtime is updated to 1.64.4.
- Public comment links no longer fail with "Public capability origin is not allowed" when Cognis runs behind a TLS-terminating reverse proxy.
- The macOS companion recognizes executor installations from both Homebrew taps and manages the service using the tap recorded in the installed receipt.
- The macOS companion loads Sparkle from the app bundle, without searching the Swift build toolchain.
- The development executor image includes both pinned Vue language servers for offline use. A language-server request timeout no longer abandons the package installer or lets a retry start a competing install.
- Background hooks are no longer judged by Intaris against the intention of the session that triggered them; the triggering session's policy restrictions still apply. Requires an Intaris version that supports `parent_alignment`.
- Executors now install a language server again when its pinned version or a pinned companion package changes, instead of reusing the earlier install from the LSP cache. The Go language server is updated to gopls v0.24.0, which builds with current Go releases; v0.17.1 no longer did.
- TypeScript and JavaScript code navigation works again on executors that install the TypeScript language server fresh. The installer and the development executor image now pin TypeScript 6.0.3, because TypeScript 7 no longer ships the `tsserver` that the language server needs.
- `office_render` now returns PPTX SVG previews and DOCX form-field JSON. OfficeCLI prints both modes instead of writing a file, so the tool previously failed with "did not produce the expected output file".
- The executor images no longer contact outside services when they start and register: LiteLLM uses its bundled model cost map, and the OfficeCLI version check at startup and `officecli` runs from `bash` skip OfficeCLI's update check. The minimal executor image now includes `uv`, so `UV_OFFLINE=1` stops skill and program dependency downloads in every executor image. Both image builds now start the application without network access and fail if it tries to reach the network. The deployment guide documents what the production images may contact and the settings that control each executor download.
- A task whose controller stopped while an executor tool call was still being authorized, for example during a rolling deploy, no longer fails with "Outcome of tool … is uncertain (missing_dispatch_identity)". Such a call never reached the executor, so the controller that recovers the task now runs a deterministic step's call once with a fresh admission, and an agent step reports the call as not run instead of uncertain.
### Upgrade notes

- The executor browser no longer forces `en-US` page locale emulation, an `en-US` Accept-Language header or the `UTC` time zone by default; it uses the host's language and time zone. Set `browser.locale`, `browser.default_accept_language` or `browser.timezone_id` in the executor settings to choose other values.
- Executors with language-server auto-install disabled no longer use the TypeScript language server or gopls from earlier cached installs. Put the servers on PATH, or let the executor install them once with network access.
## [0.22.0] - 2026-12-09

### Added

- Published Cognis controller and executor Docker images now run natively on amd64 and arm64. The Docker Compose quick start selects the host architecture automatically.
- The documentation now has a public website at https://fpytloun.github.io/cognis/ with the user guides and a showcase of live demo documents exported from Cognis.
- The Cognis Journal skill adds an optional weekly improvement review and a shared way for briefs and other outputs to show an item once when it is new and again when it is due. `journal_setup` takes `review: {enabled, cron, agent_id}`: the review reads the last 7 days of check gaps, failing or quiet checks, repeatedly postponed items, recurring health problems and noisy triage sources without an LLM, and only when it finds some does the agent propose at most three concrete changes as decision items; it changes nothing until you approve. The new `v_notice` view gives every open item the times each output channel first and last showed it. Re-run `journal_setup` on an existing journal to install the view.
- Rich documents with data sources can be downloaded as a live app: one HTML file that works offline and on static hosting, with working pages, filters, search, charts, tables, maps, calendars and family trees, evaluated in the browser by DuckDB-WASM. Only readers who may change the document can download it, because the file contains all data of its sources; downloads are recorded in the audit log.
### Changed

- Cognis Journal items from a chat must name their conversation in `source_ref`, and the journal guard rejects one that does not. Items that continue work begun in a conversation list the artifacts holding the work state in `data.context`, and the handler reads the end of the source conversation and those artifacts before it acts, so a handler or task can continue the work and deliver the result back. Re-run `journal_setup` on an existing journal to install the new guard and handler instructions.
- Switching between runtime profiles that use the same Claude model but a different reasoning effort no longer rewrites the cached conversation history on models with per-message effort (Opus 5.5, Sonnet 5.5, Haiku 5.5, Fable and Mythos 5.1 and later). The new effort is sent at the point of the switch while the request's top-level effort stays at the session's first value, so the next request reads the whole history from the prompt cache. Other models, executor-routed providers and accounts that reject the change keep changing the top-level effort as before.
- Assigning an agent to a project no longer shares it with the project's members. Each assignment has its own **Share with members** option, off by default; the executor choice applies only to shared agents, and members see and use only shared agents.
- Agents now write short actionable task outputs (notices, reminders, decisions, briefs) as Rich notice cards instead of Markdown: status and lead, key facts with the related image beside them, invoice items for payments, one warning callout, a neutral draft reply, phone and e-mail links, and for decisions one button per option with the recommended one primary. The journal handler uses this composition after its setup is rerun.
### Fixed

- Keep oversized text attachments out of model requests and let `artifact_read` continue within long lines such as minified HTML.
- Deterministic workflow steps now retry transient Intaris outages without losing their recovery state. Unattended tasks fail after retries are exhausted when no calls need reconciliation, allowing later scheduled runs to proceed.
- Allow data SQL writes when a message includes comments.
- An image an agent references by its file ID in Markdown (`![QR Platba](art_…)`) now shows inline where the text places it, in chat replies, in Markdown deliverables and in delivered task results, instead of as alt text with the image only in the attachment list. A chat reply no longer lists that image a second time among its attachments, and a deliverable that shows a task's temporary output image keeps that image from expiring. Readers who cannot open the file still see the alt text.
- Managed channel conversations can now be granted `write_deliverable` and `attach_artifact`, and `agent_conversation_create_channel` accepts a `step_profile_id` whose tool rules are resolved once into the channel's immutable allowlist, alone or together with `allowed_tools`. Granted tools are shown directly to the channel agent, and only tools both the creating turn and the channel agent may call can be granted. A document the channel agent ends its turn with now reaches the participant: Cognis app participants receive it as a shared document, external channels as the usual document message.
- Downloading PDF, single HTML or Markdown now works for documents written by an agent in a managed work conversation: the download links carry the same chat scope as the document view, so the owner no longer gets "Deliverable not found".
- New chats no longer default to an agent shared through a project, or to the project selected in the chat list filter. Without an explicit choice they start with your own agent and only its default project; switching away from a project-only agent also clears the project it required.
- Downloaded HTML dashboards preserve document tabs so readers can switch pages offline.
- Keep the Rich document's live app export dialog above the fullscreen reader, and group document download formats under More → Download.
- Key-value facts in exported HTML and PDF Rich deliverables now render their inline Markdown, including `tel:` and `mailto:` links and bold text, as the web viewer does, instead of showing the raw syntax.
- Rich metric and stat cards in the same row now match the height of the tallest card, without changing how their content wraps.
- Rich deliverables render quoted and drafted text as neutral quotes instead of an accent-tinted box that read as a warning in the Paper and dark themes. Callouts in exported HTML and PDF now show their warning, critical and positive tones, link actions look like buttons, and figure captions sit centred directly under the image. Phone numbers and e-mail addresses written as `tel:` and `mailto:` links stay clickable in Rich documents and chat; other link schemes are still removed.
- Single HTML exports show the selected filters in a compact snapshot summary. Showcase Snapshot and Live app links open in a new tab.
- Bound infrastructure retries across changing dependencies while preserving tool recovery and confirmed-progress resets.
- Keep tasks waiting through transient executor, Intaris, and model outages for up to 12 hours without replaying uncertain work.
- Pause expired unattended tasks for reconciliation when their current attempt has unsettled tool calls.
- A task step whose events could not be recorded because Intaris stayed unavailable for more than a minute now waits in the step's infrastructure outage window and resumes automatically, instead of being treated as a step timeout.
- Interrupted task steps can recover classified read-only MCP calls safely, and MCP calls on receipt-capable WebSocket executors now retain dispatch identity for receipt reconciliation.
- A task step that compacted its conversation and was then interrupted with tool calls still pending now resumes in the compacted session and settles those calls there, instead of stopping with "Interrupted child execution lacks a consistent same-turn task/attempt/StepRun delegation proof". A task that a temporary Intaris outage (HTTP 429/5xx or a connection error) used to pause now retries on its own with backoff for about 50 minutes, and pauses for the owner only if the outage lasts longer.
- Initialize task crash-recovery classification metrics at zero so Prometheus can observe subsequent increases.
- Resuming a task while its paused run was still shutting down, or answering a step question, credential or sign-in request while the step waits, now also gives the next infrastructure outage a fresh 12-hour window. Cancelling or denying such a request keeps the existing window.
- Task steps interrupted after conversation compaction now retry in the current compacted session instead of creating a resume copy that can lose the step instruction.
- Task agent steps now resume a read-only tool call that never reached the executor by running it again under a fresh Intaris admission, instead of asking the agent to repeat it. Writes and calls with an unknown outcome are still never replayed, and a repeated call that Intaris already admitted is refused.
- The Usage "Cost by work type" chart no longer reports the whole range as scheduled tasks; scheduled and one-off task costs are now measured directly.
### Upgrade notes

- The upgrade keeps project agents shared in projects that have active members, and leaves the other assignments unshared, so adding a member later does not hand them the agent. Review the Agents tab of shared projects and turn sharing off where members should not use an agent.
## [0.21.0] - 2026-12-06

### Added

- Cognis now bundles the `cognis-journal` system skill: a shared DuckDB journal of open loops (commitments, waiting-for, reminders, watches, deadlines, events) with schema v2, an ownership guard checked on every write, a v1 to v2 migration that publishes one revision, check recipes, a collect program that commits its own changes, handler and collect workflow templates, and a localizable (English/Czech) dashboard.
- Lifecycle rules keep storage tidy: a person's rules and admin instance rules (enforced or default) trash old revisions, trash whole documents, expire unsent uploads or keep content, matched by conditions over metadata, labels, sizes, ages and last access. Rules run in monitor first, act only through Trash with its in-use check, skip anything restored from a rule's Trash for 30 days, leave what a running chat turn wrote until it finishes, and record every run; a chat holds only the latest revision of a document it wrote, so rules can thin revisions an agent keeps rewriting; an administrator can stop them all with `content.lifecycle_enabled`.
- Deleted documents and files now go to a restorable Trash, and nothing that is still in use can be deleted: an image, custom view or data source of a document, a knowledgebase source, a workflow step output, a schedule trigger, a running audio or video job, a chat attachment or a commented revision blocks the delete and is listed in the refusal, while plain links only warn. Trashed content is unavailable everywhere until it is restored, and is removed for good after `content.trash_retention_days` (default 7 days).
- `data_sql` can create a new DuckDB artifact: `CREATE TABLE` and `INSERT` statements with `save_as: {"format": "duckdb"}` publish every table the call created, with its constraints. In an executor session, `save_as` without `sql` publishes every table the session created.
- `data_sql` adds `current_actor()`, the agent or person running the batch, and DuckDB sources can define a `cognis_guard` view: when it returns a row after a batch, the batch publishes nothing and fails with that row's `problem` text.
- `data_sql` batches can change the schema of a DuckDB or SQLite source they write: `CREATE [OR REPLACE] TABLE|VIEW`, `DROP TABLE|VIEW` and `ALTER TABLE … ADD|DROP|RENAME COLUMN` or `RENAME TO`, named through the source alias. A migration publishes as one revision, and an agent can now create a `cognis_guard` view without uploading a file.
- Named inference routes have an explicit Private/Global visibility control. Global routes can mix shared and personal providers; each user is served only by the targets they may use, and the route editor marks every target as shared, private, or another user's.
- Library documents can carry labels, edited in the reader's Details by people with write access and set by agents through `artifact_set_labels` or a `labels` argument on `artifact_write` and `artifact_publish`. Details also shows when a document was last opened, and the Analysis tab groups documents by last opened. Administrators can turn access tracking off or change its granularity with `content.access_tracking_enabled` and `content.access_tracking_granularity_minutes`.
- Library → Lifecycle rules lets people create, preview, order, monitor and activate their own lifecycle rules and read each rule's run history with what every run moved, kept or skipped and why; administrators edit the instance rules, enforced or default, which show when their 7 days in monitor end. Agents manage their person's own rules with the `artifact_lifecycle_rule` tool, previewing a rule in the same turn before creating or activating it.
- The Library shows how much storage your content uses: a storage strip above the tabs and an **Analysis** tab with totals for latest revisions, older revisions and temporary uploads, the biggest and most revised documents, breakdowns by kind, purpose, file type and project, and bytes added per day. Projects can be analysed by anyone with a project role, and administrators can analyse the whole instance by owner without seeing other people's titles. The reader's Details shows the revision count and size of all revisions of a document.
- The Library's storage analysis now shows the real compression ratio and how much of the content is measured, plus stored bytes over time. A daily storage inventory records the stored size of every artifact and deliverable, writes daily usage snapshots and reports orphaned objects and records with missing objects without deleting anything; operators can run it at once with `cognis-controller artifacts inventory` and watch `cognis_storage_stored_bytes` and `cognis_storage_orphan_bytes`.
- The Library can now delete documents, files and single older revisions: a dialog shows what moves to Trash, which links will break and, when the content is in use, every use instead of a delete button. A Trash tab lists restorable entries with Restore and, for the owner, Delete now; a delete can be undone from its notice, and opening trashed content shows until when it can be restored. Agents get `artifact_delete`, `artifact_restore`, `artifact_trash_list` and `artifact_storage_summary` with the same checks; they cannot delete permanently.
- Agents acting for an instance administrator can manage instance lifecycle rules with `artifact_lifecycle_rule` (`level: instance`, `mode: enforced` or `default`): list, reorder, preview across everyone's content, create, update, delete and read run history. The administrator role is read from the person's account on every call; other agents get a clear refusal, and the same preview, monitor and 7-day activation gates apply.
- Assistant replies in Cognis chat automatically attach saved images referenced by artifact ID in Markdown, using the same access checks as explicit attachments.
- Rich documents can show a live `calendar` block: a month view and agenda of events from document data, with yearly anniversaries that show their number, category filters, search, a link to a document parameter, and adding or editing events through document actions.
- Rich documents can show a family tree: `family_tree` (pan-and-zoom tree of photo cards with animated refocusing, opening on each signed-in reader's own person through a `home` query), `person_profile` (person card with photo, life events, family, photos, notes, sources and edit actions), `person_grid` and `photo_grid`, plus person links in `data_table` columns. `transient` parameters stay out of remembered filters and `language` sets the labels the viewer writes.
- Rich documents can crop photos: rows with a photo accept an optional `photo_crop` (`[x1, y1, x2, y2]` in percent) that family-tree avatars show, and the new `image_crop` action input lets readers pan and zoom a square crop of a row's photo, with touch support on phones.
- Rich documents can show interactive maps of places with searchable, clustered points and actions for adding, moving, and editing them.
  Base map tiles are fetched through Cognis from OpenStreetMap; operators can change the source or disable tiles with `COGNIS_MAP_TILE_URL`.
- A Rich person card (`person_profile`) can list documents such as register entries, certificates and letters: PDFs and image scans granted to readers by the profile's `document_purpose`, shown with a first-page preview and buttons to open or download them, with section and row actions like the other sections.
- Workflow schedules can enable a precheck that runs the workflow's leading deterministic steps when the schedule fires and creates a task only when there is work; fires with nothing to do are recorded on the schedule as idle checks instead of empty tasks.
- Precheck schedules can run on document changes (`trigger_lineages`, also as trigger-only schedules) and wake at a time their precheck returns (`next_wake_at`); changes that arrive while a check or task runs collapse into one check afterwards, and an agent's follow-up turns in the owner's own chat keep the authority of the chain the owner started.
- Schedules can carry `vars`, a JSON object that their workflow and precheck read as `{{ vars.<name> }}`, and workflow templates can read `{{ task.agent_id }}`, so one stored workflow can serve several schedules and agents.
- Skills can ship tools as self-describing `<name>.cognis.py` files. A PEP 723 `script` block and a `cognis-tool` TOML block declare the description, parameters, output schema, allowed nested tools (including MCP selectors), text assets, limits, credentials and network hosts; Cognis derives the tool on every version write and rejects an invalid file with its path and line. The tool appears like any attached skill tool without `skill_load`, is evaluated by Intaris with its own arguments, and runs as a governed program in a fresh kernel that returns its single emitted value, with every nested call evaluated on its own. Tools can import plain `.py` helper modules of the skill, declare PEP 723 dependencies (prepared once per user and dependency set on the executor), and read declared credentials that only their kernel sees and that are redacted from everything they return.
- Task steps of your own primary agents can create and manage your tasks and workflows, so a scheduled handler can start a task when awaited work arrives. Such tasks report to your preferred channel unless the step names a conversation you own, record the task that created them, and are limited to three nesting levels and ten tasks per task. The tools are search-only by default, and step or task profiles can remove them.
- Every user can manage their own private named inference routes in Settings → Routing; global routes and task-type routing stay admin-only. Agent profiles that use a global route mixing shared and personal providers no longer report missing route metadata for users who cannot see the personal provider.
- Workflow program steps can call write-capable tools from their allowlist when the step sets `allow_side_effects: true`; read-only remains the default. Each nested call is evaluated on its own, write-capable calls run one at a time, and an interrupted program is never replayed.
### Changed

- Tasks and schedules that your own primary agent creates or changes in a conversation you started in your chat (`create_task`, `manage_schedules`, `compose_and_run_workflow`, `update_task`, `update_workflow`) now run workflow program steps like ones you configure in the UI, and each step run records which agent authorized it. Shared agents used by other people, other users' agents, unverified senders on an open channel, delegated agents, task steps and managed agent or channel conversations still cannot authorize program steps; a task created before this change keeps its origin when rerun, so create a new task instead.
- The built-in Cognis Coding skill now forbids secrets and private information in committed code, tests and fixtures, requires a failing reproduction test for bug fixes, and asks agents to verify APIs and packages, regenerate generated files with their tools, and report unrelated problems instead of fixing them in the same change.
- Journal checks now work with any read-only tool, including tools that return only text: `journal_add_check` shows a sample of the tool's output, tests the transform on the real output before storing it, and accepts an `empty_pattern` for the tool's own empty answer. A collect run fails a check whose output it no longer understands instead of reporting nothing, without dropping snapshot items. The `calendar`, `gmail-replies` and `gmail-search` recipes now ship for the Google Workspace MCP. `journal_setup` previews a new journal with `dry_run`, keeps current schedule settings and the export schedule when an input is omitted, and repairs or reports schedules whose prechecks are bypassed. `manage_schedules` lists each schedule's `creation_origin`.
- The journal now has exactly two jobs. Ingest checks also sweep new mail (new `gmail-triage` recipe), chats (`matrix-chats`) and Todoist activity (`todoist-activity`) and write triage items that point to new content without storing its text; the handler triages them in the same run as its other due items and turns what needs a later touch into journal items or calendar events. `journal_setup` takes `triage_rules`, the user's own triage rules for the handler, and updates an older journal's write guard. Sweeps never triage content older than their `j.cursors` floor, so a separate mail-and-chat triage workflow can be retired without re-triaging old content.
- Library storage analysis labels sizes as original (before compression) and shows the stored size after compression next to the compression ratio.
- A Rich document can now declare up to 128 actions instead of 24, and its document chat can be allowed to run all of them.
- The Rich family tree draws partners as couples with their children beneath them, siblings apart under their parents and half siblings under their own couple. `parents` rows accept an optional `relation` (`birth`, `adopted`, `step`, `foster`, `unknown`): adoptive, step and foster parents stand beside the birth parents with a dashed, labelled line. On phones the search and buttons sit in a bar above the tree, and the tree opens with the focused person and their parents in view.
- Library storage breakdowns are shown as pie charts of the five largest groups plus the rest, with the full ranked list one click away.
- Library storage breakdowns, including the admin's per-owner breakdown, now show bytes actually stored next to the original size.
- Bundled system skills can ship packaged assets, which Cognis publishes as a new skill version when they change.
- The `create_task`, `manage_schedules` and `compose_and_run_workflow` tool descriptions tell agents to keep the default delivery so failures get agent handling, and to choose inbox-only `in_app_notifications` or `direct` completion only when the user asks for it.
- Full tool outputs are now stored once, as temporary artifacts whose anchors live in the database, instead of an additional copy in the separate tool-output store. They follow `COGNIS_ARTIFACT_COMPRESSION` like other artifacts. `read_tool_output`, search and anchors, the full-output link and the artifact tools all read the same artifact, and an output stops being readable when its artifact expires or is deleted.
- Agents can manage workflows more simply. `update_workflow` accepts the output of `get_workflow` unchanged (null means unset) and can change single steps with `step_patches` instead of resending the whole workflow. Jinja in a `run` step prompt, such as `{{ steps.due.outputs.items | tojson }}`, is now rendered with earlier step outputs and given to the agent as untrusted step input; saving rejects a run prompt whose template does not parse. Task steps, workflow programs and schedule prechecks can read your own task and schedule status: `list_tasks` (now also filtered by `schedule_id`), `get_task`, and the read operations of `manage_schedules`, while schedule changes stay refused in read-only steps.
- GPT-5.6 Sol's API pricing metadata now reflects OpenAI's current standard, long-context, cached-input, batch, flex, and Fast rates for more accurate usage-cost reporting.
### Fixed

- Artifact compression (`COGNIS_ARTIFACT_COMPRESSION=zstd`) now compresses every object that is not compressed already, including databases such as DuckDB and SQLite files, tar archives, PDFs and other binary data stored as `application/octet-stream`; images, audio, video, archives and office documents stay as they are. The new `cognis-controller artifacts compress-backfill` command compresses existing objects in place, largest first, with a dry run that estimates the savings.
- `/btw` cards in long conversations now stay next to the message they were asked after, instead of trailing the newest messages until that part of the history is scrolled into view.
- `/btw` side threads and fork-mode hooks no longer fail with "Fork preamble anchor is outside the copy" in conversations that were compacted; context updates carried across compaction now replay before the request they belong to.
- A file shown in a forked chat now counts as in use there, so deleting the original chat no longer lets the file be moved to Trash while the fork still shows it.
- The chat attachments backfill no longer stops at a chat whose history has a permanent gap; it reads the messages around the gap and reports how many histories had one.
- The chat attachments backfill reads chats that failed once more at the end of a run, so a brief Intaris error no longer leaves the backfill unfinished.
- Chat no longer keeps a user message from a failed or cancelled turn at the end of the conversation after it was saved: checking that message's status failed with a server error, so the app could never confirm it.
- Text in task lists, deeper-indented nested lists, block quotes and fenced code blocks of chat messages can now be selected for Add comment and Explain, and selections may span horizontal rules and line breaks; comment markers no longer show over the open conversation list on phones.
- Selecting text in a chat message now always offers Add comment and Explain: also while the comment list is open, on the first selection in a message, and when the comment source finishes loading in the middle of a mouse drag.
- Sessions blocked by a subscription usage limit (Claude or ChatGPT) recover as soon as the provider monitor sees the account allowing requests again, for example after a plan upgrade, instead of waiting for the originally reported reset time.
- Nothing in use is removed automatically any more: a temporary upload that a document shows or links to, or that a schedule, comment, workflow or job uses, is kept instead of expiring after 24 hours, and a workflow step draft replaced by a later write keeps its content while another document, comment, job or its running task still uses it. A file reused in another chat now counts as in use there too. Saving a schedule trigger, comment, workflow, knowledgebase source or audio job, or attaching a file to a chat, now fails cleanly when the content it names was moved to Trash at the same moment, instead of both succeeding.
- `data_sql` now publishes a changed DuckDB or SQLite source as a freshly written file, so space left by deleted or updated rows no longer carries over into each new revision. DuckDB sources keep their constraints, sequences, indexes, views, macros, types and `cognis_guard`; the few sources that cannot be written again (for example rows referencing rows of their own table) are published as before. Rewriting renumbers DuckDB's implicit `rowid`, so guards that identify rows across writes should use stored keys. Saving tables with foreign keys through `save_as` no longer fails when DuckDB copied them in the wrong order. Executor-side calls get this after the executor is updated and restarted.
- A failing `data_sql` statement now returns the DuckDB error class and the index of the failing statement in the batch. Parser errors and common binding mistakes, such as an unknown column, table or function, also include DuckDB's message, bounded in length; other errors withhold the text because it can contain source or parameter values. Invalid arguments name the argument and the reason.
- A document action refused by its own SQL check now shows the check's message. When a `data_sql` statement calls DuckDB `error('...')`, the tool returns `sql_user_error` with that text, and the action run shows it to the reader instead of a generic failure. The text is limited to one line of 500 characters. Other DuckDB errors stay generic.
- `data_sql` can read local file sources on standalone executors again: the executor now installs numpy, which DuckDB needs for the `error()` function, and a source that cannot be loaded reports why (file not found, permission denied, a directory, an unsupported file type, or the DuckDB error class) instead of a generic message.
- `data_sql` and dashboard queries over artifacts have a 512 MB DuckDB buffer budget instead of 256 MB. An integrity view with dozens of `NOT IN` checks over a 4 MB DuckDB file no longer fails with `evaluation_memory_limit`: DuckDB kept up to about 8 MiB per hash-join input until the statement ended, however few rows it read.
- `data_sql` now runs a `PIVOT` whose columns come from the data, inside a query, as a bare `PIVOT` or `UNPIVOT` statement and with `save_as`, instead of failing with an internal error. A batch error after a `PIVOT` reports the index of the statement as written.
- A workflow tool step interrupted by a controller restart after its tool result was recorded now finishes with that recorded result instead of failing with a `ToolResult` validation error. A document action whose SQL check refused the change still shows the check's own message, and a successful write keeps its outputs without running again. If the stored full output cannot be read, the step waits and retries; if it is gone or changed, the step fails without running the tool again.
- Journal collect no longer fails when the checks' tool results are large together: each check now commits on its own and every write stays below the guardrail's argument limit. A failing program step now names its cause in the task and schedule status.
- When a managed agent conversation turn publishes a deliverable, the controlling agent now receives the deliverable ID, its title and the child's final message instead of the deliverable body, and `read_conversation_messages` reads only the conversation's own session lineage (an explicit session on `latest` or `from_start` reads just that session), so delegated child sessions no longer appear as the conversation's latest message.
- Matrix channel agents no longer re-upload their avatar each time the channel restarts, so rooms stop showing repeated "changed their profile picture" notices after deploys or controller failovers.
- Programs and deterministic tool steps now receive an MCP tool's structured result, so tools that return a human preview as text (such as Todoist activity) no longer fail with an invalid-JSON error; a failed call reports the tool's own error.
- Task results now present the deliverable written by a workflow step with an optional deliverable, such as the journal handler, as a rendered deliverable with its reference, instead of pasting its text into the outcome message.
- Fix program tool calls to FastMCP tools that return wrapped text results.
- Python programs can catch a failed nested tool call (`ToolExecutionError`) and continue, also in workflow program steps; an exception in program code keeps the kernel and its variables; after the kernel expired or the executor restarted, the next call runs in a fresh kernel instead of failing on `expected_generation`; and a finished Python execution block in chat collapses again like a shell command.
- Rich action photo uploads accept iPhone photos: JPEGs with an HDR gain map are no longer rejected as invalid images, and HEIC/HEIF photos are converted to JPEG when the input accepts JPEG.
- Metric blocks inside a Rich `dashboard` block now render in the web viewer like metrics anywhere else, with their unit, document number format, typed delta and detail, sparkline, tone and description, instead of a bare number.
- A live document written by a managed agent conversation now loads its data, photos, custom views and updates when you open it in that conversation or from your Library. Before, every block showed "Source unavailable" until a regular chat published the document; who else can read it is unchanged.
- Schedules with retry enabled no longer start a new run when a task fails at its approval gate (a timed-out or failed decision); only real execution failures are retried.
- Agents can configure document trigger lineages when creating or updating schedules, and remove them with an empty list.
- Library storage statistics now count saved artifacts, such as rendered videos, which were previously left out of totals and breakdowns.
- Workflow program steps now accept MCP tools that Cognis classifies as read-only, matching the tools the program can call at runtime, instead of rejecting every MCP tool before dispatch. Owner classification overrides still decide when set.
- Tools that a workflow program step calls are now evaluated by the guardrails on their own instead of failing as a mismatched workflow step declaration. A schedule set to retry failed tasks no longer retries early after a write step (`tool_call` or `program` with `allow_side_effects`) that started but did not complete, because its effects may have applied; reconcile them, or let the schedule run at its next regular time.
### Security

- Agent `create_task` and `update_task` calls now reject a `specific_conversation` destination that is missing or not owned by the acting user, matching the task API.
- Agents can no longer read another user's or another conversation's full tool output when a model provider reuses a tool call ID. `read_tool_output`, `search_tool_output`, the anchor tools, `tool_artifact:` references, the chat full-output view and task recovery now find a saved output only in the caller's conversation and the conversations it was forked from, and tool calls that arrive without an ID get a unique one.
### Deprecated

- `COGNIS_TOOL_OUTPUT_BACKEND`, `COGNIS_TOOL_OUTPUT_S3_*` and `COGNIS_TOOL_OUTPUT_MAX_SIZE_MB` are deprecated. They now configure only the read-only store of tool outputs saved by earlier releases, which empties itself within `COGNIS_TOOL_OUTPUT_TTL_HOURS`; they will be removed in a later release.
### Removed

- The instance setting `content.lifecycle_min_age_days` is removed: lifecycle rules no longer skip content younger than 7 days, and age now protects content only through a rule's own conditions. Existing values are deleted on upgrade.
### Upgrade notes

- Migration `210_trash_chat_flag` records on each Trash entry whether a rule deleted chat attachments explicitly; existing entries are not such deletes. On installations that had chats before chat attachments were recorded, files cannot be deleted or purged (`references_not_ready`) until the chat attachments backfill has completed once. After every controller runs this release, run `cognis-controller artifacts chat-attachments-backfill` in a controller pod. It reads each chat's history from Intaris, can be interrupted and rerun (a rerun resumes where the last run stopped without a failure), and exits with status 1 until it has read every conversation completely. New installations need no backfill.
- Migration `208_content_trash` adds the Trash and the document reference index. Deleting stays unavailable until every stored document revision is indexed; controllers do this in the background, or run `cognis-controller artifacts references-backfill` in a controller pod right after the upgrade.
- Stop every controller of the previous release before controllers of this release start (for example a recreate rollout): while an older controller runs, it still expires uploads and deletes replaced workflow drafts the old way, which can remove content a document uses. Migration `209_chat_attachments` records every chat a file is attached to; attachments made before this release are known only for the chat the file came from. The document reference index is rebuilt once after the upgrade (it now also records document API links inside text and generated chat file IDs); controllers do this in the background, and until it finishes deleting answers `references_not_ready` and upload expiry pauses. Run `cognis-controller artifacts references-backfill` in a controller pod to finish it right away. Replaced workflow drafts whose content earlier releases already deleted are removed on the first maintenance pass unless something still uses them.
- Update executors together with the controller: a `data_sql` session commit through an executor that does not yet check `cognis_guard` publishes nothing and fails with `executor_sql_unavailable`.
- Active lifecycle rules may now move content younger than 7 days on their next sweep. If a rule relied on that floor, add an age condition to it or switch it back to monitor before upgrading.
- Update and restart executors to run skill program tools that declare dependencies, `requires-python`, helper modules or credentials; executors advertise this as `program-environments-v1`. Older executors keep running program tools without them and answer the others with `program_runtime_outdated`; until they are updated, an explicit `skill_load` on them also installs a tool file's dependencies into the skill's shared environment. Deploy the controller before the executors. Dependency environments are stored under `$COGNIS_DATA_DIR/program_environments/` on each executor and need access to the package index the executor's `uv` or `pip` uses.
- The upgrade adds the `artifacts.anchor_manifest` column and the `ix_artifacts_source_call` index (migration `205_artifact_tool_output_manifest`, also applied by startup bootstrap). Replace all controller replicas together: while old and new replicas run side by side, an old replica cannot read tool outputs saved by a new one, so task recovery it performs for such a call waits or asks for attention. Outputs saved before the upgrade stay readable from their artifacts; the old tool-output store records no owner and is no longer read. Keep the existing `COGNIS_TOOL_OUTPUT_*` settings for now so its maintenance can remove old copies. Once `COGNIS_TOOL_OUTPUT_TTL_HOURS` (default 7 days) has passed, check that no `*.txt` or `*.anchors.json` objects remain directly under the old store's `tool-outputs/` prefix; a dedicated old bucket or directory can then be deleted, but never delete a bucket the artifact store also uses. Rolling back after the upgrade loses `read_tool_output` access to outputs saved in between; they stay readable as artifacts.
## [0.20.1] - 2026-11-29

### Added

- Rich line, area and sparkline charts with ISO date or datetime x values now use a proportional time axis with Grafana-style tick labels instead of evenly spaced categories, and charts accept `time_bucket` to group points into Grafana intervals (`auto`, `15m`, `1d`, `1M`, `>1h`, …) with a `last`, `first`, `sum`, `avg`, `min`, `max` or `count` aggregate and a `connect`, `null` or `zero` fill for empty buckets.
- Rich metric blocks can behave like a Grafana Stat panel: a numeric `delta` with `delta_unit` (`percent` or `value`) shows a direction arrow, sign and colour controlled by `delta_polarity`; `delta_detail` adds an explanation on hover or tap that exports print after the delta; and an optional `sparkline` (literal points or an `x`, `y` query, with `sparkline_time_bucket`) draws the trend under the value.
### Fixed

- Rich chart time axes label dates and months in the document locale, add the year where the range crosses into a new year and label quarterly steps and 3-month buckets as quarters. A bound metric with a NULL delta or delta detail now shows its value instead of "No data for this selection", and NULL sparkline readings are skipped. In static HTML and PDF, line series are no longer as thin as the gridlines and category axes label every category that fits.
- Rich time-series line charts no longer draw a faded second line behind the real series, and tapping or clicking a chart no longer leaves a "Pinned datapoint" panel below it; on touch screens the chart tooltip now also hides when the page scrolls.
- Rich charts in grids, columns and Pulse layouts keep readable axis and legend text in PDF exports and print: each chart is drawn at its column's width instead of being scaled down, grids too narrow for a readable chart print as one column, and axis labels no longer get clipped at the chart edge.
- Rich bar and stacked bar charts no longer draw a thin sliver for zero values, including empty time buckets filled with zero, in the viewer, static HTML and PDF.
## [0.20.0] - 2026-11-28

### Added

- Agents and runtime profiles can set a context window limit. Cognis then budgets as if the model window were that size, so the prompt budget, projection targets, hard target, and compaction all shrink with it. The agent and profile editors offer a slider that shows the resulting hard target for each step, and `manage_agents` can set the limit.
- Artifact storage can now compress text-like objects with zstd by setting `COGNIS_ARTIFACT_COMPRESSION=zstd` (Helm `artifacts.compression`). It applies to new and rewritten text, JSON, Markdown, Rich document, XML, SVG and similar objects of at least 4 KiB when compression saves at least 20%; media and existing objects stay as they are. Every reader still receives the original bytes, and compressed objects remain readable after compression is turned off again. The default is `none`.
- Extract validated JSON from images and PDFs with `artifact_read.output_schema`, including one validation retry and deterministic workflow output mapping without an agent step.
- Recover retryable bash commands after executor interruptions. Set `retryable`
  explicitly, or let the configured classifier conservatively assess only the
  command text when recovery needs a replay decision. Retries remain bounded,
  preserve receipt reconciliation and cancellation, and distinguish shutdown
  interruptions from requested stops.
- File uploads can replace an owned artifact using its exact current revision, preserving the document lineage, live references and immutable history for binary data sources.
- `COGNIS_ATTACHMENT_UPLOAD_MAX_SIZE_MB` (default 200) sets the largest chat attachment. The limit is advertised to clients, and the controller rejects larger chat and library upload bodies before buffering them to temporary disk.
- `/loop` repeats a prompt in the current chat on a fixed interval (`/loop 30m <prompt>`) or self-paced, where the agent picks each next delay with `loop_next` or ends the loop with `loop_stop`. Each iteration is an ordinary turn with the chat's own policy, approvals and channel; it fires only while the chat is idle, skips missed slots instead of stacking runs, retries failures with backoff and stops after three in a row. `/loop`, `/loop stop [id|all]` and `/loop run [id]` list, stop and resume loops in every channel, and active loops appear in the Ongoing work drawer with their next run and stop and run controls. Intervals just above the prompt-cache lifetime are aligned below it, iteration requests carry the `loop` usage purpose, and the new `loop.default_expiry_days` (7) and `loop.max_expiry_days` (30) settings bound a loop's lifetime.
- Chats and agents can select a step profile: set an agent's profile in its Tools tab, or a single chat's profile from the tool-profile chip in the chat details row. A chat's profile wins over the agent's, and a hard profile at either level limits which tools the agent can see and call. Managed channel conversations are now limited by their creation allowlist with the same enforcement as hard profiles.
- The chat's context bars mark the projection targets, the compaction point and the projection trigger, and the Session tab's context details show each threshold in tokens and percent, the last projection, and the prompt cache with its TTL, last confirmation, a draining countdown, its state, keepalive and what a cold start means for the next turn.
- `/goal <condition> [--max N]` keeps a chat working until the step evaluator judges the condition met, the turn limit (`goal.default_max_turns`, 20 by default) is reached, or the condition cannot be met. `/goal` shows progress, `/goal clear` removes the goal and `/goal resume` continues a paused or exhausted one. Stopping a turn pauses the goal, and it works the same in web chat and external channels. `/loop` turns in the same chat are not goal turns: they are not judged and do not use the goal's turn limit. Active and paused goals appear in the Ongoing work drawer, where Stop clears them.
- Use `data_sql` to query tabular artifacts, publish atomic batches of source revisions, and save datasets or request Python checkpoints from executor SQL sessions.
- Deliverables can carry an app-like icon: `metadata.viewer_identity.icon` accepts an icon-set name or an authorized PNG, JPEG, WebP or sanitized SVG image. The icon replaces the type icon in the Library and search, sits beside the title in chat cards, the viewer and the revision menu, and becomes the favicon and link-preview image of standalone and shared pages; revisions keep it until they change it.
- A document icon now also marks deliverables in a project's deliverables list and becomes the browser tab icon while the document is open in the Library, and generated images (`img_…`) can be used as the icon.
- Disabled accounts are shown in gray with a "(disabled)" suffix in project members, agent and knowledgebase shares, document people, task and document comments, revision authors and app contacts; their existing grants stay listed and revocable. Admins can delete a disabled user's data from the Settings users list after typing the user's email, and see either what still depends on it or what was deleted.
- A document chat with `allow_revisions` can now also update the document's declared data sources on a reader's request: JSON by patch or edits, CSV and text by edits or new content, and Parquet, DuckDB and SQLite by a single SQL `INSERT`, `UPDATE` or `DELETE`. Each write is a new source revision checked against the head the agent read and against the current document revision, the chat shows "Updated ‹source› · revision N", and the document refreshes for every reader.
- Artifacts and Rich deliverables can be authored in private, mutable drafts, checked and previewed before publishing a single revision. Drafts expire 24 hours after the last edit and are removed on publication, discard, or conversation deletion.
- MCP servers whose OAuth provider only accepts a localhost redirect can now be authorized without a browser on the executor: approve in any browser, then paste the address the browser ends on into Cognis. The automatic callback mode switches to this localhost redirect when the provider rejects the public Cognis callback, and the new `loopback_manual` mode selects it explicitly. In **Settings → Tools**, OAuth status now loads and updates live, authorization links can be opened or copied, a started authorization can be resumed, and the failure state clears as soon as authorization succeeds.
- The Ongoing work drawer groups work by kind and can stop tasks, the running turn of managed conversations, and background commands after an inline confirmation; queued messages for a stopped managed conversation still run. Background commands open into a live view of their command, directory, executor, process, status and output. The agent is told when the user stops one of its commands. Stopping commands requires an updated executor; older executors report that they need an update.
- Agent turns keep the Anthropic prompt cache warm during long tool calls by re-reading the cached request without output shortly before it expires. Refreshes stop at the next model call, when the turn ends, once they would cost more than the cache rewrite they avoid, or after two hours, and show in usage with purpose `cache_keepalive`. When a turn starts after the cache has expired, history is shortened to 15% of the effective input budget before the first model call, because the cache is re-written anyway.
- read_tool_output can now recover a tool result that has no saved copy, and the arguments of any call in the current session, from the recorded session events. Arguments come from the provider's exact recorded input when it exists.
- Recordings in Library: upload an audio file and Cognis transcribes it in the background with speaker labels and generates a title. The recording viewer plays the audio, seeks from transcript lines, lets you rename speakers and retry failed transcriptions (it asks before sending audio that may already have been billed), and deletes the recording with its audio. Start a conversation from a recording to give an agent its transcript, with or without a first message.
- Record audio in Library from the browser, including the installed web app. The audio is saved on the device while you record, an interruption such as a locked phone becomes a pause, unfinished recordings are offered for review the next time you open Library, and the local audio is deleted once the upload is confirmed.
- The Mac app records meetings from the menu bar with the microphone and system audio as separate channels, keeps the audio safe across crashes and sleep, and uploads it to Library after a review, with optional calendar and location context.
- A failed task can now continue in place with an operator instruction: `retry_task` and the task retry API accept an `instruction` and an optional `from_step` (the failed step or an earlier one), keeping earlier step outputs, deliverables and history.
- Rich actions can accept bounded file uploads with drag-and-drop, camera capture, image previews and run-history attachments. Files are admitted in the document owner's context, audited with the caller identity and protected by the existing action sharing permissions and rate limit.
- Rich deliverable action inputs can declare a `label`, help `description`, `placeholder` and `advanced: true` to collapse rarely used fields under **More options**. Number and text defaults can be bound to the document's data, so a form can prefill current values; a failing binding leaves the field empty. Number, text and file inputs can be optional, and an action can require at least one input of a group with `require_any`, checked by the server and shown in the form before upload.
- Rich action number inputs can require integers, and star ratings now reach workflows as integers.
- Rich documents gain an `actions` panel block: compact buttons that open each action's form in a dialog, or a bottom sheet on phones, with the run status badge next to the button. PDF and static exports list the actions without controls.
- Rich data bindings can use `now(timezone)` for the evaluation time and multiply numbers, so a bound value or action default can compute, for example, stock remaining since a measured baseline.
- Rich deliverables have a `custom` block: agent-written HTML, CSS and JavaScript that runs in a network-free, opaque-origin sandbox and reaches the document only through `window.cognis`, which provides the block's declared live data and params, runs its declared actions through normal admission, and supplies theme variables and resizing. Chart.js and d3 are available from Cognis with pinned integrity, and PDF, HTML and Markdown exports show the block's declared fallback.
- Rich data tables support responsive column priorities and expandable row details, show horizontal overflow shadows, keep image rows compact, and present booleans as accessible checks or review flags.
- Rich deliverable date ranges accept calendar presets (today, this or last week, month and year) resolved in the document timezone, and date range filters and action inputs show preset chips above the calendar inputs.
- Rich deliverables can start owner-context workflows or chat actions with typed inputs, optional confirmation, live status and an audit trail. Owners control action access for people and share links; project members can comment and act by default. Action tasks use a separate lane and stay out of ordinary task lists.
- Show data dependencies, linked images, action runs, live errors and refresh in Rich document Details, with access-filtered artifact links and editor-only source JSON.
- Rich deliverables can declare a `chat` so readers ask questions about the document right inside it. Each reader keeps one conversation per document across visits and revisions; the agent sees the latest revision, its data and the reader's filters, and can run the chat's declared actions or, when allowed, revise the document, which updates live. Chat opens from the toolbar as a sidebar tab on wide screens and a sheet on phones. Permission follows actions: owners and project members by default, email recipients with Can act, and link readers with Allow actions as a named guest.
- Rich chart series and donut categories keep one colour across every chart and page of a document, including after isolating series and in HTML and PDF exports. Authors can pin colours with document `chart_colors` or a chart's `series_colors`: a hue token such as `cyan` or `black`, which every theme renders in its own shade, or an exact `#rrggbb`, which gets a composition hint when it is hard to read.
- Rich documents open with a full-width header (controls, icon, large title and page tabs) that becomes one floating capsule on scroll, with pages folded into one combined title menu on phones. Documents can set `viewer_identity.accent` (a theme hue token or `#rrggbb`, defaulting to the colour of an image icon) and `header`, and live data shows freshness as a small status dot instead of an "Updated" line.
- Rich deliverables support deep-linked pages and keyboard-accessible tabs. Filters
  stay on their authored pages, and exports retain every page and panel. Coffee Lab
  now separates Overview, Studio, Bags and Insights.
- Rich deliverables have a `product_comparison` block for product search: image-first product cards with price, shop link, rated criteria, pros and cons, followed by a comparison table with the recommended product highlighted. It also works in Markdown, PDF and static exports. Visual cards now show their image above the text instead of behind it, galleries become a swipe strip on phones, and figures, galleries, card images, product photos and table images share one image viewer that pages through the block's images.
- Rich `table` and `data_table` columns accept `footer: sum|avg|min|max|count`. The footer totals the numeric cells of all filtered rows. Metrics accept a `tone` from a literal, a binding, or a `tone` column of their value query, which colors the value and the card accent and shows a labelled status icon.
- A `data_table` image column can declare `image_purpose` to show the document owner's images of that artifact purpose when a live row names them, without listing each image in `images`.
- Rich tables can run a declared action for a row, with its key passed as a validated input and other form fields editable inline.
- Rich `table` and `data_table` blocks can declare `row_actions`: icon buttons per row, such as a pencil for editing, that open an action form prefilled from mapped row columns and appear only on rows that match a simple `when` condition. The existing `row_action` keeps working, and PDF exports omit both.
- Rich deliverables format numbers by locale and unit. A document- or block-level `number_format: {locale, grouping?}` sets the locale and can override the thousands separator. `unit` and `decimals` on chart axes and series, metrics, and table columns accept Grafana unit IDs (for example `currencyCZK`, `bytes`, `ms`, `percent`) and Grafana custom notations (`prefix:`, `suffix:`, `si:`, `count:`, `currency:`, `time:`, `bool:`). Axis ticks are compact. Tooltips, legends, data tables, and metrics show full values, and static exports render the same text. Unknown unit IDs fail validation.
- Side threads let you ask short, private questions about a chat without adding them to the conversation: select text in an assistant message and choose Explain, or type `/btw <question>` in the web or app chat, also while the agent is working. A side thread sees the conversation up to that moment, reuses the chat's prompt cache, can only use read-only tools, creates no memories, supports follow-ups until the conversation is compacted, and is visible only to you, also in shared project conversations. Its cost appears as "Side threads" in the Usage dashboard.
- Added side threads to chat: select text in an assistant message and choose Explain for a short private answer in a panel, or type `/btw <question>` for a side question card that stays out of the conversation.
- Step profiles have a settings screen under Settings → Tools: list, create, edit, duplicate and delete profiles, with a description, the soft or hard mode, and a tool picker covering builtin, executor, MCP and skill tools. Each profile shows how often it is used. A profile still used by tasks, schedules, agents or chats is deleted only when you pick a replacement profile, which takes over those uses in the same change; profiles used by workflows, by the workflow of an unfinished task, or by a chat continued from a task step must be changed or finished first. The same operations are available to agents through `manage_settings`.
- Users can upload an avatar in account settings, and administrators can set one when creating or editing a user. Avatars appear on comments (also for public-link guests), task comments, project owners and members, document access, and the user list, and comment entries written by agents now show the agent's avatar instead of only an initial.
- ElevenLabs model discovery now offers Scribe v3 for speech-to-text and Scribe v3 Live for live conversation transcription and recordings. Rediscover and save the ElevenLabs provider to select them in Settings → Routing → Speech to text.
### Changed

- The chat header now shows only the agent, its profile (hover for provider, model and thinking effort), the project and an applied tool profile. Session ID, model, channel, visibility, tool profile and backing sessions moved to the conversation sidebar.
- The context window limit editor is now a continuous logarithmic slider from 64k to the model maximum with ticks at rounded values, an exact-value field, the hard target as the main readout, and a hatched range where the model's input limit already caps the budget. Existing off-tick values are kept unchanged.
- Documents opened as dashboard windows now keep their controls (contents, comments, chat, listen, more actions, freshness) in the window's title bar next to the window's own buttons, with the deliverable icon beside the title. The window's panel toggle shows and hides the document sidebar, and the document no longer has a second strip or close button.
- Clarify that routine updates to data-backed dashboards revise their source data, not the dashboard design.
- Deleting a user is now an explicit "delete user data" operation for disabled users only. It refuses, listing what depends on the content per kind, while other users or projects still rely on the user's agents, documents, knowledgebases or projects. Otherwise it removes the user's data and revokes their public share and comment links, instead of failing on remaining references or leaving shared content to be swept away later.
- Repeated runs of a published Rich document action by the same person on the same document continue one hidden step session instead of opening a new one for every run. Runs by the same person on the same document run one after another; runs by different people keep separate sessions.
- Keep developing designs and plans in chat, and batch settled deliverable
  revisions while responding promptly to clear change requests in comments.
- Workflow steps that only read or write artifacts, including Rich document actions, no longer prepare a full executor runtime and run even while the agent's executor is offline.
- Workflow steps that call memory, tool-output, image, video, speech, schedule or skill tools, such as the skill steps of Rich document actions, no longer build a full agent runtime for each call.
- Workflow steps that call an executor or MCP tool directly, such as the `bash` steps of Rich document actions, reuse the executor's tool catalog across steps and runs and resolve only the tool they call, instead of reading the catalog and building the full tool inventory for every step.
- Consecutive deterministic tool steps of a task run, such as the steps of a Rich document action, now share one step conversation and guardrail session instead of creating one per step.
- The document chat panel now uses the main chat's message rendering, composer and history sync, keeps its composer visible while the document scrolls, and loads older messages on scroll. Document chats are listed under a new **Document chat** channel, are marked read when read in the panel and never appear in Waiting; the owner's own messages show as ordinary user messages and other readers as participants. The chat list's channel filter now defaults to **Web**, and the **Tasks** channel lists both task runs and task chats, replacing the separate Task chip.
- Every full document view (Rich documents in chat fullscreen, Library, windows, standalone pages and shared links, and Markdown, text, image, PDF and other files) now uses one floating, translucent toolbar. The contents toggle sits on the left and opens its panel from the left; comments (with the open count), listen, the ⋯ menu and close sit on the right. The document's name fades in once its own title has scrolled away, and on phones the toolbar hides while you read down and returns when you scroll up.
- The document toolbar is now a translucent, blurred capsule that hides while you read down at every width and returns when you scroll up. Its title opens a contents list with a Top entry. A static HTML export no longer shows an empty toolbar or a second contents toggle, and the ⋯ menu's Show details row matches the other rows.
- Compaction now asks the conversation itself for its summary: the request the turn was about to send, with a compaction instruction appended, on the same model, tools and cached prompt prefix. Summaries are cheaper, reflect exactly what the model saw, and no longer fail because a separately built summary request exceeded the model window. `/compact` and idle checkpoints prepare the conversation's request the same way, and pressure left after a turn is compacted before the next turn's first request.
- The Library's "Project / conversation / task" view now folds repeated task runs into one node per schedule or same-title task, with run and file counts, newest runs first and "Show older" for long groups.
- The Library list uses one compact card for Deliverables and Files: image thumbnails or file-type icons, agent and project marks, indicators for items shared with you or by you, a small favorite star and open arrow on the bottom row, and a one-row toolbar with filters, view and sort in a sheet and removable filter chips.
- The Library view switch (list, by project, by conversation or task, tree) is now an icon button next to Filters in the toolbar; the icon shows the current view.
- Memory tools report whether Mnemory extracted facts or stored the text as written when the server returns the effective mode.
- Project instructions loaded from another git worktree of the same repository are no longer injected in full again. Identical instructions appear as a short reference to the copy already loaded, and changed instructions as the changed sections only. Older exposures of the same repository become projectable once a newer one replaces them, while the full copy a reference or delta builds on stays.
- Context projection can now replace old tool results that have no saved copy, such as agent_conversation_get, get_subsession or delegate results. The placeholder names read_tool_output for the original output and, where the current state matters more, the tool to call again.
- Context projection now also removes superseded transient notices, such as earlier todo, background-work, edit-tool and executor reminders, byte-identical repeats such as an unchanged memory recall, and repeated copies of the same project instructions. The latest notice of each kind always stays, a memory recall with different content is never replaced, and notices in the current turn are never removed.
- Agents now get concise guidance on when to use `python_execute` with nested tool calls for bulk reads, how to probe result shapes, keep partial results, and pass `expected_generation`, and how to brief delegates without blocking nested calls.
- `python_execute` programs now receive nested tool results complete, including the full `web_fetch` page instead of its preview and across controller replicas, and may take in up to 32 MiB of nested results per run, while the emitted value plus printed output stays limited to 1 MiB; each budget fails the run with its own `budget_exceeded` message, and a single result larger than the input budget fails only its call, with a known outcome. Update executors to get this; older executors keep the model-sized previews and one shared 1 MiB budget.
- read_tool_output, search_tool_output, list_tool_output_anchors and read_tool_output_anchor now validate their arguments against the tool schema. A negative, zero (for offset and limit), fractional, boolean or string value for offset, limit, column, context_lines, before_lines or after_lines is rejected with an error the model can correct; offset=0 no longer reads from the first line. Valid values are still capped: limit reads at most 2,000 lines from a recorded event, and each page stays within the context size limits.
- Rich deliverable actions now show their change at once: a row action puts the submitted values on its row with a Saving… marker, and form and card actions show a progress state. Saved or Done appears only after the run completed and the new data loaded; a failed run reverts the row and shows its error with a refresh hint.
- Rich action forms and cards show one status: the disabled button while a run is in progress and a single In progress, Done or Failed badge that opens the run. The separate spinner, "View run" link and "Run again" button are gone, and a run that also published a new revision of the document now reaches Done.
- Agents building Rich document actions are now guided to write state with one deterministic `artifact_write` step instead of `bash`, program, agent or chat steps, with measured step costs. Chat actions are described as running in their own conversation per person, document and action.
- Rich charts are easier to read, especially on a phone. Clicking a legend entry shows only that series (click again to restore, Ctrl/⌘-click or long-press to add or remove one, "Show all" to reset). Charts with many series get a sortable legend table with last, max and total values, collapsed behind a "22 series" control on narrow screens. The tooltip lists series by value, hides zeros, shows a total for stacked charts and limits long lists. Months on the x axis are in chronological order, stacked bars are solid, the y axis no longer starts below zero for non-negative data, and a series keeps the same theme-derived colour in every chart of a document.
- Rich filters form one compact bar: multiple-choice filters and action inputs open a searchable checkbox dropdown that reads like "Původ: Etiopie +2", and single choices use segmented buttons only for up to three short options.
- The Rich document header now puts the icon beside the title, replaces the freshness dot with a Details toggle (an info icon left of close, badged amber or red for stale or failed data), draws the accent wash edge to edge from the top of the screen, and the phone reader fills the whole screen with the Details panel as a full-screen sheet and page icons in the title menu.
- Rich deliverables support much larger dashboards: up to 80 blocks and 80 SQL queries per page, 512 of each per document, 64 levels of nesting and 1,000,000-byte payloads for inline payloads, payload files and drafts alike. Viewers now evaluate only the shown page and reuse pages already loaded for the current filters, so opening and switching pages of a large dashboard no longer evaluates the whole document. Exports, previews and document chat still evaluate every page, with a 20-second evaluation deadline; PDF rendering and preview rasterization run in killable processes with memory ceilings, bounded concurrency and 90- and 15-second deadlines.
- Rich deliverables now round-trip as editable artifact sources, support silent
  artifact writes and atomic JSON or literal text patches, and validate on write
  without mandatory preflight (including Daily Brief). Rich writes return advisory
  composition feedback; optional rendered Rich reads inspect bounded previews. The bundled
  authoring skill includes loadable report, dashboard and Pulse examples.
- Rich authoring guidance now reserves top-level pages for dashboards and microapps and puts alternatives inside a document in tabs; a non-dashboard document with pages still validates and gets a composition hint.
- An expanded `data_table` row now shows the whole record as a label/value list (every column except images) on every viewport, instead of only the columns hidden at the current width. `detail_columns` chooses and orders the listed columns.
- Rich `table` and `data_table` no longer truncate short values or headers: columns fit their content and a wide table scrolls sideways with its first column frozen and row actions pinned to the right. Long free text wraps or clips with the full value in the row details; columns accept `wrap` and `max_width`, and tables accept `freeze_first_column` and `sticky_header`.
- MCP servers in Settings → Tools now show which executors carry them, warn when none does, and can be assigned to executors from the server's edit dialog or its own executor dialog. Creating and editing MCP servers, step profile presets, projects, project sources and skill imports now happens in dialogs instead of forms that expand on the page. Project cards can open a project in a separate window directly, and the ambiguous context-usage ring was removed from the chat header; context details remain in the conversation info panel.
- Named inference routes, secrets and credentials are now created and edited in dialogs instead of forms on the page. The route list shows each route's scope and its fallback order, and the secret and credential lists have their own headers, empty states and inline validation messages.
- Rich `date_range` filters and action inputs, Usage, Work and the Library "Created" filter now share one time-range picker: a compact button with the current range and previous/next arrows, and a popover (bottom sheet on phones) with searchable quick ranges and an absolute From/To range with a calendar, in Czech or English. It replaces the native browser date inputs.
- Side-thread answers (Explain and `/btw`) now stream in live while the model writes them, on every controller replica when Redis is configured.
- Context management now follows one rule: when a prompt reaches 85% of the prompt budget, the oldest recoverable tool results are replaced by placeholders down to 25% of the budget at the start of a turn (also whenever the provider cache has expired) or 35% within a turn. The newest 3 to 10 results, up to 18% of the budget, stay verbatim, and a single new tool result is capped at 5% of the budget (8,000 to 50,000 characters, fully recoverable). When a projection cannot get the prompt at least a quarter of the way down to its target (70% of the budget at turn start, 72.5% within a turn), the session is compacted instead. Pressure modes, steady and burst targets, and the compaction threshold setting are gone; chat shows the prompt budget, projection trigger and projection targets instead. See the context management guide.
- Workflow steps, including general tasks, are now told to finish remaining work such as further pages, sources, synthesis or verification instead of reporting it as a blocker. A step should end as blocked only for an obstacle it cannot resolve itself, such as a fresh error, missing access, a required decision or an exhausted budget.
- Step profiles are now stored in the database instead of code and settings documents. The previously hardcoded default tool exposure is the new editable `system:default` profile, which keeps MCP integrations and low-frequency tools search-only exactly as before; existing custom profiles and overrides are migrated automatically, and profile edits now reach every controller replica on the next turn.
- The first request of a turn can now leave out the thinking of earlier turns for Claude models with preserved thinking when it projects context anyway (warm at the 85% trigger, or on a cold cache). The projection rewrites the prompt prefix at that point, and thinking after a rewritten point no longer passes Anthropic's prefix check, so this costs no extra cache write and leaves room for more tool evidence. The current turn keeps its thinking, retries and profile-switch reentry never drop it, the visible conversation and tool history are unchanged, and the decision is stored once and replayed identically on every replica and after compaction. Writing the decision is controlled by `session.prior_thinking_projection_enabled` (on by default). Once it has been used, roll back by disabling it only; downgrading below a version that replays the decision would invalidate newer thinking and lose the decision when a session rotates. `context projection applied` logs report `dropped_thinking_blocks` and `invalidated_thinking_blocks`. After the upgrade, each replica rebuilds its shared session cache from Intaris on first access, the second such reload on 2026-11-19.
- Agent and project avatars now use the same upload as user avatars: choose any image, frame it by moving and zooming, and a resized square is uploaded, so large photos work there too.
- The Usage cost flow now highlights the whole path through a hovered node or link, opens on Provider → Agent → Model, adds Provider → Agent → Conversation and a four-level Provider → Agent → Model → Conversation view, remembers the chosen view, and carries cost that is not broken down further through Other so every column adds up to the same total.
- Usage dashboards now allow each SQL statement up to 15 seconds and up to 10,000 grouped rows, so large projects and long date ranges load slowly instead of failing with "Query limit reached".
- Agents with the `query_usage` tool now see the same usage as the user they act for in the Usage page: all of the user's own usage across agents, any project the user can view, global usage for usage admins, and quota history for the user's own providers or, for usage admins, all providers. Long query windows now use the same daily totals as the Usage page instead of failing with `query_budget_exceeded`.
- Choosing a user avatar now opens a framing step to move and zoom the image, and uploads a resized square, so large photos (over the 2 MB upload limit) and any browser-readable image format can be used, including for avatars that administrators set for other users.
- Documents open with Contents and Details collapsed at every width and remember only a deliberate toggle. The scrolled header capsule now hides while reading down and shows going up at every width, and pages are reached through its title menu instead of a docked second row. Switching a page returns to the top of the document and focuses its heading. Rich documents (dashboards, reports, apps) open edge to edge from the Library, links and notifications, while prose and other files keep a modal sized to their content.
### Fixed

- Show images uploaded through a document's own actions in live data tables immediately, without publishing a new revision, while keeping unrelated private artifacts inaccessible.
- Explain why Retry cannot resume a task without a pending workflow gate and clarify that the memory backend can override a request for verbatim storage.
- Stop sending Claude Sonnet 5.5, Haiku 5.5 and Fable/Mythos 5.2 thinking to another Anthropic provider account, including after an account fallback; the API only dropped those blocks after receiving them. A session that alternated accounts in an open tool loop can lose that loop's earlier thinking when it first runs on the upgraded version; while old and new replicas still alternate during a rolling deploy this can repeat. Requests still succeed.
- Native Anthropic requests now share one pooled HTTP client per provider instead of opening a new client for each request, which leaked connections and memory until controllers ran out of file descriptors or were OOM-killed.
- Anthropic conversations no longer fail on every model request after a tool call whose arguments contain a JSON Schema with a nullable type such as `["string", "null"]`.
- One-shot messages to Cognis users now appear as unread contact chats with the sender agent's avatar instead of only in the notification inbox. Unshared agents remain unavailable for general use, and delivery readback reports the actual destination.
- App-channel messages now use normal assistant-message attachment rendering, including inline images, the image lightbox, file cards, and previews. Recipients can read only their published files without sharing the sender's agent or gaining access to private file revisions and comments. Existing contact conversations and inbox links remain available.
- Fixed artifact discovery stalling on large conversation histories when results require descendant-work authorization. Recent lists and searches retain the same access rules and pagination without repeatedly scanning recursive provenance. Cancelled tool executions are no longer logged as successful.
- Document drafts and direct revisions now share patch handling: edit prose in JSON
  string values with literal edits, or update text with apply_patch envelopes and
  unified diffs. Errors identify the patch field and accepted formats. Debugging,
  clear investigations, and implementation results now stay inline by default.
- `artifact_publish` now stores the requested `purpose`, so agents can publish images such as `coffee_image` for a Rich table `image_purpose` column. Malformed purposes and purposes that Cognis assigns itself are rejected before the file is read.
- `artifact_read` now analyzes video attachments through the configured native `video_analysis` route when the chat model cannot read video, so agents can answer questions about videos the same way as about images. Videos are sent to the model inline (up to 64 MB) instead of as a link, which previously froze the controller while the video was downloaded, and they are no longer placed in chat history, so Claude and GPT models no longer receive videos they cannot watch.
- Artifact revisions now inherit omitted filenames and MIME types from their base, so updating a JSON data source no longer changes it to plain text. Draft publication preserves the same metadata and respects explicit MIME overrides.
- Artifact maintenance no longer deletes attached artifacts whose owner account or chat conversation was removed; project, shared and Library documents stay available until they are deleted explicitly.
- Shell output that the executor had to cut or trim is now reported as truncated, so Python programs no longer treat it as complete, and agents are no longer told to recover output that was never saved.
- Binary uploads now include the controller's rejection reason when upload admission fails, instead of reporting only the HTTP status.
- Programs run with `python_execute` on an executor connected to the other controller replica now pass nested tool calls and results to and from that replica even when they exceed the replica bridge's 1 MiB frame limit, which JSON escaping of non-ASCII text reached well within the program's own budget; such nested calls previously ended with an unresolved outcome or a dispatch error. Large tool output and model stream items from such executors now cross the bridge as well instead of failing the call.
- Models served by an executor connected to the other controller replica now receive large requests, such as inline image and file attachments or long prompts, up to 32 MiB per request; the replica bridge previously rejected every forwarded call above 1 MiB. A larger request fails before it is sent with an error that names the limit, also for executors without chunked transport, which previously closed their connection instead.
- Messages sent with `send_channel_message` now carry deliverables in their native form instead of a Markdown copy. In the Cognis app the recipient opens the deliverable in the normal viewer with its media and can reach newer revisions; external channels receive a PDF of the sent revision, or a signed view link when no PDF can be sent. Sending a deliverable or Library file in the app shares it with that recipient like Library people sharing, is recorded in the audit log, and can be revoked there; a send to someone whose access was revoked is refused. Images and other files keep arriving as before.
- Chats kept in progress only by background work, such as a managed conversation, task, delegation, or background command, now show as in progress as soon as you return to Chat, just like chats with a running turn. The chat sidebar, Ongoing work, and the session sidebar share the same running-work state as the dashboard, so they no longer start out empty or wait for a refresh, and a read made while an executor is unreachable no longer hides running background commands.
- Showing the comments in a chat now turns assistant messages into a picker: hover outlines a paragraph, list item, heading or cell and a click or tap comments on it. Nested and multi-line list items can be commented on, an agent's reply resolves the comment unless it asks a question back, and the phone comment card no longer jumps when iOS pans the view.
- Fix attachment messages rejected during admission and add retry/delete controls for failed unsent messages in full and compact chat, preserving transaction identity and accepted history.
- Chat messages no longer fail as a whole when one attachment cannot be uploaded. Files larger than 50 MB upload directly instead of being refused, each attachment shows its own progress, error and working Retry, at most three upload at once, and you can send the message without the failed attachments while they stay in the composer. Files over the server limit or beyond 20 attachments per message are rejected when you pick them.
- Cached conversation lists request display-sized avatars instead of downloading old full-size images.
- Chat history can load while the conversation list refreshes.
- Cognis retries loading once after an update leaves an old tab with a missing app file, and preserves unsent chat drafts.
- Chat no longer shows an already processed message at the end of the conversation when its send acknowledgement was lost, and long conversations whose loaded window ended inside the first session can scroll back to their oldest history again.
- Fork-mode hooks on ChatGPT/Codex subscription providers now send their conversation's prompt cache key and session affinity, so they can read the conversation's cached prompt instead of starting uncached.
- Cold prompt-cache detection at turn start now works after a controller restart, on another replica, or once the shared runtime metadata has expired, so long idle sessions get their cold-cache history projection instead of rewriting the full history into the cache.
- When an agent keeps a comment open to ask you a question and you answer in chat, the agent can now reply to or resolve that comment in a later turn of the same conversation instead of leaving it open until you close it by hand.
- Keep table row actions compact and pinned within reach. Additional inputs open in a desktop popover or phone sheet and prefill from matching row columns. Action forms share accessible star ratings, bounded-number choices, enum controls and admission states; the Actions menu entry now has a matching icon.
- Compaction sizes its summary input with the session's provider token calibration, so long Claude sessions no longer fail compaction with "prompt is too long" and stop resuming turns.
- Dashboards and chats with running work use far less CPU in Safari and the Apple apps; activity spinners, typing dots and the running-label sweep now animate on the compositor instead of restyling the whole page every frame.
- Received contact chats use the same navigation, options and information icons as regular chats. Sender agent avatars appear in received messages and contact identities without requiring access to the sender’s agent.
- Saving an artifact or deliverable no longer slows down as an account's work history grows: deciding which agents may read the new content now follows only that content's own ancestry instead of walking every session the account ever had, which cut the database time per publication from about 0.3 s to under 0.1 s on long-lived accounts.
- The chat's context details now show the projection trigger and every other context meter after a reload, even when the controller replica serving the chat has not run that session since it started.
- The app responds faster while agents are working: the controller no longer copies a long conversation's whole history before every model request, and it skips fully checking live updates for chats it does not serve. Live updates of a running turn also no longer stop when a background delegate from an earlier turn reports progress.
- Long agent turns put less load on the controller: it no longer re-copies stored native model state for the whole history on every model call, rebuilds the system-management tool schemas on every turn, or redacts every earlier tool call's arguments before each controller tool call.
- Document windows on the dashboard no longer show the follow-up settings panel above the document (it now lives in the Details panel), no longer show the raw lifecycle status in the title bar, and show the deliverable icon instead of an agent avatar in the dock.
- Dashboards load with fewer requests: concurrent reads of the same conversation, project, agent, schedule and diagnostics data now share one request, a chat window's inspector reuses the chat's own live context usage instead of loading and subscribing to the session separately, and an agent's avatar is downloaded once instead of once per conversation.
- Hide data-table pagination when all rows fit on one page, and offer row details only when they add hidden columns or the full text of clipped cells.
- Stop Rich data tables with clipped cells from looping on re-render, which could freeze live updates and leave the Library Details sidebar unfilled.
- Pass the context and expected output supplied to the delegate tool to the child alongside its task.
- Explore and Research delegates can discover, search, and cite the caller's accessible knowledgebases without gaining knowledgebase management access.
- Delegated sessions that exhaust automatic continuations now return available partial work. Replays of older partial reports no longer suggest an unsaved parent tool-output link.
- Partial delegation results now link to saved child tool outputs and index older ones. Follow-up delegations return their own reports without putting prior verdicts first.
- A standalone page opened from a chat now loads the document's images with that chat's access, so readers who can see a managed deliverable only through the chat no longer get broken images there.
- Deterministic workflow steps no longer fail with `duplicate_admission` after an executor reconnect or controller restart: a replay that recovery proved safe gets its own Intaris admission and uses the exact original arguments. Retry task now reruns a failed deterministic step whose call is settled and either read-only or never dispatched; it keeps any other failure for explicit reconciliation. A refused `skill_load` is no longer reported as "Required skill assets are not ready."
- Deterministic tool-call workflow steps can continue a preceding tool-call conversation, so private drafts can be edited, previewed and published across explicit steps without relaxing their access scope.
- System diagnostics no longer load every executor's full tool catalog to check whether executors report tools, which removed a large share of controller work from each dashboard load.
- Error and status notifications raised from inside a dialog, such as a failed avatar upload in the user editor, now appear above the dialog instead of hidden behind it.
- A permanently failed chat message no longer retries forever with "Intaris record_events failed (HTTP 409)". The failure record now reuses the message's original timestamp and channel, so a retry matches what was already saved.
- Disabled users can no longer receive new shares or grants for agents, projects, documents, feedback or knowledgebases, and existing grants to them can only be revoked, not changed.
- Comments on a document now belong to the document, not to the revision they were written on: the latest revision shows them, placed on their quote when it is still there or under **Outdated** with a link to the original revision, so the Library count and the comments panel agree.
- The document details sidebar now shows avatars of people a document is shared with and a link marker for active public links, the project's icon, and a revision switcher. An open comment list no longer shows its loading state twice, and the toolbar's Comments and Chat buttons stay highlighted while active.
- Give the Library Details sidebar's close and agent-access buttons the same size, border and radius as the document header actions.
- The floating document toolbar now stays inside the document column beside the Details or Comments panel, scrolled text no longer shows through the toolbar band or the sticky page bar, the toolbar shrinks to its actions when a document has no contents toggle, and the Details panel disclosures use the shared chevron rows.
- Open live Rich documents no longer slow down task steps, deliverable actions and other live updates: document views now refresh in the background and only for changes that can affect them.
- Opening a deliverable or artifact no longer walks the agent's entire work history to check access: exact-reference reads now check only the item's own provenance, cutting the check from roughly 800 ms to about 150 ms on large accounts. Deliverables that are missing or not readable are no longer requested again on every chat update.
- Browser tools now select options by exact value, label, or index, replace existing text when humanized fill is enabled, and remove stale Chromium profile locks without deleting active locks. The browser evaluation tool now documents the required JavaScript function expression.
- Executor reconfiguration no longer stalls the event loop or triggers a watchdog restart on hosts with large persistent browser profiles: the stale profile-lock check now inspects only profile roots and runs off the event loop.
- Turns start faster and the controller stays responsive for agents whose executors expose large tool catalogs (many MCP servers): executor routing now uses the stored tool names instead of decoding each executor's full multi-megabyte catalog on every turn, and Anthropic requests no longer re-encode and re-parse every stored native response twice while being prepared.
- Executors under memory pressure no longer trip the event-loop watchdog while collecting resources, reconnecting, or applying configuration: TLS contexts and HTTP clients are built once off the event loop and reused, and runtime capability probes run in a worker thread.
- Keep WebSocket executors usable when an assigned MCP server needs OAuth authorization. Failed or superseded authorization attempts no longer trigger repeated executor reconfiguration.
- Executor configuration updates no longer fail with "Configuration changed; read it again" because of heartbeats or call snapshots. Executor settings now collect tool, MCP and runtime changes as a draft and apply them with one Save (one reconfigure), with Discard and a clear conflict message, and offer a Python program runtime switch. New executors start with all tools enabled.
- Long-running conversations keep working after an executor restarts or is reconfigured with a changed tool definition. Previously every call to the changed tool, such as `bash`, kept failing with a contract mismatch until the session was replaced. A rejected call is reported as not executed and can be issued again against the current definition.
- Switching one tool or group off under "All tools" in executor settings no longer drops the browser, document and Office tools from the executor. The tool list now shows every native tool the executor reports, not only the core tools the controller knows.
- Fixed the "ResizeObserver loop completed with undelivered notifications" error that Microsoft Teams reported for a shared single-page HTML export.
- Dashboard windows, pinned chats and other embedded chats open and switch faster: they mount only the newest part of the loaded history and reveal older rows as you scroll up, the inspector reuses the chat's own context measurement instead of downloading the session timeline a second time, and images keep their address across remounts so they are not downloaded again.
- A document action that writes a file no longer fails with "The producing execution is no longer active" when the same person runs it again on the same document shortly after an earlier run.
- Follow-up guidance (task results, background tool results, delegation results) now stays in conversation history after its turn, in the same place and with the same role it had live, so the next turn no longer rewrites the provider prompt cache from that point. It is controlled by `session.follow_up_context_replay_enabled` (on by default); roll back by disabling it. Task-control snapshots and interruption recovery instructions stay limited to their own turn.
- Fork-mode hooks now reuse the conversation's warm prompt cache instead of rewriting the whole history: the hook copies the conversation exactly, runs on the model and provider account that answered the conversation's last message, shows the same system prompt and tools, and on Anthropic writes no cache for its own output. Tools a hook may not use are still rejected when called, and bundled hooks no longer pre-select their memory or skill tools.
- Fixed the fullscreen document view: with Contents open the table of contents no longer takes most of the width and squeezes the document into a narrow column.
- `/handoff` no longer fails on native Anthropic providers when the conversation uses a longer prompt-cache lifetime. It now reads the conversation's existing prompt cache and no longer writes cache entries for its one-shot instruction.
- Chat and `artifact_read` model requests now carry attachments as inline content instead of artifact URLs, so private instances work with every chat model provider and neither the provider nor LiteLLM downloads files from Cognis. PDFs and other files reach Gemini, Anthropic and OpenAI models natively, oversized attachments report the 20 MiB per-attachment limit, and remote media URLs are withheld from model requests. This also fixes controller stalls and restarts when a model request contained an image URL.
- A very large tool output no longer freezes the controller for several seconds while its result is recorded: the guardrail context now redacts only the outcome fields it reports instead of the whole output, and fitting the output into the model's token budget only counts tokens of the shortened candidates. During such a freeze every chat, stream and page on that controller waited.
- Library cards keep the agent and project mark slots filled at their final size while images load, so rows no longer jump.
- The Library reader keeps the document toolbar over the text column when the Details panel is collapsed, the Details and Comments tabs share one panel width, and the panel is hidden with a panel icon instead of a close glyph.
- Editing a Library artifact shows its Preview, Cancel, Save changes and Close controls again in the floating toolbar; they had disappeared in the production build. The Share dialog keeps keyboard focus on its Close button while it loads the people list instead of dropping it to the page, and returns focus to the ⋯ button that opened it when it closes.
- Chats and documents with pictures load and scroll much lighter: avatars are served at display size and kept in the browser cache instead of being downloaded at full resolution on every view, document photos load at the size they are shown and only when they scroll into view (opening a photo still shows the original), and the app no longer rewrites its offline copy of the chat list on every live update.
- Tool outputs, uploads and other non-document artifact records are saved again on PostgreSQL. Live document updates no longer try to announce them, which had made the whole save fail and left workflow steps with "Artifact not found: None".
- Agent work tools that take a conversation_id now also accept the link_id (mconv_...) returned by agent_conversation_create, instead of reporting that the conversation was not found.
- A task step keeps control of the agent conversations it started after its context is compacted: it can still read, list and steer them, and it still waits for their running turns before completing. When an agent can no longer answer or forward a question from an agent it controls, the error now says why, for example that the asking turn was interrupted by a restart, instead of a generic "changed, expired, or not assigned" message.
- A dashboard revised from a managed conversation no longer shows "Source unavailable." to its owner: a revision of an existing regular document keeps that document's visibility, while documents that started in a managed conversation still need their controlling chat.
- Markdown in chat, Rich documents, Markdown files, and exports now renders the inline HTML tags `small`, `sub`, `sup`, `kbd`, `mark`, `abbr` (with `title`), `ins`, `del`, `s`, `u`, and `br`, including Markdown inside them, instead of showing the tags as text. Other raw HTML is still shown as text.
- MCP tools with several enum arguments, such as Todoist `find-tasks`, no longer fail every call with a tool contract mismatch when the conversation runs on a different controller replica from the executor's connection.
- MCP OAuth callback cleanup now finishes for sign-in challenges that had already expired, instead of retrying them every few seconds on every controller.
- Stop new chats from showing "Conversation history is temporarily unavailable" while their first message is still being recorded.
- Tasks started with an explicit runtime profile no longer fail at workflow steps that run on another agent, such as the architect review in software development. The task profile now applies only to steps on the task's own agent; other steps use their configured step profile or that agent's default.
- Agent access to artifacts and deliverables no longer depends on the chat or task the agent is working in. The owner agent, an agent assigned to the document's project, and an agent with an explicit share (at its read or write level) can read and revise the document from any chat or task of the same person, including one in another project or in no project; previously such writes from another project were refused with `supersedes_not_found`. The person's role on the document's project still caps the agent (viewer reads, member also revises). Default `artifact_list_recent` and `artifact_search` results still keep to the current project and the agent's own documents, and naming a project now also lists the agent's own and shared documents there. When an agent is denied a document its person can see, reads now answer `Access denied` and revisions `supersedes_access_denied` with the reason, instead of claiming the document does not exist.
- An agent can again revise its own artifacts and deliverables after their chat was added to a project the agent is not assigned to, and a shared project chat can name its own project explicitly when writing a new document.
- Conversation windows left minimized on a dashboard for more than 30 seconds stop rendering in the background and reload when restored, so dashboards with several minimized chats use much less CPU and memory. Windows with a message still sending stay loaded.
- Stop advertising unverified recovery links when a failed delegation yields only partial tool evidence.
- Claude Opus 5.5, Haiku 5.5, and Fable and Mythos 5.1 and 5.2 now follow Anthropic's preserved-thinking contract on the native Messages transport, as Sonnet 5.5 already did: after a context projection, compaction or tool change, thinking whose prefix changed is no longer sent back as stale reasoning, valid thinking (including the open tool loop's) is sent back unchanged, and the thinking that is sent never leaves a gap. Model switches and account fallbacks on `api.anthropic.com` keep every model's thinking in the request, as Anthropic requires, so returning to a model reads its earlier reasoning again; thinking from earlier models such as Opus 5 is kept after a switch to a newer model on the same provider. Private thinking never crosses an endpoint boundary on any model the native transport serves: it is not sent to a custom Messages endpoint other than the one that produced it, and legacy thinking stored without a native envelope, whose origin is unknown, is no longer sent at all. On `api.anthropic.com` these requests also ask Anthropic to drop any block the local check missed instead of failing the turn, and log what was dropped as counts in `Anthropic input transformations` with the Cognis request and attempt IDs; a malformed report can never fail a request. Manual thinking budgets on adaptive-only models and forced tool choice on the models that reject it, or with a manual budget, now fail before sending. Once every controller and executor runs this version, existing native sessions on these models rewrite their prompt cache once while they stay on the same model and account, because their stored thinking proofs are recomputed; during a rolling deploy, replicas on different versions filter thinking differently, so a session served by both can rewrite its cache more than once.
- Long conversations under context pressure compact again instead of ending a turn without a reply: the preserved history tail is now sized by the conversation's own prompt budget and real replay cost.
- Typing in a chat that shows a product comparison is no longer laggy in Safari and the Apple apps; product photos no longer force a full page relayout on every keystroke.
- An agent profile that selects a named `cognis/<route>` model no longer inherits the agent's default provider, so turns using that profile stop failing with "A named route cannot override a concrete provider".
- The dashboard project list ordered by activity loads several times faster: latest activity is now read for all projects at once instead of with four queries per project.
- Project instruction files up to 64,000 bytes now load completely; previously anything after 32,000 characters was silently dropped. Larger files end at a line boundary with a marker that names the file, its size and the `read` call that returns the rest.
- Anthropic prompt caches now survive the next turn after a blocking delegation, an attached or written deliverable, or a finalization reminder. Replayed history previously added or dropped notices the live request had not shown, so the next turn re-wrote most of the conversation into the cache.
- Keep prompt-token calibration across controller restarts and Redis expiry by deriving it from the session history, measured against the request that actually served each response, so projection and compaction thresholds no longer act on an estimate about a third too low; and restart context usage revisions at the Redis server clock after the idle expiry of runtime metadata, so the session details show the current measurement and projection thresholds again instead of an older one.
- The first `python_execute` call after a kernel was lost (idle expiry, executor restart) no longer fails with `expected_generation_required`; it runs in a fresh kernel and reports `state_lost_reason`. A live kernel still requires its current generation. Idle kernels now live 60 minutes instead of 30 (`COGNIS_PTC_IDLE_TTL_SECONDS`), and at the kernel cap, now 32 (`COGNIS_PTC_MAX_KERNELS`), the least recently used idle kernel is evicted instead of new kernels being refused.
- `python_execute` works again for agents with more than 256 tools (for example many MCP servers). The tool plan is now a compact allowlist kept on the controller, and Python resolves tool descriptions on demand through `cognis.tools.search`, `describe` and aliases.
- python_execute on an executor older than the controller now says that the executor must be updated, instead of failing with an unexplained tool_manifest_mismatch. Tool argument validation never fetches remote schema references.
- Nested tool calls in `python_execute` now return JSON results parsed in `ToolValue.data`, with `ToolValue.text` free of the model trust wrapper and the provenance kept in `ToolValue.trust`.
- Nested tool calls from `python_execute` work again on standalone executors; a failing nested call now reports its actual cause instead of a generic message.
- Open Cognis windows send far fewer requests while agents run. Typing in one window no longer reloads comment staging in every other window, live chat streaming no longer reloads dashboard and project lists, project dashboards ignore changes to other projects' chats, background work and navigation counts are read once per window at a steady pace, and documents shown in chats or project resources are no longer fetched again on every update. Editing a task now refreshes open task lists immediately.
- Recordings in WebM from a browser recorder, which carry no duration in the file, now transcribe instead of failing with "media_probe_failed".
- Long sessions no longer rewrite their whole prompt cache at the start of a turn when the turn runs on a different controller replica or after a restart: user messages without a stored timestamp (question answers, controller instructions, older messages) now render identically on every replica.
- Retrying a paused task with no pending interaction now tells the agent how and where to resume it, including the task ID and current attempt number.
- The revision list in the document ⋯ menu no longer overlaps titles and timestamps on phones, marks the current revision with a check, and the revision row no longer stays highlighted after a tap.
- A revision that keeps its document's image icon now gets the icon's derived accent even when the earlier revision was written before accents existed, and a phone's document capsule moves the Chat button into the more menu so the title stays readable.
- Rich action sheets now open above document content with a persistent submit footer and safe bottom spacing. Table action cells match row stripes and hover colors, and leading headers align with their values. Unavailable data has a Refresh action without weakening freshness checks. Datetime inputs support a dynamic `now` default and fit narrow screens; form labels and file-size hints use clearer wording.
- Use consistent document controls in chat, Library and shared viewers, move Actions into the more menu, keep runs visible above fullscreen, and fill the screen when reading Library deliverables on phones.
- The document capsule's title menu is now shown in the browser top layer, like the more menu, so a tap on its rows reaches them on iPhone instead of the page underneath.
- Rich donut charts now show the tooltip for the slice under the pointer, labelled with the slice name, value, and share instead of `series-1`. Adjacent slices, including the first and last, no longer share a color. Chart hover no longer shifts the layout with a readout below the chart. The chart source line has moved to the end of the "Chart data table" and links the source data artifact in the Library when the reader may open it.
- Chat actions on Rich deliverables now ask the agent in their own conversation for each caller instead of posting into the conversation that published the document. Their buttons show a chat icon and which agent answers, and the owner gets an "Open conversation" link. "Share link" and favorites now render as normal rows in the document menu.
- Rich dashboards now show accessible disclosure indicators, natural-height column cards, compact filters with one changed-defaults action, readable source timestamps, nearby signed metric deltas, and authorized image thumbnails in data tables.
- Rich data tables size short values and headers from content, share row backgrounds with pinned icon actions, and combine row expansion into the first cell, with 57 px desktop and 69 px phone rows across report and dashboard layouts.
- Paged Rich documents show one stable header above a flat, sticky page bar on every page and surface, the chat card's comment count moves next to its controls, and Mermaid diagrams fit the width on phones and open in the image viewer to zoom and pan.
- Images declared in a newer revision of a live Rich document now load when the viewer was opened on an older revision and follows the latest one.
- The Rich data table's sideways-scroll hint no longer draws a bright vertical bar beside the pinned actions column, a phone's document capsule keeps room for the document and page name instead of squeezing it to two letters, and static exports keep their contents navigation.
- Restore data-source evaluation in private draft previews and publish lineage pointers using the canonical artifact and deliverable lifecycle states. Preserve explicitly typed Pulse payloads in generic Rich revisions while rejecting untyped inline Pulse claims and keeping validation preflight optional.
- Rich documents, their PDF exports and previews now render Czech, Slovak, Polish and other Latin Extended characters such as ů, ř and ł in the document font instead of a heavier fallback font in headings, bold text, table headers, summary cards and tab labels.
- Links in Rich documents, including those in table cells, key-value rows, cards and lists, are now shown in the accent colour with an underline instead of looking like plain text until hovered.
- Load Rich metrics on demand to keep chat startup within its bundle budget.
- Older revisions of a document you own now load their data again. A revision written by a managed child conversation that a regular chat later published showed "Source unavailable" in every block and "Deliverable not found" in the sidebar; you can read the whole history of your published documents. Dense line charts draw markers only on the point under the pointer, a long chart data table scrolls sideways instead of wrapping each cell, and a series keeps its colour across every chart of a document.
- Rich documents with pages work better on phones: date and time fields fit their cards
  on iPhone, filters open from a clear Filters button with the active count, switching
  or re-tapping a page scrolls to the top (Back returns to where you were), and the
  desktop page bar lines up with the content.
- Rich dashboards reserve loading space without exposing bindings or queries, keep metric rows compact in Safari, and contain wide tables. Phone readers use consistent header buttons, revision history in More, and collapsible compact filters with one save-defaults action.
- Keep relative date-range filter values available while another dashboard filter refreshes.
- Rich deliverable exports and the viewer render status tones as an icon with a name in the document language instead of raw English tone words, colour toned key-value items in static and PDF exports too, give chart y-axes round steps and room for the longest tick label, name a lone chart series after the y-axis or chart title in the data table, show "–" for missing points, and draw chart text in the document typeface.
- Every declared row action icon in a table now shows: the pinned actions column fits its icons instead of clipping all but the first.
- Live Rich documents reload faster after a source changes: unchanged sources are no longer loaded from storage again for every evaluation.
- PDF exports and rendered previews of Rich deliverables now show image columns in data tables as thumbnails instead of artifact IDs, and live action blocks show the action's label and description instead of an empty card.
- Rich table headers no longer spread accented labels into single letters or capitalise letters inside a word, and a table with pinned row actions no longer shows a vertical bar across its rows.
- Unify Rich viewer header icon buttons and menu icons, show Actions only when a document has actions, give document sources a type, host and excerpt, remove stacked divider rules, and open the desktop contents list as a popover anchored at its button.
- Close an open row-action popover before dismissing its fullscreen viewer when pressing Escape.
- Keep the unread blue dot visible alongside the activity spinner until a running chat is read.
- Recordings and voice input transcribed with ElevenLabs Scribe live models no longer fail when the audio ends shortly after a pause; Scribe live errors now keep their documented error type.
- ElevenLabs Scribe transcripts no longer contain filler words and false starts, and long voice messages no longer show cut-off words followed by invented fillers such as "Mm-hmm ..." every 16 seconds: realtime segments are now committed in speech pauses.
- Dashboards stay responsive while agents work on the same controller: each model cycle now resolves historical tool calls against the tool inventory once per tool name instead of once per call, and background-work and managed-conversation reads no longer rebuild their session-table aliases on every request.
- Signing-in again in the background no longer reloads open project dashboards, document conversation previews and favorites, so they stop flickering and refetching when the session refreshes. A project dashboard also loads its conversation and task lists once on open instead of twice.
- A side thread no longer shows "Conversation history is temporarily unavailable" while its first answer is still running.
- Agents running tasks that allow silent completion are now told that finishing without a notification stays silent, so they request a direct notification when a scheduled check finds something to report.
- Executor skill asset preparation failures now log correlated error types, OS error numbers, and code locations without logging asset contents or exception messages.
- A standalone document page that follows a newer revision now loads that revision's images, gallery and table images and changed icon instead of failing to find them.
- Fix image icons appearing as clipped strips in static Rich document renders.
- A step profile that is no longer available now fails clearly everywhere instead of falling back to other rules or to no tools: a task step fails with "Step profile ‹id› is no longer available" (an interactive task asks for attention, a scheduled task fails), a chat or channel turn is refused with that message, and an embedded document chat shows it in its panel. API calls return the error code `step_profile_unavailable`. Deleting a profile that a document's chat declares, or that a document chat uses, is now blocked too.
- Retrying a failed workflow step whose first attempt failed before any model turn (for example while its executor was offline) now admits the step instruction in the resumed session instead of failing with "Current user instruction is missing from history".
- A task that an agent creates from a chat now notifies that chat when it pauses on a gate, so the agent can explain the pause and resolve it before the gate times out. Before, only tasks created directly by the user triggered this follow-up. Resolving a task gate also reports the decision that was applied, so an explicit step retry no longer reads as "continue".
- The time-range picker on Usage, Work, Library and Rich filters again shows quick ranges and the custom range side by side on desktop, opens next to its trigger instead of over the sidebar, and stays open inside a Rich row action.
- Tasks interrupted while a parallel delegate call was still waiting for a free slot now resume and run that delegate, instead of pausing with "Legacy delegation has no unambiguous child reservation".
- The Usage Forecast tab projects again instead of always asking for more complete days, and it now also projects spend per provider and shows where each subscription rate limit is heading before its reset.
- The chat Usage tab no longer reloads its breakdown on every background update, and usage queries no longer restart the sidebar and navigation counts that are loading at the same time.
- Stop pricing Codex models that are newer than the bundled price catalog at $0, refresh the bundled catalog with GPT-6.2 prices, and fill the historical cost of calls made before a model's price became available once that price is published.
- The project Usage dashboard no longer fails with "Query limit reached", and project usage no longer includes task step rows that belong to a session outside that step's session lineage.
- Usage dashboard loads again for personal views once attempts accumulate; a per-subject attempt index keeps the readiness check within its query budget.
- Usage charts grouped by purpose, model or agent no longer fail with "Query limit reached" on busy hourly ranges; the row budget of a trend now grows with its number of buckets.
- Sending a chat message that contains only a voice recording works again instead of failing with "Nothing left to send".
- `web_fetch` reads old.reddit.com links again: Reddit now sends logged-out old.reddit.com visitors to a login page, so the fetch loads the same public page from www.reddit.com and reports the original URL in its metadata.
- Open Cognis windows no longer reload their sidebar and Work lists after every tool call an agent makes; only changes that the lists actually show trigger a refresh.
- Work activity overviews and chat snapshots are much smaller for conversations with many untitled delegations: a workstream title is now a short label of the delegated brief instead of the full brief, repeated on every Work item.
- Keep the Work panel loading for conversations with many managed children: the node cap no longer drops a compacted session while keeping its delegates, which failed with "Authorized Work graph must contain exactly one logical root".
- Open chat pages no longer reload the full sidebar each time a background agent's tool calls are projected; they refresh only running work and the Waiting list, and the full list only when chat list contents change.
- Open Work views and inspectors no longer reload every 15 seconds while any of the account's agents is working. Periodic reconciliation now invalidates Work only for changes whose live signal never arrived, parent and focused Work views refresh live when a child conversation changes, and a hidden Overview tab is not reread on Work changes.
- Workflow steps that never recorded their instruction, for example because they were interrupted while the executor reconnected or while Intaris could not create the step session, or because a route skipped them and later returned to them, now start normally on any controller replica, including steps that continue an earlier step's session or history. Steps suspended mid-turn continue with their admitted instruction and original step history boundary, while incomplete continuation history still fails closed.
- A review step that completes with a `rejected` outcome now continues to its review route, which sends the work back for revision with the review as context and applies the route's loop limit, instead of failing the task.
- Deterministic workflow steps now report a template reference to a missing value as an undefined value at its template location instead of an "unsafe value" error, name the size and limit of oversized context strings, and record when a tool or program result was too large to parse as JSON.
- Workstream, agent, and status filters in Work now retain activity from older compacted sessions instead of incorrectly treating it as root-conversation work.
- Keep executor heartbeats responsive while glob reads file metadata, separate superseded chat relay updates from expired deliveries in monitoring, and record content-free event-loop stacks before executor watchdog restarts.
- Deterministic workflow steps now report the source step and original result size when a tool result is too large to expose a requested field or array element, instead of silently treating it as undefined or reading a character from the preview.
- The phone Details sheet and full-screen reader now also apply between 640 and 767 px in the Library, keep keyboard focus on a focused overflow row, restore the browser status bar to the app's current appearance after a reader closes, and the PDF document icon is fixed without changing browser HTML exports.
- Moving a chat into a shared project from the conversation sidebar works in the native app again; the sharing confirmation now uses the in-app dialog.
- Starting a conversation from a recording sends the recording with the first message again instead of asking to send without it.
### Security

- Voice-message audio conversion now runs ffmpeg with a wall-time limit, file-only input, capped output and a guaranteed kill on timeout or cancellation, so a malformed or hostile voice message can no longer stall the controller or make it fetch remote media.
- Creating a channel contact mapping now only maps an external sender to your own account; administrators can map other accounts. The target must be an active user, so a sender can no longer be verified as another, disabled or unknown user.
- Hard step profiles are now enforced at dispatch: a step can no longer run a tool outside its hard profile by naming it directly, through `call_tool`, through orchestration, or from a Python program, and such calls return a clear `tool_not_in_profile` error while allowed calls are still evaluated by Intaris. Tasks and schedules accept a `step_profile_id`, and profiles apply with the precedence step, task, agent, default, where every less specific hard profile also limits the step.
- Static HTML and PDF exports of Markdown no longer turn raw HTML such as `div`, `span`, `img`, links, `details`, or `class` attributes into live markup after sanitization; it is now shown as text, as in the app.
- Enable the Python program runtime (`python_execute`, `python_kernel_*`) on every executor by default instead of requiring a host opt-in; set `config.program_runtime.host_enabled: false` (or `enabled: false`) to switch it off. The kernel runs with the executor user's full access, like `bash`. Python programs can now call every tool in the agent's own inventory, including management, task, workflow, joined orchestration, and model-invoking tools; each nested call still goes through the agent's tool permissions, `deny_tools`, and Intaris evaluation and approval. Only turn-control, tool-discovery, and the program runtime tools stay unavailable inside a cell. A cell may now make up to 200 nested calls.
- An explicit read-only restriction (`read_only_required`) now admits only tool operations declared read-only. Writes such as `memory_add`, write operations of multi-action tools, and external tools without a read-only declaration are refused, directly and through `call_tool`; Bash is still assessed per command.
- Native recording uploads use a per-device key that a native sign-in is exchanged for once; the key can only create and upload its own recordings and is listed and revocable with the other API keys.
- Every tool result, including artifacts, knowledgebase hits, memory search, conversation reads, feedback reads, delegated-agent results and `python_execute` output, now reaches the model as untrusted data inside a content-bound `<tool_result id="…">` wrapper that embedded text cannot close or forge; recalled memories and task details use the same framing. Content that looks like a prompt injection gets an `untrusted_content_alert` placed before it (tool-result alerts are also logged without content), and the system prompt explains how to treat both.
- Require resource ownership for private WebSocket operations regardless of the account's administrative role.
### Upgrade notes

- Enable artifact compression only after every controller replica runs this release with `COGNIS_ARTIFACT_COMPRESSION=none`; older releases cannot read compressed artifacts. After enabling it, do not downgrade below this release unless every `~zst` object has first been decompressed to its original name.
- Replace `document_source_write` in custom document chat profiles with `data_sql` for tables and `artifact_write` for patch, edit, or content updates to declared sources.
- Claude Opus 5.5, Sonnet 5.5, Haiku 5.5, and Fable and Mythos 5.1 and 5.2 now require the native Anthropic Messages transport. A provider that serves them through the LiteLLM transport (a custom endpoint with protocol `litellm`, or `auto` on a host other than `api.anthropic.com`) now fails these requests before sending; set the provider's protocol to `anthropic_messages` or use the official endpoint. A saved `none` reasoning effort for Opus 5.5 or the Fable and Mythos 5.x models (agent, runtime profile or session override) now fails the request before sending instead of degrading to another effort, because Anthropic rejects disabled thinking on these models; change it to `default` or an effort level.
- `session.prior_thinking_projection_enabled` and `session.follow_up_context_replay_enabled` are new and on by default; an explicitly stored value is kept. When upgrading from an earlier version, no older and newer controller may process turns at the same time, whatever the replica count: a rolling update overlaps old and new pods even at one replica. Stop all controllers before starting the new version (scale to zero, or use a `Recreate` strategy), or set both settings to false before the rollout, confirm they read false, and restore your intended values once every controller runs this version. Older versions reject unknown keys through the settings API; the Context management guide gives a rerunnable database statement and a preflight query for those.
## [0.19.2] - 2026-11-13

### Fixed

- Keep attachment presentation metadata out of assistant prose in model history,
  preserve historical file references through replay and pruning, and clarify that
  file inspection does not attach content to a reply.
- Consecutive file and resource exploration calls now share one tool group across model cycles in task-step Logs and chat, while command, edit and turn boundaries remain separate.
- In the Paper theme, assistant messages, chat documents and the task handling row now share the inset of tool rows.
## [0.19.1] - 2026-11-13

### Fixed

- Restore macOS ARM executor release builds using a supported GitHub Actions runner.
## [0.19.0] - 2026-11-13

### Added

- Automatically choose an eligible profile when a conversation starts, with Auto, Default, and explicit-profile choices and a configurable confidence threshold. Add per-agent session analytics controls independent of guardrails. The classifier route accepts native typed decisions or chat models; auxiliary_generation handles chat-only recap and workflow generation.
- Transfer artifact files over streaming HTTP with integrity checks and atomic downloads instead of embedding file bodies in control messages. Deterministic workflows can publish large files and retain compact artifact references.
- Share document lineages with named users and grant authorized agents read or write access across revisions. Revision history records each author, and conflicting writes do not overwrite a newer revision. Public comment links are opt-in and revocable; private links require authenticated access.
- Allow agents to contact Cognis users through the built-in app channel. Managed exchanges use normal chat and expose only delivered messages to recipients. Channel settings keep the app channel available, and managed conversations can select a project or use the target agent's default project.
- Add catalog support for GPT-6.1 Terra and Claude Fable 5.2, and recognize GPT Image 2.6 Flare and Sunburst image capabilities and prices. Preserve GPT-Image-2 generation and editing while reporting its upstream deprecated status.
- Add executor-hosted Python tool calling for conversations and reviewed workflow `program` steps, with live output and linked tool activity. Nested tools use normal authorization and approval. Writable calls remain subject to explicit read-only restrictions, and accepted or uncertain effects are not replayed. Conversation kernels retain state while alive; workflow steps start fresh kernels.
- Add comments on assistant messages, documents, table ranges, file changes, images, and PDFs, with explicit HTML-preview captures. Comments retain their exact source revision. Review and include them in a chat message or send them to a chosen conversation or task revision. Agents can reply to and resolve individual comments; sending does not resolve them.
- Add ElevenLabs synthesis and transcription, per-agent speech settings, document narration, and narrative podcasts. Supported OpenAI and ElevenLabs routes can stream audio before synthesis finishes. Conversation mode supports live transcription and interruption. Podcasts offer source-based Shorter, Default, and Longer estimates. Optional message-listening adaptation is disabled by default.
- Add usage accounting for model and media requests, with token and native-unit totals, immutable price snapshots, and separate provider-reported usage and estimates. Configured prices take precedence over the bundled catalog. Unknown usage and incomplete pricing remain visible. History cleanup is disabled by default.
- Add a Usage dashboard and read-only `query_usage` tool for costs, tokens, performance, companion services, forecasts, and stored provider limits. Compare work by conversation, task, schedule, agent, provider, model, or API client. Chat inspectors show conversation and child-work usage. Cost views keep currencies, pricing coverage, and known priced subtotals distinct. The default-enabled Usage analytics switch disables collection, processing, and analytics access after a controller restart without deleting history.
- Add retained request and proxy-session explorers with status, retries, timings, token totals, and estimated cost. Filter API-client traffic separately from Cognis inference and inspect authorized client, key, and allowlisted HTTP metadata without recording request content.
### Changed

- Open deliverables and project dashboards in separate desktop windows, including native macOS windows. The macOS companion adds app links, a configurable global panel shortcut, display selection for avatars, and Save dialogs for downloads. Spotlight restores account-local search history and uses Control-Shift-1 through 9 for numbered matches.
- New public artifact links and public deliverable links open the latest live document revision. Existing legacy artifact links remain pinned to their original revision. Comments remain attached to the revision that was reviewed.
- List assigned skills in agent context and discover other visible skills through skill_search. Skills created, imported, or edited by an agent are attached to that agent. Shared agents and system specialists can load authorized skills without gaining unrelated tools. Required asset preparation can recover on the same executor and fails before dependent output is rendered if preparation remains incomplete.

  Add a bundled Claude Code skill for scoped CLI delegation. Claude's native tools are not individually evaluated by Cognis or Intaris; use explicit permissions and an isolated executor.
- Task outcomes support direct delivery, agent handling, and optional finish instructions. Default handling sends successful results directly and uses an agent for other outcomes. Existing always-agent settings remain available as Agent. Primary agents can inspect and revise their owner's tasks from the owner's main chat. Task history distinguishes previous outputs from a replacement in progress.
### Fixed

- Restore the chat deliverable footer below the document and remove the separate task link line under successful task results.
- Preserve message order, interrupted replies, queued input, and the current request across refresh, compaction, and reconnects. Repair disconnected device-history windows and duplicate cached timeline identities. Add Force refresh to rebuild server history without discarding unsent or recoverable input. Recover PWA sessions after temporary browser-storage failures.
- Added document-local Find with Command-F / Ctrl-F, literal matching, match counts and previous/next navigation for opened deliverables and text, HTML and PDF artifacts. Chat and documents share compact search controls inside their existing toolbar, without covering or shifting content. On phones search replaces the header contents at the same height. Document action bars and extended menus offer search on touch devices. Search stays inside the document instead of reaching the Library or a view behind a modal.
- Unify document controls and revision selection across chat, Work, Library, and standalone viewers. Include assistant attachments in Work, group image revisions in a gallery, and prepare authorized documents with chat history. Improve PDF zoom, mobile controls, rich-document first paint, and public audio and video previews.
- Keep tasks queued through executor outages and recover delegated work across controller interruptions without replacing its execution identity. Preserve proven non-delivery and durable tool receipts. Agent steps can inspect uncertain mutation outcomes before continuing; deterministic steps still require explicit reconciliation rather than automatic replay.
- Fix reference-image edits, configured image-provider routing, and Gemini image retries. Recover supported inline Gemini video results without submitting generation again. Video job details can expose bounded, redacted provider rejection information only after explicit owner opt-in in a private conversation.
- Keep shared-conversation attention reader-specific, update project dashboards as work changes, and make questions and approvals easier to read without covering chat. Improve mobile navigation, Mermaid controls, history reading position, and comment-source navigation.
- Report expired or revoked Claude and ChatGPT sign-ins as requiring reauthorization. Stop affected requests instead of retrying them, show the provider and recovery action in chat and on the dashboard, and notify the provider owner or the administrator of a shared provider.
- Reduce repeated runtime, catalog, skill, and document lookups while retaining current authorization checks. Refresh executor eligibility during long-running work, improve bridge admission and reconnection, and keep updates flowing across controller replicas. Optional memory recall now defaults to a 500 ms budget; configured overrides and core memory bootstrap are unchanged.
- Allow the `manage_schedules` tool to set the auto (Default) completion delivery mode it already advertises, instead of rejecting it as invalid.
- Prevent SQLite cancellation cleanup from stalling controller shutdown by avoiding a driver release with non-idempotent connection cleanup.
- Finished tasks now link back to their task view from chat. Successful direct
  results keep their normal presentation; new failures and cancellations show a
  compact outcome card with partial output and expandable steps. Agent-handled
  outcomes use a task handling row without sending that boundary to external channels.
- Keep retained request pages and conversation usage summaries within their query budgets while preserving child-work access checks and incomplete-pricing indicators.
### Security

- Update DOMPurify to 3.4.17 and the locked devalue dependency to 5.9.4. Update Sharp to 0.35.5 to fix SVG decoding in developer image-review tools. Exclude local validation credentials and browser-review artifacts from controller image build contexts.
- Use authorized encrypted credential references for private MCP bearer authentication and executor tokens. MCP bearer resolution fails closed unless the executor connection supports credential-binding enforcement; upgrade and reconnect older executors. Isolate speech caches by owner and acting scope, recheck document access before signing audio, and reject cross-user transcription.

  Guardrails can match interpreter-run script files against executor-observed SHA-256 evidence. The evidence grants no permission by itself.
- Require the selected executor's explicit host-execution opt-in for native Python tools and evaluate nested local-tool arguments through the normal guardrail boundary. Python is not a sandbox: it can access the executor user's files, credentials, mounts, network, and processes. Enable it only on an appropriate execution host.
### Removed

- Remove automatic task workflow selection and its agent settings. Tasks without an explicit workflow use General task; explicit workflows and decomposed skills remain supported.
### Upgrade notes

- Upgrade Intaris before Cognis to a version that persists and acknowledges analytics_enabled and guardrails_enabled session flags. Cognis rejects session admission if those acknowledgements are missing or do not match.
- Upgrade controllers and executors together. Configure ingress to allow the intended upload and download sizes without whole-request buffering, and use shared artifact storage across controllers. S3 cleanup needs multipart-abort and ListBucketMultipartUploads permissions; retain an incomplete-multipart lifecycle rule. Deterministic attachment templates no longer receive inline content_b64, transfer capabilities, or signed URLs beside artifact IDs. Use artifact IDs and authorized artifact value references; URL-only, lazy, and deliverable references remain supported.
- Upgrade WebSocket executors with controllers and preserve their data and receipt directories. Unacknowledged receipts are not evicted and can block admission. Acknowledged payloads remain for up to fourteen days but may be reclaimed earlier under pressure; permanent identities still prevent replay. The default payload budget is 1 GiB. Set COGNIS_EXECUTOR_RECEIPT_MAX_BYTES and COGNIS_EXECUTOR_RECEIPT_MAX_CALLS in the executor environment to change limits. For existing systemd units, set OOMPolicy=continue and reload the manager; package upgrades do not replace custom units.
- Upgrade all controller workers before using relative-length podcasts. Apply migration 175 or the equivalent startup bootstrap. Finish or cancel these jobs before downgrading, because rollback removes their word-budget metadata. Existing jobs and explicit-minute API requests keep their previous budgets. Recorded audio sent to ElevenLabs realtime transcription requires FFmpeg on the inference host.
- Update scripted General task completion calls: blocked results require a failed outcome, and completed results require verification arrays named checks_run, results, and checks_not_run, with nonempty results. Historical outputs and custom workflows are unchanged. Retired available_workflow_ids, default_workflow_id, and workflow_selection_mode settings are discarded when execution settings are saved. Configure auxiliary_generation if recaps and workflow generation must keep the chat model previously assigned to classifier; otherwise they use the default chat route.
- Upgrade all accounting workers together; do not mix old and new traffic-dimension writers. Apply migration 187 or the equivalent startup bootstrap and allow automatic history rebuilding to finish before using affected views. Client, key, and HTTP detail cannot be recovered after detail expiry; archives retain only coarse traffic and authentication dimensions. Upgrade controller, common, and executor packages together before enabling untiered tariffs.
## [0.18.3] - 2026-11-03

### Fixed

- Keep timeline reading positions stable when wheel, touch, or keyboard input interrupts pending automatic scrolling.
- Keep dashboard provider cards compact when several quota windows and reset times are displayed, without hiding reset information or reducing refresh controls.
- Keep knowledge search and document navigation responsive after opening a search result or a document deep link.
- Keep full-chat drafts synchronized with pinned and dashboard views, and align tucked avatars at custom interface font sizes.
- Render dashboard agent chat windows from their canonical agent identity so newly opened or retained windows no longer appear empty when optional metadata is absent.
- Deliver canonical event updates to conversation subscribers that connected before the first session existed, while preserving child-session isolation.
- Keep agent configuration usable when persisted model metadata omits optional reasoning-effort or fast-mode capabilities.
- Allow controller package publication to retry an existing immutable project tag without rebuilding from a newer application revision, and recognize the build-only workspace manifest needed by locked dependency export while continuing to reject executor implementation in controller images.
- Preserve known running activity during incomplete executor telemetry, including conversations without unread messages and activity reported across Waiting pages.
- Finish database-session rollback before a cancelled caller returns, including repeated cancellation during cleanup.
- Mark conversations as read only after their displayed transcript is loaded, preserving read tracking across minimized windows and avoiding duplicate updates when pinned panels resume.
## [0.18.2] - 2026-10-24

### Highlights

- **Cognis on your Mac.** Menu-bar chats, pinned conversations, native notifications, and simple tool approvals.
- **Reusable agent hooks.** Configure reminders, memory consolidation, and skill learning, and inspect hook runs in chat.
- **Continue elsewhere with `/handoff`.** Prepare a continuation brief to copy or open in a new conversation.
- **A Library for ongoing work.** Organize documents, inspect revisions, manage sharing, and favorite deliverables.
- **Make the workspace yours.** Porcelain, Classic, Gruvbox, and Paper themes with Light, Dark, and System modes.
- **Offline continuity.** Read cached PWA content, queue uploads, and switch between cached chats faster.
- **Find work with Spotlight.** Search agents, conversations, projects, tasks, and Library documents.
- **Latest recovery and chat fixes.** Concise tool-output recovery guidance, compact session headers, correct attempt ordering, and historical-window placement.

### Changed

- Chat deliverables now flow with assistant responses, using chat typography and colors without a nested document frame. Right-aligned icons provide fullscreen, download, sharing, and responsive contents navigation; less frequent actions live under the three-dot control. Revision history stays below the content. Fullscreen and standalone readers retain their publication layout.
- Move chat diagnostic downloads to the bottom of the Session tab's collapsed context and runtime details, match the session panel styling, and include the conversation identifier in the filename.
- Keep the documented incomplete regression baseline: no further unit, contract, GUI/browser, or live-model tests are rerun at the operator's request, and skipped checks are not passing qualification. Ad-hoc Mac packages remain unnotarized and use normal app-icon/text notifications.
### Fixed

- Reduce prompt-cache invalidation by reusing accepted within-turn context when only a soft sizing target is crossed, while retaining exact pressure checks, protected evidence, and durable projection decisions.
- Keep completed local admissions and session compactions that demonstrably precede a partial history window before that window, instead of trailing recent activity. Preserve canonical history, live work and cached source data.
- Unify compact task and subsession headers with consistent info controls, chronological attempt selection below the step title, and a subtle running indicator without redundant follow labels or refresh rows.
- Reduce repeated tool-output recovery guidance in context placeholders and truncated previews while preserving recovery handles, anchors, artifact references, and existing replayed context.
- Use the standard square-and-up-arrow share icon consistently across document readers and native attachment sharing, keeping it distinct from copy-link and open-in-new-window controls.
- Chat now opens reliably after sign-in or delayed device-storage initialization without requiring a detour through the dashboard.
- Restore Classic Dark's original translucent warning, success, error, and information colors in deliverables, including callouts, badges, and status treatments. Other themes now preserve semantic background and border transparency.
- Restore Classic as the default theme and its subdued dark color treatments, improve neutral Porcelain surfaces and Paper typography, and align tool, approval, queued-message and mobile overlay styling with the selected theme family.

  Explicitly accept a 405 KiB chat-critical JavaScript budget for this release's measured 402.0 KiB graph; CSS and largest-chunk limits remain unchanged.
- Recover transient inference admission failures and preserve provider-directed waits in task steps without spending workflow quality attempts. Failed turns and tasks show the actual error with a recovery action; chat recovery controls clear when execution resumes or a newer message supersedes the failure, including after reconnect.
- Task logs retain compacted session history, expose earlier retry attempts, and share the dashboard and pinned chat workspace with work inspection and parent navigation. Upward history loading advances through event-only pages without requiring another scroll gesture.
- Allow task retries after pre-execution setup failures to create their first step session when the current attempt has no execution evidence, while keeping missing previously-started context and history-dependent initialization fail-closed.
## [0.18.1] - 2026-10-24

### Highlights

- **Cognis on your Mac.** Open agent chats from the menu bar, keep pinned conversations on your desktop, and review notifications or respond to simple tool approvals without returning to the main workspace.
- **Reusable hooks for your agents.** Configure reminders, memory consolidation, and skill learning around agent activity. Customize bundled hooks in Tools and inspect their runs directly in chat.
- **Continue elsewhere with `/handoff`.** Prepare a self-contained continuation brief—even during an active turn—then copy it or open a new-conversation draft.
- **A Library for ongoing work.** Organize documents by project, inspect revisions, manage sharing, and favorite artifacts and deliverables.
- **Make the workspace yours.** Choose Porcelain, Classic, Gruvbox, or Paper, each with Light, Dark, and System modes.
- **Offline continuity.** Read cached PWA content, queue attachment uploads, and switch between cached chats faster.
- **Find your work with Spotlight.** Search agents, conversations, projects, tasks, and Library documents with Command-K or Control-K.

### Changed

- The first published 0.18 distributions bring the macOS desktop companion, reusable agent hooks, in-app handoff, the Library, refreshed themes, offline continuity, and Spotlight project/session search. This release supersedes the unpublished 0.18.0 binary candidates; post-freeze upstream changes are reserved for a following release.
- Retain the documented incomplete regression baseline. At the operator's request, further unit, contract, GUI/browser, and live-model tests are not rerun; these waivers are not passing qualification. Ad-hoc Mac distributions remain unnotarized, use normal app-icon/text notifications, and are not Developer ID releases.
### Fixed

- Find the exact reviewed macOS draft prerelease through the release-aware lookup before attaching immutable assets, retaining draft/prerelease checks and refusing asset replacement.
### Security

- Replace environment-specific presentation, executor, and workflow examples with coherent synthetic fixtures, preserving identity relationships, protocol syntax, canonical digests, and long-token layout pressure.
## [0.18.0] - 2026-10-24

### Highlights

- **Cognis on your Mac.** Open agent chats from the menu bar, keep pinned conversations on your desktop, and review notifications or respond to simple tool approvals without returning to the main workspace.
- **Reusable hooks for your agents.** Configure reminders, memory consolidation, and skill learning around agent activity. Customize bundled hooks in Tools and inspect their runs directly in chat.
- **Continue elsewhere with `/handoff`.** Prepare a self-contained continuation brief—even during an active turn—then copy it or open a new-conversation draft. Add a focus to guide what the handoff preserves.
- **A Library for ongoing work.** Organize documents by project, inspect revision history, manage sharing, and favorite useful artifacts and deliverables. Favorites follow revisions as your work evolves.
- **Make the workspace yours.** Choose Porcelain, Classic, Gruvbox, or Paper, each with Light, Dark, and System modes that carry through chat, documents, and native chrome.
- **Better continuity on unreliable connections.** Read cached PWA content offline, queue attachment uploads, and switch between cached chats faster. Recovery better preserves reading positions and live updates.
- **Find your work with Spotlight.** Use Command-K or Control-K to search agents, conversations, projects, tasks, and Library documents, or jump straight to common actions.

**Mac distribution:** Initial builds use ad-hoc signing, not Apple Developer ID signing or notarization. macOS or organizational policy may restrict installation. Notifications use the standard app icon rather than communication avatars.

### Added

- Add admin API-key controlled, bounded controller profiling with light, CPU, allocation and combined levels, HA incarnation targeting, finite boot configuration, automatic cleanup and bounded structured reports instead of verbose diagnostic logs.
- Assign reusable agent lifecycle hooks for reminders, background actions, and idle skill learning. Manage hooks in Tools, inspect their outcomes in chat, and run detached prompts in internal child sessions without adding separate user notifications.
- Added account-aware light, dark and system appearance across application surfaces, chat, tools, documents and settings, with semantic colors, themed prose and syntax, live browser/native chrome updates, and system-matched loading, recovery and Apple launch screens. Embedded rich documents now follow application appearance by default while preserving explicit viewer Light, Dark and operating-system System choices. Standalone image viewers have a safe-area fallback, and printed documents hide viewer controls.
- Cognis now includes Porcelain, Classic, Gruvbox and Paper appearance families, each with independent Light, Dark and System modes. Classic is the default, Gruvbox restores its original warm yellow Light surfaces, and Paper provides warm neutral styling with compact chat text. Embedded readers retain the selected family when overriding their mode, and native chrome updates when the family changes.
- Export metadata-only chat diagnostics from the conversation inspector to investigate device-specific history ordering without sharing message text or tool inputs and outputs.
- Command-F and Ctrl-F focus and select the current view's existing search field. Full conversation search opens when collapsed; dialogs keep search focus inside their own content.
- Add disabled-by-default, pod-selectable controller resource attribution with delayed bounded CPU stack sampling, content-free session memory estimates, and automatic cleanup.
- Star artifacts and deliverables from chat, tasks, previews, or Library and filter Library to personal favorites. Favorites follow document revisions without granting access.
- Add `/handoff [focus]` to prepare a self-contained continuation brief with the current model and effective context, including during an active turn. Handoffs persist in the source session and appear as collapsed cards with copy and new-conversation draft actions.
- Include read-only allocator and Python-block accounting in explicitly requested resource captures to distinguish live allocation pressure from retained free arena space.
- Use an authenticated OpenAI-compatible inference API and reusable Cognis routes with operation-aware targets, fallback and recovery policies, executor selection, and provenance-backed model capacity information.
- Agents can manage model providers, custom inference routes, task model bindings, typed system settings, workflow profiles, and executors through dedicated action tools and bundled management skills. QuickStart enables full instance-management access for the first agent by default, with explicit opt-out and existing authorization, policy evaluation, and approval checks preserved.
- Browse the Library, author versioned artifacts, revise deliverables, and inspect revision history. Organize documents by project and manage public links and explicit agent access from the shared document viewer.
- Add an explicit public ad-hoc Mac distribution class with sealed bundles, truthful trust metadata, dual-architecture verification and post-publication Homebrew cask generation, while retaining strict Developer ID and notarization requirements for trusted releases.
- Add macOS companion packaging with whole-bundle development signing, gated Developer ID and notarized DMG builds for Apple Silicon and Intel, and checksum-verified Homebrew cask generation. Developer ID and notarized distribution remain gated on signing credentials and release qualification.
- Configure Claude prompt-cache lifetimes per provider model: primary conversations default to one hour; task steps, delegates, compaction, hooks and background requests default to five minutes. Supported TTL choices follow the backend. Route sessions may probe a higher-priority target after the shorter of their cache lifetime and the new one-hour idle-failback timeout, without interrupting active requests.
- The macOS companion now lists available agents independently of pins, provides native local Settings, aligns desktop avatars with the web rail, and improves conversation chrome and notification presentation. Simple tool approvals support unlock-required actions through the existing authenticated client; communication avatars remain subject to macOS signing capability.
- Review a persistent notification inbox and take targeted actions on approvals, task failures, and provider issues. Authentication challenges expire with their notifications, and project task results can notify relevant collaborators.
- Add bounded, yielding session-field memory estimates to explicitly requested diagnostic captures, without global heap scanning, tracing or cache mutation.
- Collaborate through project members, project agents, shared knowledgebases, and read-only shared conversation history. Discover accessible project chats and browse paginated project tasks, schedules, conversations, and documents.
- Monitor provider health and usage from the dashboard, configure SystemOne inference, and use GPT-6.1 Sol, Claude Sonnet 5.5, and Claude Haiku 5.5 with model-aware reasoning controls.
- Browse release history and compare versions in the app's What's new view. Development-time changelog fragments now generate the same release material for the app and GitHub release notes.
- Projects navigation returns to the last opened project and tab on this browser, with an explicit All projects link and a fallback when the project is no longer accessible.
- Global Spotlight-style command palette with keyboard navigation, bounded metadata search, schedule and settings discovery, dashboard-aware opening, and document workspace windows.
- Dashboard workspace windows can display artifacts and deliverables using the Library document reader.
- Set up Cognis in three guided steps: configure system models with an OpenRouter preset or custom providers, connect an executor, and create an assistant. Optional Codex, OpenAI, and Anthropic accounts, provider and model pickers, reusable agent templates, and avatar generation are available without exposing advanced configuration by default. Setup completion is saved across devices.
### Changed

- Manage system-agent overrides, secondary agents, owner-scoped credentials, and primary executors through agent management tools. Switch conversation profiles quickly and inspect acknowledged guardrail policy in agent context.
- Use transparent vector Cognis artwork across the web app, favicons, installation icons, splash screens, and notification assets.
- Bring compact chats closer to the main chat experience, improve pinned-agent dock interactions and display controls, and show activity-ordered projects on the dashboard. Preserve upload progress, improve command navigation, and apply selected chat motion settings.
- Dashboard provider columns now stack up to four health-only providers and fill space below short usage reports without reducing text size or hiding controls.
- Local Compose now uses the published Mnemory and Intaris images from GHCR, matching the Cognis and executor image references.
- Download portable HTML and Markdown deliverables with consistent hosted and offline rendering, preserved links, image previews, and simpler gallery controls.
- Cache the PWA workspace for offline reading, queue attachment uploads, and recover more efficiently on slow or interrupted connections. Keep previews and file saving inside the installed app, with faster cached chat switching and smaller reconnect payloads.
- Load the optional session details view on demand, with an explicit retry if its code cannot be loaded.
- Prepare portable skill assets and shared Python environments from the current load manifest, ingest knowledgebase images, and move running shell commands to the background from chat.
- Make Spotlight a balanced launcher for work, app pages, main-agent conversations and project dashboards. Keep idle results stable, use conversation avatars as primary icons, and pin desktop search above Notifications.
- Keep Spotlight stable during background updates, allow slower bounded searches, show agent avatars and update times, distinguish file producers, prefer agent-produced files, show only the latest scheduled task execution, and add subtle multi-select result-type filtering.
- Reduce repeated agent metadata reads and coalesce concurrent dashboard and sidebar requests without retaining authorization-sensitive results between requests.
### Fixed

- Retry executor bridge capacity rejection within the original tool admission, with bounded attempts and accurate capacity errors. Do not repeat duplicate admission requests or replay potentially started commands.
- Image tools and artifact read tools can use current agent avatars when the acting user has use or manage access to the owning agent.
- Agent settings now confirm hook and delegation changes with success notifications instead of repeated save notices. The detail header includes the agent avatar, and memory and guardrail settings are grouped with advanced evaluation controls disclosed separately.
- Load custom-route capabilities for existing agent and profile selections on every editor tab. Distinguish loading and discovery failures from unsupported thinking efforts, preserve saved settings, and offer retry before saving.
- Preserve upstream rate-limit and outage categories when every inference-route target is blocked. Report the earliest eligible target's retry time and retry known resets within the request deadline without resetting attempt or fallback limits.
- Forward exact approval receipts on evaluated retries, reconcile restored escalation pauses before claiming work, contain evaluation conflicts, and report sanitized evaluation-size and response errors.
- Artifact recovery recognizes URLs from the configured public controller origin instead of assuming a deployment-specific host. Set `COGNIS_PUBLIC_BASE_URL` when exposing the controller.
- Direct chat now exposes configured core tool groups by default under the direct soft profile, while preserving other profile, hard-profile, and explicit-exclusion limits. When a provider rejects a named tool omitted from the request—during stream opening or generation—Cognis can promote an exact authorized match or provide bounded discovery guidance and retry with a changed request. Recovery limits persist across same-turn reentry and reset for a new turn.
- Prevent background delegates from failing when the spawning chat turn completes and releases its execution fence.
- Upgrade databases that were initialized by startup bootstrap without duplicate-table failures in project knowledgebase assignments, inference routes, and agent hooks. Migrations preserve existing tables and create any missing tables independently.
- Prevent large rendered-history snapshots from failing workflow steps with Intaris HTTP 422 errors by recording size-bounded chunks and replaying only complete snapshots without truncating context.
- Preserve projection decisions across cached retries, keep per-call executor schemas stable during temporary outages, and retain native Responses message envelopes across cold replay and profile changes to avoid unnecessary prompt-cache misses.
- Keep background chat preloading from replacing the selected conversation, interrupting its loading, or changing its reading position. Clear stale compact-chat command results and isolate pending controls when switching conversations or session views.
- Foreground chat opening now handles account-context invalidation during cached hydration with the existing session-verification state, while ignoring obsolete route failures and ordinary navigation cancellation.
- Keep live sidebar updates ahead of device cache, preserve timeline refreshes received during loading, and show cached-history freshness. Compact and pinned work summaries avoid full history reads; reconnects refresh promptly without bypassing rate limits. Add bounded send/admission timing diagnostics.
- Keep chat history reading positions stable when another view loads older messages, preserve live updates during canonical history recovery, and allow upward history loading to complete when animation frames are paused.
- Prevent Safari scroll jumps and oversized chat rows, stabilize jump navigation and Markdown streaming, restore project document previews, and order grouped Library folders by document recency.
- Assistant messages use the same 70-character reading measure as rich deliverables in every theme; in Paper, tables and code blocks can use the full chat width. Long unbreakable text in notices no longer widens the chat or adds a horizontal scrollbar.
- Prevent older completed messages and tool activity from reappearing below recent chat history after reconnecting or reopening a PWA during a long-running turn.
- Restore Classic Dark to its pre-theme colors: original translucent status tints, slate-950 sheets, finer muted/strong text and raised-surface shades, and original timeline label tints. Make Paper status and category colors distinguishable.
- Avoid rebuilding the complete tool registry for individual classified-tool lookups and ledger updates, while retaining effective-definition validation and current handler routing.
- Prevent multi-minute context preparation delays in long conversations by avoiding repeated scans of tool groups during prompt pruning.
- Reuse exact native token counts for unchanged history blocks during long turns, reducing repeated context-projection CPU work without retaining message contents or changing prompt budgets.
- Reduce temporary memory used by large executor bridge results while preserving canonical bytes, and make the optional startup allocation profiler honor the profiling flag and selected pod.
- Refresh executor inventory and diagnostics, bind controller-owned readers correctly, return explicit errors for unsupported executor RPC methods, and avoid downloading tokenizer or model metadata assets at runtime.
- Synchronize admitted user messages across open chat clients through canonical append notifications and cursor recovery. Preserve timeline state across equivalent scope updates and isolate conflicting API providers without resetting sibling views.
- Clicking the background on main and project dashboards now minimizes all workspace windows without activating background controls, matching the tray's minimize-all action.
  New chats reuse the previous eligible agent across dashboards and Chat. Sending a message resumes timeline follow, typing in compact composers preserves the viewport, and composer profile settings are hidden during active turns. Chat defaults its channel filter to Web while retaining explicit saved selections.
- Restore existing dashboard conversation windows without requiring a free retained-window slot or redundant allocation metadata request. Distinguish visible, retained, and pinned-agent limits from owner, synchronization, and other open failures.
- Dashboard windows update their position and size once per animation frame while dragging or resizing, and save the final geometry when the gesture ends instead of writing saved layouts on every pointer movement.
- Deliverables inside Cognis now follow your account appearance, including task outputs and fullscreen views. Separate light, dark, and system controls apply only to external document readers.
- Projected conversation history now replays consistently across turns and cold-cache recovery without storing duplicate prompt or tool-result content.
- Controller and executor Docker builds now install runtime dependencies using frozen constraints exported from the workspace lockfile, preventing incompatible dependency drift.
- Resume persisted workflow gates after controller recovery without rerunning completed steps or clearing their evidence. Preserve original deadlines, arbitrate timeout/operator decisions durably, clear pauses atomically on cancellation, and reject stale gate responses from refreshed task controls.
- Prevent database deadlocks between trusted memory evidence or conversation forks and TODO persistence, and keep database pool occupancy metrics accurate after failed connection acquisition or invalidation.
- Executor image builds prefer IPv4 and retry when downloading browser components, so transient Playwright CDN failures no longer block executor releases.
- Release consumed executor WebSocket payloads and dispatch closures before waiting for the next frame, rather than retaining completed results on idle connections.
- Executor container images install the shared common package normally instead of as an editable workspace link, fixing executors that crashed at startup with a missing `cognis.json_codec` module.
- Preserve executor assignment notices in canonical session history across turns and cache loss, without duplicating unchanged notices or rewriting earlier assignments.
- Fix repeated Intaris rejections of executor recovery notices by deriving valid, stable append keys from persisted notice identities. Pending notices retry without changing their content or already-valid append keys.
- New conversation turns no longer inherit an expired executor recovery deadline from previous work. Executor recovery waits and successful recovery now appear as chat notices, and recovery timeouts explain how to continue.
- Preserve original message times in newly forked history, show completed delegations correctly after reload, render delegation results as Markdown, and confirm message-level forks before creating a separate conversation.
- Gemini image generation and editing now translate requested sizes into image configuration on both controller and executor instead of sending an invalid image_size field.
- Gemini providers configured with a base URL now use the versioned inference endpoint correctly, including custom provider roots.
- Gemini model discovery now includes Veo video-generation models and marks them as video models instead of chat models.
- Show handoff progress and failures immediately, update the result live, and preserve it across history loading. Simplify recipient creation to a source-defaulted profile picker, prepare a normal unsent draft, and persist a link to the created conversation on the original handoff card.
- Allow compatible Anthropic account fallback when earlier completed history contains Responses tool metadata. Keep active Responses continuations blocked and preserve explicit incompatibility errors instead of reporting false integrity failures.
- Keep configured hook assignments distinct from rendered conversation evidence when creating child guardrail sessions. Hook prompts explicitly request execution of the configured task while retaining inherited restrictions.
- Run each detached hook once within its original configured timeout, using normal session recovery instead of hook-level retries. Queue later eligible occurrences, retire legacy retrying runs as failed, and keep failed delivery independent of execution. Web chat now uses friendly hook names and one live hook card with direct session inspection.
- Resume unfinished hook sessions safely after runtime metadata or profile changes. Persistent failures now retry automatically with capped backoff and visible failure details instead of permanently blocking later occurrences; previously blocked runs recover without manual resets.
- Prevent historical idle-hook backfill, deduplicate and bound evidence reads, wait for the configured idle boundary, and prevent learning hooks from modifying system skills.
- Idle hooks now evaluate work accumulated since that hook's last successful detached run in the conversation, so a question-only follow-up no longer hides earlier work. Failed runs retain the unprocessed work window.
- Keep image attachments and composer text recoverable when local storage fails, and serialize reactive attachment metadata safely before queuing messages in full and compact chat.
- Image tools now offer provider-qualified models from active, visible providers and resolve those references consistently with model routing, including publisher-namespaced model IDs.
- Avoid restarting pending metadata reads for routine executor, progress and notification updates, keep sidebar refreshes serialized, and stop unrelated executor and schedule changes from rebuilding open chat timelines. Access-change and account fences remain immediate.
- Preserve numeric output-token counts in inference logs, accept optional operation and request correlation metadata without forwarding it to providers, and add bounded route labels to inference metrics. Accounting now distinguishes unknown usage from reported zero and emits nullable price estimates with provenance rather than implying failed requests are free.
- Delegated sessions inherit the parent's Intaris policy, including nested mode changes, instead of selecting the child agent's default. New agent and policy-editor defaults are Balanced; explicit Legacy selections remain available. Policy refreshes return the canonical acknowledged policy, and stale-approval messages no longer assume that a session change was the cause.
- Load the new-chat dialog on demand instead of including it in every conversation's initial JavaScript bundle.
- Library and chat share artifact previews for Markdown, CSV tables, Mermaid diagrams, highlighted code, PDF, HTML, and media. Markdown renders immediately on opening; editing preserves the original source with an optional draft preview.
- Calm the light themes: neutral status and category containers without colored outlines, a single-tone tool timeline, borderless assistant messages with soft user bubbles, and brighter Classic and Porcelain content surfaces with darker navigation.
- Rework the light themes: near-white content on a faintly tinted frame, hairline borders, and sentence-case section labels instead of letter-spaced uppercase.
- Keep the loading screen visible while restoring a session on the login page, avoiding a brief sign-in form flash for signed-in users.
- Restore LSP metrics for configured executors whose display names are not valid metric labels. Use a validated configured executor ID as the fallback, retain collision and cardinality guards, and use the same label in executor inventory.
- Ad-hoc macOS builds no longer include a restricted communication-notification entitlement that prevents launch. Notifications retain agent names, text and actions using the standard app icon.
- Preserve the pinned-agent rail's avatar glow at its scroll boundaries, including the first and last avatars, without removing activity or selection effects.
- Close MCP transports in their owning task when initialization is cancelled or times out, preventing orphaned background tasks and sustained executor CPU usage.
- Click outside a modal to dismiss it across the app. Unsaved editor and creation drafts ignore accidental backdrop clicks, including artifact edits and mobile sheets.
- Preserve native tool-call argument formatting across executor and controller replay, expose bounded authorized tools before bundled hook inference, and log content-free projection trigger and budget diagnostics.
- Restore isolated HTML artifact previews in the macOS app, including inline scripts, styles and supported embedded media. Clear previews on account changes and reject native actions initiated by artifact frames.
- Schedules no longer wait for conversation history or creation-only options before appearing. Task, schedule, agent, and workflow pages show primary data independently of auxiliary configuration lists, and avoid redundant list requests.
- Preserve retained results in partially pruned parallel tool batches across normal cycles and cold replay, protect interruption evidence, and retain pending projection decisions during below-threshold retries.
- Pinned avatar conversations now stay open in the web app and PWA until dismissed or navigation changes, instead of closing immediately after selection.
- Project instructions loaded mid-turn retain their canonical role across live requests and cold replays, preserving Anthropic prompt-prefix continuity.
- Normalize Anthropic artifact images and high-resolution JPEG/MPO attachments before inference, preserve supported thinking transitions and tool replay, and keep retry ownership and provider-qualified model identities consistent.
- Controller-only annotations are now removed from provider-bound messages across chat, Responses, streaming, and executor-routed inference, without modifying nested provider payloads.
- Prevent internal question JSON from appearing as an assistant response after answering structured questions, including when replaying existing chat history.
- Clear submitted chat messages from the composer reliably when draft autosave overlaps durable queue storage, while preserving newer edits and drafts from other windows.
- Continue from saved work when native reasoning output times out instead of ending the turn after one attempt, and show one error card for model and turn failures belonging to the same turn.
- Python distribution metadata now names the existing Business Source License, and controller source archives exclude private qualification reports.
- Align runtime test fixtures and UI contract checks with current session, document-access, sharing, and collaboration behavior. Correct controller type annotations and fail cleanly when a manual hook has lost its foreground session or artifact storage is unavailable. Release qualification now records risk-based coverage and infrastructure gaps explicitly.
- Preserve prompt-cache reuse by keeping controller tool discovery append-only through call_tool, replaying newly recorded native tool batches faithfully across turns, and avoiding larger omission placeholders for short tool outputs.
- Reduce repeated artifact permission queries, executor discovery queries, and dashboard inventory transfers. Restore PostgreSQL inventory metrics, release metadata connections before external requests, and add snapshot-copy and database connection diagnostics.
- Preserve provider failures when a Responses stream ends after an error event, and keep the original workflow failure instead of replacing it with a missing-deliverable error.
- Interrupted detached hooks now resume their existing session after reconciling outstanding tools. Bounded retries retain the same-hook reservation, expose retry/blocked card states, and allow manual continuation without starting duplicate work.
- Keep conversation-list and child-work refresh signals during WebSocket stream pressure, and prevent continuous child updates from repeatedly restarting sidebar requests. Coalesce follow-up reads without polling; reconnect saturated connections instead of leaving views silently stale.
- Reduce controller memory pressure from S3 retention inventories, avoid decoding unselected executor tool schemas for explicit assignments, and reuse the optimized JSON decoder for database reads without changing stored JSON.
- Stop recording and replaying full-transcript prompt snapshots that can exceed event limits and fail turns, while retaining threshold-triggered context projection and independent cache fixes.
- Reconcile recovered-turn notices with canonical history instead of changing payloads under an existing idempotency key. Report event-store failures separately from model failures. Refresh session details after model switches, preserve actual serving-provider provenance, and prevent stale context or quota data from replacing newer runtime measurements.
- Resolve thinking-effort and fast-mode options from custom route target models in agent and runtime-profile settings, offering only options supported by every fallback target.
- Preserve request-scoped routing notices across turns and cold-cache replay, and keep the executor-switch tool schema stable during temporary executor outages without relaxing runtime target validation.
- Preserve task intention across compaction, split oversized single turns, and bound consecutive compaction recovery without blocking progress. Defer automatic recaps until attached background work finishes.
- Preserve Unicode text and formatting when copying selected text from standalone deliverables, shared previews, and offline HTML, avoiding native clipboard URL encoding of colon-prefixed prose on iPadOS.
- Conversations without an active session now render correctly before a runtime model selection is available.
- Settings loads only the selected section instead of waiting for unrelated diagnostics and registries. Opening or switching settings sections no longer triggers an unsaved-changes warning without edits; real unsaved edits remain protected.
- Keep conversation drafts synchronized across full chat, dashboard, and pinned views so an untouched composer cannot block attachment sending. Remove dashboard chat refresh layout jumps and prevent empty search results from flashing during the search debounce.
- Conversation sidebar rows no longer shift when opening a conversation reveals its bookmark button.
- Recover stale conversations, unread indicators, and child-work activity when reopening the conversation list without polling. Keep current child TODOs and status authoritative over cached delegation previews.
- Sidebar and Waiting updates now recover automatically after temporary failures, with bounded retries that pause while the app is hidden or offline. Resource-local failures no longer unnecessarily delay independent refreshes; server-directed cooldowns remain shared.
- Restore single-click conversation forking without a browser confirmation dialog, with immediate progress feedback and duplicate-click protection.
- Keep skill loading and tool discovery append-only: activation no longer changes direct tool schemas, dynamic-skill sessions use a stable discovery surface, and canonical replay preserves skill instructions, activation eligibility, attachment context, and artifact reminders.
- Add a touch-accessible Spotlight magnifier beside Close in the mobile navigation menu, with safe focus handoff and tap-outside dismissal.
- Show configured project avatars or colored project icons in Spotlight instead of a generic project symbol.
- Finish stale approval waits immediately when Intaris invalidates their session or policy receipt, including after controller restart. Return a re-evaluation result instead of recording a human denial, and remove the settled approval card without bypassing freshness checks or executing the tool.
- The loading screen and browser color now use the last selected theme on this device instead of Classic, and Library and attachment preview controls, the image viewer, and model cache settings follow the active theme.
- Remove favorite stars from chat attachment rows and image thumbnails. Favorites remain available in previews and Library with smaller, borderless controls.
- Restore Classic as the default theme and its subdued dark color treatments, improve neutral Porcelain surfaces and Paper typography, and align tool, approval, queued-message and mobile overlay styling with the selected theme family.

  Explicitly accept a 401 KiB chat-critical JavaScript budget for this release's measured 400.8 KiB graph; CSS and largest-chunk limits remain unchanged.
- Keep accepted tool history stable across turns and reduce old tool evidence only above the lightweight-compaction threshold, preserving provider cache reuse.
- Settle open chat timelines when the account or server context is invalidated, release obsolete subscriptions, and offer verified same-account recovery instead of leaving a loading spinner. Bound typed JSON requests through coordination and response decoding, and cancel pending-request reads when their view closes or changes.
- Share cached timeline data and in-flight loads across full chat, compact chat, dashboard, and tray views. Bound stalled response-body reads, keep critical history errors actionable, and advance empty history without depending on animation frames. Load the optional Work inspector on demand to reduce chat startup resources.
- Resolve unambiguous MCP server-name references consistently across skill loading and tool discovery/dispatch. Report unresolved skill bindings explicitly and return exact tool matches before relevance-ranked results, including already-visible tools.
- Avoid repeating successful audits of unchanged native tool contracts during registry construction, while preserving fresh validation for modified contracts, arguments and authorization.
- Pinned and native tray chats load account-owned chat preferences on cold open and refresh changes made in other windows. Expanded activity groups use consistent compact spacing between tools and assistant messages.
- Preserve controller reminders and mid-turn context notices in their original prompt positions across turns, allowing provider caches to reuse conversation history.
- Wait for TypeScript project diagnostics on the first semantic query so cross-file definition lookup resolves imported symbols instead of stopping at a temporary single-file import alias.
- Preserve existing video job tables when applying database migrations after startup bootstrap.
- Fix Codex turn failures caused by unsupported regular expressions in video-tool cost schemas, while preserving exact decimal cost validation and spending limits.
- Veo routing now accepts the video-generation metadata returned by model catalogs. Video spending limits are optional and off by default, with advanced account controls instead of a JSON and job-administration panel on Routing.
- Prompts now require models to use only tools visible in the current request and discover other authorized capabilities before calling them. Deterministic provider rejections for unavailable tool names stop retrying the identical request, while transient failures retain recovery.
- Fixed workflow steps failing with an async database error when an executor briefly disconnects between steps. New step sessions retain the executor pin generation, and recovery safely reloads pin identity after a rolled-back projection.
- Preserve scheduler wakeups received during an evaluation pass, reduce direct-turn discovery queries, and prevent older settled failures from hiding pending failure notifications.
### Security

- Enforce explicit agent artifact entitlements, project membership, revision visibility, and document-sharing boundaries. Keep published rich-artifact references scoped to their authorized source and retain authenticated owner-only recovery for expired deliverable links.
- Keep managed-session deliverables scoped to their authorized conversation when viewing or downloading them in the browser. Owner authentication alone no longer provides an unscoped fallback around managed-conversation access checks.
- Reconstruct example fixtures with fictional data and remove operational screenshots from the current documentation.
### Upgrade notes

- Do not mix hook-enabled and older controller runtimes that cannot honor hook activation and handoff boundaries. Follow the Agent Hooks rollout guidance, preserve durable hook state, and reconcile active work before a downgrade.
- Upgrade Intaris alongside Cognis before enabling the new plan-mode and workflow-step policy behavior. Plan mode does not itself impose a strict read-only ceiling; select the required outcome bounds explicitly. Older Intaris versions can still infer a read-only ceiling from plan mode. See the Chat modes guide.
- Back up the Cognis database and apply migrations before starting the new controller fleet. This release adds project collaboration, document revisions/access, notification inbox, inference routes, and hook persistence. Upgrade executors as well so skill asset preparation and background shell controls use matching contracts.
- Video policy `enabled` now enables optional spending limits rather than enabling video generation. Missing or disabled policies no longer block authorized video requests. Existing enabled policies retain their limits, and explicit request cost caps still require a model estimate. Provider charges and normal tool authorization continue to apply.
### Release qualification

- The full final-tree regression baseline is incomplete. Existing qualification and focused checks for the latest fixes are retained; expensive broad-suite reruns were explicitly waived.
- GUI/browser acceptance, including headless Linux and native macOS scenarios, was explicitly skipped and is not a passing qualification. Earlier GUI failures have not been cleared by that waiver.
- Initial Mac artifacts are ad-hoc signed and unnotarized. Dual-architecture packaging does not establish physical Intel runtime or communication-avatar acceptance.

## [0.17.1] - 2026-09-28

### Fixed

- Made automatic continuation replay stable across server-generated message timestamps while retaining conflicts for changed explicit metadata, content, and metadata origin.
- Preserved exact replay of existing pending and completed admissions without rewriting persisted hashes or inferring the origin of legacy metadata. Legacy timestamp differences remain conflicts.
- Replaced full-history window ranking in recent Work activity with batched index-ordered pages, preserving distinct top-ten results and artifact visibility checks.

### Upgrade notes

- Coordinate the upgrade of all controller admission writers, including automatic continuations and recovery workers. Quiesce ingress and finish active admission/handoff transactions before stopping old writers; resume only after the complete fleet is upgraded.
- Mixed-version admission writers and rolling downgrade after new admissions are not supported. Keep existing rows and idempotency keys; reconcile uncertain requests rather than deleting records or issuing fresh keys.
- Existing requests without their original timestamp cannot use the exact legacy replay path. Draining pending work alone does not remove this limitation.
- This patch supersedes the tagged v0.17.0 candidate. Do not replace its tags or attach patch-version binaries to that tag.

## [0.17.0] - 2026-09-28

### Added

- Added persistent conversation recaps with recent-work summaries and richer artifact and file-diff statistics.
- Added configurable agent outcome bounds and conversation YOLO mode, with stored-policy verification and visible guardrail warnings.
- Added GPT-6 Sol and Luna and Claude Opus 5.5 model support, plus a credential-free model-support preflight for repository maintainers.
- Added agent and task escalation timeout overrides and richer, routed PWA notifications.

### Changed

- Improved context budgeting with calibrated projection, deferred compaction, and durable lifecycle cards.
- Improved deliverable diagrams, tables, typography, and print layouts; reduced cache and runtime memory pressure.

### Fixed

- Fixed turn recovery, retry lineage, managed-session ownership, and deterministic workflow keys across sessions.
- Fixed Anthropic orphan results, executor bridge cancellation, and transient Chat recovery notices.
- Fixed documentation navigation, recap projection typing, and evidence-admission validation at the release gates.
- Fixed mobile rich-text overflow and Mermaid layout with reduced motion enabled.
- Preserved authoritative streaming updates without Redis and restored table-of-contents focus across responsive layout changes.
- Prevented competing service-worker registrations from reinstalling the same worker during page reloads.

## [0.16.0] - 2026-09-20

### Added

- Added attributed application observability, event-loop lag monitoring, maintenance leases, and high-availability background-worker diagnostics.
- Added richer publication-grade deliverables with reusable viewer chrome, embedded fonts, additional composed scenarios, and expanded responsive visual coverage.
- Added broader artifact preview support and managed delegation policy controls across the API, runtime, and agent editor.

### Changed

- Improved canonical history replay, context assembly, compaction publication, session caching, and turn scheduling for large or interrupted conversations.
- Improved Chat v2 runtime authority, sidebar activity reconciliation, attachment presentation, and mobile/PWA layout behavior.
- Improved deliverable export, retention, maintenance, and validation contracts.

### Fixed

- Fixed transient history gaps, claimed-turn reconciliation, abandoned stream progress, stale runtime state, and recoverable tool-result ordering.
- Fixed Anthropic tool adjacency and orphan-result handling across interrupted or retried turns.
- Fixed high-availability maintenance fencing, executor connection ownership, session-fork recovery, and trusted-evidence queue behavior.

## [0.15.0] - 2026-09-13

### Added

- Added bounded LSP code intelligence with capability negotiation, compact query output, directory outlines, call hierarchy, edit diagnostics, telemetry, and real-server coverage.
- Added per-agent skill assignment management across the API, runtime, tools, and UI.
- Added Anthropic usage and rate-limit reporting, adaptive reasoning support for Claude Fable 5.1, and model-registry drift visibility.

### Changed

- Improved provider reasoning, fast-mode handling, prompt estimation, and session-scoped runtime behavior.
- Improved Matrix rich-message formatting and model settings diagnostics.

### Fixed

- Fixed direct-turn tool dispatch fencing and task dispatch compatibility across concurrent sessions.
- Fixed Anthropic prompt caching, duplicate replay, deterministic rejection handling, and unbound wire tool-name recovery.
- Hardened MCP OAuth network destinations and bounded untrusted LSP server output, startup, cancellation, and telemetry.
- Fixed recoverable direct turns, stale stream retirement, and Chat v2 runtime authority behavior.
- Fixed session runtime diagnostics and cached-token layout in session details.

## [0.14.2] - 2026-09-11

### Fixed

- Fixed runtime authority lifecycle typing in the Chat v2 relay and scheduler.
- Fixed embedded documentation so bundled WebP screenshots resolve correctly.
- Fixed Anthropic tool schema compilation for explicit object roots with cross-field `oneOf` and `anyOf` constraints.

## [0.14.1] - 2026-09-11

### Changed

- Clarified project-specific harness instructions and orchestration guidance.
- Improved task and conversation Work activity grouping and scope identity.

### Fixed

- Fixed Chat v2 runtime authority ordering, durable revisions, scoped overlay reconciliation, and read-tail behavior.
- Fixed rich step deliverable hydration and truncated memory result previews.
- Fixed plain-text selection copying so copied text does not include Markdown syntax.
- Fixed executor rollout recovery and kept delegated Work graphs single-rooted.

## [0.14.0] - 2026-09-09

### Added

- Added focused child-session diagnostics, bounded nested-session discovery, and improved scoped Work activity inspection.
- Added richer executor capability reporting and safer targeted-executor path routing.

### Changed

- Improved managed channel lifecycle controls, delivery recovery, and route occupancy diagnostics.
- Improved compact dashboard chat windows, conversation inspector state, and rich deliverable navigation across responsive layouts.
- Improved Work projection seeding, materialization recovery, and browser release coverage.
- Improved direct web search with bounded DDGS engine selection, diagnostics, and deadlines.

### Fixed

- Fixed managed channel recovery and delivery ordering across controller and remote executors.
- Fixed stale focused-session identity, nested overview synchronization, compact outbox drains, and historical runtime attribution.
- Fixed rich deliverable SVG identifier collisions while preserving internal Mermaid references.
- Fixed browser regressions in mobile controls, Task Cockpit navigation, standalone deliverables, file history, rotation, and Work refresh behavior.

## [0.13.0] - 2026-08-09

### Added

- Added durable Work projections, scoped inspection, file evidence, activity trees, and responsive workspace navigation for task and conversation execution.
- Added explicit channel recipient resolution, managed channel conversations, observed message history, and artifact delivery across supported adapters.
- Added knowledgebase sharing, lifecycle recovery, document follow-ups, and richer browser and management surfaces.
- Added workflow task-cockpit controls, persistent task control chats, deterministic step execution, and reusable owner artifacts.

### Changed

- Improved Chat v2 synchronization, cache behavior, high-availability recovery, context management, executor routing, and provider telemetry.
- Improved local model discovery and reconciliation, rich deliverable rendering, web extraction reliability, and responsive mobile UI behavior.

### Fixed

- Fixed managed conversation routing, task and channel delivery, durable turn recovery, session navigation, and Work projection consistency.
- Fixed streaming, cache, browser, provider, migration, and background-repair races across controller and UI surfaces.

## [0.12.0] - 2026-07-25

### Added

- Added publication-grade rich deliverables with canonical charts, artifact-backed media, standalone exports, authenticated sharing, PDF rendering, and Pulse authoring contracts.
- Added native Anthropic Messages support, subscription authentication, server-side tool search, recursive tool schemas, and preserved native response envelopes.
- Added managed local-model discovery, provider-owned deployments, Ollama reconciliation, hardware capacity planning, and executor resource-health reporting.
- Added runtime profile management and switching, unified tool introspection, managed-conversation lineage operations, and durable delegate follow-up recovery.

### Changed

- Migrated conversation, session, and task-step presentation to the scoped Chat v2 protocol with shared rendering, deterministic grouping, and improved streaming performance.
- Improved context projection, idle compaction, executor reconnect handling, channel delivery, MCP OAuth lifecycle, and release validation coverage.
- Expanded rich UI presentation, mobile/PWA resilience, channel formatting, and operational diagnostics.

### Fixed

- Fixed duplicate or missing tool activity, attachment and deliverable recovery, managed-conversation delivery, and stale Chat v2 state across reconnects and navigation.
- Fixed executor retry and browser lifecycle races, provider routing edge cases, migration/bootstrap gaps, and local-model configuration consistency.
- Removed obsolete legacy WebSocket transport tests that could block the complete backend suite and refreshed unit fixtures for current orchestration contracts.

## [0.11.2] - 2026-07-06

### Fixed

- Fixed workflow step evaluation so persisted deliverable content is used instead of stale transient output.
- Fixed oversized context projection handling to avoid entering critical mode solely because of a single large tool result.
- Improved the managed-conversation mobile footer layout in the chat UI.

## [0.11.0] - 2026-07-05

### Added

- Added the Chat v2 realtime sync architecture with runtime overlay frames, REST snapshot/sync/backfill endpoints, and invariant coverage for ordering, deduplication, reconnection, and final-state preservation.
- Added a deterministic mock-LLM E2E harness, browser replay scenarios, and expanded golden streams for streaming, tool-output, reconnect, and multi-phase assistant flows.
- Added Matrix channel support and richer channel/account controls, including group-room handling, authenticated media download, thread overrides, and improved formatting.
- Added Anthropic subscription OAuth support, executor-routed inference fields, live context-usage streaming, chat display preferences, and rich Chat v2 tool/thinking/delegation rendering.

### Changed

- Reworked chat rendering around scoped Chat v2 projections, grouped activity/tool segments, stable runtime ordering, scroll stability, and shared session/task-step views.
- Improved MCP OAuth, executor reconfiguration, provider routing, Responses/Anthropic request handling, prompt-cache assembly, and tool-call loop hygiene.
- Improved task board/detail performance, PWA update handling, sidebar/conversation state reconciliation, structured question UX, and mobile chat controls.
- Expanded backend and UI tests across Chat v2, channels, MCP OAuth, provider routing, notifications, executor runtime, and E2E streaming scenarios.

### Fixed

- Fixed Chat v2 streaming races that caused duplicate, disappearing, stale, or incorrectly ordered messages across tools, thinking blocks, compaction, reconnects, and refreshes.
- Fixed notification retry idempotency, managed conversation delivery, channel attachment handling, Matrix room classification, and known Matrix thread follow-ups.
- Fixed LLM/provider edge cases for Responses transcript persistence, cache breakpoint lists, provider kwargs sanitization, stream failure continuations, and model discovery.
- Fixed executor/tool hardening issues around skill asset materialization, rejected OAuth-token recovery, MCP server changes, artifact refs, file diagnostics freshness, and legacy MCP category disables.

## [0.10.0] - 2026-06-21

### Added

- Added MCP OAuth device-code flow support with token refresh serialization and regression coverage.
- Added contextual controller aliases for tools and deterministic workflow step specifications.
- Added backend filtering for expired one-shot schedules and UI grouping for conversation history by activity date.
- Added markdown output anchors and recovery support for large tool-output navigation.

### Changed

- Improved chat timeline projection, live-state reconciliation, sidebar projection loading, and conversation open performance.
- Refined structured question prompts, inline answers, pagination, and pending-question collapse behavior.
- Tuned workflow and software-development prompts, delegated language guidance, and background activity reminders.
- Improved managed-conversation maintenance, stale conversation cleanup, and reusable managed-chat reminders.

### Fixed

- Fixed streamed context overflow recovery, native attachment preservation, and retained assistant/user timeline state across replay and refresh.
- Fixed MCP OAuth redirect URI handling and token refresh serialization.
- Fixed runtime completion notifications, stale managed conversations, and delegated specialist/system-agent selection safeguards.
- Fixed markdown output anchor deduplication and tool-output recovery anchors.

## [0.9.0] - 2026-06-14

### Added

- Added runtime profiles and per-agent execution profile controls across agents, schedules, workflows, APIs, bootstrap, migrations, and UI forms.
- Added system tool override management for agents, including MCP/system tool toggles and regression coverage.
- Added certified Signal CLI runtime management with install validation, direct JSON-RPC receive mode, and receive-mode tests.
- Added hidden-user projection support for provider controller notices and expanded Anthropic proxy/tool discovery compatibility.

### Changed

- Improved agent loop, workflow engine, tool exposure, context assembly, and delegation routing to respect profile-scoped execution and conversation surfaces.
- Improved message projection and LLM provider handling for Anthropic-compatible proxies, tool argument schemas, deferred loading, and search tool discovery.
- Refined task, schedule, and workflow serialization surfaces for runtime profile metadata and execution selectors.
- Expanded UI and unit coverage for agent profiles, tool exposure, direct Signal receive mode, workflow runtime behavior, and provider projection.

### Fixed

- Fixed cross-agent profile leakage in delegated conversations and isolated conversation profiles by agent.
- Fixed classified tool execution metadata usage, channel read receipts, history cursors, and chat reset handling.
- Fixed Signal direct receive notification handling and JSON-RPC startup behavior.
- Fixed workflow evaluation evidence to include session tool events and deferred tasks while executors reconnect.

## [0.8.0] - 2026-06-10

### Added

- Added managed agent conversations with chat UI support, retry handling, parent notifications, and durable managed-conversation state.
- Added first-class workflow question sets, richer workflow tool rendering, evaluator retry todo reopening, and a conversation summary tool.
- Added MCP server group tool assignment, OfficeCLI document tools, local compose stack support, and proactive skill update guidance.
- Added session policy UI/API propagation, compaction progress cards, background work reminders, and richer chat timeline status indicators.

### Changed

- Improved Responses and LLM streaming ownership, reasoning-state preservation, replay behavior, and content-part gating.
- Hardened context projection, compaction recovery, same-turn pressure handling, memory recall preservation, and task context injection.
- Improved MCP OAuth initialization, token refresh, timeout handling, executor reconfiguration, and nested auth failure classification.
- Refined chat routing, sidebar state, active chat recovery, route-change handling, conversation switching, and selected-agent direct chat behavior.

### Fixed

- Fixed oversized tool argument handling, classifier retry loop bounds, streamed assistant commentary preservation, and final transcript isolation.
- Fixed managed queued message handling, async work handoff behavior, agent-work continuations, and parent notification for async managed conversation creation.
- Fixed local compose release validation, migration sanity checks, OfficeCLI validation, executor websocket reconfigure recovery, and release-blocking regressions.
- Fixed UI loops, compaction timeline persistence, read-state synchronization, active tool snapshots, and workflow/task rendering regressions.

## [0.7.0] - 2026-06-01

### Added

- Added MCP OAuth authorization support with dynamic client registration, OAuth settings in the tools UI, and persistent MCP OAuth storage.
- Added sticky agent-direct chats, cached conversation switching, chat forking during active turns, and long-lived chat idle checkpoint compaction.
- Added UI affordances for selected-agent chat shortcuts, degraded executor visibility, native patch preparation, backing-session counts, and step todo summaries.
- Added session policy propagation to Intaris and new task session policy metadata.

### Changed

- Improved direct chat lifecycle handling, sidebar history refresh behavior, notification state synchronization, and conversation attention indicators.
- Tuned Codex and ChatGPT streaming, provider retry diagnostics, context projection, compaction, and runtime recovery behavior.
- Improved executor reconnect handling, MCP transport isolation, browser session behavior configuration, and schedule/runtime routing.
- Expanded API, workflow, runtime, and UI test coverage for recent chat, executor, MCP, scheduler, and workflow behavior.

### Fixed

- Hardened native apply-patch retry handling, malformed empty patch rejection, custom tool input streaming, and degenerate response stream diagnostics.
- Fixed orphan live tool-output buffering, stale active tool snapshots, history chronology, cached refresh banners, and direct conversation session recovery.
- Fixed Intaris title waits for adoptable conversations, task/session policy typing, weighted todo progress calculations, and browser/web extraction edge cases.
- Restored release validation tests and improved release-blocking regression coverage.

## [0.6.3] - 2026-05-24

### Fixed

- Auto-continued chat turns after the tool-call ceiling is reached so tool-heavy turns can finish instead of stopping early.
- Allowed task creator agents to manage delegated tasks they created, preserving delegated task ownership metadata through APIs and queues.
- Inferred routing model capabilities more accurately for provider/model settings and routing UI.
- Hardened executor image generation and structured image tool results, including fallback image result URLs and provider-compatible output handling.
- Cleaned up implementation-stage tracking documentation.

## [0.6.2] - 2026-05-24

### Fixed

- Hardened compaction session rotation so provider identity and guardrail context survive rotated sessions.
- Preserved provider identity metadata through guardrail calls and added regression coverage for session rotation behavior.

## [0.6.1] - 2026-05-23

### Added

- Added explicit CRUD support for agent-specific tool assignments across runtime support, managed-agent tooling, documentation, and tests.

### Fixed

- Preserved the original artifact owner context when reading artifacts through routed tools so shared or delegated reads do not lose access to the source artifact.
- Allowed repeated idle continuations in the agent loop so silent or continuation-only turns can keep progressing instead of stopping after the first idle continuation.

## [0.6.0] - 2026-05-23

### Added

- Knowledgebase ingestion and retrieval with artifact-backed sources, native hybrid search, source context reads, per-agent assignments, CRUD tools, token-aware chunking, configurable per-knowledgebase chunking settings, and embedding model routing.
- Direct Codex transport and native Codex discovery/usage support, plus Claude Agent SDK executor integration, Claude model catalogs, setup flows, provider settings, and Anthropic-compatible base URLs.
- Plan/build chat modes, starred conversations, separate chat popup windows, same-conversation undo/redo, todo progress indicators, and richer context diagnostics.
- Background shell status reporting, executor reconnect and routing improvements, project metadata loading for path-scoped agents, and channel context exposure to agents.
- Paged full tool-output viewing, streamed tool-output snapshot preservation, visible tool select matches, improved browser fetch consent handling, and Reddit JSON fetch fallback.

### Changed

- Reworked context projection and compaction around pressure-aware tool output budgeting, provider-overflow recovery, canonical projection, bounded compaction recursion, and more stable within-turn re-projection.
- Refined LLM provider behavior by removing Responses continuation dependence, dropping the Claude Code SDK provider, improving ChatGPT/Codex stream caching and idle recovery, and making model/provider routing more explicit.
- Improved conversation loading and live chat reconciliation with cached switches, authoritative reload boundaries, stable event state, preserved queued messages, and clearer recovery notices.
- Tightened runtime/delegation recovery with preserved tool runtime metadata, async delegation workspace context, saved child-result salvage, workflow log exposure, and explicit task slash-command routing.
- Strengthened mobile and UI behavior around keyboard safe areas, history ordering, fixed headers, mode markers, context controls, and sidebar todo visibility.

### Fixed

- Hardened knowledgebase tool exposure, assignment access, structured tool results, Docker dependencies, metadata ingestion, hybrid search, and embedding route ordering.
- Stabilized direct Codex generate streaming, provider stream diagnostics, idle LLM recovery, recoverable model failures, custom Responses call IDs, and provider credential scoping.
- Fixed stale projection tool prefixes, compaction session rebuilds, historical tool-output projection caps, tool argument validation, local tool argument rejection, and malformed select aliases.
- Corrected executor pin expiry, executor switching/rebinding, foreground shell timeout cleanup, LSP initialization/default analysis bounds, and remote provider target validation.
- Preserved chat timelines, live tails, user message identity, chat filters, activity ordering, attachment handling, markdown rendering, and mobile overlay safe areas.

### Documentation

- Added and updated knowledgebase source-context guidance, long-running bash/background command guidance, task agent ownership notes, additional executor handling, and provider/context diagnostics documentation.

## [0.5.0] - 2026-05-08

### Added

- Voice mode with TTS, web STT, conversation playback, mobile recording flows, sentence-buffered audio, and per-agent/system voice routing.
- Cognis conversation search with local and server-backed matching, search highlighting, in-conversation navigation, and conversation search tools.
- Multi-executor agent support, workflow same-executor routing, executor configuration UI/API matrix, and non-expiring revokable remote executor tokens.
- Chat continuation forks, queued web messages, active turn indicators, file diff display for tool edits, and richer push notifications.
- Browser attachment and interaction tools, iframe payment input improvements, and ChatGPT subscription OAuth provider support.

### Changed

- Made coding and research workflows more review-driven, with clearer revision loop prompts, stronger finalization boundaries, and reduced planning/tool overhead.
- Improved delegation contracts and task session logs, including slim system-agent sub-sessions and parallel delegation reliability updates.
- Refined PWA/mobile viewport handling, safe-area behavior, notification routing, task board column collapse, and settings/provider mobile layouts.
- Optimized context assembly and agent-loop latency by replaying history attachments natively, pruning post-step state, and parallelizing safe classified tools.

### Fixed

- Hardened queued chat sends, attachment-only message deduplication, assistant event `turn_id` persistence, PDF attachments, and stale escalation prompt expiry.
- Stabilized voice playback, microphone teardown, mobile keep-awake behavior, TTS caching, and conversation-mode text suppression.
- Fixed delegated result extraction, delegated deliverable prioritization, sub-session turn limits, and delegation failure handling.
- Improved workflow routing, retry output preservation, automatic workflow selection, provider JSON fallback, and native `apply_patch` replay safeguards.
- Fixed conversation search scoring and exact-match preservation, task recovery after restart, schedule definition exposure, recall payload limits, and uploaded filename sanitization.

### Documentation

- Added and completed voice mode, conversation search, and multi-executor implementation specifications.

## [0.4.0] - 2026-04-29

### Added

- Browser stealth defaults, Patchright runtime support, autoconsent handling, input humanization, and fingerprint hardening.
- Web push notifications, preferred channel delivery defaults, managed agent tooling, and task/schedule interaction mode overrides.
- Project workflow and revision management, including project workflow bindings and the completed project management UI.
- Expanded web tooling with SearXNG, browser fetch fallback, DIY crawl/map support, structured extraction metadata, media extraction, headed fallback, and binary fetch artifacts.

### Changed

- Improved browser session lifecycle, navigation waits, headed/headless runtime behavior, persistent manager handling, and browser auto-install safeguards.
- Refined mobile and workflow UI navigation, task metadata panels, board filters, avatar/workflow presentation, bottom navigation spacing, and unfocused chat notifications.
- Strengthened shared-agent runtime ownership, memory owner preservation, discovered tool exposure persistence, and lifecycle event recording.

### Fixed

- Stabilized in-flight assistant stream recovery, session history hydration after restart, markdown fence rendering, fetch fallback retry behavior, and chat scroll preservation.
- Fixed executor reconfiguration teardown, default executor workdir selection, stalled LLM stream handling, JSON fallback handling, rejected todo write preservation, and inline browser OTP challenges.
- Corrected PostgreSQL channel delivery defaults, schedule preferred channel delivery exposure, memory delete discoverability, and shared agent grantee runtime support.

### Documentation

- Added the Projects, step metadata gating, and human revision specification.
- Polished public launch materials, refreshed launch diagrams and README screenshots, and removed OpenClaw references.

## [0.3.0] - 2026-04-26

### Added

- Workflow deliverables, composition and promotion flows, decomposed skill workflow sources, step tool profiles, task reruns, and artifact save/download/discovery tools.
- Mobile-first PWA and chat UX overhaul, including installable assets, safe-area handling, navigation drawers, edge swipes, chat virtualization, attachment previews, copy buttons, themes, and agent/profile affordances.
- Assistant thinking/reasoning support, Responses immutable-prefix handling, prompt critical rules, model routing thinking effort, and native `apply_patch` editing support.
- Agent sharing and multi-user ownership controls, user-scoped private MCP management, linked skill runtime tool bindings, and tightened shared-resource authorization.

### Changed

- Refined tool exposure around promoted tools, deferred discovery, OpenAI tool handling, step profile defaults, and model-family-specific edit tools.
- Moved the web app to browser sessions and improved runtime selection, executor binding, local executor restrictions, and MCP HTTP failure containment.
- Improved workflow runtime contracts, lifecycle invariants, session recovery, context compaction, attachment shaping, and task/status metadata.

### Fixed

- Stabilized chat turn ordering, phase replay, fresh conversation handling, queued input boundaries, task prompts, reasoning block rendering, tool artifact replay, and direct step profile application.
- Hardened workflow gates, evaluators, delegated deliverables, step completion metadata, timeouts, retries, leaked step-slot recovery, and default task delivery.
- Improved UI reliability across mobile, iOS PWA keyboard/safe-area behavior, drawers, sidebars, task logs, scroll containment, onboarding, and stale service-worker updates.
- Fixed executor, LLM, memory, search, attachment, artifact, and tool-call recovery paths including streamed argument replay and native patch result replay.

### Documentation

- Added and updated specifications for deliverables, step profiles, workflow composition, agent sharing, harness stabilization, deployment, Docker, and Kubernetes executor examples.

## [0.2.0] - 2026-04-14

### Added

- Browser credentials and automation, including persistent Playwright profiles, Xvfb fallback, session discovery, and lower-level inspection controls.
- Executor HTTP transport support for MCP plus stricter `apply_patch` handling in executor tooling.
- In-chat task and workflow management tools, general task fallback, paused gate chat commands, and operator-guided gate resolution.
- Signal preview metadata and richer attachment context for channel delivery.
- Resettable system management skills and sharper routing support for follow-ups and chat turns.

### Fixed

- Browser session lifecycle, display readiness, snapshot targeting, and credential failure recovery across the executor/browser stack.
- Workflow evaluation, reviewer handoff, gate targeting, UI outcome routing, and evaluator content truncation.
- Executor and MCP degradation handling, shell resolution, fresh-read enforcement before file edits, and LSP/runtime auto-install behavior.
- Attachment replay preservation, Signal markdown/artifact handling, queue observer isolation, Intaris-first session syncing, and escalation recovery.
- Embedded documentation links, executor settings polling, prompt todo churn, and live session info visibility.

### Documentation

- Added and refined runtime, takeover, recording, and auto-routing specifications.
