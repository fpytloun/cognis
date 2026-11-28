"""Ongoing-work controls: owner-checked stop actions through each kind's lifecycle owner."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from cognis.api.app import create_app
from cognis.core.background_work_control import (
    BackgroundWorkActionRequest,
    BackgroundWorkActionResult,
    BackgroundWorkControl,
)
from cognis.core.conversation_goal import ConversationGoal, GoalEvaluationRecord
from cognis.models.tool import ExecutorCapabilities
from cognis.providers.executor.websocket import ExecutorRPCError
from cognis.store.queries import (
    create_agent,
    create_conversation,
    create_managed_conversation_link,
    create_session,
    create_task,
    create_user,
    get_conversation,
    get_managed_conversation_link,
    get_session_row,
    get_task,
    update_conversation_context_data,
)

OWNER = "user@example.com"
OTHER = "other@example.com"


def _client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")
    return TestClient(create_app())


def _headers(app: Any, email: str = OWNER, role: str = "user") -> dict[str, str]:
    token = app.state.auth_provider.sign_access_token(email, email.split("@")[0].title(), role)
    return {"Authorization": f"Bearer {token}"}


def _path(conversation_id: str, kind: str, work_id: str, action: str = "stop") -> str:
    return f"/api/v1/conversations/{conversation_id}/background-work/{kind}/{work_id}/{action}"


async def _seed_conversation(app: Any, *, context_type: str = "web") -> str:
    async with app.state.session_factory() as db:
        for email in (OWNER, OTHER):
            await create_user(
                db,
                email=email,
                name=email.split("@")[0].title(),
                password_hash=app.state.password_hasher.hash("password123"),
                role="user",
            )
        await create_agent(
            db, agent_id="agent-chat", owner_email=OWNER, name="Agent", status="active"
        )
        conversation = await create_conversation(
            db, user_email=OWNER, agent_id="agent-chat", context_type=context_type
        )
        conversation.active_executor_id = "exec-a"
        await db.commit()
        return conversation.conversation_id


def test_task_stop_cancels_owned_task_and_rejects_others(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def seed() -> tuple[str, str]:
            conversation_id = await _seed_conversation(app)
            async with app.state.session_factory() as db:
                task = await create_task(
                    db,
                    created_by=OWNER,
                    agent_id="agent-chat",
                    title="Nightly build",
                    status="ready",
                    source_type="chat",
                    source_ref=conversation_id,
                    source_session_id="sess-controller",
                )
                await db.commit()
                return conversation_id, task.task_id

        conversation_id, task_id = client.portal.call(seed)
        path = _path(conversation_id, "task", task_id)

        # Another user, even an admin, cannot stop the owner's task.
        denied = client.post(path, headers=_headers(app, OTHER, role="admin"))
        assert denied.status_code == 404

        response = client.post(path, headers=_headers(app))
        assert response.status_code == 200, response.text
        assert response.json() == {
            "kind": "task",
            "work_id": task_id,
            "action": "stop",
            "status": "cancelled",
        }

        async def task_status() -> str:
            async with app.state.session_factory() as db:
                return str((await get_task(db, task_id)).status)

        assert client.portal.call(task_status) == "cancelled"
        again = client.post(path, headers=_headers(app))
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "not_running"


def test_unknown_kind_and_unsupported_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        conversation_id = client.portal.call(_seed_conversation, app)

        unknown_kind = client.post(_path(conversation_id, "nebula", "x"), headers=_headers(app))
        assert unknown_kind.status_code == 404
        # A goal's work ID must be its conversation ID.
        assert (
            client.post(_path(conversation_id, "goal", "x"), headers=_headers(app)).status_code
            == 404
        )
        unsupported = client.post(
            _path(conversation_id, "task", "x", action="run_now"), headers=_headers(app)
        )
        assert unsupported.status_code == 409
        assert unsupported.json()["error"]["code"] == "action_not_supported"
        missing_task = client.post(_path(conversation_id, "task", "missing"), headers=_headers(app))
        assert missing_task.status_code == 404


def test_delegated_session_has_no_drawer_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def seed() -> tuple[str, str]:
            conversation_id = await _seed_conversation(app)
            async with app.state.session_factory() as db:
                parent = await create_session(
                    db, conversation_id=conversation_id, user_email=OWNER, agent_id="agent-chat"
                )
                child = await create_session(
                    db,
                    conversation_id=conversation_id,
                    user_email=OWNER,
                    agent_id="agent-chat",
                    parent_session_id=parent.session_id,
                    delegation_mode="sync",
                    delegation_task="Review the diff",
                )
                await db.commit()
                return conversation_id, child.session_id

        conversation_id, child_id = client.portal.call(seed)
        response = client.post(
            _path(conversation_id, "delegated_session", child_id), headers=_headers(app)
        )
        assert response.status_code == 404

        async def child_row() -> Any:
            async with app.state.session_factory() as db:
                return await get_session_row(db, child_id)

        assert client.portal.call(child_row).status == "active"


def test_managed_conversation_stop_interrupts_running_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def seed() -> tuple[str, str, str]:
            conversation_id = await _seed_conversation(app)
            async with app.state.session_factory() as db:
                target = await create_conversation(
                    db, user_email=OWNER, agent_id="agent-chat", context_type="agent_work"
                )
                link = await create_managed_conversation_link(
                    db,
                    user_email=OWNER,
                    controller_agent_id="agent-chat",
                    controller_conversation_id=conversation_id,
                    controller_session_id="sess-controller",
                    target_agent_id="agent-chat",
                    target_conversation_id=target.conversation_id,
                    target_session_id="sess-target",
                    title="Review",
                    turn_state="running",
                    active_turn_id="turn-1",
                )
                await db.commit()
                return conversation_id, target.conversation_id, link.link_id

        conversation_id, target_id, link_id = client.portal.call(seed)
        scheduler = app.state.turn_scheduler
        running: dict[str, dict[str, Any]] = {target_id: {"turn_id": "turn-1"}}

        async def running_states(ids: list[str], **_: Any) -> dict[str, dict[str, Any]]:
            return {i: running[i] for i in ids if i in running}

        cancel = AsyncMock(return_value=True)
        monkeypatch.setattr(scheduler, "durable_running_turn_states", running_states)
        monkeypatch.setattr(scheduler, "cancel_active_turn", cancel)
        stop_conversation = AsyncMock(return_value=True)
        monkeypatch.setattr(app.state.command_dispatcher, "stop_conversation", stop_conversation)
        path = _path(conversation_id, "managed_conversation", link_id)

        async def link_row() -> Any:
            async with app.state.session_factory() as db:
                return await get_managed_conversation_link(db, link_id, user_email=OWNER)

        def assert_untouched() -> None:
            link = client.portal.call(link_row)
            assert link.turn_state == "running"
            assert link.active_turn_id == "turn-1"
            assert link.notify_on_completion is False
            assert not (link.control_metadata or {}).get("cancelled_by_user")

        assert client.post(path, headers=_headers(app, OTHER)).status_code == 404
        cancel.assert_not_awaited()

        # The scheduler runs a different turn than the link tracks: a stale stop.
        running[target_id] = {"turn_id": "turn-2"}
        stale = client.post(path, headers=_headers(app))
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "not_running"
        cancel.assert_not_awaited()
        assert_untouched()

        # The turn finished between the read and the cancel: nothing changes.
        running[target_id] = {"turn_id": "turn-1"}
        cancel.return_value = False
        missed = client.post(path, headers=_headers(app))
        assert missed.status_code == 409
        assert missed.json()["error"]["code"] == "not_running"
        assert_untouched()

        cancel.reset_mock()
        cancel.return_value = True
        response = client.post(path, headers=_headers(app))
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "interrupted"
        # Only that turn is cancelled; the conversation-wide stop (which clears
        # the target's queue) is never used.
        cancel.assert_awaited_once_with(target_id, turn_id="turn-1")
        stop_conversation.assert_not_awaited()
        link = client.portal.call(link_row)
        # The supervising conversation is told the user stopped the turn.
        assert link.notify_on_completion is True
        assert link.control_metadata["cancelled_by_user"] is True
        assert link.control_metadata["cancel_source"] == "ongoing_work"
        assert link.active_turn_id == "turn-1"


def test_background_command_stop_goes_through_executor_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        conversation_id = client.portal.call(_seed_conversation, app)
        shell = {
            "shell_id": "shell-dev",
            "conversation_id": conversation_id,
            "user_email": OWNER,
            "incarnation": "inc-1",
            "status": "running",
            "done": False,
        }
        connection = SimpleNamespace(
            background_shell_status=AsyncMock(return_value={"shells": [shell]}),
            background_shell_stop=AsyncMock(return_value={"stopped": True}),
        )
        executor = app.state.providers.executor
        current = SimpleNamespace(
            executor_id="exec-a", capabilities=ExecutorCapabilities(background_shell_stop=True)
        )
        monkeypatch.setattr(executor, "list_active", AsyncMock(return_value=[current]))
        monkeypatch.setattr(executor, "get_executor", AsyncMock(return_value=connection))
        path = _path(conversation_id, "background_command", "shell-dev")

        assert client.post(path, headers=_headers(app, OTHER, role="admin")).status_code == 404
        connection.background_shell_stop.assert_not_awaited()

        response = client.post(path, headers=_headers(app))
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "killed"
        connection.background_shell_stop.assert_awaited_once_with(
            shell_id="shell-dev", conversation_id=conversation_id, incarnation="inc-1"
        )

        connection.background_shell_status.return_value = {
            "shells": [{**shell, "user_email": OTHER}]
        }
        assert client.post(path, headers=_headers(app)).status_code == 404
        connection.background_shell_status.return_value = {
            "shells": [{**shell, "done": True, "status": "completed"}]
        }
        finished = client.post(path, headers=_headers(app))
        assert finished.status_code == 409
        assert finished.json()["error"]["code"] == "not_running"
        monkeypatch.setattr(executor, "list_active", AsyncMock(return_value=[]))
        assert client.post(path, headers=_headers(app)).status_code == 503


def test_background_command_stop_on_outdated_executor_explains_the_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        conversation_id = client.portal.call(_seed_conversation, app)
        shell = {
            "shell_id": "shell-dev",
            "conversation_id": conversation_id,
            "user_email": OWNER,
            "incarnation": "inc-1",
            "done": False,
        }
        connection = SimpleNamespace(
            background_shell_status=AsyncMock(return_value={"shells": [shell]}),
            background_shell_stop=AsyncMock(
                side_effect=ExecutorRPCError(-32601, "Method not found: shell.background_stop")
            ),
        )
        executor = app.state.providers.executor
        monkeypatch.setattr(executor, "get_executor", AsyncMock(return_value=connection))
        path = _path(conversation_id, "background_command", "shell-dev")

        # An executor that did not advertise the stop protocol is never asked.
        legacy = SimpleNamespace(executor_id="exec-a", capabilities=ExecutorCapabilities())
        monkeypatch.setattr(executor, "list_active", AsyncMock(return_value=[legacy]))
        response = client.post(path, headers=_headers(app))
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "executor_outdated"
        assert (
            response.json()["error"]["message"] == "This executor needs an update to stop commands"
        )
        connection.background_shell_stop.assert_not_awaited()

        # A stale advertisement still ends in the same explanation, not a server error.
        stale = SimpleNamespace(
            executor_id="exec-a", capabilities=ExecutorCapabilities(background_shell_stop=True)
        )
        monkeypatch.setattr(executor, "list_active", AsyncMock(return_value=[stale]))
        response = client.post(path, headers=_headers(app))
        assert response.status_code == 409
        assert (
            response.json()["error"]["message"] == "This executor needs an update to stop commands"
        )


def test_a_kind_can_be_registered_only_once() -> None:
    class Handler:
        actions = frozenset({"stop"})

        async def perform(self, request: BackgroundWorkActionRequest) -> BackgroundWorkActionResult:
            return BackgroundWorkActionResult(status="stopped")

    control = BackgroundWorkControl(session_factory=lambda: None, handlers={})
    control.register("loop", Handler())
    with pytest.raises(ValueError):
        control.register("loop", Handler())


def test_goals_are_listed_and_stop_clears_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        created = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
        expires = datetime.now(UTC) + timedelta(days=3)

        async def seed() -> tuple[str, str, str]:
            active_id = await _seed_conversation(app)
            async with app.state.session_factory() as db:
                ids = [active_id]
                for _ in range(2):
                    conversation = await create_conversation(
                        db, user_email=OWNER, agent_id="agent-chat", context_type="web"
                    )
                    ids.append(conversation.conversation_id)
                goals = {
                    ids[0]: ConversationGoal(
                        condition="all tests pass",
                        max_turns=20,
                        turns=3,
                        created_at=created,
                        expires_at=expires,
                        last_evaluation=GoalEvaluationRecord(
                            decision="revise", reason="two tests fail", at=created
                        ),
                    ),
                    ids[1]: ConversationGoal(
                        condition="release notes written",
                        max_turns=5,
                        turns=1,
                        status="paused",
                        created_at=created,
                        expires_at=expires,
                    ),
                    # A met goal is no longer ongoing work.
                    ids[2]: ConversationGoal(
                        condition="done",
                        max_turns=5,
                        turns=1,
                        status="met",
                        created_at=created,
                        expires_at=expires,
                    ),
                }
                for conversation_id, goal in goals.items():
                    await update_conversation_context_data(
                        db,
                        conversation_id,
                        context_data={"goal": goal.model_dump(mode="json")},
                    )
                await db.commit()
                return ids[0], ids[1], ids[2]

        active_id, paused_id, met_id = client.portal.call(seed)

        def goal_items() -> dict[str, dict[str, Any]]:
            response = client.get("/api/v1/conversations/background-work", headers=_headers(app))
            assert response.status_code == 200, response.text
            return {
                item["work_id"]: item
                for item in response.json()["background_work"]["items"]
                if item["kind"] == "goal"
            }

        items = goal_items()
        assert set(items) == {active_id, paused_id}
        active = items[active_id]
        assert (active["title"], active["status"], active["actions"]) == (
            "all tests pass",
            "active",
            ["stop"],
        )
        assert active["subtitle"] == "turn 3/20 · two tests fail"
        assert active["controller_conversation_id"] == active_id
        assert datetime.fromisoformat(active["expires_at"]) == expires
        assert (items[paused_id]["status"], items[paused_id]["actions"]) == ("paused", ["stop"])

        path = _path(paused_id, "goal", paused_id)
        assert client.post(path, headers=_headers(app, OTHER, role="admin")).status_code == 404
        # The work ID must be the conversation the request is for.
        assert (
            client.post(_path(paused_id, "goal", active_id), headers=_headers(app)).status_code
            == 404
        )

        response = client.post(path, headers=_headers(app))
        assert response.status_code == 200, response.text
        assert response.json() == {
            "kind": "goal",
            "work_id": paused_id,
            "action": "stop",
            "status": "cleared",
        }
        assert set(goal_items()) == {active_id}
        assert client.post(path, headers=_headers(app)).status_code == 404

        # A goal that left the open states after the drawer rendered is kept.
        stale = client.post(_path(met_id, "goal", met_id), headers=_headers(app))
        assert stale.status_code == 404

        async def met_status() -> str | None:
            async with app.state.session_factory() as db:
                row = await get_conversation(db, met_id)
                return (row.context_data.get("goal") or {}).get("status")

        assert client.portal.call(met_status) == "met"


def test_projection_offers_stop_only_for_running_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import cognis.api.routes.conversations as conversations_routes

    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def seed() -> tuple[str, str]:
            conversation_id = await _seed_conversation(app)
            async with app.state.session_factory() as db:
                task = await create_task(
                    db,
                    created_by=OWNER,
                    agent_id="agent-chat",
                    title="Nightly build",
                    status="running",
                    source_type="chat",
                    source_ref=conversation_id,
                    source_session_id="sess-controller",
                )
                await db.commit()
                return conversation_id, task.task_id

        conversation_id, task_id = client.portal.call(seed)

        async def shells(request: object, *, user_email: str, **_: Any) -> list[dict[str, Any]]:
            return [
                {
                    "shell_id": shell_id,
                    "executor_id": "exec-a",
                    "user_email": user_email,
                    "conversation_id": conversation_id,
                    "status": status,
                    "created_at": 1_750_000_000.0,
                }
                for shell_id, status in (("shell-run", "running"), ("shell-done", "completed"))
            ]

        monkeypatch.setattr(conversations_routes, "_active_background_shells", shells)
        response = client.get("/api/v1/conversations/background-work", headers=_headers(app))
        assert response.status_code == 200, response.text
        actions = {
            item["work_id"]: item["actions"] for item in response.json()["background_work"]["items"]
        }
        assert actions == {task_id: ["stop"], "shell-run": ["stop"], "shell-done": []}
