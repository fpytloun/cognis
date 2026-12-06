# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///

# /// cognis-tool
# description = """Add or change one journal check. Give a recipe (see the skill's recipes.json) \
# with its params, or a custom check with tool, args and transform_sql; the tool may return JSON \
# or text. A custom check without transform_sql only calls the tool and returns a sample of its \
# output, to write the transform against. Before anything is stored the check is tested: the \
# tool is called (or test_payload, the output of a tool outside this tool's allowlist, is used) \
# and the transform runs on that output; the result reports the rows it made. With \
# empty_pattern, a non-empty output that makes no row and does not match the pattern is refused \
# here and fails the check in collect. The check id keys the row: an existing check keeps its \
# run state and becomes the given check, so a migrated custom check turns into a recipe check \
# by calling this with its id and the recipe. The tool is resolved to its canonical ID, added \
# to the journal's allowed tools and to the collect workflow's program tools. A call that \
# changes nothing writes nothing. For a one-shot watch give item_id, one_shot and expires_at."""
# side_effects = true
# tools = [
#   "builtin:data_sql",
#   "builtin:get_workflow",
#   "builtin:update_workflow",
#   "builtin:manage_schedules",
#   { mcp_tool = "get_events", server = "*googleworkspace*" },
#   { mcp_tool = "search_gmail_messages", server = "*googleworkspace*" },
#   { mcp_tool = "find-activity", server = "*todoist*" },
#   { mcp_tool = "list_rooms", server = "*matrix*" },
# ]
# assets = ["recipes.json", "checks/instantiate.sql"]
# limits = { wall_seconds = 90, max_calls = 14 }
#
# [parameters]
# type = "object"
# required = ["journal", "check_id", "agent_id"]
# additionalProperties = false
# properties.journal = { type = "string", pattern = "^art_[0-9a-f]{32}$", description = "Journal lineage ID." }
# properties.check_id = { type = "string", pattern = "^[a-z0-9][a-z0-9_.-]{0,63}$" }
# properties.agent_id = { type = "string", pattern = "^[a-z0-9_-]+$", description = "Handler of the items the check produces." }
# properties.recipe = { type = "string", description = "Recipe id from recipes.json." }
# properties.params = { type = "object", description = "Recipe parameters." }
# properties.tool = { type = "string", description = "Custom check: tool name or ID from this tool's allowlist, or the canonical ID (with ':') of any read-only tool together with test_payload." }
# properties.args = { type = "object", description = "Custom check: tool arguments; {now}, {now+8d}, {now-3h} placeholders and _fields allowed." }
# properties.transform_sql = { type = "string", description = "Custom check: SELECT over raw(check_id, payload, error) returning journal items; payload is the tool's JSON or text. Omit it to get a sample of the tool's output." }
# properties.empty_pattern = { type = "string", description = "Regex (Python re.search) for the tool's own empty answer, e.g. '^No events found'. A non-empty output that makes no row and does not match it fails the check. For a transform that filters (keeps only some entries) also match a well-formed listing. Empty string removes it." }
# properties.test_payload = { type = "string", description = "Output of the check's tool, called by you with the same args, for a tool outside this tool's allowlist." }
# properties.snapshot = { type = "boolean", description = "Custom check: the tool returns the full current set." }
# properties.description = { type = "string" }
# properties.interval_minutes = { type = "integer", minimum = 30, maximum = 10080 }
# properties.enabled = { type = "boolean", default = true }
# properties.item_id = { type = "string", description = "Watch item of a one-shot check." }
# properties.one_shot = { type = "boolean", default = false }
# properties.expires_at = { type = "string", description = "ISO time when a one-shot check stops." }
# properties.dry_run = { type = "boolean", default = false }
#
# [output_schema]
# type = "object"
# required = ["check_id", "changed", "tool"]
# ///
"""Add or change one journal check. The header is the contract."""

import json
import re
from datetime import UTC, datetime, timedelta

journal = inputs["journal"]
sources = {"j": journal}
check_id = inputs["check_id"]
dry_run = bool(inputs.get("dry_run", False))
recipes = {item["id"]: item for item in json.loads(inputs["_assets"]["recipes.json"])["recipes"]}
NOT_UNDERSTOOD = "output not understood; the tool's format may have changed"
# collect sends the output in one data_sql call below the guardrail's argument limit.
PAYLOAD_LIMIT = 50000
SAMPLE_CHARS = 8000
_PLACEHOLDER = re.compile(r"\{now(?:([+-])(\d+)([hd]))?\}")


def expand(value):
    """Replace {now}, {now+8d}, {now-3h} like collect does."""
    now = datetime.now(UTC)
    if isinstance(value, str):

        def repl(m):
            t = now
            if m.group(1):
                n = int(m.group(2))
                delta = timedelta(hours=n) if m.group(3) == "h" else timedelta(days=n)
                t = t + delta if m.group(1) == "+" else t - delta
            return t.strftime("%Y-%m-%dT%H:%M:%SZ")

        return _PLACEHOLDER.sub(repl, value)
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v) for v in value]
    return value


async def in_plan(tool_id):
    try:
        await cognis.tools.describe(tool_id)
    except KeyError:
        return False
    return True


async def tool_output(tool_id, args):
    """The payload collect would hand to the transform for this call."""
    args = dict(args)
    fields = args.pop("_fields", None)
    args.pop("_empty_pattern", None)
    result = await cognis.tools.load(tool_id)(**expand(args))
    data = result.data
    if fields and isinstance(data, list):
        data = [{k: row.get(k) for k in fields} for row in data if isinstance(row, dict)]
    return result.text if data is None else json.dumps(data, ensure_ascii=False)


async def canonical_tool(selector):
    """Resolve a recipe selector or a tool name to a canonical tool ID of this call's plan."""
    if isinstance(selector, dict) and "builtin" in selector:
        key = selector["builtin"]
    elif isinstance(selector, dict):
        found = [
            item["tool_id"]
            for item in await cognis.tools.search(selector["mcp_tool"], 20)
            if item["tool_id"].startswith("mcp:")
            and item["tool_id"].endswith(":" + selector["mcp_tool"])
        ]
        if len(found) != 1:
            raise RuntimeError(f"tool {selector['mcp_tool']} is not available to you")
        return found[0]
    else:
        key = selector
    try:
        return (await cognis.tools.describe(key))["tool_id"]
    except KeyError:
        if isinstance(selector, str) and ":" in key and "test_payload" in inputs:
            # Any tool: collect checks that the call is a read.
            return key
        raise RuntimeError(
            f"tool {key} is not available to this journal tool; give its canonical ID "
            "and test_payload"
        ) from None


# Disabling an existing check by id alone needs neither its tool nor its transform,
# so a check whose tool was removed can still be switched off.
disable_only = inputs.get("enabled") is False and not any(
    key in inputs for key in ("recipe", "tool", "args", "transform_sql")
)
# Step one of a custom check: show the output the transform will read.
sample_only = not inputs.get("recipe") and "tool" in inputs and "transform_sql" not in inputs

if sample_only:
    if "args" not in inputs:
        raise ValueError("a custom check needs args")
    desired = {"tool": await canonical_tool(inputs["tool"]), "args": inputs["args"]}
elif disable_only:
    desired = {"expires_at": None}
elif inputs.get("recipe"):
    if any(key in inputs for key in ("tool", "args", "transform_sql", "snapshot")):
        raise ValueError("give either a recipe or tool, args and transform_sql, not both")
    recipe = recipes.get(inputs["recipe"])
    if recipe is None:
        raise ValueError(f"unknown recipe {inputs['recipe']}; known: {', '.join(sorted(recipes))}")
    built = await cognis.tools.data_sql(
        sql=inputs["_assets"]["checks/instantiate.sql"],
        params={
            "recipe": json.dumps(recipe),
            "params": json.dumps(inputs.get("params") or {}),
            "check_id": check_id,
        },
    )
    row = built.data["rows"][0]
    desired = {
        "recipe_id": recipe["id"],
        "recipe_version": recipe["version"],
        "params": json.loads(row["params"]) if isinstance(row["params"], str) else row["params"],
        "tool": await canonical_tool(recipe["tool"]),
        "args": json.loads(row["args"]) if isinstance(row["args"], str) else row["args"],
        "transform_sql": row["transform_sql"],
        "snapshot": recipe["snapshot"],
        "interval_minutes": inputs.get("interval_minutes", recipe["interval_minutes"]),
        "description": inputs.get("description", recipe["description"]),
    }
else:
    missing = [key for key in ("tool", "args", "transform_sql") if key not in inputs]
    if missing:
        raise ValueError("a custom check needs " + ", ".join(missing))
    desired = {
        "recipe_id": None,
        "recipe_version": None,
        "params": None,
        "tool": await canonical_tool(inputs["tool"]),
        "args": inputs["args"],
        "transform_sql": inputs["transform_sql"],
        "snapshot": bool(inputs.get("snapshot", False)),
        "interval_minutes": inputs.get("interval_minutes", 30),
        "description": inputs.get("description"),
    }

checked = not (disable_only or sample_only)
if checked and "empty_pattern" in inputs:
    desired["args"] = dict(desired["args"])
    if inputs["empty_pattern"]:
        try:
            re.compile(inputs["empty_pattern"])
        except re.error as exc:
            raise ValueError(f"empty_pattern is not a valid regex: {exc}") from None
        desired["args"]["_empty_pattern"] = inputs["empty_pattern"]
    else:
        desired["args"].pop("_empty_pattern", None)

if not disable_only:
    # Collect refuses a check tool call that is not a read; refuse it here already,
    # before this tool calls it for a sample or a test.
    READ_OPERATIONS = {"manage_schedules": ("action", {"list", "status"})}
    tool_in_plan = await in_plan(desired["tool"])
    if tool_in_plan:
        descriptor = await cognis.tools.describe(desired["tool"])
        if not descriptor.get("read_only"):
            argument, reads = READ_OPERATIONS.get(descriptor["name"], (None, ()))
            if argument is None or desired["args"].get(argument) not in reads:
                raise ValueError(
                    f"{descriptor['name']} with these args is not a read; a check only reads"
                )
    elif "test_payload" not in inputs:
        raise ValueError(
            f"tool {desired['tool']} is outside this tool's allowlist; give test_payload"
        )

if checked:
    one_shot = bool(inputs.get("one_shot", False))
    if one_shot and not inputs.get("expires_at"):
        raise ValueError("a one-shot check needs expires_at")
    try:
        await cognis.tools.data_sql(
            sources=sources,
            sql=(
                "WITH raw AS (SELECT CAST(NULL AS VARCHAR) AS check_id, CAST(NULL AS VARCHAR) AS "
                "payload, CAST(NULL AS VARCHAR) AS error WHERE false) SELECT id, kind, title, "
                "owner, source_ref, fingerprint, due_at, next_at, urgency, data "
                f"FROM ({desired['transform_sql']}) AS t LIMIT 0"
            ),
        )
    except Exception as exc:
        raise ValueError(
            "transform_sql must be a SELECT over raw returning id, kind, title, owner, "
            f"source_ref, fingerprint, due_at, next_at, urgency, data: {getattr(exc, 'value', exc)}"
        ) from None


async def test_check(desired):
    """Run the transform on the tool's real output; refuse output it does not understand."""
    if "test_payload" in inputs:
        payload, source = inputs["test_payload"], "test_payload"
    else:
        payload, source = await tool_output(desired["tool"], desired["args"]), "live"
    if len(payload) > PAYLOAD_LIMIT:
        raise ValueError(
            f"the tool output is too large for a check ({len(payload)} characters, limit "
            f"{PAYLOAD_LIMIT}); narrow the args or use _fields"
        )
    entry = {"check_id": check_id, "payload": payload, "error": None}
    try:
        # The same typed projection collect applies, over every row.
        tested = await cognis.tools.data_sql(
            sources=sources,
            sql=(
                "WITH raw AS (SELECT * FROM (SELECT unnest(from_json($raw_json, "
                '\'[{"check_id":"VARCHAR","payload":"VARCHAR","error":"VARCHAR"}]\'), '
                "recursive := true))), typed AS (SELECT CAST(id AS VARCHAR) AS id, "
                "CAST(kind AS VARCHAR) AS kind, CAST(title AS VARCHAR) AS title, "
                "CAST(owner AS VARCHAR) AS owner, CAST(source_ref AS VARCHAR) AS source_ref, "
                "CAST(fingerprint AS VARCHAR) AS fingerprint, "
                "CAST(due_at AS TIMESTAMPTZ) AS due_at, CAST(next_at AS TIMESTAMPTZ) AS next_at, "
                "CAST(urgency AS VARCHAR) AS urgency, CAST(data AS JSON) AS data "
                f"FROM ({desired['transform_sql']}) AS t), "
                "counted AS (SELECT count(*) AS n, count(data) AS with_data, "
                "count(*) FILTER (WHERE id IS NULL OR kind IS NULL OR title IS NULL "
                "OR urgency IS NULL) AS incomplete FROM typed) "
                "SELECT counted.n AS total, counted.incomplete, typed.id, typed.kind, typed.title, "
                "CAST(typed.due_at AS VARCHAR) AS due_at, "
                "CAST(typed.next_at AS VARCHAR) AS next_at, typed.urgency "
                "FROM counted LEFT JOIN (SELECT * FROM typed LIMIT 3) AS typed ON true"
            ),
            params={"raw_json": json.dumps([entry], ensure_ascii=False)},
        )
    except Exception as exc:
        raise ValueError(
            f"transform_sql fails on the tool's output: {getattr(exc, 'value', exc)}"
        ) from None
    first = tested.data["rows"][0]
    if first["incomplete"]:
        raise ValueError(
            f"transform_sql made {first['incomplete']} of {first['total']} rows without "
            "id, kind, title or urgency; collect cannot store them"
        )
    total = first["total"]
    rows = tested.data["rows"] if total else []
    pattern = desired["args"].get("_empty_pattern")
    empty_answer = not payload.strip() or bool(pattern and re.search(pattern, payload))
    if pattern and not total and not empty_answer:
        raise ValueError(
            f"{NOT_UNDERSTOOD}: the transform made no row and the output does not match "
            f"empty_pattern; output starts with {payload[:500]!r}"
        )
    return {
        "source": source,
        "rows": total,
        "sample_rows": [
            {k: v for k, v in row.items() if k not in ("total", "incomplete")} for row in rows
        ],
        "empty_answer": empty_answer,
        "guarded": bool(pattern),
    }


test = None
if checked:
    if inputs.get("enabled", True):
        test = await test_check(desired)
    desired.update(
        agent_id=inputs["agent_id"],
        enabled=bool(inputs.get("enabled", True)),
        item_id=inputs.get("item_id"),
        one_shot=one_shot,
        expires_at=inputs.get("expires_at"),
    )


async def disable_by_id():
    """Switch one check off reading only small columns, so a check too large or
    broken to read whole can still be stopped."""
    found = await cognis.tools.data_sql(
        sources=sources,
        sql=(
            "SELECT (SELECT bool_or(enabled) FROM j.checks WHERE id = $id) AS enabled, "
            "(SELECT max(tool) FROM j.checks WHERE id = $id) AS tool, "
            "(SELECT to_json(list(DISTINCT tool ORDER BY tool)) FROM j.checks "
            "WHERE enabled AND id <> $id) AS other_tools, "
            "(SELECT max(value) FROM j.meta WHERE key = 'collect_workflow') AS collect_workflow"
        ),
        params={"id": check_id},
    )
    facts = found.data["rows"][0]
    if facts["enabled"] is None:
        raise ValueError(f"there is no check {check_id} to disable")
    if facts["enabled"] and not dry_run:
        await cognis.tools.data_sql(
            sources=sources,
            sql=[
                "UPDATE j.checks SET enabled = false WHERE id = $id AND enabled",
                "INSERT INTO j.events VALUES (now(), NULL, current_actor(), 'checks', "
                "'check ' || $id || ' disabled')",
            ],
            params={"id": check_id},
            commit=f"journal: disable check {check_id}",
            expected={"j": found.data["source_vector"]["j"]["artifact_id"]},
        )
    return facts


def comparable(row):
    return {
        key: (json.loads(value) if key in {"params", "args"} and isinstance(value, str) else value)
        for key, value in row.items()
    }


async def set_check(desired):
    """Write the full check row when it changed; the facts, whether it changed, the row."""
    state = await cognis.tools.data_sql(
        sources=sources,
        sql=(
            "SELECT (SELECT to_json(list(c)) FROM (SELECT description, recipe_id, recipe_version, "
            "params, tool, args, transform_sql, snapshot, interval_minutes, enabled, agent_id, "
            "item_id, one_shot, "
            "strftime(expires_at AT TIME ZONE 'UTC', '%Y-%m-%dT%H:%M:%SZ') AS expires_at "
            "FROM j.checks c WHERE id = $id) c) AS current, "
            "(SELECT max(value) FROM j.meta WHERE key = 'allowed_tools') AS allowed, "
            "(SELECT to_json(list(DISTINCT tool ORDER BY tool)) FROM j.checks "
            "WHERE enabled AND id <> $id) AS other_tools, "
            "(SELECT max(value) FROM j.meta WHERE key = 'collect_workflow') AS collect_workflow, "
            "strftime(CAST($expires AS TIMESTAMPTZ) AT TIME ZONE 'UTC', '%Y-%m-%dT%H:%M:%SZ') "
            "AS expires"
        ),
        params={"id": check_id, "expires": desired["expires_at"]},
    )
    head = state.data["source_vector"]["j"]["artifact_id"]
    facts = state.data["rows"][0]
    current = json.loads(facts["current"] or "[]")
    current = current[0] if current else None
    allowed = json.loads(facts["allowed"] or "[]")
    desired["expires_at"] = facts["expires"]  # same UTC text form as the stored value

    row_changed = current is None or comparable(current) != comparable(desired)
    tool_missing = desired["enabled"] and desired["tool"] not in allowed
    changed = row_changed or tool_missing
    if changed and not dry_run:
        values = {
            **desired,
            "id": check_id,
            "params": None if desired["params"] is None else json.dumps(desired["params"]),
            "args": json.dumps(desired["args"]),
            "allowed": json.dumps(
                sorted({*allowed, desired["tool"]} if desired["enabled"] else set(allowed))
            ),
        }
        columns = (
            "description = $description, recipe_id = $recipe_id, recipe_version = $recipe_version, "
            "params = CAST($params AS JSON), tool = $tool, args = CAST($args AS JSON), "
            "transform_sql = $transform_sql, snapshot = $snapshot, "
            "interval_minutes = $interval_minutes, enabled = $enabled, agent_id = $agent_id, "
            "item_id = $item_id, one_shot = $one_shot, "
            "expires_at = CAST($expires_at AS TIMESTAMPTZ), consecutive_failures = 0"
        )
        await cognis.tools.data_sql(
            sources=sources,
            sql=[
                f"UPDATE j.checks SET {columns} WHERE id = $id",
                "INSERT INTO j.checks SELECT $id, $description, $recipe_id, $recipe_version, "
                "CAST($params AS JSON), $tool, CAST($args AS JSON), $transform_sql, $snapshot, "
                "$interval_minutes, $enabled, $agent_id, $item_id, $one_shot, "
                "CAST($expires_at AS TIMESTAMPTZ), NULL, NULL, 0 "
                "WHERE NOT EXISTS (SELECT 1 FROM j.checks WHERE id = $id)",
                "UPDATE j.meta SET value = $allowed WHERE key = 'allowed_tools' "
                "AND value <> $allowed",
                "INSERT INTO j.meta SELECT 'allowed_tools', $allowed "
                "WHERE NOT EXISTS (SELECT 1 FROM j.meta WHERE key = 'allowed_tools')",
                "INSERT INTO j.events VALUES (now(), $item_id, current_actor(), 'checks', "
                "'check ' || $id || ' set')",
            ],
            params=values,
            commit=f"journal: check {check_id}",
            expected={"j": head},
        )
    return facts, changed


async def update_collect_tools(facts):
    """Give the collect program exactly the tools of the enabled checks."""
    program_tools = [
        "builtin:data_sql",
        *sorted(
            set(json.loads(facts["other_tools"] or "[]"))
            | ({desired["tool"]} if desired["enabled"] else set())
        ),
    ]
    collect_id = facts["collect_workflow"]
    if not collect_id:
        return "missing"
    try:
        definition = (await cognis.tools.get_workflow(workflow_id=collect_id)).data
    except Exception as exc:
        if "Workflow not found" not in str(getattr(exc, "value", exc)):
            raise
        return "missing"
    step = next(item for item in definition["steps"] if item["name"] == "collect")
    if step["program"]["tools"] == program_tools:
        return "unchanged"
    if not dry_run:
        program = {**step["program"], "tools": program_tools}
        await cognis.tools.update_workflow(
            workflow_id=collect_id,
            step_patches=[{"name": "collect", "set": {"program": program}}],
        )
    return "updated"


if sample_only:
    payload = inputs.get("test_payload")
    if payload is None:
        payload = await tool_output(desired["tool"], desired["args"])
    result = {
        "check_id": check_id,
        "changed": False,
        "applied": False,
        "tool": desired["tool"],
        "sample": payload[:SAMPLE_CHARS],
        "payload_chars": len(payload),
    }
else:
    if disable_only:
        facts = await disable_by_id()
        changed = bool(facts["enabled"])
        desired = {"tool": facts["tool"], "enabled": False}
    else:
        facts, changed = await set_check(desired)
    result = {
        "check_id": check_id,
        "changed": changed,
        "applied": changed and not dry_run,
        "tool": desired["tool"],
        "collect_workflow": await update_collect_tools(facts),
        "test": test,
    }
await cognis.emit(result)
