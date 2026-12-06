"""In-memory Cognis platform for running the journal skill's tool programs.

The nested workflow, schedule, sharing and document tools are stand-ins with
the result shapes of the real builtins; workflows go through the real workflow
validation and Rich payloads through the real Rich normalization, so what the
tools store is what Cognis would accept.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from cognis.core.management import validate_workflow_definition
from cognis.models.deliverable import normalize_required_rich_payload
from cognis.tools.skill_tool_file import derive_program_tool_specs
from tests.unit.journal_skill_support import (
    OWNER,
    SKILL_DIR,
    JournalStore,
    ProgramRun,
    ToolExecutionError,
    data_sql_tool,
    run_program,
    skill_text,
    tool_value,
)

GMAIL = "mcp:mcp_0000000000aa:search_gmail_messages"
CATALOG = [
    {"tool_id": f"builtin:{name}", "name": name, "alias": name}
    for name in (
        "data_sql",
        "get_workflow",
        "create_workflow",
        "update_workflow",
        "manage_schedules",
        "artifact_share",
        "artifact_write",
        "artifact_get_content",
    )
] + [
    {
        "tool_id": GMAIL,
        "name": "mcp_googleworkspace__search_gmail_messages",
        "alias": "mcp_googleworkspace__search_gmail_messages",
    }
]


def declared_assets(tool: str) -> list[str]:
    """The assets a tool file's header declares, read by Cognis's own tool-file parser."""
    files = {
        str(path.relative_to(SKILL_DIR)): path.read_bytes()
        for path in SKILL_DIR.rglob("*")
        if path.is_file()
    }
    spec = next(item for item in derive_program_tool_specs(files) if item.name == tool)
    return list(spec.recipe.program.assets)


HANDLERS = [{"agent_id": "riker"}, {"agent_id": "lumi", "active_days": [1, 2, 3, 4, 5]}]


def failure(message: str) -> ToolExecutionError:
    return ToolExecutionError(
        {"text": json.dumps({"error": message}), "outcome_certainty": "known"}
    )


class Platform:
    """In-memory workflows, schedules, shares and documents of one user."""

    def __init__(self, tmp_path: Path, stores: dict[str, JournalStore], actor: str) -> None:
        self.stores = stores
        self.workflows: dict[str, dict[str, Any]] = {}
        self.schedules: dict[str, dict[str, Any]] = {}
        self.shares: dict[str, dict[str, str]] = {}
        self.documents: dict[str, list[dict[str, Any]]] = {}
        self.mutations: list[str] = []
        # Provenance a schedule create or update records, as the caller's chat decides it.
        self.origin = "owner_delegated"
        self.tools = {
            "builtin:data_sql": data_sql_tool(stores, actor=actor, workdir=tmp_path),
            "builtin:get_workflow": self.get_workflow,
            "builtin:create_workflow": self.create_workflow,
            "builtin:update_workflow": self.update_workflow,
            "builtin:manage_schedules": self.manage_schedules,
            "builtin:artifact_share": self.artifact_share,
            "builtin:artifact_write": self.artifact_write,
            "builtin:artifact_get_content": self.artifact_get_content,
        }

    async def get_workflow(self, workflow_id: str) -> Any:
        if workflow_id not in self.workflows:
            raise failure("Workflow not found.")
        return tool_value(copy.deepcopy(self.workflows[workflow_id]))

    async def create_workflow(self, **definition: Any) -> Any:
        assert definition["workflow_id"] not in self.workflows
        self.workflows[definition["workflow_id"]] = validate_workflow_definition(definition)
        self.mutations.append(f"create_workflow {definition['workflow_id']}")
        return tool_value({"status": "created"})

    async def update_workflow(self, workflow_id: str, **changes: Any) -> Any:
        current = copy.deepcopy(self.workflows[workflow_id])
        for patch in changes.pop("step_patches", []):
            step = next(item for item in current["steps"] if item["name"] == patch["name"])
            step.update(patch["set"])
        current.update(changes)
        self.workflows[workflow_id] = validate_workflow_definition(current)
        self.mutations.append(f"update_workflow {workflow_id}")
        return tool_value({"status": "updated"})

    async def manage_schedules(self, action: str, **arguments: Any) -> Any:
        if action == "list":
            if not self.schedules:
                return tool_value(None, text="No schedules found.")
            return tool_value(copy.deepcopy(list(self.schedules.values())))
        if action == "create":
            assert arguments["precheck"] is True and arguments["workflow_id"] in self.workflows
            schedule_id = f"sched_{len(self.schedules):032x}"
            self.schedules[schedule_id] = {
                "schedule_id": schedule_id,
                **arguments,
                "creation_origin": self.origin,
            }
            self.mutations.append(f"create_schedule {arguments['name']}")
            return tool_value(
                None, text=f"Schedule '{arguments['name']}' created (ID: {schedule_id})."
            )
        assert action == "update"
        schedule_id = arguments.pop("schedule_id")
        self.schedules[schedule_id].update(arguments, creation_origin=self.origin)
        self.mutations.append(f"update_schedule {schedule_id} {sorted(arguments)}")
        return tool_value(copy.deepcopy(self.schedules[schedule_id]))

    async def artifact_share(self, content_ref: str, action: str, **arguments: Any) -> Any:
        grants = self.shares.setdefault(content_ref, {})
        if action == "grant":
            grants[arguments["agent_id"]] = arguments["permission"]
            self.mutations.append(f"grant {arguments['agent_id']}")
        agents = [
            {"agent_id": agent, "explicit": True, "inherited": False, "explicit_permission": level}
            for agent, level in grants.items()
        ]
        return tool_value({"agents": agents, "project_id": None, "owner_agent_id": "riker"})

    async def artifact_write(self, **arguments: Any) -> Any:
        if "supersedes" in arguments:
            lineage = next(
                key
                for key, revisions in self.documents.items()
                if revisions[-1]["artifact_id"] == arguments["supersedes"]
            )
            revision = {**self.documents[lineage][-1], "content": arguments["content"]}
        else:
            lineage = f"art_{len(self.documents) + 0xD000:032x}"
            revision = {"content": arguments["content"], "mime_type": arguments["mime_type"]}
            self.documents[lineage] = []
        if revision["mime_type"] == "application/vnd.cognis.rich+json":
            normalize_required_rich_payload(json.loads(revision["content"]))
            lineage_ref = "dlv_" + lineage[4:]
        else:
            lineage_ref = None
        revision["artifact_id"] = f"{lineage[:-4]}{len(self.documents[lineage]):04x}"
        self.documents[lineage].append(revision)
        self.mutations.append(f"write {lineage}")
        return tool_value(
            {"status": "saved", "artifact_id": revision["artifact_id"]}
            | ({"deliverable_id": lineage_ref} if lineage_ref else {})
        )

    async def artifact_get_content(self, artifact_id: str, latest: bool) -> Any:
        assert latest is True
        lineage = next(
            key
            for key, revisions in self.documents.items()
            if any(item["artifact_id"] == artifact_id for item in revisions)
        )
        head = self.documents[lineage][-1]
        return tool_value({"artifact_id": head["artifact_id"], "content": head["content"]})

    def deliverable(self, ref: str) -> dict[str, Any]:
        """Latest content of a Rich document written through artifact_write."""
        return json.loads(self.documents["art_" + ref.removeprefix("dlv_")][-1]["content"])

    async def run(self, tool: str, inputs: dict[str, Any]) -> ProgramRun:
        """Run one tool file with the assets its header declares, as dispatch supplies them."""
        return await run_program(
            f"tools/{tool}.cognis.py",
            {**inputs, "_assets": {name: skill_text(name) for name in declared_assets(tool)}},
            self.tools,
            CATALOG,
        )

    async def journal_setup(self, **inputs: Any) -> dict[str, Any]:
        """Run journal_setup for the synthetic owner and handlers."""
        run = await self.run(
            "journal_setup", {"owner_email": OWNER, "handlers": HANDLERS, **inputs}
        )
        return run.emitted
