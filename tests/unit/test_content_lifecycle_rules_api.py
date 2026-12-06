"""Lifecycle rules through the Library routes and the agent tool.

Expected answers are written by hand from the design's rules: people edit their own
rules, admins the instance rules; others see applicable instance rules read-only;
an agent works with its person's rules, and with the instance rules only while its
person is an admin; it previews before it creates or activates, and Intaris
decides every write before it runs.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request

from cognis import json_codec as json
from cognis.api.authentication import AuthenticatedUser
from cognis.api.routes.content_lifecycle_rules import router
from cognis.core.content_lifecycle_rule_service import ContentLifecycleRuleService, RuleViewer
from cognis.core.content_lifecycle_rules import LifecycleRuleInput
from cognis.core.storage_stats import StorageStatsService
from cognis.models.tool import ToolMutationKind
from cognis.store.models import User
from cognis.tools.builtin.artifact_tools import (
    ARTIFACT_LIFECYCLE_RULE_TOOL,
    ContentTools,
    artifact_call_evaluated,
    handle_artifact_tool,
)
from tests.unit.content_trash_env import (
    AGENT,
    CHAT,
    MANAGER,
    OTHER,
    OWNER,
    trash_env,  # noqa: F401 - fixture
)

IMAGES = {"field": "kind", "op": "eq", "value": "image"}
TRASH = {"type": "trash_documents"}


class Clock:
    """Ahead of the real clock, so fresh content is old enough for rules."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC) + timedelta(days=10)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def api(trash_env):  # noqa: F811
    clock = Clock()
    rules = ContentLifecycleRuleService(
        session_factory=trash_env.factory, lifecycle=trash_env.service, clock=clock
    )
    app = FastAPI()
    app.state.content_lifecycle_rules = rules
    app.include_router(router)

    @app.middleware("http")
    async def identity(request: Request, call_next):
        # Authentication is isolated here; production uses the normal app middleware.
        if email := request.headers.get("x-user"):
            request.state.user = AuthenticatedUser(
                email=email, role=request.headers.get("x-role", "user")
            )
        return await call_next(request)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://rules.test"
    ) as client:
        yield SimpleNamespace(
            env=trash_env,
            client=client,
            rules=rules,
            clock=clock,
            tools=ContentTools(
                lifecycle=trash_env.service,
                storage=StorageStatsService(trash_env.factory),
                rules=rules,
            ),
        )


def _as(email: str, role: str = "user") -> dict[str, str]:
    return {"x-user": email, "x-role": role}


ADMIN = _as(MANAGER, "admin")


def draft(state: str = "monitor", **extra: Any) -> dict[str, Any]:
    return {"name": "Old images", "state": state, "conditions": IMAGES, "action": TRASH, **extra}


def _detail(response: httpx.Response) -> dict[str, Any]:
    return response.json()["detail"]


async def _create(client, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    response = await client.post("/api/v1/content-lifecycle/rules", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


# ------------------------------------------------------------------ routes


async def test_a_person_creates_previews_orders_and_activates_own_rules(api):
    client = api.client
    image = await api.env.file()
    first = await _create(client, draft(), _as(OWNER))
    assert (first["state"], first["editable"], first["trashed_this_month"]) == (
        "monitor",
        True,
        0,
    )
    preview = await client.post(
        "/api/v1/content-lifecycle/rules/preview",
        json={"rule_id": first["rule_id"]},
        headers=_as(OWNER),
    )
    assert preview.status_code == 200, preview.text
    assert (preview.json()["would_trash"], preview.json()["samples"][0]["target_id"]) == (1, image)

    second = await _create(client, draft(name="Keep images", action={"type": "keep"}), _as(OWNER))
    order = await client.put(
        "/api/v1/content-lifecycle/rules/order",
        json={"level": "user", "rule_ids": [second["rule_id"], first["rule_id"]]},
        headers=_as(OWNER),
    )
    assert [rule["rule_id"] for rule in order.json()] == [second["rule_id"], first["rule_id"]]

    stale = await client.put(
        f"/api/v1/content-lifecycle/rules/{first['rule_id']}",
        json={"rule": draft("active"), "expected_revision": 1},
        headers=_as(OWNER),
    )
    assert (stale.status_code, _detail(stale)["code"]) == (409, "revision_conflict")
    active = await client.put(
        f"/api/v1/content-lifecycle/rules/{first['rule_id']}",
        json={"rule": draft("active"), "expected_revision": 2},
        headers=_as(OWNER),
    )
    assert (active.status_code, active.json()["state"]) == (200, "active")

    await api.rules.sweep()
    runs = await client.get(
        f"/api/v1/content-lifecycle/rules/{second['rule_id']}/runs", headers=_as(OWNER)
    )
    (run,) = runs.json()["runs"]
    assert (run["state"], run["matched"]) == ("monitor", 1)
    listed = await client.get("/api/v1/content-lifecycle/rules?level=user", headers=_as(OWNER))
    assert [rule["rule_id"] for rule in listed.json()] == [second["rule_id"], first["rule_id"]]

    deleted = await client.delete(
        f"/api/v1/content-lifecycle/rules/{second['rule_id']}?expected_revision=2",
        headers=_as(OWNER),
    )
    assert deleted.status_code == 204
    hidden = await client.get(
        f"/api/v1/content-lifecycle/rules/{first['rule_id']}", headers=_as(OTHER)
    )
    assert hidden.status_code == 404


async def test_instance_rules_need_an_admin_and_others_see_them_read_only(api):
    client = api.client
    await api.env.file()
    instance = draft(level="instance", mode="default")
    for request in (
        client.post("/api/v1/content-lifecycle/rules", json=instance, headers=_as(OWNER)),
        client.get("/api/v1/content-lifecycle/rules?level=instance", headers=_as(OWNER)),
        client.post(
            "/api/v1/content-lifecycle/rules/preview",
            json={"rule": instance, "scope": "instance"},
            headers=_as(OWNER),
        ),
    ):
        refused = await request
        assert (refused.status_code, _detail(refused)["code"]) == (403, "forbidden")

    created = await _create(client, instance, ADMIN)
    assert created["activation_allowed_at"] is not None
    early = await client.put(
        f"/api/v1/content-lifecycle/rules/{created['rule_id']}",
        json={"rule": {**instance, "state": "active"}, "expected_revision": 1},
        headers=ADMIN,
    )
    assert (early.status_code, _detail(early)["code"]) == (409, "monitor_required")
    opens = _detail(early)["details"]["activation_allowed_at"]
    assert datetime.fromisoformat(opens) == datetime.fromisoformat(created["activation_allowed_at"])

    aggregate = await client.post(
        "/api/v1/content-lifecycle/rules/preview",
        json={"rule_id": created["rule_id"], "scope": "instance"},
        headers=ADMIN,
    )
    assert aggregate.status_code == 200 and aggregate.json()["groups"]

    (shown,) = (
        await client.get("/api/v1/content-lifecycle/rules?level=applicable", headers=_as(OWNER))
    ).json()
    assert (shown["rule_id"], shown["editable"], shown["created_by"]) == (
        created["rule_id"],
        False,
        None,
    )
    personal = await client.post(
        "/api/v1/content-lifecycle/rules/preview",
        json={"rule_id": created["rule_id"]},
        headers=_as(OWNER),
    )
    assert (personal.status_code, personal.json()["would_trash"]) == (200, 1)
    edit = await client.put(
        f"/api/v1/content-lifecycle/rules/{created['rule_id']}",
        json={"rule": instance, "expected_revision": 1},
        headers=_as(OWNER),
    )
    assert edit.status_code == 403
    runs = await client.get(
        f"/api/v1/content-lifecycle/rules/{created['rule_id']}/runs", headers=_as(OWNER)
    )
    assert runs.status_code == 403


async def test_invalid_rules_and_viewers_are_refused_with_a_reason(api):
    client = api.client
    invalid = await client.post(
        "/api/v1/content-lifecycle/rules",
        json=draft(conditions={"field": "title", "op": "regex", "value": "(?i)^thesis("}),
        headers=_as(OWNER),
    )
    assert invalid.status_code == 422
    assert "at position 12" in json.dumps(_detail(invalid))
    viewer = await client.post(
        "/api/v1/content-lifecycle/rules", json=draft(), headers=_as(OWNER, "viewer")
    )
    assert viewer.status_code == 403
    anonymous = await client.get("/api/v1/content-lifecycle/rules")
    assert anonymous.status_code == 401


# ------------------------------------------------------------------ agent tool


async def _tool(api, arguments: dict[str, Any], *, turn: str = "turn_1", user: str = OWNER) -> Any:
    # Called past the router, as after an Intaris approval of a write (the router records
    # it); test_instance_rules_change_only_after_an_intaris_decision covers the router.
    return await handle_artifact_tool(
        ARTIFACT_LIFECYCLE_RULE_TOOL.name,
        arguments,
        llm=None,
        artifact_store=api.env.store,
        session_factory=api.env.factory,
        user_email=user,
        runtime_metadata={
            "conversation_id": CHAT,
            "agent_id": AGENT,
            "session_id": "sess_1",
            "turn_id": turn,
            "intaris_decided": True,
        },
        content_tools=api.tools,
    )


def _payload(result: Any) -> dict[str, Any]:
    return json.loads(result.output)


async def test_an_agent_previews_before_it_creates_and_activates(api):
    await api.env.file()
    rule = draft()
    refused = await _tool(api, {"action": "create", "rule": rule})
    assert (refused.is_error, _payload(refused)["error"]) == (True, "preview_required")

    preview = await _tool(api, {"action": "preview", "rule": rule})
    assert (preview.is_error, _payload(preview)["would_trash"]) == (False, 1)
    # A preview counts only in its own turn.
    other_turn = await _tool(api, {"action": "create", "rule": rule}, turn="turn_2")
    assert _payload(other_turn)["error"] == "preview_required"
    # A different draft needs its own preview.
    changed = await _tool(
        api,
        {"action": "create", "rule": {**rule, "conditions": {**IMAGES, "value": "file"}}},
    )
    assert _payload(changed)["error"] == "preview_required"
    # An agent never creates an active rule, even after a preview.
    active = await _tool(api, {"action": "create", "rule": {**rule, "state": "active"}})
    assert _payload(active)["error"] == "monitor_required"

    created = _payload(await _tool(api, {"action": "create", "rule": rule}))
    rule_id, revision = created["rule"]["rule_id"], created["rule"]["revision"]
    assert (created["status"], created["rule"]["state"]) == ("created", "monitor")

    activate = {
        "action": "update",
        "rule_id": rule_id,
        "rule": {**rule, "state": "active"},
        "expected_revision": revision,
    }
    later = await _tool(api, activate, turn="turn_2")
    assert _payload(later)["error"] == "preview_required"
    await _tool(api, {"action": "preview", "rule_id": rule_id}, turn="turn_2")
    unmonitored = await _tool(api, activate, turn="turn_2")
    assert _payload(unmonitored)["error"] == "monitor_required"

    api.clock.now += timedelta(hours=1)
    await api.rules.sweep()
    runs = _payload(await _tool(api, {"action": "runs", "rule_id": rule_id}, turn="turn_2"))
    (run,) = runs["runs"]
    assert (run["state"], run["would_trash"]) == ("monitor", 1)
    items = _payload(
        await _tool(api, {"action": "run_items", "run_id": run["run_id"]}, turn="turn_2")
    )
    assert [item["outcome"] for item in items["items"]] == ["would_trash"]
    activated = _payload(await _tool(api, activate, turn="turn_2"))
    assert (activated["status"], activated["rule"]["state"]) == ("updated", "active")
    listed = _payload(await _tool(api, {"action": "list"}))
    assert [rule["rule_id"] for rule in listed["rules"]] == [rule_id]


async def test_a_preview_by_id_vouches_only_for_the_rule_it_showed(api, monkeypatch):
    await api.env.file()
    saved = await _create(api.client, draft(), _as(OWNER))
    edited = draft(conditions={**IMAGES, "value": "file"})
    shown = api.rules.preview

    async def preview_then_edit(viewer, request):
        result = await shown(viewer, request)
        # The person saves a change while the agent's preview is on its way back.
        await api.rules.update_rule(
            RuleViewer(email=OWNER),
            saved["rule_id"],
            LifecycleRuleInput.model_validate(edited),
            expected_revision=1,
        )
        return result

    monkeypatch.setattr(api.rules, "preview", preview_then_edit)
    previewed = _payload(await _tool(api, {"action": "preview", "rule_id": saved["rule_id"]}))
    assert previewed["would_trash"] == 1
    activate = await _tool(
        api,
        {
            "action": "update",
            "rule_id": saved["rule_id"],
            "rule": {**edited, "state": "active"},
            "expected_revision": 2,
        },
    )
    assert _payload(activate)["error"] == "preview_required"


async def _role(api, email: str, role: str) -> None:
    async with api.env.factory() as session:
        await session.execute(sa.update(User).where(User.email == email).values(role=role))
        await session.commit()


async def test_an_agent_for_someone_not_an_admin_is_refused_instance_rules(api):
    instance_draft = draft(level="instance", mode="default")
    instance = await _create(api.client, instance_draft, ADMIN)
    for arguments in (
        {"action": "list", "level": "instance"},
        {"action": "preview", "rule": instance_draft},
        # Refused outright, not asked for a preview it could never get.
        {"action": "create", "rule": instance_draft},
        {
            "action": "update",
            "rule_id": instance["rule_id"],
            "rule": {**instance_draft, "state": "active"},
            "expected_revision": 1,
        },
        # A person-level draft aimed at an instance rule: refused, not asked for a preview.
        {
            "action": "update",
            "rule_id": instance["rule_id"],
            "rule": draft("active"),
            "expected_revision": 1,
        },
        {"action": "delete", "rule_id": instance["rule_id"], "expected_revision": 1},
        {"action": "reorder", "level": "instance", "rule_ids": [instance["rule_id"]]},
        {"action": "preview", "rule_id": instance["rule_id"]},
        {"action": "runs", "rule_id": instance["rule_id"]},
    ):
        refused = await _tool(api, arguments)
        assert (refused.is_error, _payload(refused)["error"]) == (True, "forbidden"), arguments
        assert "not an admin" in _payload(refused)["message"]
    # The arguments cannot claim the role.
    claimed = await _tool(
        api, {"action": "list", "level": "instance", "is_admin": True, "role": "admin"}
    )
    assert _payload(claimed)["error"] == "invalid_tool_arguments"
    listed = await api.client.get("/api/v1/content-lifecycle/rules?level=instance", headers=ADMIN)
    assert [rule["revision"] for rule in listed.json()] == [1]


async def test_an_admins_agent_manages_instance_rules_with_the_same_gates(api):
    await _role(api, MANAGER, "admin")
    await api.env.file()
    await api.env.file(owner=OTHER, owner_agent_id=None)
    rule = draft(level="instance", mode="default")
    refused = await _tool(api, {"action": "create", "rule": rule}, user=MANAGER)
    assert _payload(refused)["error"] == "preview_required"

    preview = _payload(await _tool(api, {"action": "preview", "rule": rule}, user=MANAGER))
    # The aggregate instance preview: everyone's content, with totals per owner.
    assert (preview["scope"], preview["would_trash"]) == ("instance", 2)
    assert sorted(group["owner_email"] for group in preview["groups"]) == [OTHER, OWNER]
    # The mode is part of what was previewed: enforced overrides people's keep rules.
    enforced = await _tool(
        api, {"action": "create", "rule": {**rule, "mode": "enforced"}}, user=MANAGER
    )
    assert _payload(enforced)["error"] == "preview_required"
    for state in ("active", "disabled"):
        started = await _tool(
            api, {"action": "create", "rule": {**rule, "state": state}}, user=MANAGER
        )
        # Every rule an agent creates starts in monitor.
        assert _payload(started)["error"] == "monitor_required", state
    created = _payload(await _tool(api, {"action": "create", "rule": rule}, user=MANAGER))
    rule_id = created["rule"]["rule_id"]
    assert (created["rule"]["level"], created["rule"]["state"], created["rule"]["editable"]) == (
        "instance",
        "monitor",
        True,
    )
    listed = _payload(await _tool(api, {"action": "list", "level": "instance"}, user=MANAGER))
    assert [item["rule_id"] for item in listed["rules"]] == [rule_id]

    activate = {
        "action": "update",
        "rule_id": rule_id,
        "rule": {**rule, "state": "active"},
        "expected_revision": 1,
    }
    api.clock.now += timedelta(hours=1)
    await api.rules.sweep()
    await _tool(api, {"action": "preview", "rule_id": rule_id}, user=MANAGER)
    early = _payload(await _tool(api, activate, user=MANAGER))
    assert early["error"] == "monitor_required" and early["activation_allowed_at"]
    runs = _payload(await _tool(api, {"action": "runs", "rule_id": rule_id}, user=MANAGER))
    assert [(run["state"], run["would_trash"]) for run in runs["runs"]] == [("monitor", 2)]

    api.clock.now += timedelta(days=7)
    activated = _payload(await _tool(api, activate, user=MANAGER))
    assert (activated["status"], activated["rule"]["state"]) == ("updated", "active")
    reordered = await _tool(
        api, {"action": "reorder", "level": "instance", "rule_ids": [rule_id]}, user=MANAGER
    )
    assert not reordered.is_error, reordered.output

    # The role is read on every call: once it is gone, so are instance rules.
    await _role(api, MANAGER, "user")
    revoked = await _tool(
        api, {"action": "delete", "rule_id": rule_id, "expected_revision": 2}, user=MANAGER
    )
    assert _payload(revoked)["error"] == "forbidden"
    await _role(api, MANAGER, "admin")
    deleted = await _tool(
        api, {"action": "delete", "rule_id": rule_id, "expected_revision": 2}, user=MANAGER
    )
    assert _payload(deleted)["status"] == "deleted"


async def test_an_agent_is_refused_other_peoples_rules_and_invalid_drafts(api):
    others = await _create(api.client, draft(), _as(OTHER))
    hidden = await _tool(
        api, {"action": "delete", "rule_id": others["rule_id"], "expected_revision": 1}
    )
    assert _payload(hidden)["error"] == "not_found"
    missing = await _tool(api, {"action": "update", "rule_id": "lcr_1"})
    assert _payload(missing)["error"] == "invalid_tool_arguments"
    owner_field = await _tool(
        api,
        {
            "action": "preview",
            "rule": draft(conditions={"field": "owner_email", "op": "eq", "value": OTHER}),
        },
    )
    assert _payload(owner_field)["error"] == "invalid_rule"
    nothing = _payload(await _tool(api, {"action": "preview"}))
    assert (nothing["error"], nothing["message"]) == (
        "invalid_rule",
        "Preview a rule draft (rule), a saved rule (rule_id), or both.",
    )
    pattern = await _tool(
        api,
        {
            "action": "preview",
            "rule": draft(
                conditions={"all": [IMAGES, {"field": "title", "op": "regex", "value": "^thesis("}]}
            ),
        },
    )
    assert _payload(pattern)["errors"] == [
        "Value error, Invalid regular expression at position 8: missing )."
    ]


def _routed(
    api, decision: str, *, user: str = OWNER, guardrails_backend: str = "intaris"
) -> tuple[Any, Any]:
    """Tool calls through the real ToolRouter, with Intaris answering ``decision``."""
    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import (
        AgentCapabilities,
        AgentDefinition,
        AgentPermissions,
        Permission,
    )
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolCall
    from cognis.tools.registry import RegisteredTool, ToolRegistry

    guardrails = SimpleNamespace(
        evaluate=AsyncMock(
            return_value=SimpleNamespace(
                decision=decision,
                reasoning=f"Intaris said {decision}.",
                risk=None,
                path=None,
                latency_ms=0,
                call_id="eval_1",
                session_status=None,
                status_reason=None,
            )
        )
    )
    tool_router = ToolRouter(
        guardrails=guardrails,
        non_bypassable_patterns=[],
        artifact_store=api.env.store,
        session_factory=api.env.factory,
    )
    tool_router.configure_content_tools(api.tools)
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=ARTIFACT_LIFECYCLE_RULE_TOOL))
    agent = AgentDefinition(
        agent_id=AGENT,
        owner_email=user,
        name="Agent",
        tools={},
        permissions=AgentPermissions(tool_permissions={"*": Permission.ALLOW}),
        capabilities=AgentCapabilities(guardrails_backend=guardrails_backend),
    )
    session = SessionModel(
        session_id="sess_1", conversation_id=CHAT, user_email=user, agent_id=AGENT
    )

    async def call(arguments: dict[str, Any]) -> Any:
        return await tool_router.execute(
            ToolCall(call_id="call_1", name=ARTIFACT_LIFECYCLE_RULE_TOOL.name, arguments=arguments),
            session,
            agent,
            registry,
            None,
            turn_id="turn_1",
        )

    return call, guardrails


@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_intaris_decides_rule_writes_but_not_reads(api, decision):
    call, guardrails = _routed(api, decision)
    preview = await call({"action": "preview", "rule": draft()})
    assert not preview.is_error, preview.output
    malformed = await call({"action": ["create"], "rule": draft()})
    assert (malformed.is_error, malformed.metadata["code"]) == (True, "invalid_tool_arguments")
    guardrails.evaluate.assert_not_awaited()
    created = await call({"action": "create", "rule": draft()})
    guardrails.evaluate.assert_awaited_once()
    rules = await api.rules.list_rules(RuleViewer(email=OWNER), "user")
    if decision == "approve":
        assert not created.is_error, created.output
        assert [rule.name for rule in rules] == ["Old images"]
    else:
        assert created.is_error and created.metadata["evaluation"]["decision"] == "deny"
        assert rules == []


async def test_instance_rules_change_only_after_an_intaris_decision(api):
    await _role(api, MANAGER, "admin")
    instance = draft(level="instance", mode="default")
    # An admin's agent with guardrails off is approved without Intaris: refused here.
    call, guardrails = _routed(api, "approve", user=MANAGER, guardrails_backend="none")
    assert not (await call({"action": "preview", "rule": instance})).is_error
    refused = await call({"action": "create", "rule": instance})
    assert (refused.is_error, refused.metadata.get("error")) == (True, "evaluation_required"), (
        refused.output
    )
    saved = await _create(api.client, instance, ADMIN)
    for arguments in (
        {
            "action": "update",
            "rule_id": saved["rule_id"],
            "rule": {**instance, "name": "Renamed"},
            "expected_revision": 1,
        },
        {"action": "delete", "rule_id": saved["rule_id"], "expected_revision": 1},
        {"action": "reorder", "level": "instance", "rule_ids": [saved["rule_id"]]},
    ):
        result = await call(arguments)
        assert result.metadata.get("error") == "evaluation_required", result.output
    guardrails.evaluate.assert_not_awaited()
    listed = await api.client.get("/api/v1/content-lifecycle/rules?level=instance", headers=ADMIN)
    assert [(rule["rule_id"], rule["revision"]) for rule in listed.json()] == [
        (saved["rule_id"], 1)
    ]

    # With Intaris deciding, the same admin's agent changes instance rules.
    call, guardrails = _routed(api, "approve", user=MANAGER)
    await call({"action": "preview", "rule": instance})
    created = await call({"action": "create", "rule": instance})
    assert not created.is_error, created.output
    guardrails.evaluate.assert_awaited_once()


def test_the_rule_tool_is_classified_and_shaped_from_the_service_model() -> None:
    tool = ARTIFACT_LIFECYCLE_RULE_TOOL
    assert tool.non_bypassable and not tool.read_only
    kinds = {
        operation.operation: operation.mutation_kind for operation in tool.native_operations or []
    }
    assert kinds == {
        "list": ToolMutationKind.READ,
        "preview": ToolMutationKind.READ,
        "create": ToolMutationKind.CREATE,
        "update": ToolMutationKind.UPDATE,
        "delete": ToolMutationKind.DELETE,
        "reorder": ToolMutationKind.UPDATE,
        "runs": ToolMutationKind.READ,
        "run_items": ToolMutationKind.READ,
    }
    evaluated = {
        action for action in kinds if artifact_call_evaluated(tool.name, {"action": action})
    }
    assert evaluated == {"create", "update", "delete", "reorder"}
    create = next(op for op in tool.native_operations or [] if op.operation == "create")
    rule = create.input_schema["properties"]["rule"]
    # The whole rule, level and mode included, comes from the service's model.
    assert set(rule["properties"]) == {"level", "name", "mode", "state", "conditions", "action"}
    assert rule["properties"]["level"] == {
        "default": "user",
        "enum": ["user", "instance"],
        "type": "string",
    }
    assert rule["additionalProperties"] is False
    for name in ("list", "reorder"):
        operation = next(op for op in tool.native_operations or [] if op.operation == name)
        assert operation.input_schema["properties"]["level"] == rule["properties"]["level"]
    # An instance write is evaluated like any other write; reading instance rules is not.
    assert artifact_call_evaluated(tool.name, {"action": "reorder", "level": "instance"})
    assert not artifact_call_evaluated(tool.name, {"action": "list", "level": "instance"})
