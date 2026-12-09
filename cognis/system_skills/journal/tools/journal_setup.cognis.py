# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///

# /// cognis-tool
# description = """Create or reconcile a journal and everything around it: the journal \
# artifact (when journal is omitted), its settings, write access for the handler agents, the \
# workflows journal-handler and journal-collect (and journal-export), one handler schedule \
# per handler agent with precheck and a journal trigger, the collect schedule, an optional \
# export schedule and the dashboard. Check tools stored by name are rewritten to canonical \
# tool IDs. Only differences are written, so a second identical call changes nothing. An \
# omitted input keeps the current value: an existing schedule keeps its cron, active days, \
# enabled state and export schedule unless an input names them. Schedules created or \
# changed here act with the authority of the conversation that calls this tool: call it in \
# the owner's own chat, or the prechecks are bypassed. A call from the owner's chat repairs \
# schedules of the journal whose prechecks are bypassed; precheck_bypassed lists the ones \
# still bypassed. Use dry_run first (it also previews a new journal). Existing journals must \
# be on schema 2 (journal_migrate). Checks are added with journal_add_check. triage_rules \
# sets the user's own triage rules that the handler applies to triage items. review turns the \
# optional weekly improvement review (workflow journal-review) on or off; omitted, an \
# existing review schedule stays as it is. A journal whose guard or views (v_export_markdown, \
# v_notice) are older than this skill's gets the current ones."""
# side_effects = true
# tools = [
#   "builtin:data_sql",
#   "builtin:get_workflow",
#   "builtin:create_workflow",
#   "builtin:update_workflow",
#   "builtin:manage_schedules",
#   "builtin:artifact_share",
#   "builtin:artifact_write",
#   { mcp_tool = "get_events", server = "*googleworkspace*" },
#   { mcp_tool = "search_gmail_messages", server = "*googleworkspace*" },
#   { mcp_tool = "find-activity", server = "*todoist*" },
#   { mcp_tool = "list_rooms", server = "*matrix*" },
# ]
# assets = [
#   "schema/v2.sql",
#   "schema/guard.sql",
#   "schema/export.sql",
#   "schema/notice.sql",
#   "workflows/journal-handler.json",
#   "workflows/journal-collect.json",
#   "workflows/journal-export.json",
#   "workflows/journal-review.json",
#   "programs/collect.py",
#   "tools/journal_export.cognis.py",
#   "dashboard/dashboard.rich.json",
#   "dashboard/labels.json",
# ]
# limits = { wall_seconds = 180, max_calls = 64 }
#
# [parameters]
# type = "object"
# required = ["owner_email", "handlers"]
# additionalProperties = false
# properties.journal = { type = "string", pattern = "^art_[0-9a-f]{32}$", description = "Journal lineage ID; omit to create a new journal." }
# properties.owner_email = { type = "string", minLength = 3, description = "The person who owns the journal and the schedules." }
# properties.collector = { type = "string", pattern = "^[a-z0-9_-]+$", description = "Agent that runs the collect schedule; default the journal's current collector, else the first handler." }
# properties.timezone = { type = "string", description = "IANA timezone of a new journal; an existing journal keeps its own." }
# properties.handler_cron = { type = "string", description = "Safety poll of the handler schedules (new ones: 0 7-21 * * *); wakes come from the journal trigger and next_wake_at. Omit to keep the current cron." }
# properties.collect_cron = { type = "string", description = "Collect schedule cron (new one: */30 7-21 * * *). Omit to keep the current cron." }
# properties.export_target = { type = "string", pattern = "^art_[0-9a-f]{32}$", description = "Export document for a journal-export schedule. Omit to keep the current export schedule as it is (or have none); disable one with disable_schedules." }
# properties.export_cron = { type = "string", description = "Export schedule cron (new one: 0 6 * * *). Omit to keep the current cron." }
# properties.dashboard = { type = "boolean", default = true, description = "Create the dashboard when the journal has none." }
# properties.language = { type = "string", enum = ["en", "cs"], default = "en", description = "Language of the labels of a new dashboard; item titles stay as written." }
# properties.triage_rules = { type = "string", maxLength = 4000, description = "The user's own rules for triaging new mail, chats and tasks (language of titles, calendar tool, privacy), appended to the handler prompt. Omit to keep the current rules; an empty string removes them." }
# properties.disable_schedules = { type = "array", items = { type = "string" }, description = "Schedule IDs to disable (hand-built predecessors)." }
# properties.dry_run = { type = "boolean", default = false }
#
# [parameters.properties.handlers]
# type = "array"
# minItems = 1
# items = { type = "object", required = ["agent_id"], additionalProperties = false, properties.agent_id = { type = "string", pattern = "^[a-z0-9_-]+$" }, properties.active_days = { type = "array", items = { type = "integer", minimum = 1, maximum = 7 }, minItems = 1, description = "ISO weekdays the handler works (new schedule: all). Omit to keep the current ones." } }
#
# [parameters.properties.review]
# type = "object"
# required = ["enabled"]
# additionalProperties = false
# description = "Weekly improvement review: the agent turns the journal's evidence of the last 7 days into at most 3 proposals (decision items for the owner) and changes nothing itself. Omit to keep the current review schedule as it is (or have none)."
# properties.enabled = { type = "boolean", description = "true creates or enables the review schedule; false disables it." }
# properties.cron = { type = "string", description = "Review cron in the journal's timezone (new one: 0 18 * * 0, Sundays 18:00). Omit to keep the current cron." }
# properties.agent_id = { type = "string", pattern = "^[a-z0-9_-]+$", description = "Agent that runs the review and handles its proposals; default the current review agent, else the collector." }
#
# [output_schema]
# type = "object"
# required = ["journal", "changes", "applied"]
# ///
"""Create or reconcile one journal and its setup. The header is the contract."""

import hashlib
import json
import re

assets = inputs["_assets"]
dry_run = bool(inputs.get("dry_run", False))
owner_email = inputs["owner_email"]
handlers = inputs["handlers"]
changes = []


def change(kind, target, action, detail=None):
    changes.append(
        {"kind": kind, "id": target, "action": action, **({"detail": detail} if detail else {})}
    )


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]


def render_dashboard(journal, tz, agents):
    """Fill the dashboard template: ${t:key} labels, ${q:key} labels inside SQL literals."""
    labels = json.loads(assets["dashboard/labels.json"])[inputs.get("language", "en")]

    def fill(text):
        def one(match):
            kind, name = match[1], match[2]
            if kind is None:
                return {"journal": journal, "timezone": tz}[name]
            value = labels[name]
            return value.replace("'", "''") if kind == "q" else value

        return re.sub(r"\$\{(?:([tq]):)?([a-z_]+)\}", one, text)

    def walk(value):
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        return fill(value) if isinstance(value, str) else value

    payload = walk(json.loads(assets["dashboard/dashboard.rich.json"]))
    payload["params"]["agent"]["options"] = agents
    return payload


async def nested_error(call):
    """Return a nested call's result, or None when it failed with not found."""
    try:
        return await call
    except Exception as exc:
        if "not found" in str(getattr(exc, "value", exc)).lower():
            return None
        raise


# 1. The journal itself.
journal = inputs.get("journal")
created_journal = journal is None
# A dry run of a new journal plans against an empty one and writes nothing.
planned_journal = created_journal and dry_run
if created_journal:
    change("journal", None, "create")
if created_journal and not dry_run:
    saved = await cognis.tools.data_sql(sql=assets["schema/v2.sql"], save_as={"format": "duckdb"})
    journal = saved.data["artifact_id"]
    await cognis.tools.data_sql(
        sources={"j": journal},
        sql=[
            assets["schema/guard.sql"],
            assets["schema/export.sql"],
            assets["schema/notice.sql"],
            "INSERT INTO j.meta VALUES ('schema_version', '2'), ('timezone', $tz), "
            "('quiet_hours', '22-7'), ('check_failure_limit', '5'), ('allowed_tools', '[]')",
        ],
        params={"tz": inputs.get("timezone") or "UTC"},
        commit="journal: create",
    )
sources = {"j": journal}
key = "<new>" if planned_journal else journal[4:16]
ids = {
    "handler": "journal-handler-" + hashlib.sha256(owner_email.encode()).hexdigest()[:12],
    "collect": "journal-collect-" + key,
    "export": "journal-export-" + key,
    "review": "journal-review-" + key,
}
review = inputs.get("review")
VIEWS = ["schema/export.sql", "schema/notice.sql"]

# 2. Settings and canonical check tools, in one commit.
if planned_journal:
    head = None
    meta = {"schema_version": "2", "timezone": inputs.get("timezone") or "UTC"}
    check_tools = []
else:
    state = await cognis.tools.data_sql(
        sources=sources,
        sql=(
            "SELECT (SELECT to_json(map(list(key), list(value))) FROM j.meta) AS meta, "
            "(SELECT to_json(list(DISTINCT tool ORDER BY tool)) FROM j.checks WHERE enabled) "
            "AS tools"
        ),
    )
    head = state.data["source_vector"]["j"]["artifact_id"]
    meta = json.loads(state.data["rows"][0]["meta"] or "{}")
    check_tools = json.loads(state.data["rows"][0]["tools"] or "[]")
if meta.get("schema_version") != "2":
    raise RuntimeError(
        f"journal is on schema {meta.get('schema_version')!r}; run journal_migrate first"
    )
tz = meta.get("timezone", "UTC")
# An omitted collector keeps the journal's current one.
collector = inputs.get("collector") or meta.get("collector") or handlers[0]["agent_id"]

renames = {}
for tool in check_tools:
    if ":" in tool:
        continue
    try:
        renames[tool] = (await cognis.tools.describe(tool))["tool_id"]
    except KeyError:
        raise RuntimeError(f"check tool {tool} is not available to journal_setup") from None
enabled_tools = sorted({renames.get(tool, tool) for tool in check_tools})
allowed = json.loads(meta.get("allowed_tools", "[]"))
canonical_allowed = sorted({renames.get(tool, tool) for tool in allowed} | set(renames.values()))
desired_meta = {
    "owner": "user:" + owner_email,
    "collector": collector,
    "collect_workflow": ids["collect"],
    "allowed_tools": json.dumps(canonical_allowed),
    # The guard view is installed with the journal; a newer skill's guard replaces it.
    "guard_digest": digest(assets["schema/guard.sql"]),
    # Likewise the read views; CREATE OR REPLACE keeps them in step with the skill.
    "views_digest": digest([assets[name] for name in VIEWS]),
}
if "triage_rules" in inputs:
    desired_meta["triage_rules"] = inputs["triage_rules"].strip()
meta_changes = {name: value for name, value in desired_meta.items() if meta.get(name) != value}
for name in meta_changes:
    change("meta", name, "set")
for old, new in renames.items():
    change("check_tool", old, "rename", new)
dashboard_ref = meta.get("dashboard")
if inputs.get("dashboard", True) and not dashboard_ref:
    change("dashboard", None, "create")
    if not dry_run:
        agents = sorted({item["agent_id"] for item in handlers} | {collector})
        payload = render_dashboard(journal, tz, agents)
        written = await cognis.tools.artifact_write(
            filename="journal-dashboard.rich.json",
            content=json.dumps(payload, ensure_ascii=False),
            mime_type="application/vnd.cognis.rich+json",
        )
        dashboard_ref = written.data.get("deliverable_id") or written.data["artifact_id"]
        meta_changes["dashboard"] = dashboard_ref
if (meta_changes or renames) and not dry_run:
    statements = [assets["schema/guard.sql"]] if "guard_digest" in meta_changes else []
    if "views_digest" in meta_changes:
        statements += [assets[name] for name in VIEWS]
    params = {}
    for index, (old, new) in enumerate(renames.items()):
        params[f"old{index}"], params[f"new{index}"] = old, new
        statements.append(f"UPDATE j.checks SET tool = $new{index} WHERE tool = $old{index}")
    for index, (name, value) in enumerate(meta_changes.items()):
        params[f"k{index}"], params[f"v{index}"] = name, value
        statements += [
            f"UPDATE j.meta SET value = $v{index} WHERE key = $k{index}",
            f"INSERT INTO j.meta SELECT $k{index}, $v{index} "
            f"WHERE NOT EXISTS (SELECT 1 FROM j.meta WHERE key = $k{index})",
        ]
    statements.append(
        "INSERT INTO j.events VALUES (now(), NULL, current_actor(), 'setup', 'journal_setup')"
    )
    await cognis.tools.data_sql(
        sources=sources,
        sql=statements,
        params=params,
        commit="journal: setup",
        expected={"j": head},
    )

# The owner's schedules of this journal. A schedule keeps its settings unless
# an input names them: an omitted cron or active_days is not a reset.
listed = await cognis.tools.manage_schedules(action="list")
existing = listed.data if isinstance(listed.data, list) else []


def journal_schedules(rows):
    return [
        row
        for row in rows
        if row.get("workflow_id") in ids.values()
        and (row.get("vars") or {}).get("journal") == journal
    ]


def of(role):
    return [row for row in journal_schedules(existing) if row.get("workflow_id") == ids[role]]


export_schedules = of("export")
review_schedules = of("review")
review_agent = None
if review and review["enabled"]:
    review_agent = (
        review.get("agent_id")
        or next((row["agent_id"] for row in review_schedules if row.get("enabled")), None)
        or collector
    )

# 3. Write access for the handler agents, the collector and the review agent.
writers = set()
if not planned_journal:
    access = (await cognis.tools.artifact_share(content_ref=journal, action="get")).data
    writers = {
        agent["agent_id"]
        for agent in access["agents"]
        if "write" in (agent.get("explicit_permission"), agent.get("inherited_permission"))
    }
    writers.add(access.get("owner_agent_id"))
agents = {item["agent_id"] for item in handlers} | {collector}
if review_agent:
    agents.add(review_agent)
for agent_id in sorted(agents):
    if agent_id not in writers:
        change("grant", agent_id, "write")
        if not dry_run:
            await cognis.tools.artifact_share(
                content_ref=journal, action="grant", agent_id=agent_id, permission="write"
            )

# 4. Workflows, keyed by a digest tag so an unchanged template writes nothing.
# The collect program may call only the tools of enabled checks: a tool listed
# there that the collector lost would stop every check, not just its own.
templates = {"handler": json.loads(assets["workflows/journal-handler.json"])}
collect = json.loads(assets["workflows/journal-collect.json"])
collect["steps"][0]["program"]["code"] = assets["programs/collect.py"]
collect["steps"][0]["program"]["tools"] = ["builtin:data_sql", *enabled_tools]
templates["collect"] = collect
if inputs.get("export_target") or export_schedules:
    export = json.loads(assets["workflows/journal-export.json"])
    export["steps"][0]["program"]["code"] = assets["tools/journal_export.cognis.py"]
    templates["export"] = export
if review_agent or review_schedules:
    templates["review"] = json.loads(assets["workflows/journal-review.json"])
for role, definition in templates.items():
    definition = {**definition, "workflow_id": ids[role]}
    tag = "cognis-journal:" + digest(definition)
    definition["tags"] = [*definition["tags"], tag]
    current = None
    if not (planned_journal and role != "handler"):
        current = await nested_error(cognis.tools.get_workflow(workflow_id=ids[role]))
    if current is None:
        change("workflow", ids[role], "create")
        if not dry_run:
            await cognis.tools.create_workflow(**definition)
    elif tag not in current.data.get("tags", []):
        change("workflow", ids[role], "update")
        if not dry_run:
            await cognis.tools.update_workflow(
                **{name: value for name, value in definition.items() if name != "workflow_id"},
                workflow_id=ids[role],
            )

# 5. Schedules: one per (workflow, agent) of this journal. A new schedule gets
# the given or default cron and active days; an existing one changes only what
# an input names, and keeps its enabled state (disable_schedules turns one off).
# A schedule whose provenance does not grant (made or last changed outside the
# owner's chat) has its prechecks bypassed; an update from the owner's chat
# re-derives it, so one is sent.
GRANTING = {"owner_configured", "owner_delegated"}
mine = [] if planned_journal else journal_schedules(existing)
desired = [
    {
        "name": "Journal collect",
        "workflow_id": ids["collect"],
        "agent_id": collector,
        "cron_expr": inputs.get("collect_cron"),
        "default_cron": "*/30 7-21 * * *",
        "trigger_lineages": [],
        "vars": {"journal": journal},
    }
]
for item in handlers:
    desired.append(
        {
            "name": f"Journal handler - {item['agent_id']}",
            "workflow_id": ids["handler"],
            "agent_id": item["agent_id"],
            "cron_expr": inputs.get("handler_cron"),
            "default_cron": "0 7-21 * * *",
            "trigger_lineages": [journal],
            "vars": {"journal": journal, "active_days": item.get("active_days")},
            "default_vars": {"active_days": [1, 2, 3, 4, 5, 6, 7]},
        }
    )
if inputs.get("export_target"):
    desired.append(
        {
            "name": "Journal export",
            "workflow_id": ids["export"],
            "agent_id": collector,
            "cron_expr": inputs.get("export_cron"),
            "default_cron": "0 6 * * *",
            "trigger_lineages": [],
            "vars": {"journal": journal, "export": inputs["export_target"]},
        }
    )
if review_agent:
    # review.enabled turns the schedule on; other review schedules of the journal
    # (another agent's) are disabled below.
    desired.append(
        {
            "name": "Journal review",
            "workflow_id": ids["review"],
            "agent_id": review_agent,
            "cron_expr": review.get("cron"),
            "default_cron": "0 18 * * 0",
            "trigger_lineages": [],
            "vars": {"journal": journal},
            "enable": True,
        }
    )
common = {
    "schedule_type": "cron",
    "timezone": tz,
    "precheck": True,
    "allow_silent_completion": True,
}
matched = set()
disabled = []
for want in desired:
    default_cron = want.pop("default_cron")
    default_vars = want.pop("default_vars", {})
    enable = want.pop("enable", False)
    want = {**common, **want}
    match = next(
        (
            row
            for row in mine
            if row.get("workflow_id") == want["workflow_id"]
            and row.get("agent_id") == want["agent_id"]
        ),
        None,
    )
    if match is None:
        want["cron_expr"] = want["cron_expr"] or default_cron
        want["vars"] = {
            **default_vars,
            **{name: value for name, value in want["vars"].items() if value is not None},
        }
        change("schedule", want["name"], "create")
        if not dry_run:
            await cognis.tools.manage_schedules(
                action="create",
                task_title=want["name"],
                task_description=f"Run {want['workflow_id']} for journal {journal}.",
                enabled=True,
                **want,
            )
        continue
    matched.add(match["schedule_id"])
    if want["cron_expr"] is None:
        del want["cron_expr"]
    current_vars = match.get("vars") or {}
    want["vars"] = {
        **current_vars,
        **{name: value for name, value in want["vars"].items() if value is not None},
    }
    diff = {name: value for name, value in want.items() if match.get(name) != value}
    if enable and not match.get("enabled"):
        diff["enabled"] = True
    if match.get("creation_origin") not in GRANTING:
        change("schedule", match["schedule_id"], "repair_provenance")
        diff.setdefault("precheck", True)
    if diff:
        change("schedule", match["schedule_id"], "update", sorted(diff))
        if not dry_run:
            await cognis.tools.manage_schedules(
                action="update", schedule_id=match["schedule_id"], **diff
            )
    if not diff.get("enabled", match.get("enabled")):
        disabled.append(match["schedule_id"])

# Other schedules of this journal (an export schedule without export_target, a
# handler or collector no longer listed) are kept as they are: only an explicit
# export_cron, a review input and a provenance repair touch them.
for row in mine:
    if row["schedule_id"] in matched:
        continue
    diff = {}
    if review and row.get("workflow_id") == ids["review"] and row.get("enabled"):
        diff["enabled"] = False
    if (
        row.get("workflow_id") == ids["export"]
        and inputs.get("export_cron")
        and row.get("cron_expr") != inputs["export_cron"]
    ):
        diff["cron_expr"] = inputs["export_cron"]
    if row.get("creation_origin") not in GRANTING:
        change("schedule", row["schedule_id"], "repair_provenance")
        diff.setdefault("precheck", True)
    if diff:
        change("schedule", row["schedule_id"], "update", sorted(diff))
        if not dry_run:
            await cognis.tools.manage_schedules(
                action="update", schedule_id=row["schedule_id"], **diff
            )
    if not diff.get("enabled", row.get("enabled")):
        disabled.append(row["schedule_id"])

for schedule_id in inputs.get("disable_schedules") or []:
    row = next((row for row in existing if row.get("schedule_id") == schedule_id), None)
    if row is None:
        raise RuntimeError(f"schedule {schedule_id} not found")
    if row.get("enabled"):
        change("schedule", schedule_id, "disable")
        if not dry_run:
            await cognis.tools.manage_schedules(
                action="update", schedule_id=schedule_id, enabled=False
            )

# What is still bypassed after this run: a call outside the owner's chat cannot
# repair provenance, and its own updates demote the schedules they touch.
if dry_run:
    still = mine
else:
    relisted = await cognis.tools.manage_schedules(action="list")
    still = journal_schedules(relisted.data if isinstance(relisted.data, list) else [])
precheck_bypassed = sorted(
    row["schedule_id"] for row in still if row.get("creation_origin") not in GRANTING
)

await cognis.emit(
    {
        "journal": journal,
        "created_journal": created_journal,
        "workflows": ids,
        "dashboard": dashboard_ref,
        "changes": changes,
        "applied": not dry_run,
        "disabled_schedules": sorted(disabled),
        "precheck_bypassed": precheck_bypassed,
    }
)
