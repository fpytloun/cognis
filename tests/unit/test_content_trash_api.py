"""Delete, Trash, restore and Delete now through the Library routes and the agent tools.

Expected answers are written by hand from Filip's rules: nothing in use is deleted,
plain links only warn, chat attachments stay while their chat exists, and people
who could see trashed content learn it is in Trash with its restore deadline.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request

from cognis import json_codec as json
from cognis.api.authentication import AuthenticatedUser
from cognis.api.routes.library import router as library_router
from cognis.core.content_lifecycle_rule_service import ContentLifecycleRuleService
from cognis.core.storage_stats import StorageStatsService
from cognis.store.models import ContentTrashRow, Conversation
from cognis.tools.builtin.artifact_tools import ContentTools, handle_artifact_tool
from tests.unit.content_trash_env import (
    AGENT,
    CHAT,
    MANAGER,
    MEMBER,
    OTHER,
    OTHER_AGENT,
    OTHER_CHAT,
    OWNER,
    PROJECT,
    rule,
    trash_env,  # noqa: F401 - fixture
)


@pytest.fixture
async def api(trash_env):  # noqa: F811
    app = FastAPI()
    app.state.session_factory = trash_env.factory
    app.state.artifact_store = trash_env.store
    app.state.content_lifecycle = trash_env.service
    app.include_router(library_router)

    @app.middleware("http")
    async def identity(request: Request, call_next):
        # Authentication is isolated here; production uses the normal app middleware.
        if email := request.headers.get("x-user"):
            role = request.headers.get("x-role", "user")
            request.state.user = AuthenticatedUser(email=email, role=role)
        return await call_next(request)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://trash.test"
    ) as client:
        yield trash_env, client


def _as(email: str, role: str = "user") -> dict[str, str]:
    return {"x-user": email, "x-role": role}


def _item(ref: str) -> str:
    kind = "deliverable" if ref.startswith("dlv_") else "artifact"
    return f"/api/v1/library/items/{kind}/{ref}"


async def _impact(client, ref: str, user: str = OWNER, scope: str = "document") -> dict:
    response = await client.get(f"{_item(ref)}/deletion-impact?scope={scope}", headers=_as(user))
    assert response.status_code == 200, response.text
    return response.json()


async def _delete(client, ref: str, user: str = OWNER, **body) -> httpx.Response:
    digest = body.pop("impact_digest", None) or (await _impact(client, ref, user))["impact_digest"]
    return await client.post(
        f"{_item(ref)}/trash", headers=_as(user), json={"impact_digest": digest, **body}
    )


def _detail(response: httpx.Response) -> dict:
    return response.json()["detail"]


async def _tool(env, name: str, arguments: dict, *, user=OWNER, agent=AGENT, chat=CHAT):
    return await handle_artifact_tool(
        name,
        arguments,
        llm=None,
        artifact_store=env.store,
        session_factory=env.factory,
        user_email=user,
        runtime_metadata={"conversation_id": chat, "agent_id": agent, "session_id": "sess_1"},
        content_tools=_content_tools(env),
    )


def _content_tools(env) -> ContentTools:
    return ContentTools(
        lifecycle=env.service,
        storage=StorageStatsService(env.factory),
        rules=ContentLifecycleRuleService(session_factory=env.factory, lifecycle=env.service),
    )


# ------------------------------------------------------------------ people


async def test_a_file_in_use_is_refused_with_every_user(api):
    env, client = api
    image = await env.file()
    report = await env.document(
        title="Quarterly report",
        rich={"type": "report", "blocks": [{"type": "figure", "media": {"ref": image}}]},
    )
    await env.document(
        title="Private notes",
        conversation_id=OTHER_CHAT,
        owner=OTHER,
        content=f"![x](/api/v1/artifacts/{image}/bytes)",
    )

    impact = await _impact(client, image)
    assert {
        (use["user_kind"], use["user_id"], use["title"], use["owner_email"])
        for use in impact["in_use"]
    } == {
        ("document", None, None, OTHER),
        ("document", report, "Quarterly report", OWNER),
    }
    refused = await _delete(client, image)
    assert refused.status_code == 409
    assert _detail(refused)["code"] == "in_use"
    assert _detail(refused)["message"] == (
        f"{image} is in use and cannot be deleted. Used by: document 'Quarterly report' "
        f"({report}), 1 document of {OTHER}. Remove these uses first."
    )
    assert len(_detail(refused)["details"]["in_use"]) == 2
    assert (await client.get(_item(image), headers=_as(OWNER))).status_code == 200


async def test_a_plain_link_warns_but_does_not_block(api):
    env, client = api
    linked = await env.file()
    report = await env.document(content=f"[download](/api/v1/artifacts/{linked}/bytes)")

    impact = await _impact(client, linked)
    assert impact["in_use"] == []
    assert [(link["ref_kind"], link["user_id"]) for link in impact["links"]] == [
        ("url_link", report)
    ]
    deleted = await _delete(client, linked, impact_digest=impact["impact_digest"])
    assert deleted.status_code == 201, deleted.text
    assert deleted.json()["entry"]["kind"] == "artifact"


async def test_a_chat_attachment_stays_until_its_chat_is_deleted(api):
    env, client = api
    attachment = await env.file(conversation_id=CHAT, message_role="user")

    impact = await _impact(client, attachment)
    assert [(use["user_kind"], use["user_id"], use["title"]) for use in impact["in_use"]] == [
        ("chat", CHAT, "Trash chat")
    ]
    refused = await _delete(client, attachment)
    assert (refused.status_code, _detail(refused)["code"]) == (409, "in_use")
    agent_refused = await _tool(env, "artifact_delete", {"content_ref": attachment})
    assert agent_refused.is_error and agent_refused.metadata["error"] == "in_use"
    assert "chat 'Trash chat'" in agent_refused.output

    async with env.factory() as session:
        await session.execute(
            sa.update(Conversation)
            .where(Conversation.conversation_id == CHAT)
            .values(status="deleted")
        )
        await session.commit()
    deleted = await _delete(client, attachment)
    assert deleted.status_code == 201, deleted.text
    listed = (await client.get("/api/v1/library/trash", headers=_as(OWNER))).json()
    # A person's delete never carries the rule-only chat attachment allowance.
    assert [(e["trash_id"], e["chat_attachments_allowed"]) for e in listed["entries"]] == [
        (deleted.json()["entry"]["trash_id"], False)
    ]


async def test_delete_now_keeps_a_rules_chat_attachment_while_the_chat_exists(api):
    env, client = api
    attachment = await env.file(conversation_id=CHAT, message_role="user")
    result = await env.service.trash(rule(), "artifact", attachment, allow_chat_attachments=True)

    # The rule's choice covers its own timed purge; a person still may not remove
    # what a live chat shows.
    refused = await client.delete(
        f"/api/v1/library/trash/{result.entry.trash_id}", headers=_as(OWNER)
    )
    assert (refused.status_code, _detail(refused)["code"]) == (409, "in_use"), refused.text
    assert "chat 'Trash chat'" in _detail(refused)["message"]
    assert await env.status(attachment) == "trashed"


async def test_trash_restore_and_the_in_trash_answer(api):
    env, client = api
    report = await env.document(title="Plan", project_id=PROJECT)

    deleted = await _delete(client, report)
    assert deleted.status_code == 201, deleted.text
    entry = deleted.json()["entry"]
    assert (entry["title"], entry["actor_kind"], entry["state"]) == ("Plan", "person", "trashed")

    owner_view = await client.get(_item(report), headers=_as(OWNER))
    assert owner_view.status_code == 404
    assert _detail(owner_view)["code"] == "in_trash"
    assert _detail(owner_view)["details"] == {
        "purge_after": entry["purge_after"],
        "trash_id": entry["trash_id"],
    }
    # A project member who could read it learns the deadline but cannot restore.
    member_view = await client.get(_item(report), headers=_as(MEMBER))
    assert _detail(member_view)["code"] == "in_trash"
    assert _detail(member_view)["details"]["trash_id"] is None
    outsider = await client.get(_item(report), headers=_as(OTHER))
    assert _detail(outsider)["code"] == "not_found"

    for user, code in ((MEMBER, 404), (OWNER, 200)):
        restored = await client.post(
            f"/api/v1/library/trash/{entry['trash_id']}/restore", headers=_as(user)
        )
        assert restored.status_code == code, restored.text
    assert restored.json()["head_id"] == report
    assert (await client.get(_item(report), headers=_as(OWNER))).status_code == 200
    again = await client.post(
        f"/api/v1/library/trash/{entry['trash_id']}/restore", headers=_as(OWNER)
    )
    assert (again.status_code, _detail(again)["code"]) == (409, "entry_not_trashed")


async def test_delete_now_is_for_the_owner_only(api):
    env, client = api
    report = await env.document(project_id=PROJECT)

    assert (await client.get(f"{_item(report)}/deletion-impact", headers=_as(MEMBER))).json()[
        "detail"
    ]["code"] == "trash_forbidden"
    by_manager = await _delete(client, report, user=MANAGER)
    assert by_manager.status_code == 201, by_manager.text
    trash_id = by_manager.json()["entry"]["trash_id"]

    refused = await client.delete(f"/api/v1/library/trash/{trash_id}", headers=_as(MANAGER))
    assert (refused.status_code, _detail(refused)["code"]) == (403, "purge_forbidden")
    read_only = await client.delete(
        f"/api/v1/library/trash/{trash_id}", headers=_as(OWNER, role="viewer")
    )
    assert read_only.status_code == 403
    purged = await client.delete(f"/api/v1/library/trash/{trash_id}", headers=_as(OWNER))
    assert purged.status_code == 202, purged.text
    assert purged.json()["state"] == "purged"
    assert await env.status(report) == "deleted"
    listed = (await client.get("/api/v1/library/trash", headers=_as(OWNER))).json()
    assert listed == {"entries": [], "next_cursor": None}


async def test_a_changed_impact_is_refused(api):
    env, client = api
    image = await env.file()
    stale = (await _impact(client, image))["impact_digest"]
    await env.document(content=f"[download](/api/v1/artifacts/{image}/bytes)")

    refused = await _delete(client, image, impact_digest=stale)
    assert (refused.status_code, _detail(refused)["code"]) == (409, "impact_changed")
    assert await env.status(image) == "attached"


async def test_a_manager_deletes_a_project_document_without_bundling_own_files(api):
    env, client = api
    manager_image = await env.file(owner=MANAGER, project_id=PROJECT)
    report = await env.document(
        project_id=PROJECT, content=f"![plan](/api/v1/artifacts/{manager_image}/bytes)"
    )

    listed = await client.get(_item(report), headers=_as(MANAGER))
    assert listed.json()["can_trash"] is True
    assert (await client.get(_item(report), headers=_as(MEMBER))).json()["can_trash"] is False
    impact = await _impact(client, report, user=MANAGER)
    # One Trash entry has one owner, who alone may delete it now.
    assert impact["exclusive_dependencies"] == []
    deleted = await _delete(
        client,
        report,
        user=MANAGER,
        impact_digest=impact["impact_digest"],
        include_exclusive_dependencies=True,
    )
    assert deleted.status_code == 201, deleted.text
    assert [item["id"] for item in deleted.json()["items"]] == [report]
    assert await env.status(manager_image) == "attached"


async def test_links_to_optional_files_are_shown_before_they_break(api):
    env, client = api
    image = await env.file()
    report = await env.document(
        rich={"type": "report", "blocks": [{"type": "figure", "media": {"ref": image}}]},
    )
    notes = await env.document(title="Notes", content=f"[photo](/api/v1/artifacts/{image}/bytes)")

    impact = await _impact(client, report)
    assert [item["id"] for item in impact["exclusive_dependencies"]] == [image]
    assert impact["links"] == []
    assert [(link["user_id"], link["title"]) for link in impact["dependency_links"]] == [
        (notes, "Notes")
    ]
    deleted = await _tool(
        env,
        "artifact_delete",
        {"content_ref": report, "include_exclusive_dependencies": True},
    )
    payload = json.loads(deleted.output)
    assert sorted(payload["items"]) == sorted([report, image])
    assert [link["user_id"] for link in payload["broken_links"]] == [notes]


async def test_an_agent_learns_other_peoples_uses_only_as_a_count(api):
    env, client = api
    image = await env.file(project_id=PROJECT)
    shared = await env.document(
        title="Team page",
        owner=OTHER,
        conversation_id=OTHER_CHAT,
        project_id=PROJECT,
        content=f"![chart](/api/v1/artifacts/{image}/bytes)",
    )
    # A second revision keeps the image: two referencing rows, still one document.
    await env.document(
        title="Team page",
        owner=OTHER,
        conversation_id=OTHER_CHAT,
        project_id=PROJECT,
        content=f"![chart](/api/v1/artifacts/{image}/bytes)",
        supersedes=shared,
    )

    # The person can open the page and sees it by title (design: "documents the person
    # can open by title and link"); the agent's reads are narrower, so it gets a count.
    person = await _impact(client, image)
    assert {(use["title"], use["owner_email"]) for use in person["in_use"]} == {
        ("Team page", OTHER)
    }
    assert len(person["in_use"]) == 2 and shared in {use["user_id"] for use in person["in_use"]}
    refused = await _tool(env, "artifact_delete", {"content_ref": image})
    assert refused.metadata["error"] == "in_use"
    assert [
        (use["user_id"], use["title"], use["owner_email"]) for use in refused.metadata["in_use"]
    ] == [(None, None, OTHER)]
    assert f"Used by: 1 document of {OTHER}." in refused.metadata["message"]
    assert "Team page" not in refused.output and shared not in refused.output


# ------------------------------------------------------------------ agents


async def test_an_agent_deletes_and_restores(api):
    env, client = api
    linked = await env.file()
    report = await env.document(content=f"[file](/api/v1/artifacts/{linked}/bytes)")

    deleted = await _tool(
        env, "artifact_delete", {"content_ref": linked, "reason": "duplicate upload"}
    )
    assert not deleted.is_error, deleted.output
    payload = json.loads(deleted.output)
    assert (payload["status"], payload["kind"], payload["items"]) == (
        "trashed",
        "artifact",
        [linked],
    )
    assert [(link["ref_kind"], link["user_id"]) for link in payload["broken_links"]] == [
        ("url_link", report)
    ]
    listed = json.loads((await _tool(env, "artifact_trash_list", {})).output)
    assert [entry["trash_id"] for entry in listed["entries"]] == [payload["trash_id"]]
    assert listed["entries"][0]["actor_agent_id"] == AGENT

    restored = await _tool(env, "artifact_restore", {"content_ref": linked})
    assert not restored.is_error, restored.output
    assert json.loads(restored.output)["head_id"] == linked
    assert await env.status(linked) == "attached"


@pytest.mark.parametrize("decision", ["deny", "escalate", "approve"])
async def test_intaris_decides_an_agent_delete_before_it_runs(api, decision):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentDefinition, AgentPermissions, Permission
    from cognis.models.session import SessionModel
    from cognis.models.tool import ToolCall
    from cognis.tools.builtin.artifact_tools import ARTIFACT_DELETE_TOOL
    from cognis.tools.registry import RegisteredTool, ToolRegistry

    env, _client = api
    report = await env.document()
    guardrails = SimpleNamespace(
        evaluate=AsyncMock(
            return_value=SimpleNamespace(
                decision=decision,
                reasoning=f"Intaris said {decision}.",
                risk=None,
                path=None,
                latency_ms=0,
                call_id="eval_1",
                # A deny may also end the session; the agent loop acts on this.
                session_status="terminated" if decision == "deny" else None,
                status_reason="Repeated deletes" if decision == "deny" else None,
            )
        )
    )
    router = ToolRouter(
        guardrails=guardrails,
        non_bypassable_patterns=[],
        artifact_store=env.store,
        session_factory=env.factory,
    )
    router.configure_content_tools(_content_tools(env))
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=ARTIFACT_DELETE_TOOL))
    agent = AgentDefinition(
        agent_id=AGENT,
        owner_email=OWNER,
        name="Agent",
        tools={},
        permissions=AgentPermissions(tool_permissions={"*": Permission.ALLOW}),
    )
    session = SessionModel(
        session_id="sess_1", conversation_id=CHAT, user_email=OWNER, agent_id=AGENT
    )
    call = ToolCall(call_id="call_1", name="artifact_delete", arguments={"content_ref": report})

    result = await router.execute(call, session, agent, registry, None)

    guardrails.evaluate.assert_awaited_once()
    if decision == "approve":
        assert not result.is_error, result.output
        assert await env.status(report) == "trashed"
    else:
        evaluation = result.metadata["evaluation"]
        assert result.is_error and evaluation["decision"] == decision
        if decision == "deny":
            assert (evaluation["session_status"], evaluation["status_reason"]) == (
                "terminated",
                "Repeated deletes",
            )
        assert await env.status(report) == "delivered"


def test_agent_tool_classification() -> None:
    from cognis.models.tool import ToolCapability
    from cognis.tools.builtin.artifact_tools import (
        ARTIFACT_DELETE_TOOL,
        ARTIFACT_RESTORE_TOOL,
        ARTIFACT_STORAGE_SUMMARY_TOOL,
        ARTIFACT_TRASH_LIST_TOOL,
    )

    # Intaris evaluates every delete and restore (decision Q12: delete is destructive).
    assert ARTIFACT_DELETE_TOOL.non_bypassable and ARTIFACT_RESTORE_TOOL.non_bypassable
    assert ToolCapability.DESTRUCTIVE in ARTIFACT_DELETE_TOOL.capabilities
    assert ToolCapability.DESTRUCTIVE not in ARTIFACT_RESTORE_TOOL.capabilities
    assert ARTIFACT_TRASH_LIST_TOOL.read_only and ARTIFACT_STORAGE_SUMMARY_TOOL.read_only


async def test_an_agent_bundles_only_files_it_may_change(api):
    env, _client = api
    own = await env.file()
    foreign = await env.file(owner_agent_id=OTHER_AGENT)
    report = await env.document(
        content=(f"![a](/api/v1/artifacts/{own}/bytes) ![b](/api/v1/artifacts/{foreign}/bytes)")
    )
    # Targeted directly, the other agent's file is refused...
    direct = await _tool(env, "artifact_delete", {"content_ref": foreign})
    assert direct.is_error and direct.metadata["error"] == "trash_forbidden"

    # ...so it does not ride along with a document either.
    deleted = await _tool(
        env, "artifact_delete", {"content_ref": report, "include_exclusive_dependencies": True}
    )
    assert not deleted.is_error, deleted.output
    assert sorted(json.loads(deleted.output)["items"]) == sorted([report, own])
    assert await env.status(foreign) == "attached"


async def test_an_agent_lists_and_restores_only_what_it_may_change(api):
    env, client = api
    own = await env.file()
    own_trash = (await _delete(client, own)).json()["entry"]["trash_id"]
    # A mixed bundle: the agent's document with a file only another agent may change.
    foreign = await env.file(owner_agent_id=OTHER_AGENT)
    report = await env.document(content=f"![x](/api/v1/artifacts/{foreign}/bytes)")
    impact = await _impact(client, report)
    deleted = await _delete(
        client,
        report,
        impact_digest=impact["impact_digest"],
        include_exclusive_dependencies=True,
    )
    assert deleted.status_code == 201, deleted.text
    assert sorted(item["id"] for item in deleted.json()["items"]) == sorted([report, foreign])
    trash_id = deleted.json()["entry"]["trash_id"]
    # The hidden entry is the newest one.
    async with env.factory() as session:
        await session.execute(
            sa.update(ContentTrashRow)
            .where(ContentTrashRow.trash_id == own_trash)
            .values(trashed_at=datetime(2026, 1, 1, tzinfo=UTC))
        )
        await session.commit()

    # It neither appears nor bounds a page: the next visible entry fills it.
    listed = json.loads((await _tool(env, "artifact_trash_list", {"limit": 1})).output)
    assert ([entry["trash_id"] for entry in listed["entries"]], listed["next_cursor"]) == (
        [own_trash],
        None,
    )
    refused = await _tool(env, "artifact_restore", {"trash_id": trash_id})
    assert refused.is_error and refused.metadata["error"] == "not_found"
    assert await env.status(foreign) == "trashed"
    # The person still sees and restores it.
    restored = await client.post(f"/api/v1/library/trash/{trash_id}/restore", headers=_as(OWNER))
    assert restored.status_code == 200, restored.text


async def test_agent_tools_validate_and_deny_honestly(api):
    env, client = api
    report = await env.document()

    invalid = await _tool(env, "artifact_delete", {"content_ref": report, "scope": "all"})
    assert invalid.is_error and invalid.metadata == {"code": "invalid_tool_arguments"}
    both = await _tool(env, "artifact_restore", {"trash_id": "trash_x", "content_ref": report})
    assert both.is_error and both.output == "Give exactly one of trash_id or content_ref."
    stranger = await _tool(
        env,
        "artifact_delete",
        {"content_ref": report},
        user=OTHER,
        agent=OTHER_AGENT,
        chat=OTHER_CHAT,
    )
    assert stranger.is_error and stranger.metadata["error"] == "not_found"
    not_trashed = await _tool(env, "artifact_restore", {"content_ref": report})
    assert not_trashed.metadata["error"] == "not_found"
    assert not_trashed.metadata["message"] == f"{report} is not in Trash."
    assert await env.status(report) == "delivered"


async def test_agent_storage_summary_stays_within_the_persons_scopes(api):
    env, client = api
    await env.document(title="Plan")

    summary = await _tool(env, "artifact_storage_summary", {})
    assert not summary.is_error, summary.output
    assert json.loads(summary.output)["scope"] == "mine"
    biggest = json.loads(
        (await _tool(env, "artifact_storage_summary", {"section": "lineages"})).output
    )
    assert [item["title"] for item in biggest["items"]] == ["Plan"]
    instance = await _tool(env, "artifact_storage_summary", {"scope": "instance"})
    assert instance.is_error
