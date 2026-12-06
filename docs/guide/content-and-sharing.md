# Content and Temporary Sharing

## Document headers

Document headers use one **Share** control. Choose **Private** in the expiration
selector to copy the internal Library link without creating a public link or
granting anyone access. Choose a duration or custom expiration to create a
public link. Private is the default when an internal link is available.

The star beside the document name toggles the same favorite state used by
Library. Saved favorites also show a filled star in Work and project activity
lists, without needing to open the document.

## Conversation Work

The conversation **Work** sidebar lists agent-produced artifacts and deliverables,
not uploaded user attachments. **All workstreams** includes historical backing
sessions and descendant work; select a child workstream to narrow the list.
Search matches output names and deliverable preview text as well as workstream
and agent names. Filtered lists continue loading older pages, so a search is not
limited to the first page. Time filters preserve the selected tab.

Output rows show a relative creation or revision time and a revision label such
as **v4**. Artifact rows also identify the latest live revision when the listed
reference is older. The listed file remains the exact revision produced or
attached at that point; it is not silently replaced by newer content.

## Library

Agent authoring drafts (`drf_` IDs) are separate from Library documents. They
are visible only to their authoring user, agent, and conversation, cannot be
attached or shared, and do not appear in Library, search, or output cards.
They expire 24 hours after their last edit; reads do not extend retention.
Publication, discard, or conversation deletion removes the draft.

### Create and edit files

Use **New artifact** to upload a file (up to 20 MiB) or write text (up to 1 MiB).
The filename is editable and starts with the uploaded filename. Select agents
to grant explicit access, or leave the artifact private. Creation from a project
Resources browser also shares the document with that project.

Artifact owners can choose **Edit** for eligible text files. The existing source
pane becomes editable in place. **Save** creates a new immutable revision;
**Cancel** discards the edit. JSON is validated while editing and on the server.
The eye button previews eligible JSON, HTML, and Markdown drafts without saving.
HTML previews are sandboxed. Invalid JSON cannot be saved, and a concurrent
revision returns a conflict instead of overwriting another change. Old revisions
remain readable. New drafts and unsaved edits warn before navigation or reload.

### Share documents

![Sharing a document with a named local commenter](../assets/screenshots/document-sharing.png)

The example uses fictional local accounts. It shows the owner's sharing
controls, not a verified reviewer or anonymous-access test.

Artifacts and deliverables use the same preview-header controls in chat and
Library. Next to **Download**, **Copy internal link** copies the authenticated
Library address, and **Share public link** opens a separate dialog.

- **Agent access:** the details sidebar shows owner and recipient avatars.
  Use **+** to open the agent picker and select explicit recipients. The same
  picker is available in **New artifact**. Existing documents offer **Read** or
  **Read + write** for each explicit recipient. Project, producer, and other
  inherited access is labeled separately and cannot be removed by clearing an
  explicit selection. Explicit changes apply to the document's existing revision
  history; new revisions inherit these grants. Explicit grants work independently
  of project membership and remain until revoked. Agents assigned to the
  document's project inherit read + write automatically. The picker shows both
  sources; removing an explicit grant does not remove inherited project access.
  A document grant never grants project browsing or access to its source chat,
  task, or other documents.
- **Public link:** choose **View in browser** or **Download file**, then select
  an expiry or custom expiration. Previewable formats default to View; unsupported
  formats default to Download. HTML View links open the standalone page.
  Links always open the latest version of the document: a link created from any
  revision serves the newest live revision when it is opened, and public viewers
  get no revision history. Comments made through a link stay on the revision they
  were written against.

Anyone with a public link can use it until expiration. These are signed,
stateless links: there is no individual-link revocation, and removing an agent
grant does not invalidate a public link already issued. Editing and sharing
and grant-management controls are owner-only. Agent write access permits only a
new revision, not deletion, resharing, or changing the lineage's owner/project.
Each revision records its author separately from the owner; revision history
and Library details show that author.

Agents use `artifact_share` to inspect or change sharing. Its `grant` action
defaults to `permission: "read"`; use `"write"` explicitly to allow revisions.
The `set` action accepts `agent_ids` and its `write_agent_ids` subset.
Both `artifact_write` and `write_deliverable` require the exact revision last
read as `supersedes` when continuing a lineage. If another write has moved the
head, the server rejects the write with the current head. Re-read it and decide
what to write; the server never merges or retries. This also applies to two
writes from one session and explicit revisions from the same workflow step.
Revoking or downgrading write takes effect at the next publication transaction,
including in running sessions. It does not cancel already committed revisions.

Agent artifact writes also accept a `dlv_` base for non-step-owned deliverables.
Rich sources round-trip as JSON via `artifact_get_content` and `artifact_save`;
`application/vnd.cognis.rich+json` creates a new silent Rich deliverable.
`artifact_write` can apply an atomic RFC 6902 patch to JSON, or literal
`old_string`/`new_string` edits to text and parsed JSON string values (not keys).
Literal uniqueness is counted across all string leaves; repeated matches require
`replace_all`. Text also accepts an apply_patch envelope or unified-diff update
string, with exactly one update and its path ignored. JSON rejects diff strings.
The same forms work on drafts and direct revisions. Matching is exact, not fuzzy.
Use `attach_artifact` or `write_deliverable` to present content. In Cognis chat,
a final assistant reply can also attach a saved image with a Markdown image
whose target is the artifact ID (`art_…`). Cognis applies the same access checks as `attach_artifact`
and shows the image once, even if the reply references it more than once.

JSON is pretty-printed and highlighted in the shared source and code readers,
including artifact previews, chat attachments, knowledge documents, and rich
JSON code blocks. Formatting does not modify stored bytes or downloads.

### Browse documents

Open **Library** in the main navigation to find work without knowing which
conversation or agent produced it. **Deliverables** shows documents; **Files**
shows persistent uploaded and generated files. Project **Resources** uses the
same browser, scoped to that project.

- Search matches titles and filenames, not document bodies.
- Filter by project, agent, ownership, format, creation dates, and file source.
  Upload and agent icons distinguish **User uploads** from **Agent outputs**.
- Choose **List**, **By project**, **By conversation / task**, or the nested
  **Project / conversation / task tree**. Readable task outputs, including files
  from specialist sessions, appear under **Task: title**. Folders load on expansion; counts cover all
  matching accessible items, not just the first page.
- Sorting applies to both documents and folders. **Recently updated** orders
  each folder by its most recently updated matching document; **Recently created**
  uses its newest matching document's creation time, including nested folders.
- Lists show the current eligible revision of each document. Open an item in a modal to
  read it, view revision history, download it, and copy its internal link.
  Existing sharing controls appear where permitted.
- Artifact previews use the same renderer in chat and Library. Markdown,
  CSV/TSV tables, and Mermaid diagrams open rendered immediately; code and JSON
  stay highlighted, PDFs have page and zoom controls, and HTML stays sandboxed.
  **Edit** opens the original text source; **Preview** shows the draft.
- Use the **star** beside a document or in its preview header to add or remove a
  personal favorite. In chat, open an attachment preview or image lightbox to
  favorite it; message attachment rows and thumbnails stay free of stars.
  The same control is available in task deliverables.
  **Favorites** in Library filters both list and grouped views. Favorites follow
  new revisions, are private to your account, and never override content access.
- Click the backdrop to close a modal. A dialog with unsaved edits ignores that
  accidental dismissal; save or explicitly cancel the changes first.
- Filters and view choices live in the URL and persist per user and browser,
  separately for Library and each project. Explicit URL filters take precedence.
  Closing a modal preserves loaded pages and folder state. Resource links work
  independently of recent activity and can still open as standalone pages.

### Storage analysis

The strip above the Library tabs shows how much your content takes: the total,
older revisions and temporary uploads. In a project it covers the project's
content. Select a number or the **Analysis** tab for the details:

- **Mine**, **Project** or, for administrators, **Instance** chooses the scope.
  A project scope needs a role in that project.
- **Biggest documents** and **Revision-heavy documents** list documents with
  all their revisions: the latest revision's size and the size of all
  revisions. A project scope lists only documents you can open. The instance
  scope shows each document's owner and size; titles appear only for your own
  documents.
- Breakdowns by kind, purpose, file type and project (and owner on the
  instance scope) show where the space goes. **Added per day** shows what was
  added in the last 30 days, by creation day in UTC, for content that is still
  stored.
- **All revisions** in a document's Details, and the document lists of a
  project, count only the revisions you can open.

Sizes are original sizes: files as uploaded or written, and documents with
their content, Rich and output files. By file type, a Rich document counts
once with all its files. **Compression ratio** compares original sizes with
the bytes the same files occupy in storage. New content is measured when it is
written; older content once the daily storage inventory has run. Until all
content is measured, the ratio covers the measured part and says how much that
is. **Stored over time** shows the stored bytes the inventory measured each
day. On the instance scope, **Object storage** lists what the inventory found
beyond Library content: other files (metadata, render caches, avatars and
other system files), orphaned objects that no record refers to, and records
whose stored object is missing. These are reported only; nothing is deleted.
Results are computed at most once a minute per scope; the Analysis tab shows
when. The reader's **Details** shows **All revisions** with
the revision count and size of the open document.

### Labels and last opened

A document's **Details** shows its **labels** and when it was **last opened**.

- **Labels** are key and value pairs that belong to the whole document, every
  revision included. Everyone who can open the document in the Library sees
  them; its owner (with write access to the document's project, if it has one)
  selects **Edit** to change them. A document has at most 32 labels; keys start with a
  lowercase letter and use lowercase letters, digits, `_`, `.` and `-` (up to
  64 characters); values have up to 256 characters. When someone else changed
  the labels in the meantime, Cognis shows the current set instead of
  overwriting it.
- Agents set labels with an optional `labels` argument on `artifact_write` and
  `artifact_publish` (added to the document's labels) and replace the whole set
  with `artifact_set_labels`, which needs the `labels_version` from
  `artifact_get_metadata`. Agents may label a document when they may revise it.
- **Last opened** counts reads of any revision by people, agents and link
  holders: the reader, downloads, rendered views and exports, public and
  comment links, signed URLs when they are issued, media and data sources
  served with an open document, and agent reads such as `artifact_read`,
  `artifact_get_content`, `data_sql` sources and document chat. Lists, search,
  metadata, revision history and system work (maintenance, statistics,
  previews, indexing, cache generation, schedule prechecks) do not count. A
  cached PDF of a document without data sources counts for the document, not
  for the images inside it.
  The time is recorded at most once per hour per document, so it can be up to
  an hour behind; reads from the last few minutes before a restart can be lost.
- The Analysis tab's **By last opened** panel groups documents by when they were
  last opened: within 30, 90 or 365 days, earlier, or never since tracking
  started.

Administrators control tracking in Settings with
`content.access_tracking_enabled` (default on) and
`content.access_tracking_granularity_minutes` (default 60, 1–1440).

The Library includes your content and readable project documents. It does not
grant agents additional access. Sharing a document does not expose its private
source conversation or task metadata. Retained documents remain readable after
their source conversation is deleted. Expired/deleted files, temporary uploads,
avatars, and internal tool-output caches are excluded.

Cognis keeps content and the URL used to share it as separate concerns. An
artifact can remain available to its authorized owner after a temporary sharing
link has expired.

> Cognis temporary sharing is not web hosting. A signed URL is a bearer link:
> anyone who has it can use it until it expires.

## Feedback and revocable commenting links

**Feedback** opens source-bound threads beside a document or in a narrow-screen
sheet. Comments retain their exact revision or recorded event. Missing historical
locations are reported, not silently moved to a newer revision. Thread
resolution, delivery and agent work status are separate.

Saving does not dispatch work. In chat, review and explicitly include prepared
feedback in the composer. Outside chat, choose an authorized destination: an
origin, preferred follow-up, fresh conversation or eligible task reopen. A task
reopen requires confirmation of the target, downstream invalidation and
side-effect warning. Changing the selection or destination invalidates that
confirmation.

Review freezes exact entry versions and minimum parent context. Outside-chat
sends are saved before dispatch. After reload or response loss, **Check saved
send** reconciles the same creation key. A new review requires a known accepted
or rejected delivery.

In **Access**, feedback read, comment, moderation, dispatch and disclosure are
independent permissions. Viewing content alone does not grant these powers.
Revocable commenting links are separate from ordinary stateless public links.
They pin one document revision and enable comments explicitly. **Own comments
only** is the default; shared discussion is an explicit alternative. Owners can
disable commenting or revoke a link.

For Rich actions, **Can act** on an email grant includes commenting. Project
members can comment and act by default. A revocable link has a separate
**Allow actions** switch and can permit actions without comments. Signed-in link
visitors retain their verified identity but receive only the link's rights,
including when the visitor owns the document. Other visitors use a guest
session; neither kind of caller receives access to backing artifacts.

Guest names are unverified labels, not account identities. Guests have no agent
send control or owner-session fallback, even in a signed-in browser. The public
viewer exchanges and removes the raw URL token, then uses bounded public
capabilities rather than private URLs or owner cookies. Guest recovery is
tab-scoped. Offline exports remain read-only.

Public outcomes show only an owner-published disposition and reason, never
private packet text, task IDs or conversation links. Authorized internal history
can inspect the immutable packet and exact results. Dashboard documents expose
their preferred follow-up and explicitly linked result revisions.

## Content lifecycle

| Use case | Stored as | Retention | Sharing behavior |
|---|---|---|---|
| A user uploads an image, PDF, or file for an agent | Temporary artifact | Upload records expire after 24 hours unless something uses them (see below) | Use it in the conversation while it is retained; do not rely on it as durable storage |
| An agent generates an image | Attached artifact | Retained until deletion or an applicable storage cleanup policy | Rendered in web chat; a new temporary URL can be generated when needed |
| An agent generates a PDF or other document | Local executor output, then a published artifact when delivered | Published artifacts are retained until deletion or cleanup policy | Share the published artifact with a signed download URL |
| An agent generates a self-contained HTML page | `text/html` artifact | Retained until deletion or cleanup policy | Share an inline-view signed URL; this is a one-shot page, not a hosted site |
| An agent writes a rich deliverable | Durable deliverable record with fallback content | Managed as a deliverable, separately from file artifacts | Rendered in Cognis; a standalone temporary link can be generated from the Share action |

Retention is not a promise of permanent storage. Administrators may apply
storage cleanup policies and users can delete their content.

### Trash and content in use

Deleting a document or file moves it to **Trash**; nothing is removed at once.

- **Nothing in use can be deleted.** A file or document cannot go while
  anything that can still be opened uses it: an image, icon, custom view,
  data source or embedded link of a document (any revision, including
  documents in Trash), a knowledgebase source, the output of a workflow step,
  the draft of a task that has not finished, a schedule that watches the
  document, an audio or video job that has not finished, a chat message the
  file is attached to (while the chat exists), comments on that exact
  revision, a Rich action's uploaded input, or an ID written into a stored
  workflow. The refusal lists every user: documents and other uses you can
  open by name, other people's uses as a count with their owner. A plain link
  to the content does not block; it is listed as a link that will break.
- A photo or document declared through an `image_purpose` or
  `document_purpose` (photo grids, family trees, person profiles) counts as in
  use when the declaring document actually shows it. When that cannot be
  checked, the delete is refused.
- A whole document goes with all its revisions as one Trash entry. Single
  older revisions can go on their own; the current revision only with its
  document. A document's own files that nothing else uses can go in the same
  entry.
- Content in Trash is unavailable everywhere: the Library, search, agent
  tools, shared and comment links, embedded views and data sources. People who
  could open it see that it is in Trash and until when it can be restored;
  others see that it was not found. Nobody can write a new revision onto it,
  and a document revision that shows it (as an image, embed, view or data
  source) cannot be written until it is restored. Shares, links, labels and
  comments are kept, so a restore brings everything back.
- The owner, an owner or manager of the document's project, and the owner's
  agents can delete and restore; only the owner can delete permanently.
  Administrators have no extra rights.
- After the Trash period (`content.trash_retention_days`, default 7 days,
  1–90; fixed when the item is deleted) the content is removed for good, with
  its shares, labels, favorites and comment threads. A document's chats stay.
- Nothing automatic removes content that is in use either, and for automatic
  removal a plain link counts too. A temporary upload that a document shows or
  links to, or that a schedule, comment, workflow or job uses, is kept like an
  attachment instead of expiring after 24 hours. When a workflow step replaces
  its draft, the old draft keeps its content while anything uses it (for
  example another document that links to it, or its task until it finishes)
  and is removed only afterwards.
- A new use of content and its deletion never both succeed: if the content
  went to Trash first, saving the document, schedule, workflow, comment,
  knowledgebase source, chat message or job that names it fails.
- A file is in use in every chat that shows it: each chat it was attached to,
  each fork of such a chat, and the chat that wrote it while it is the latest
  revision of its document. Older revisions an agent wrote are the document's
  history; an attached revision stays held. On an upgraded installation, files cannot be
  deleted until an administrator has run the chat attachments backfill once (see
  the [deployment guide](deployment.md#content-trash-and-the-reference-index)).
  A chat attachment goes only with its chat, or through a lifecycle rule that
  explicitly targets chat attachments; such Trash entries are marked, and
  restoring one puts the file back in its chat.

#### Delete, restore and Delete now in the Library

- **Delete** sits on each of your rows in the Library list and in the reader's
  menu; an older revision has **Delete this revision**. The dialog first shows
  what moves to Trash and its size, the links that will stop working, and,
  for a document, an option to also delete the files only that document uses.
  When something uses the content, the dialog lists every use instead, with
  links to your own documents, chats, tasks and knowledgebases, and offers no
  delete. If anything changed between the preview and the delete, the dialog
  shows the new state and you confirm again.
- After a delete, a notice offers **Undo**, which restores the entry.
- The **Trash** tab lists your entries and those of projects you own or manage:
  name, what it holds, size, who removed it (you, another person, an agent or a
  lifecycle rule), when, and when it is deleted permanently. **Restore** brings
  an entry back; **Delete now** (owner only, after a confirmation) removes it
  for good at once and frees its storage shortly after. Delete now is refused
  while anything uses the content, including a chat that still shows a file a
  lifecycle rule removed.
- Opening a document or file that is in Trash shows **In Trash** with the date
  until which it can be restored, and **Restore** for people who may restore it.

#### Agent tools

Agents use the same checks through four tools:

| Tool | What it does |
|---|---|
| `artifact_delete` | Moves a document (`scope=document`) or one older revision (`scope=revision`) to Trash, optionally with the files only that document uses. A refusal names every use; the result lists links that broke. |
| `artifact_restore` | Restores by `trash_id` or by the ID of the trashed content. |
| `artifact_trash_list` | Lists restorable entries with their deletion date. |
| `artifact_storage_summary` | Library Analysis for your content or a project you belong to. |

Agents cannot delete permanently. An agent lists and restores only entries whose
content it may change, and bundles only files it may change. A refusal names
only your own uses; other people's are counted with their owner.
`artifact_delete` and `artifact_restore` are always evaluated by Intaris.

### Lifecycle rules

A lifecycle rule keeps storage tidy on its own: it matches content by
conditions and moves it to Trash, or keeps it. A person's rules match only
their own content; administrators write instance rules that match everyone's.

Rules live in **Library → Lifecycle rules**. *Mine* lists every rule that can
act on your content in the order it applies: the administrator's enforced
rules, then your own rules, then the administrator's default rules. Your rules
show their state (Off, Monitor, Active), what they do and what the last run did;
you reorder them with the arrows. The administrator's rules are locked, marked
Enforced or Default, and offer **Preview for my content**; when their
conditions name specific people, the conditions are not shown. Administrators
switch to *Instance* (or follow **Edit in Instance**) to edit the instance
rules, grouped into enforced and default, with a line showing the instance
switches. Open a rule to see its run history, with every item a run moved, kept
(and what used it) or skipped, and to preview it. *New rule* opens the editor:
conditions (groups of *all* or *any*, each condition can be negated), an action,
and a state. The preview follows the draft as you edit it and reports an invalid
pattern with its position; Save waits until the preview of the current draft
has loaded, and Active asks for confirmation. A rule in monitor shows how long
it has been monitored; an instance rule that moves documents to Trash shows
when its 7 days in monitor end and cannot be activated before then. The
instance switches (`content.lifecycle_*`) stay in Settings → System → Content,
which links back with **Manage lifecycle rules**.

- **Actions.** *Trash old revisions* keeps the newest revisions (`keep_last`),
  everything younger than `keep_all_younger_than`, and the newest revision of
  each of the last `daily_for` days, `weekly_for` weeks and `monthly_for` months,
  counted in the time zone the rule names (a person's rule names theirs;
  instance rules count in UTC); the current revision always stays. *Trash documents* moves whole documents. *Expire
  uploads* ends temporary uploads that were never sent once they are older than
  `older_than` (at least 1 hour); they are removed for good, without Trash, and
  cannot be restored. *Keep* exempts matching content.
- **Conditions** combine `all`, `any` and `not` (at most 4 levels, 32
  conditions) over metadata (kind, purpose, format, MIME type, file name, title,
  project, chat, agent, origin), labels (`label.<key>`), sizes, revision counts,
  ages (created, modified, last opened) and whether the document is shared, has
  a public link, is a favorite, belongs to a project or is attached to a chat.
  Text can be compared exactly, as a glob (`image/*`) or as a regular
  expression; regular expressions get 10 ms per document and a slow one leaves
  the document alone. "Last opened" counts from when access tracking started,
  so content nobody opened since then is not old before that time has passed.
- **Order.** Every matching *enforced* instance rule applies, and nobody can
  exempt their content from it. Otherwise your own rules decide, in the order
  you set: the first one that matches wins, so a *Keep* rule placed first
  protects content from your later rules and from *default* instance rules.
  Only when none of your rules matches does the first matching default
  instance rule apply. For old revisions, the strictest of the applicable keep
  sets wins.
- **Monitor first.** A rule is disabled, in monitor, or active. In monitor it
  records what it would do on every run and changes nothing. An instance rule
  that trashes whole documents must spend 7 days in monitor with its current
  conditions before it can be activated; an agent can activate a rule only after
  a run has monitored it.
- **Safety.** Rules move documents and revisions only to Trash (expired uploads
  are the one thing removed for good), through the same checks as a manual
  delete, and stricter: anything in use stays, including content a
  document only links to and every photo of a purpose a document declares.
  Chat attachments stay unless the rule explicitly targets them with
  `chat_attachment` together with a last opened age. What a chat's turn wrote
  stays until that turn has finished. Age protects content only
  through a rule's own conditions, such as a minimum age or a last opened age;
  monitor mode and the preview show what a rule would take first. If you
  restore content a rule trashed, rules leave it alone for 30 days. Each
  document is checked again with the current rules right before it moves; if it
  or the rules changed so that it no longer qualifies, it stays. Content a rule
  moved to Trash is not removed for good while anything links to it; you can
  still restore it or delete it yourself. A link is a warning, not a use, so a
  link saved at the moment a rule moves a document to Trash or removes it for
  good can still miss it, as can a link to a document's latest revision once
  its revisions sit in separate Trash entries; such a link then opens nothing,
  as after a manual delete.
- **Preview and history.** A preview shows what a rule would do now, without
  changing anything: counts, bytes, and up to 50 examples with the reason for
  each. Every run records per rule what matched, what moved to Trash and why
  the rest stayed (in use, held, changed, not ready), kept for 90 days.

Agents manage rules with `artifact_lifecycle_rule` (found through tool
search): `list`, `preview`, `create`, `update`, `delete`, `reorder`, `runs`
and `run_items`. By default they work with your own rules (`level: user`).
When you are an instance administrator, an agent acting for you can also manage
the instance rules (`level: instance`, `mode: enforced` or `default`): list,
create, change, delete and reorder them, preview one across everyone's content
with totals per owner, and read their run history. Whether you are an
administrator is read from your account on every call, so an agent loses access
to instance rules as soon as your role changes; nothing in the tool call can
grant it. Anyone else's agent is told that instance rules need an
administrator. Every rule an agent creates starts in monitor; the agent
activates a rule only after a run has monitored it, and an instance rule that
moves documents to Trash only after its 7 days in monitor. Before it creates a
rule or activates one, it must preview the same level, mode, conditions and
action in the same turn. Changes (`create`, `update`, `delete`, `reorder`) go
to Intaris the same way as `artifact_delete`; reads and previews change nothing
and are not evaluated. Changes to instance rules always need an Intaris
decision: an agent whose guardrails are turned off is refused them, though it
can still change your own rules.

## Artifacts

Artifacts are the binary or file-like objects Cognis persists: uploads,
generated images, PDFs, data files, and published HTML. Artifact IDs can be
used with artifact-aware tools and references.

### Temporary signed links

`artifact_get_url` mints a signed URL for an existing artifact:

- Minimum TTL: 60 seconds.
- Maximum TTL: 7 days.
- Default TTL: 1 hour.
- `mode="download"` prompts a download.
- `mode="view"` serves supported content inline. HTML viewing requires
  `text/html`.

The link expiry does **not** delete the artifact. An owner or another
authorized Cognis user can mint a replacement link while the artifact still
exists. A recipient who only has the old bearer URL cannot refresh it.

The returned `public_url` or `signed_url` is a temporary capability URL, not a
permanent public URL.

### Self-contained HTML

Publishing a `text/html` artifact is useful for a disposable, single-page
report or micro-experience. Inline viewing deliberately uses a restrictive
content-security policy: make the page self-contained, using inline
JavaScript/CSS and `data:` or `blob:` assets. Do not depend on external network
requests.

This feature is intentionally not a replacement for application hosting. A
future micro-app/public-hosting capability will have separate publication,
routing, versioning, and revocation semantics.

### Revisions and stable IDs

Artifacts use the same revision model as deliverables. Every revision is its
own immutable artifact with its own `art_` ID, so an existing ID, attachment,
or `$artifact:<id>.*` reference always means the same bytes. The first
revision's ID is the document's stable `lineage_id`.

- `artifact_write` saves text (for example JSON configuration or state)
  without an executor file. `artifact_publish` uploads an executor file. Both
  accept `supersedes` (the `art_` ID you last read) to create the next
  revision.
- Revisions inherit an omitted filename and MIME type from their base, including
  inline writes, patches, file publication, and drafts. Explicit values override
  them. The document's kind and project are preserved; new documents still infer
  their MIME type from the filename when none is supplied.
- Only the latest revision can be superseded. A stale write fails with
  `supersedes_not_latest` and `latest_artifact_id`; re-read and retry. A JSON
  MIME type must contain valid JSON. A rejected write stores nothing.
- `artifact_get_content` returns exact text, or parsed JSON, plus revision
  facts. An ID returns that exact revision; `latest: true` returns the newest
  revision of the document. It also accepts `dlv_` IDs.
- `artifact_get_metadata` adds `lineage_id`, `revision`,
  `latest_artifact_id` (or `latest_deliverable_id`), `is_latest`, and the
  revisions the caller may read.
- Search and listing return only the latest revision of each document.
- `artifact_write` is silent: nothing is attached to the reply and nobody is
  notified. Use `attach_artifact` to present a file, or reference a saved image
  from the final chat reply using Markdown.

Typical deterministic state loop (for example a scheduled price watcher):

1. Store the checkpoint's stable `lineage_id` in the configuration.
2. `artifact_get_content(<lineage_id>, latest=true)` and keep the returned
   `artifact_id`.
3. Run the search. With no new results, finish silently.
4. Write the report as a deliverable, then
   `artifact_write(supersedes=<artifact_id read>)` with the new checkpoint.
5. A `supersedes_not_latest` conflict means another run advanced the
   checkpoint; re-read and stop or retry.

The checkpoint records that the report was persisted, not that a notification
was delivered.

### Project documents

Artifacts and deliverables store their project. A document written in project
work that is shared with the project (a project-visible chat or task, or an
agent's default project) joins that project automatically. Private chats and
tasks inside a project produce private documents. A new document created
outside project work may name `project_id` explicitly. Every revision keeps its
document's project.

Documents follow their chat. When a chat is added to a project, moved to
another project, removed from a project, or switched between shared and
private, the documents that started in that chat move with it, including every
revision. A document placed explicitly in another project, or started in
another chat or a task, keeps its project.

- People with a project role can read project documents; writing a revision
  needs a role that can use the project.
- An agent may read and revise an artifact or deliverable in exactly these
  cases, from any chat or task of the acting person, in another project or in
  none:
  - it is the document's owner agent;
  - the document belongs to a project the agent is assigned to and usable in;
  - the document is shared with the agent explicitly, at the share's level
    (a read share reads, a write share also revises).

  A project document also needs the acting person's current role on the
  document's own active project (view to read, use to revise), so an agent
  never exceeds what its person may do there. For project documents of other
  members, the project grant to the person is that share: their assigned
  agents read with a viewer role and also revise with a member role. A revision
  keeps its document's project. Nothing else grants access: another person
  without a project grant or a share gets nothing, and another agent of the
  same person needs one of the cases above. For an agent shared with the
  person, assignment counts only where the person may use the agent in the
  document's project, and its own and explicitly shared content needs a use
  grant for the work it acts in; specialists and managed or delegated children
  keep their narrower rules for their own work.
- When an agent may not use a document its person can see, the tools say so:
  reads return `Access denied: ...` and revisions fail with
  `supersedes_access_denied`, naming the owner agent, the project and what
  would grant access. Content the person cannot see is still reported as not
  found, so its existence is not revealed.
- A shared project chat or task may name its own active project as
  `project_id` explicitly; new documents join that project anyway. Naming any other
  project requires assignment to it.
  Membership never opens the owner's private artifacts.
- `artifact_search` and `artifact_list_recent` include the current project's
  documents and accept `project_id` (or `"current"`). Without `project_id` they
  list the current project and the agent's own documents; documents of other
  projects the agent is assigned to appear when that project is named. Task
  deliverables are included as well.
- `GET /api/v1/artifacts/{id}/revisions` lists readable revisions.

## Documents and PDFs

`document_generate` turns Markdown or HTML into a PDF on an executor. The
generated local file becomes a shareable chat attachment only after it is
published as a Cognis artifact.

Use documents when the desired output is a conventional portable file: a
proposal, invoice, report, or print-ready document. Use a rich deliverable
when the primary experience is an interactive Cognis-native page.

## Expired deliverable links

Expiration revokes anonymous bearer access. An anonymous visitor cannot open an
expired deliverable link. If you open it while authenticated as the deliverable's
owner, Cognis redirects to the owner view and shows **Shared link expired**.
Other authenticated users do not gain access through this recovery path.

To share it again, open the deliverable in Library and create a new public link
from **Share public link**. Recovering owner access does not extend the old
link's lifetime. This recovery applies to deliverable view links, not to every
artifact download or temporary URL.

## Related guides

- [Rich Deliverables](rich-deliverables.md)
- [Rich Deliverable Composition](rich-deliverable-composition.md)
- [Tools and Skills](tools-and-skills.md)
