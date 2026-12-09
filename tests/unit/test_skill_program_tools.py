"""Skill program tools from publication to a governed run in a real kernel."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.bootstrap import run_schema_bootstrap
from cognis.core.agent_loop import AgentLoop, StepContext
from cognis.core.scheduler import Scheduler
from cognis.core.tool_router import ToolRouter
from cognis.core.trusted_evidence import authenticated_direct_user_origin
from cognis.core.untrusted_content import unwrap_untrusted_tool_output
from cognis.core.workflow_management import create_user_workflow
from cognis.models.agent import AgentDefinition
from cognis.models.credential import CredentialResolution
from cognis.models.session import ConversationContext, SessionModel
from cognis.models.skill import ResolvedSkillSet, SkillToolRecipe
from cognis.models.tool import ExecutorConfig, ToolCall, ToolResult, stable_tool_id
from cognis.models.workflow import StepDefinition
from cognis.providers.executor.in_process import InProcessExecutorProvider
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, User
from cognis.store.queries import create_skill, list_schedules, set_current_version
from cognis.tools.builtin.datetime_tools import (
    GET_CURRENT_DATETIME_TOOL,
    handle_get_current_datetime,
)
from cognis.tools.builtin.schedule import MANAGE_SCHEDULES_TOOL
from cognis.tools.executor.definitions import ALL_EXECUTOR_TOOLS
from cognis.tools.registry import RegisteredTool, ToolRegistry
from cognis.tools.skill_parser import parse_skill_md
from cognis.tools.skill_service import (
    create_skill_version_with_assets,
    validate_authored_skill_tools,
)
from cognis.tools.skills import (
    attached_skill_tool_ids,
    executor_recipe_tools,
    resolve_skills_for_agent,
    skill_tools_to_definitions,
)

_OWNER = "owner@example.com"
_AGENT = "agent-1"

_COUNT_TOOL = """\
# /// cognis-tool
# description = "Report the time and the listed schema."
# tools = ["builtin:get_current_datetime"]
# assets = ["schema.sql"]
#
# [parameters]
# type = "object"
# required = ["journal"]
# properties.journal = { type = "string", maxLength = 20 }
#
# [output_schema]
# type = "object"
# required = ["journal", "now", "schema", "refused"]
# ///
now = await cognis.tools.get_current_datetime(timezone="UTC")
try:
    await cognis.tools.manage_schedules(action="list")
    refused = None
except Exception as error:
    refused = type(error).__name__
await cognis.emit({
    "journal": inputs["journal"],
    "now": now.data["timezone"],
    "schema": inputs["_assets"]["schema.sql"],
    "refused": refused,
})
"""

_SCHEDULE_TOOL = """\
# /// cognis-tool
# description = "Create the journal's handler schedule."
# side_effects = {side_effects}
# tools = ["builtin:manage_schedules"]
#
# [parameters]
# type = "object"
# required = ["workflow_id"]
# properties.workflow_id = {{ type = "string" }}
# ///
try:
    created = await cognis.tools.manage_schedules(
        action="create",
        name="Journal handler",
        schedule_type="interval",
        interval_seconds=3600,
        agent_id="{agent}",
        workflow_id=inputs["workflow_id"],
        precheck=True,
    )
    await cognis.emit({{"created": True}})
except ToolExecutionError as error:
    await cognis.emit({{"created": False, "error": str(error)}})
"""


class _RecordingGuardrails:
    """Approves every call and records what Intaris would evaluate."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def evaluate(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        context: dict[str, Any],
    ) -> object:
        del session_id
        self.calls.append((tool_name, dict(arguments), context))
        return SimpleNamespace(
            decision="approve",
            reasoning="test",
            risk="low",
            path="test",
            latency_ms=0,
            call_id=f"evaluation-{len(self.calls)}",
        )


@dataclass
class _Harness:
    session_factory: Any
    artifact_store: ArtifactStore
    guardrails: _RecordingGuardrails
    provider: InProcessExecutorProvider
    connection: Any = None
    executor_id: str = ""
    dispatched: list[ToolCall] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
async def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Harness]:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("COGNIS_PTC_STATE_PATH", str(tmp_path / "ptc-state.json"))
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/skills.db")
    await run_schema_bootstrap(engine)
    session_factory = create_session_factory(engine)
    async with session_factory() as session:
        session.add(User(email=_OWNER, name="Owner", password_hash="x", role="user"))
        await session.flush()
        session.add(
            Agent(
                agent_id=_AGENT,
                owner_email=_OWNER,
                name="Agent",
                permissions={"allowed_credentials": ["probe"]},
            )
        )
        await session.commit()
    artifact_store = ArtifactStore(
        ArtifactStoreConfig(
            path=str(tmp_path / "artifacts"),
            base_url="http://testserver",
            signing_secret="test-secret",
        )
    )
    provider = InProcessExecutorProvider(session_factory=session_factory)
    state = _Harness(session_factory, artifact_store, _RecordingGuardrails(), provider)
    program_tools = [tool for tool in ALL_EXECUTOR_TOOLS if tool.name == "python_execute"]
    state.executor_id = f"skill-program-{uuid4().hex}"
    handle = await provider.spawn(
        ExecutorConfig(
            executor_id=state.executor_id,
            program_runtime_executor_id=state.executor_id,
            tools=program_tools,
            metadata={"user_email": _OWNER, "agent_id": _AGENT},
        )
    )
    connection = await provider.get_executor(handle)
    original = connection.tool_execute

    async def recording_tool_execute(tool_call: ToolCall, *args: Any, **kwargs: Any) -> Any:
        state.dispatched.append(tool_call)
        return await original(tool_call, *args, **kwargs)

    connection.tool_execute = recording_tool_execute
    state.connection = connection
    try:
        yield state
    finally:
        await provider.cleanup()
        await engine.dispose()


async def _publish(
    harness: _Harness, files: dict[str, str], tools: list[dict[str, Any]] | None = None
) -> tuple[str, ResolvedSkillSet]:
    async with harness.session_factory() as session:
        row = await create_skill(
            session, name="Probe", instructions="Probe tools.", owner_email=_OWNER
        )
        version = await create_skill_version_with_assets(
            session,
            harness.artifact_store,
            skill_id=row.skill_id,
            version_number=1,
            owner_email=_OWNER,
            instructions="Probe tools.",
            tools=tools,
            prompt_templates=None,
            secret_placeholders=None,
            steps=None,
            assets=[{"filename": name, "content": text} for name, text in files.items()],
            allow_binary_assets=False,
        )
        await set_current_version(session, row.skill_id, version.version_id)
        await session.commit()
        resolved = await resolve_skills_for_agent(session, _agent(row.skill_id), owner_email=_OWNER)
    return row.skill_id, resolved


def _agent(skill_id: str | None = None) -> AgentDefinition:
    return AgentDefinition(
        agent_id=_AGENT,
        owner_email=_OWNER,
        name="Agent",
        agent_type="primary",
        skills={"items": [{"skill_id": skill_id}]} if skill_id else {},
    )


def _loop(harness: _Harness, credentials: Any = None) -> AgentLoop:
    loop: Any = object.__new__(AgentLoop)
    loop._session_factory = None
    loop.tool_router = ToolRouter(
        guardrails=harness.guardrails,
        session_factory=harness.session_factory,
        credentials_provider=credentials,
    )
    loop.providers = SimpleNamespace(executor=None)
    loop.session_manager = SimpleNamespace(session_factory=harness.session_factory)
    loop.artifact_store = harness.artifact_store
    loop.session_cache = SimpleNamespace(
        get_loaded_skill_snapshots=lambda _: {},
        get_events_since_compaction=lambda *_, **__: [],
    )
    loop._program_invocations = {}
    loop._program_invocations_lock = asyncio.Lock()

    async def flush_events(_ctx: Any, events: list[Any], **_kwargs: Any) -> None:
        harness.events.extend(dict(event.data) for event in events)

    async def persist(_ctx: Any, _call: ToolCall, result: ToolResult) -> ToolResult:
        return result

    loop._flush_events_incremental = flush_events
    loop.persist_controller_tool_output = persist
    loop._record_execution_evidence = lambda *_args, **_kwargs: None
    return loop


def _registry(resolved: ResolvedSkillSet) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        RegisteredTool(definition=GET_CURRENT_DATETIME_TOOL, handler=handle_get_current_datetime)
    )
    registry.register(RegisteredTool(definition=MANAGE_SCHEDULES_TOOL))
    for definition in skill_tools_to_definitions(resolved):
        registry.register(RegisteredTool(definition=definition))
    return registry


def _context(harness: _Harness, registry: ToolRegistry, *, task_step: bool = False) -> StepContext:
    async def program_policy(_connection: object) -> bool:
        return True

    session = SessionModel(
        session_id=f"session-{uuid4().hex}",
        conversation_id=f"conversation-{uuid4().hex}",
        user_email=_OWNER,
        agent_id=_AGENT,
    )
    return StepContext(
        step_definition=StepDefinition(name="chat", type="run"),
        session=session,
        conversation=SimpleNamespace(
            conversation_id=session.conversation_id,
            context=ConversationContext(type="task" if task_step else "web"),
        ),
        agent=_agent(),
        tool_registry=registry,
        executor_connection=harness.connection,
        active_executor_id=harness.executor_id,
        program_policy=program_policy,
        user_origin=authenticated_direct_user_origin(),
        task_id="task-1" if task_step else None,
        step_run_id="run-1" if task_step else None,
        turn_id=f"turn-{uuid4().hex}",
    )


def _tool_name(registry: ToolRegistry, skill_id: str, name: str) -> str:
    return next(
        item.definition.name
        for item in registry.items()
        if stable_tool_id(item.definition) == f"skill:{skill_id}:{name}"
    )


def _payload(result: ToolResult) -> Any:
    return json.loads(unwrap_untrusted_tool_output(result.output))


@pytest.mark.asyncio
async def test_published_tool_file_is_an_attached_skill_tool_without_skill_load(
    harness: _Harness,
) -> None:
    skill_id, resolved = await _publish(
        harness, {"tools/count.cognis.py": _COUNT_TOOL, "schema.sql": "SELECT 1;"}
    )

    (definition,) = skill_tools_to_definitions(resolved)
    assert stable_tool_id(definition) == f"skill:{skill_id}:count"
    assert definition.description == "Report the time and the listed schema."
    assert definition.parameters["required"] == ["journal"]
    assert definition.read_only is True
    # Search and describe offer it as soon as the skill is attached.
    assert stable_tool_id(definition) in attached_skill_tool_ids(resolved)
    # No executor registers a recipe handler for it.
    assert executor_recipe_tools(resolved.skills[0].tools) == []


@pytest.mark.asyncio
async def test_invalid_tool_file_rejects_the_version_write_and_stores_nothing(
    harness: _Harness, tmp_path: Path
) -> None:
    broken = _COUNT_TOOL.replace('assets = ["schema.sql"]', 'assets = ["missing.sql"]')

    with pytest.raises(ValueError, match=r"^tools/count\.cognis\.py:4: .*missing\.sql"):
        await _publish(harness, {"tools/count.cognis.py": broken})

    assert not list((tmp_path / "artifacts").rglob("*.cognis.py"))


def test_program_recipes_cannot_be_authored() -> None:
    authored = {
        "name": "count",
        "description": "Count.",
        "recipe": {"mode": "program", "entry": "tools/count.cognis.py"},
    }

    with pytest.raises(ValidationError, match="cognis.py skill asset"):
        SkillToolRecipe.model_validate(authored["recipe"])
    with pytest.raises(ValueError, match="cognis.py skill asset"):
        validate_authored_skill_tools([authored])
    with pytest.raises(ValueError, match="cognis.py skill asset"):
        parse_skill_md(
            "---\nname: Probe\ntools:\n  - name: count\n    description: Count.\n"
            "    recipe:\n      mode: program\n      entry: tools/count.cognis.py\n"
            "---\nInstructions\n"
        )


@pytest.mark.asyncio
async def test_new_version_rebuilds_program_tools_from_its_own_files(
    harness: _Harness,
) -> None:
    skill_id, resolved = await _publish(
        harness, {"tools/count.cognis.py": _COUNT_TOOL, "schema.sql": "SELECT 1;"}
    )
    first = resolved.skills[0].tools

    async with harness.session_factory() as session:
        # Carrying the earlier derived spec forward neither keeps nor duplicates it.
        version = await create_skill_version_with_assets(
            session,
            harness.artifact_store,
            skill_id=skill_id,
            version_number=2,
            owner_email=_OWNER,
            instructions="Probe tools.",
            tools=[tool.model_dump(mode="json") for tool in first],
            prompt_templates=None,
            secret_placeholders=None,
            steps=None,
            assets=[{"filename": "notes.md", "content": "No tools."}],
            allow_binary_assets=False,
        )

    assert version.tools == []


@pytest.mark.asyncio
async def test_program_tool_runs_its_pinned_code_with_each_nested_call_evaluated(
    harness: _Harness,
) -> None:
    skill_id, resolved = await _publish(
        harness, {"tools/count.cognis.py": _COUNT_TOOL, "schema.sql": "SELECT 1;"}
    )
    registry = _registry(resolved)
    name = _tool_name(registry, skill_id, "count")
    loop = _loop(harness)
    call_id = f"call-{uuid4().hex}"

    result = await loop.execute_controller_tool(
        _context(harness, registry),
        ToolCall(call_id=call_id, name=name, arguments={"journal": "crew"}),
    )

    assert result.is_error is False, result.output
    assert _payload(result) == {
        "journal": "crew",
        "now": "UTC",
        "schema": "SELECT 1;",
        # Outside the tool file's allowlist, so not in the program's plan.
        "refused": "KeyError",
    }
    program = result.metadata["program"]
    assert program["kernel_reused"] is False
    assert program["state_lost_reason"] == "workflow_terminal"
    # The outer call is evaluated as the skill tool, then each nested call on its own.
    evaluated = [(tool, arguments) for tool, arguments, _context in harness.guardrails.calls]
    assert evaluated == [
        (name, {"journal": "crew"}),
        ("get_current_datetime", {"timezone": "UTC"}),
    ]
    outer_context = harness.guardrails.calls[0][2]
    assert outer_context["tool"]["program"]["nested_tools"] == ["builtin:get_current_datetime"]
    # The nested call's own audit records are linked to the skill tool call.
    nested = [event for event in harness.events if event.get("name") == "get_current_datetime"]
    assert nested and all(event["parent_call_id"] == call_id for event in nested)
    (dispatched,) = harness.dispatched
    assert dispatched.name == "python_execute"
    assert dispatched.arguments["inputs"]["_assets"] == {"schema.sql": "SELECT 1;"}


_VERSIONED_TOOL = """\
# /// cognis-tool
# description = "Report the published version."
# ///
await cognis.emit({{"version": {version}}})
"""


@pytest.mark.asyncio
async def test_a_turn_keeps_running_the_version_it_resolved(harness: _Harness) -> None:
    skill_id, resolved = await _publish(
        harness, {"version.cognis.py": _VERSIONED_TOOL.format(version=1)}
    )
    turn_registry = _registry(resolved)
    async with harness.session_factory() as session:
        version = await create_skill_version_with_assets(
            session,
            harness.artifact_store,
            skill_id=skill_id,
            version_number=2,
            owner_email=_OWNER,
            instructions="Probe tools.",
            tools=None,
            prompt_templates=None,
            secret_placeholders=None,
            steps=None,
            assets=[
                {"filename": "version.cognis.py", "content": _VERSIONED_TOOL.format(version=2)}
            ],
            allow_binary_assets=False,
        )
        await set_current_version(session, skill_id, version.version_id)
        await session.commit()
        next_turn = _registry(
            await resolve_skills_for_agent(session, _agent(skill_id), owner_email=_OWNER)
        )
    loop = _loop(harness)

    results = [
        await loop.execute_controller_tool(
            _context(harness, registry),
            ToolCall(
                call_id=f"call-{uuid4().hex}",
                name=_tool_name(registry, skill_id, "version"),
                arguments={},
            ),
        )
        for registry in (turn_registry, next_turn)
    ]

    assert [_payload(result) for result in results] == [{"version": 1}, {"version": 2}]


def test_mcp_selectors_bind_to_the_callers_tool_and_refuse_ambiguity() -> None:
    from cognis.core.skill_program_tools import (
        SkillProgramUnavailable,
        resolve_program_allowlist,
    )
    from cognis.models.skill import SkillProgramSpec
    from cognis.models.tool import ToolDefinition, ToolSource

    def mcp_tool(server: str) -> ToolDefinition:
        return ToolDefinition(
            name=f"{server}__get_events",
            description="Events.",
            parameters={"type": "object", "properties": {}},
            source=ToolSource(
                type="local_mcp",
                server_id=f"srv-{server}",
                server_name=server,
                raw_tool_name="get_events",
            ),
        )

    spec = SkillProgramSpec(
        file_hash="0" * 64,
        tools=["builtin:data_sql", {"mcp_tool": "get_events", "server": "calendar-*"}],
    )
    inventory = [mcp_tool("calendar-work"), mcp_tool("mail")]

    assert resolve_program_allowlist(spec, inventory) == [
        "builtin:data_sql",
        "mcp:srv-calendar-work:get_events",
    ]
    with pytest.raises(SkillProgramUnavailable) as ambiguous:
        resolve_program_allowlist(spec, [*inventory, mcp_tool("calendar-home")])
    assert ambiguous.value.code == "program_tool_selector_ambiguous"


@pytest.mark.asyncio
async def test_emit_that_breaks_the_output_schema_fails_the_call(harness: _Harness) -> None:
    broken = _COUNT_TOOL.replace('"journal": inputs["journal"],', "")
    skill_id, resolved = await _publish(
        harness, {"tools/count.cognis.py": broken, "schema.sql": "SELECT 1;"}
    )
    registry = _registry(resolved)
    loop = _loop(harness)

    result = await loop.execute_controller_tool(
        _context(harness, registry),
        ToolCall(
            call_id=f"call-{uuid4().hex}",
            name=_tool_name(registry, skill_id, "count"),
            arguments={"journal": "crew"},
        ),
    )

    assert result.is_error is True
    assert result.metadata["code"] == "output_schema_invalid"
    assert _payload(result)["code"] == "output_schema_invalid"


@pytest.mark.asyncio
async def test_arguments_outside_the_parameters_fail_before_dispatch(
    harness: _Harness,
) -> None:
    skill_id, resolved = await _publish(
        harness, {"tools/count.cognis.py": _COUNT_TOOL, "schema.sql": "SELECT 1;"}
    )
    registry = _registry(resolved)
    loop = _loop(harness)

    result = await loop.execute_controller_tool(
        _context(harness, registry),
        ToolCall(
            call_id=f"call-{uuid4().hex}",
            name=_tool_name(registry, skill_id, "count"),
            arguments={"journal": "x" * 21},
        ),
    )

    assert result.is_error is True
    assert result.metadata["code"] == "invalid_tool_arguments"
    assert harness.dispatched == []


async def _schedule_workflow(harness: _Harness) -> str:
    row = await create_user_workflow(
        session_factory=harness.session_factory,
        owner_email=_OWNER,
        payload={
            "name": "Journal handler",
            "steps": [{"name": "act", "type": "run", "instructions": "Handle due items."}],
        },
    )
    return str(row.workflow_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_step", "bypassed"),
    [
        # The owner's own primary agent in the owner's web chat acts for the owner.
        (False, False),
        # The same program from a task step configures nothing for the owner.
        (True, True),
    ],
)
async def test_schedules_a_program_tool_creates_keep_the_calling_turns_authority(
    harness: _Harness, task_step: bool, bypassed: bool
) -> None:
    workflow_id = await _schedule_workflow(harness)
    skill_id, resolved = await _publish(
        harness,
        {"setup.cognis.py": _SCHEDULE_TOOL.format(side_effects="true", agent=_AGENT)},
    )
    registry = _registry(resolved)
    loop = _loop(harness)

    result = await loop.execute_controller_tool(
        _context(harness, registry, task_step=task_step),
        ToolCall(
            call_id=f"call-{uuid4().hex}",
            name=_tool_name(registry, skill_id, "setup"),
            arguments={"workflow_id": workflow_id},
        ),
    )

    assert result.is_error is False, result.output
    assert _payload(result) == {"created": True}
    async with harness.session_factory() as session:
        (schedule,) = await list_schedules(session, created_by=_OWNER)
    assert schedule.precheck is True
    reason = Scheduler._precheck_bypass_reason(schedule)
    if bypassed:
        assert schedule.creation_origin == "agent_composed"
        assert reason is not None and "Not configured by the owner" in reason
    else:
        assert schedule.creation_origin == "owner_delegated"
        assert reason is None


@pytest.mark.asyncio
async def test_program_tool_without_side_effects_cannot_write(harness: _Harness) -> None:
    workflow_id = await _schedule_workflow(harness)
    skill_id, resolved = await _publish(
        harness,
        {"setup.cognis.py": _SCHEDULE_TOOL.format(side_effects="false", agent=_AGENT)},
    )
    registry = _registry(resolved)
    loop = _loop(harness)

    result = await loop.execute_controller_tool(
        _context(harness, registry),
        ToolCall(
            call_id=f"call-{uuid4().hex}",
            name=_tool_name(registry, skill_id, "setup"),
            arguments={"workflow_id": workflow_id},
        ),
    )

    assert result.is_error is False, result.output
    assert _payload(result)["created"] is False
    async with harness.session_factory() as session:
        assert await list_schedules(session, created_by=_OWNER) == []


_SECRET_TOOL = """\
# /// cognis-tool
# description = "Read a token."
# credentials = [{ env = "PROBE_TOKEN", id = "probe", field = "token" }]
# ///
import os
print("token", os.environ["PROBE_TOKEN"])
await cognis.emit({"token": os.environ["PROBE_TOKEN"]})
"""


class _Credentials:
    def __init__(self, value: str | None) -> None:
        self.value = value
        self.refs: list[str] = []

    async def resolve_ref(self, ref: str, *, agent: AgentDefinition, user_email: str) -> Any:
        from cognis.models.credential import CredentialAccessError

        self.refs.append(ref)
        if self.value is None:
            raise CredentialAccessError("credential_not_found", "Credential not found: probe")
        return CredentialResolution(credential_id="probe", field="token", value=self.value)


@pytest.mark.asyncio
async def test_declared_credential_reaches_only_the_kernel(harness: _Harness) -> None:
    secret = "probe-secret-5d1e"
    skill_id, resolved = await _publish(harness, {"read_token.cognis.py": _SECRET_TOOL})
    registry = _registry(resolved)
    credentials = _Credentials(secret)
    loop = _loop(harness, credentials)

    result = await loop.execute_controller_tool(
        _context(harness, registry),
        ToolCall(
            call_id=f"call-{uuid4().hex}",
            name=_tool_name(registry, skill_id, "read_token"),
            arguments={},
        ),
    )

    assert result.is_error is False, result.output
    assert credentials.refs == ["$credential:probe.token"]
    assert _payload(result) == {"token": "[REDACTED:secret]"}
    assert secret not in json.dumps(result.metadata, default=str)
    assert secret not in json.dumps(harness.guardrails.calls, default=str)
    (dispatched,) = harness.dispatched
    assert secret not in json.dumps(dispatched.arguments)


@pytest.mark.asyncio
async def test_missing_credential_is_refused_before_dispatch(harness: _Harness) -> None:
    skill_id, resolved = await _publish(harness, {"read_token.cognis.py": _SECRET_TOOL})
    registry = _registry(resolved)
    loop = _loop(harness, _Credentials(None))

    result = await loop.execute_controller_tool(
        _context(harness, registry),
        ToolCall(
            call_id=f"call-{uuid4().hex}",
            name=_tool_name(registry, skill_id, "read_token"),
            arguments={},
        ),
    )

    assert result.is_error is True
    assert result.metadata["code"] == "credential_unavailable"
    assert result.metadata["credential_id"] == "probe"
    assert result.metadata["outcome_certainty"] == "known"
    assert harness.dispatched == []


@pytest.mark.asyncio
async def test_outdated_executor_refuses_tools_that_need_program_environments(
    harness: _Harness,
) -> None:
    skill_id, resolved = await _publish(harness, {"read_token.cognis.py": _SECRET_TOOL})
    registry = _registry(resolved)
    loop = _loop(harness, _Credentials("value"))
    ctx = _context(harness, registry)
    ctx.executor_connection = SimpleNamespace(
        executor_id=harness.executor_id,
        executor_instance_id="older-executor",
        program_environments=False,
        register_program_tool_call_handler=lambda *_args: None,
        unregister_program_tool_call_handler=lambda *_args: None,
    )

    result = await loop.execute_controller_tool(
        ctx,
        ToolCall(
            call_id=f"call-{uuid4().hex}",
            name=_tool_name(registry, skill_id, "read_token"),
            arguments={},
        ),
    )

    assert result.is_error is True
    assert result.metadata["code"] == "program_runtime_outdated"
    assert result.metadata["outcome_certainty"] == "known"
    assert harness.guardrails.calls == []


@pytest.mark.asyncio
async def test_task_recovery_never_replays_a_read_only_program_tool(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import MethodType
    from unittest.mock import AsyncMock

    from cognis.core.agent_loop import _append_tool_call_event
    from cognis.core.harness_guards import SameTurnToolCallLedger
    from cognis.core.task_tool_recovery import recover_task_tools

    skill_id, resolved = await _publish(
        harness, {"tools/count.cognis.py": _COUNT_TOOL, "schema.sql": "SELECT 1;"}
    )
    from cognis.models.tool import ToolCapability

    unclassified = _registry(resolved)
    name = _tool_name(unclassified, skill_id, "count")
    # Read-only by its header and classified as a read, yet its code may reach
    # the network or the filesystem.
    classified = unclassified.get(name).definition.model_copy(
        update={"capabilities": [ToolCapability.READ]}
    )
    assert classified.read_only is True
    registry = unclassified.with_definition_overrides({f"skill:{skill_id}:count": classified})
    assert registry.get(name).definition.capabilities == [ToolCapability.READ]
    session_id, turn_id, call_id = (uuid4().hex for _ in range(3))
    batches = {
        "batch": {
            "session_id": session_id,
            "turn_id": turn_id,
            "tool_calls": [
                {
                    "call_id": call_id,
                    "tool_name": name,
                    "dispatch_state": "bound",
                    "executor_id": harness.executor_id,
                    "executor_instance_id": "lost-instance",
                }
            ],
        }
    }
    events: list[Any] = []
    _append_tool_call_event(
        events, ToolCall(call_id=call_id, name=name, arguments={"journal": "crew"})
    )
    events[0].data["turn_id"] = turn_id
    ctx = SimpleNamespace(
        turn_id=turn_id,
        session=SimpleNamespace(session_id=session_id, intaris_session_id=session_id),
        tool_registry=registry,
        same_turn_tool_call_ledger=SameTurnToolCallLedger(),
        tool_call_ledger_candidates={},
        execution_fence=SimpleNamespace(
            assert_current=AsyncMock(), complete_tool_dispatch=AsyncMock(return_value=[])
        ),
    )
    loop = _loop(harness)
    # The executor that ran the call was lost; its receipt cannot settle it.
    loop._reconcile_accepted_tool_call = AsyncMock(
        return_value=("unresolved", None, "instance_replaced")
    )
    loop.execute_controller_tool = AsyncMock(side_effect=AssertionError("replayed"))
    loop.providers = SimpleNamespace(guardrails=object())
    loop.session_cache = SimpleNamespace(append_recorded_events=AsyncMock())
    loop._tool_call_can_replay_unknown = MethodType(AgentLoop._tool_call_can_replay_unknown, loop)
    monkeypatch.setattr(
        "cognis.core.task_tool_recovery.read_canonical_tool_pairs",
        AsyncMock(return_value={call_id: ({"type": "tool_call", "data": events[0].data}, None)}),
    )
    monkeypatch.setattr(
        "cognis.core.task_tool_recovery.append_tool_result_once",
        AsyncMock(
            side_effect=lambda *args, event, **kwargs: SimpleNamespace(
                event=event.model_dump(), append_result=object()
            )
        ),
    )

    recovered = await recover_task_tools(loop, ctx, batches)

    result = recovered.results[call_id]
    assert result is not None and result.is_error
    assert json.loads(result.output)["status"] == "outcome_unknown"
    assert harness.dispatched == []
