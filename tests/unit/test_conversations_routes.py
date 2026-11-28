from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, call

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import cognis.api.routes.conversations as conversations_routes
from cognis.api.app import create_app
from cognis.api.routes.conversations import (
    _CHAT_LAST_OPENED_GLOBAL_STATE_KEY,
    _remember_chat_last_opened,
)
from cognis.store.models import DirectTurnRequestRow, Task
from cognis.store.queries import (
    create_agent,
    create_conversation,
    create_deliverable,
    create_managed_conversation_link,
    create_project,
    create_session,
    create_user,
    get_conversation,
    get_user_ui_state_value,
    update_conversation_active_session,
    update_managed_conversation_link,
)


def _create_test_client(monkeypatch: object, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))  # type: ignore[attr-defined]
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")  # type: ignore[attr-defined]
    return TestClient(create_app())


def _auth_headers(app: object, *, email: str, role: str = "user") -> dict[str, str]:
    token = app.state.auth_provider.sign_access_token(email, email.split("@")[0].title(), role)  # type: ignore[attr-defined]
    return {"Authorization": f"Bearer {token}"}


async def _seed_user_and_agent(app: object, *, email: str = "user@example.com") -> None:
    async with app.state.session_factory() as session:  # type: ignore[attr-defined]
        await create_user(
            session,
            email=email,
            name=email.split("@")[0].title(),
            password_hash=app.state.password_hasher.hash("password123"),  # type: ignore[attr-defined]
            role="user",
        )
        await create_agent(
            session,
            agent_id="agent-chat",
            owner_email=email,
            name="Agent",
            status="active",
        )
        await session.commit()


def _assert_sidebar_upsert_call(
    send_sidebar_update: AsyncMock,
    conversation_id: str,
) -> None:
    send_sidebar_update.assert_awaited()
    args = send_sidebar_update.await_args.args
    kwargs = send_sidebar_update.await_args.kwargs
    assert args == (
        conversation_id,
        {"type": "sidebar_conversation_upsert", "conversation_id": conversation_id},
    )
    assert kwargs == {"include_subscribers": True}


@pytest.mark.parametrize("recipient_kind", ["owned", "missing", "foreign"])
def test_handoff_link_requires_created_recipient_and_source_session(
    monkeypatch: Any,
    tmp_path: Path,
    recipient_kind: str,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def seed() -> tuple[str, str, str]:
            await _seed_user_and_agent(app)
            async with app.state.session_factory() as db:
                await create_user(
                    db,
                    email="other@example.com",
                    name="Other",
                    password_hash=app.state.password_hasher.hash("testpass123"),
                    role="user",
                )
                source = await create_conversation(
                    db,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                )
                recipient = await create_conversation(
                    db,
                    user_email="other@example.com"
                    if recipient_kind == "foreign"
                    else "user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                )
                session = await create_session(
                    db,
                    conversation_id=source.conversation_id,
                    agent_id="agent-chat",
                    session_id="sess-source-handoff",
                    user_email="user@example.com",
                )
                await db.commit()
                return source.conversation_id, recipient.conversation_id, session.session_id

        source_id, recipient_id, session_id = client.portal.call(seed)
        link = AsyncMock()
        app.state.handoff_service = SimpleNamespace(link_recipient=link)
        payload = {
            "source_session_id": session_id,
            "source_event_seq": 8,
            "recipient_conversation_id": recipient_id
            if recipient_kind != "missing"
            else "missing-recipient",
        }
        response = client.post(
            f"/api/v1/conversations/{source_id}/handoff-links",
            json=payload,
            headers=_auth_headers(app, email="user@example.com"),
        )
        if recipient_kind == "owned":
            assert response.status_code == 200, response.text
            assert response.json() == {"ok": True}
            assert link.call_args.args[0].conversation_id == source_id
            assert link.call_args.args[1].session_id == session_id
            assert link.call_args.kwargs == {
                "event_seq": 8,
                "recipient_id": recipient_id,
                "agent_owner_email": "user@example.com",
            }
        else:
            assert response.status_code in {403, 404}
            link.assert_not_awaited()
        link.reset_mock()
        denied = client.post(
            f"/api/v1/conversations/{source_id}/handoff-links",
            json=payload,
            headers=_auth_headers(app, email="other@example.com"),
        )
        assert denied.status_code in {403, 404}
        link.assert_not_awaited()


def test_active_background_shells_filters_by_owner() -> None:
    matching = {
        "shell_id": "shell_owned",
        "user_email": "user@example.com",
        "conversation_id": "conv_owned",
    }
    other = {
        "shell_id": "shell_other",
        "user_email": "other@example.com",
        "conversation_id": "conv_other",
    }
    connection = SimpleNamespace(
        background_shell_status=AsyncMock(
            return_value={
                "shells": [
                    matching,
                    {**matching, "executor_id": "spoofed"},
                    other,
                ]
            }
        )
    )
    executor = SimpleNamespace(
        list_active=AsyncMock(
            return_value=[
                SimpleNamespace(executor_id="exec-a"),
                SimpleNamespace(executor_id="exec-a"),
            ]
        ),
        get_executor=AsyncMock(return_value=connection),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(providers=SimpleNamespace(executor=executor)))
    )

    result = asyncio.run(
        conversations_routes._active_background_shells(
            cast(Any, request),
            user_email="user@example.com",
        )
    )

    assert result == [{**matching, "executor_id": "exec-a"}]
    connection.background_shell_status.assert_awaited_once_with(include_completed=False)


def test_sidebar_completes_with_snapshot_revision_during_continuous_churn(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def seed() -> str:
            await _seed_user_and_agent(app)
            async with app.state.session_factory() as session:
                row = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Title 0",
                )
                await session.commit()
                return row.conversation_id

        conversation_id = client.portal.call(seed)
        original = conversations_routes._conversation_page_projection
        written_revisions: list[int] = []

        async def churn(request: Any, **kwargs: Any) -> Any:
            assert kwargs["session"] is not None
            async with app.state.session_factory() as writer:
                row = await get_conversation(writer, conversation_id)
                row.title = f"Title {len(written_revisions) + 1}"
                await writer.commit()
                written_revisions.append(
                    await conversations_routes.read_live_work_revision(writer, "user@example.com")
                )
            return await original(request, **kwargs)

        monkeypatch.setattr(conversations_routes, "_conversation_page_projection", churn)
        monkeypatch.setattr(
            conversations_routes, "_active_background_shells", AsyncMock(return_value=[])
        )
        for index in range(3):
            response = client.get(
                "/api/v1/conversations/sidebar",
                headers=_auth_headers(app, email="user@example.com"),
            )
            assert response.status_code == 200
            body = response.json()
            assert body["conversations"]["items"][0]["title"] == f"Title {index}"
            assert int(body["sidebar_revision"]) < written_revisions[-1]
        assert len(written_revisions) == 3  # One assembly, never a churn retry.
        monkeypatch.setattr(
            conversations_routes,
            "_active_background_shells",
            AsyncMock(side_effect=TimeoutError("executor unavailable")),
        )
        response = client.get(
            "/api/v1/conversations/sidebar",
            headers=_auth_headers(app, email="user@example.com"),
        )
        assert response.status_code == 200
        assert response.json()["background_work_changed"] is False
        monkeypatch.setattr(conversations_routes, "_conversation_page_projection", original)
        response = client.get(
            "/api/v1/conversations/waiting",
            headers=_auth_headers(app, email="user@example.com"),
        )
        assert response.status_code == 200
        assert response.json()["activity_complete"] is False


@pytest.mark.parametrize("failure", ["offline", "timeout", "malformed"])
def test_waiting_refreshes_unread_data_when_executor_activity_is_unavailable(
    monkeypatch: Any,
    tmp_path: Path,
    failure: str,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def seed() -> str:
            await _seed_user_and_agent(app)
            async with app.state.session_factory() as session:
                row = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Fresh unread topic",
                )
                row.last_message_at = datetime.now(UTC)
                row.last_read_at = row.last_message_at - timedelta(minutes=1)
                await session.commit()
                return row.conversation_id

        conversation_id = client.portal.call(seed)
        list_active = AsyncMock(return_value=[SimpleNamespace(executor_id="exec-a")])
        if failure == "offline":
            list_active.side_effect = ConnectionError("executor registry unavailable")
        if failure == "timeout":
            status = AsyncMock(side_effect=TimeoutError("executor timeout"))
        else:
            status = AsyncMock(return_value={})
        monkeypatch.setattr(app.state.providers.executor, "list_active", list_active)
        monkeypatch.setattr(
            app.state.providers.executor,
            "get_executor",
            AsyncMock(return_value=SimpleNamespace(background_shell_status=status)),
        )
        headers = _auth_headers(app, email="user@example.com")
        response = client.get("/api/v1/conversations/waiting", headers=headers)
        assert response.status_code == 200
        assert response.json()["activity_complete"] is False
        assert [item["conversation_id"] for item in response.json()["conversations"]["items"]] == [
            conversation_id
        ]

        async def mark_read() -> None:
            async with app.state.session_factory() as session:
                row = await get_conversation(session, conversation_id)
                row.last_read_at = datetime.now(UTC)
                await session.commit()

        client.portal.call(mark_read)
        response = client.get("/api/v1/conversations/waiting", headers=headers)
        assert response.status_code == 200
        assert response.json()["conversations"]["items"] == []
        list_active.side_effect = None
        status.side_effect = None
        status.return_value = {"shells": []}
        response = client.get("/api/v1/conversations/waiting", headers=headers)
        assert response.status_code == 200
        assert response.json()["activity_complete"] is True


def test_background_command_details_are_owner_conversation_and_executor_scoped(
    monkeypatch: Any, tmp_path: Path
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def seed_owner() -> str:
            await _seed_user_and_agent(app)
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="other@example.com",
                    name="Other",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                row = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Command owner",
                )
                row.active_executor_id = "exec-a"
                await session.commit()
                return row.conversation_id

        conversation_id = client.portal.call(seed_owner)
        shell = {
            "shell_id": "shell-preview",
            "conversation_id": conversation_id,
            "user_email": "user@example.com",
            "command": "npm run dev",
            "status": "completed",
            "output_tail": "Ready",
            "exit_code": 0,
        }
        connection = SimpleNamespace(
            background_shell_status=AsyncMock(return_value={"shells": [shell]})
        )
        monkeypatch.setattr(
            app.state.providers.executor,
            "list_active",
            AsyncMock(return_value=[SimpleNamespace(executor_id="exec-a")]),
        )
        monkeypatch.setattr(
            app.state.providers.executor, "get_executor", AsyncMock(return_value=connection)
        )
        path = f"/api/v1/conversations/{conversation_id}/background-commands/shell-preview"
        headers = _auth_headers(app, email="user@example.com")
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        assert response.json()["command"] == "npm run dev"
        assert response.json()["output_tail"] == "Ready"
        assert "user_email" not in response.json()
        connection.background_shell_status.assert_awaited_once_with(include_completed=True)
        assert (
            client.get(
                path, headers=_auth_headers(app, email="other@example.com", role="admin")
            ).status_code
            == 403
        )
        for field, value in [
            ("user_email", "other@example.com"),
            ("conversation_id", "another-conversation"),
            ("shell_id", "another-shell"),
        ]:
            connection.background_shell_status.return_value = {"shells": [{**shell, field: value}]}
            assert client.get(path, headers=headers).status_code == 404
        app.state.providers.executor.list_active.return_value = [
            SimpleNamespace(executor_id="exec-b")
        ]
        connection.background_shell_status.return_value = {"shells": [shell]}
        assert client.get(path, headers=headers).status_code == 404


@pytest.mark.parametrize("path", ["/sidebar", "/background-work"])
def test_sidebar_projects_active_background_command(
    monkeypatch: object,
    tmp_path: Path,
    path: str,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> tuple[str, str]:
            await _seed_user_and_agent(app)
            async with app.state.session_factory() as session:
                conversation = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Controller",
                )
                conversation.active_executor_id = "exec-a"
                await create_user(
                    session,
                    email="other@example.com",
                    name="Other",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                other_conversation = await create_conversation(
                    session,
                    user_email="other@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Other controller",
                )
                await session.commit()
                return conversation.conversation_id, other_conversation.conversation_id

        conversation_id, other_conversation_id = client.portal.call(_seed)

        async def _background_shells(
            request: object, *, user_email: str, require_complete: bool = False
        ):
            assert user_email == "user@example.com"
            return [
                {
                    "shell_id": "shell_active",
                    "executor_id": "exec-a",
                    "user_email": user_email,
                    "conversation_id": conversation_id,
                    "session_id": "sess_parent",
                    "agent_id": "agent-chat",
                    "description": "Run integration tests",
                    "status": "running",
                    "created_at": 1_750_000_000.0,
                    "last_activity_at": 1_750_000_005.0,
                },
                {
                    "shell_id": "shell_spoofed",
                    "executor_id": "exec-a",
                    "user_email": user_email,
                    "conversation_id": other_conversation_id,
                    "agent_id": "agent-chat",
                    "description": "Spoofed command",
                    "status": "running",
                    "created_at": float("nan"),
                },
            ]

        monkeypatch.setattr(  # type: ignore[attr-defined]
            conversations_routes,
            "_active_background_shells",
            _background_shells,
        )
        if path == "/background-work":
            for name in (
                "list_conversations",
                "list_conversation_context_types",
                "_agent_direct_chat_projection",
            ):
                monkeypatch.setattr(  # type: ignore[attr-defined]
                    conversations_routes,
                    name,
                    AsyncMock(side_effect=AssertionError(f"background-only read invoked {name}")),
                )
            assert client.get("/api/v1/conversations/background-work").status_code == 401
        response = client.get(
            f"/api/v1/conversations{path}",
            headers=_auth_headers(app, email="user@example.com"),
        )

        assert response.status_code == 200
        background_work = response.json()["background_work"]
        assert background_work["active_count"] == 1
        item = background_work["items"][0]
        assert item["kind"] == "background_command"
        assert item["work_id"] == "shell_active"
        assert item["controller_conversation_id"] == conversation_id
        assert item["controller_session_id"] == "sess_parent"
        assert item["executor_id"] == "exec-a"
        assert item["title"] == "Run integration tests"
        assert item["agent_id"] == "agent-chat"
        assert item["status"] == "running"
        assert conversations_routes._background_shell_timestamp(float("nan")) is None
        assert conversations_routes._background_shell_timestamp(float("inf")) is None
        if path == "/background-work":
            assert response.json()["background_work_changed"] is True
            assert response.json()["agent_direct_chats"] == []
            homes = AsyncMock(return_value=[])
            monkeypatch.setattr(conversations_routes, "_agent_direct_chat_projection", homes)  # type: ignore[attr-defined]
            result = client.get(
                "/api/v1/conversations/background-work?include_agent_direct=true",
                headers=_auth_headers(app, email="user@example.com", role="admin"),
            )
            assert result.status_code == 200
            assert homes.await_args.kwargs["user_email"] == "user@example.com"
            monkeypatch.setattr(  # type: ignore[attr-defined]
                conversations_routes,
                "_active_background_shells",
                AsyncMock(side_effect=RuntimeError("executor unavailable")),
            )
            partial = client.get(
                "/api/v1/conversations/background-work",
                headers=_auth_headers(app, email="user@example.com"),
            )
            assert partial.status_code == 200
            assert partial.json()["background_work_changed"] is False


def test_mark_read_always_emits_authoritative_acknowledgement(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        send_to_user = AsyncMock()
        app.state.ws_manager = SimpleNamespace(send_to_user=send_to_user)

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="user@example.com",
                    name="User",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="agent-chat",
                    owner_email="user@example.com",
                    name="Agent",
                    status="active",
                )
                conversation = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Unread conversation",
                )
                last_message_at = datetime.now(UTC)
                conversation.last_message_at = last_message_at
                conversation.last_read_at = last_message_at - timedelta(minutes=1)
                await session.commit()
                return conversation.conversation_id

        conversation_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        response = client.post(f"/api/v1/conversations/{conversation_id}/read", headers=headers)

        assert response.status_code == 200
        assert response.json() == {"ok": True}
        send_to_user.assert_awaited_once()
        user_email, payload = send_to_user.await_args.args  # type: ignore[union-attr]
        assert user_email == "user@example.com"
        assert payload["type"] == "conversation_updated"
        assert payload["conversation_id"] == conversation_id
        assert payload["has_unread"] is False
        assert isinstance(payload["last_read_at"], str)
        assert isinstance(payload["last_message_at"], str)

        async def _last_read_at() -> datetime | None:
            async with app.state.session_factory() as session:
                conversation = await get_conversation(session, conversation_id)
                return conversation.last_read_at if conversation else None

        stored_last_read_at = client.portal.call(_last_read_at)
        assert stored_last_read_at is not None
        assert (
            datetime.fromisoformat(payload["last_read_at"]).replace(tzinfo=None)
            == stored_last_read_at
        )

        response = client.post(f"/api/v1/conversations/{conversation_id}/read", headers=headers)

        assert response.status_code == 200
        assert send_to_user.await_count == 2
        second_payload = send_to_user.await_args.args[1]  # type: ignore[union-attr]
        assert second_payload["type"] == "conversation_updated"
        assert second_payload["conversation_id"] == conversation_id
        assert second_payload["has_unread"] is False
        assert datetime.fromisoformat(second_payload["last_read_at"]) >= datetime.fromisoformat(
            payload["last_read_at"]
        )

        assert send_to_user.await_args_list == [
            call("user@example.com", payload),
            call("user@example.com", second_payload),
        ]


def test_create_conversation_emits_sidebar_upsert(monkeypatch: object, tmp_path: Path) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        send_sidebar_update = AsyncMock()
        app.state.ws_manager = SimpleNamespace(send_sidebar_update_to_owner=send_sidebar_update)
        client.portal.call(_seed_user_and_agent, app)
        headers = _auth_headers(app, email="user@example.com")

        response = client.post(
            "/api/v1/conversations",
            headers=headers,
            json={"agent_id": "agent-chat", "title": "Created from REST"},
        )

        assert response.status_code == 200
        conversation_id = response.json()["conversation_id"]
        _assert_sidebar_upsert_call(send_sidebar_update, conversation_id)


def test_sidebar_projects_open_managed_work_and_active_delegations(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        conversations_routes, "_active_background_shells", AsyncMock(return_value=[])
    )
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> tuple[str, str, str]:
            await _seed_user_and_agent(app)
            async with app.state.session_factory() as session:
                controller = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Controller",
                )
                parent = await create_session(
                    session,
                    controller.conversation_id,
                    "user@example.com",
                    "agent-chat",
                    session_id="sess_parent",
                )
                controller.active_session_id = parent.session_id
                await session.flush()
                await create_session(
                    session,
                    controller.conversation_id,
                    "user@example.com",
                    "agent-chat",
                    session_id="sess_delegate",
                    parent_session_id=parent.session_id,
                    activity_scope_id=parent.activity_scope_id,
                    delegation_mode="delegate",
                    delegation_task="Inspect active work",
                )
                target = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="agent_work",
                    title="Managed target",
                )
                link = await create_managed_conversation_link(
                    session,
                    user_email="user@example.com",
                    controller_agent_id="agent-chat",
                    controller_conversation_id=controller.conversation_id,
                    controller_session_id=parent.session_id,
                    target_agent_id="agent-chat",
                    target_conversation_id=target.conversation_id,
                    target_session_id=None,
                    title="Managed target",
                )
                session.add(
                    DirectTurnRequestRow(
                        request_id="dtr_sidebar",
                        turn_id="turn_live",
                        conversation_id=target.conversation_id,
                        session_id=None,
                        agent_id="agent-chat",
                        user_id="user@example.com",
                        idempotency_scope="sidebar-test",
                        idempotency_key="sidebar-test",
                        admission_hash="admission",
                        payload_hash="payload",
                        payload={},
                        status="running",
                    )
                )
                session.add(
                    Task(
                        task_id="task_sidebar",
                        title="Investigate task activity",
                        status="running",
                        created_by="user@example.com",
                        agent_id="agent-chat",
                        source_type="agent",
                        source_ref=controller.conversation_id,
                        source_session_id=parent.session_id,
                    )
                )
                session.add(
                    Task(
                        task_id="task_unrelated_api",
                        title="Unrelated API task",
                        status="running",
                        created_by="user@example.com",
                        agent_id="agent-chat",
                        source_type="api",
                        source_ref=controller.conversation_id,
                        source_session_id=parent.session_id,
                    )
                )
                await session.commit()
                return controller.conversation_id, target.conversation_id, link.link_id

        controller_id, target_id, link_id = client.portal.call(_seed)
        scheduler_durable_running = app.state.turn_scheduler.durable_running_turn_state
        scheduler_durable_running_many = app.state.turn_scheduler.durable_running_turn_states
        target_running = True

        async def _durable_running_turn_state(conversation_id: str, *, session=None):
            if conversation_id == target_id and target_running:
                return {"turn_id": "turn_live"}
            return await scheduler_durable_running(conversation_id, session=session)

        app.state.turn_scheduler.durable_running_turn_state = _durable_running_turn_state

        async def _durable_running_turn_states(conversation_ids: list[str], *, session=None):
            assert session is not None
            states = await scheduler_durable_running_many(conversation_ids, session=session)
            if target_id in conversation_ids and target_running:
                states[target_id] = {"turn_id": "turn_live"}
            return states

        app.state.turn_scheduler.durable_running_turn_states = _durable_running_turn_states
        response = client.get(
            "/api/v1/conversations/sidebar",
            headers=_auth_headers(app, email="user@example.com"),
        )

        assert response.status_code == 200
        initial_body = response.json()
        background_work = initial_body["background_work"]
        assert background_work["active_count"] == 3
        assert background_work["truncated"] is False
        assert {
            (item["kind"], item["controller_conversation_id"], item["status"])
            for item in background_work["items"]
        } == {
            ("delegated_session", controller_id, "active"),
            ("managed_conversation", controller_id, "running"),
            ("task", controller_id, "running"),
        }
        managed = next(
            item for item in background_work["items"] if item["kind"] == "managed_conversation"
        )
        delegated = next(
            item for item in background_work["items"] if item["kind"] == "delegated_session"
        )
        task = next(item for item in background_work["items"] if item["kind"] == "task")
        assert managed["target_conversation_id"] == target_id
        assert managed["controller_session_id"] == "sess_parent"
        assert managed["parent_session_id"] is None
        assert delegated["parent_session_id"] == "sess_parent"
        assert delegated["controller_session_id"] is None
        # Delegated children are not stoppable from the drawer in this release.
        assert delegated["actions"] == []
        assert managed["actions"] == ["stop"]
        assert task["task_id"] == "task_sidebar"
        assert task["controller_session_id"] == "sess_parent"
        assert task["title"] == "Investigate task activity"
        assert all(item["work_id"] != "task_unrelated_api" for item in background_work["items"])

        unchanged_delta = client.get(
            "/api/v1/conversations/sidebar",
            params={
                "changed_since": initial_body["sync_timestamp"],
                "sidebar_revision": initial_body["sidebar_revision"],
            },
            headers=_auth_headers(app, email="user@example.com"),
        )
        assert unchanged_delta.status_code == 200
        assert unchanged_delta.json()["is_delta"] is True
        assert unchanged_delta.json()["background_work_changed"] is True
        assert unchanged_delta.json()["background_work"] is not None

        async def _settle_durable_turn() -> None:
            async with app.state.session_factory() as session:
                row = (
                    await session.execute(
                        select(DirectTurnRequestRow).where(
                            DirectTurnRequestRow.request_id == "dtr_sidebar"
                        )
                    )
                ).scalar_one()
                row.status = "completed"
                row.updated_at = datetime.now(UTC)
                await session.commit()

        client.portal.call(_settle_durable_turn)
        target_running = False
        scheduler_delta = client.get(
            "/api/v1/conversations/sidebar",
            params={
                "changed_since": initial_body["sync_timestamp"],
                "sidebar_revision": initial_body["sidebar_revision"],
            },
            headers=_auth_headers(app, email="user@example.com"),
        )
        assert scheduler_delta.status_code == 200
        scheduler_body = scheduler_delta.json()
        assert scheduler_body["is_delta"] is False
        target_sidebar_row = next(
            item
            for item in scheduler_body["conversations"]["items"]
            if item["conversation_id"] == target_id
        )
        assert target_sidebar_row["has_active_turn"] is False
        assert scheduler_body["background_work_changed"] is True
        scheduler_managed = next(
            item
            for item in scheduler_body["background_work"]["items"]
            if item["kind"] == "managed_conversation"
        )
        assert scheduler_managed["status"] == "active"

        async def _leave_stale_running_state() -> None:
            async with app.state.session_factory() as session:
                await update_managed_conversation_link(
                    session,
                    link_id,
                    turn_state="running",
                    active_turn_id="turn_stale",
                )
                await session.commit()

        client.portal.call(_leave_stale_running_state)
        app.state.turn_scheduler.durable_running_turn_state = scheduler_durable_running
        app.state.turn_scheduler.durable_running_turn_states = scheduler_durable_running_many
        idle_response = client.get(
            "/api/v1/conversations/sidebar",
            params={"changed_since": initial_body["sync_timestamp"]},
            headers=_auth_headers(app, email="user@example.com"),
        )
        assert idle_response.status_code == 200
        assert idle_response.json()["background_work_changed"] is True
        idle_background_work = idle_response.json()["background_work"]
        assert idle_background_work["active_count"] == 2
        idle_managed = next(
            item for item in idle_background_work["items"] if item["kind"] == "managed_conversation"
        )
        assert idle_managed["status"] == "active"

        async def _settle_cancelled_turn() -> None:
            async with app.state.session_factory() as session:
                await update_managed_conversation_link(
                    session,
                    link_id,
                    turn_state="interrupted",
                    clear_active_turn_id=True,
                    last_error="The turn was cancelled",
                )
                await session.commit()

        client.portal.call(_settle_cancelled_turn)
        cancelled_response = client.get(
            "/api/v1/conversations/sidebar",
            headers=_auth_headers(app, email="user@example.com"),
        )
        assert cancelled_response.status_code == 200
        cancelled_managed = next(
            item
            for item in cancelled_response.json()["background_work"]["items"]
            if item["kind"] == "managed_conversation"
        )
        assert cancelled_managed["status"] == "cancelled"


def test_update_conversation_title_star_archive_and_project_emit_sidebar_upserts(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        send_sidebar_update = AsyncMock()
        app.state.ws_manager = SimpleNamespace(send_sidebar_update_to_owner=send_sidebar_update)

        async def _seed() -> tuple[str, str]:
            await _seed_user_and_agent(app)
            async with app.state.session_factory() as session:
                project = await create_project(
                    session,
                    owner_email="user@example.com",
                    name="Project",
                    project_id="proj-rest",
                )
                conversation = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Before",
                )
                await session.commit()
                return conversation.conversation_id, project.project_id

        conversation_id, project_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        mutations = [
            {"title": "After"},
            {"starred_at": "2026-01-01T00:00:00+00:00"},
            {"archived": True},
            {"archived": False},
            {"project_id": project_id},
        ]
        for payload in mutations:
            response = client.patch(
                f"/api/v1/conversations/{conversation_id}",
                headers=headers,
                json=payload,
            )
            assert response.status_code == 200

        assert send_sidebar_update.await_count == len(mutations)
        for awaited in send_sidebar_update.await_args_list:
            assert awaited.args == (
                conversation_id,
                {"type": "sidebar_conversation_upsert", "conversation_id": conversation_id},
            )
            assert awaited.kwargs == {"include_subscribers": True}


def test_delete_and_purge_conversation_emit_sidebar_removal(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        send_to_user = AsyncMock()
        app.state.ws_manager = SimpleNamespace(send_to_user=send_to_user)
        app.state.providers.guardrails.delete_session = AsyncMock()
        terminate_program_scope = AsyncMock()
        app.state.providers.executor.terminate_program_scope = terminate_program_scope

        async def _seed() -> tuple[str, str]:
            await _seed_user_and_agent(app)
            async with app.state.session_factory() as session:
                soft_deleted = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Soft delete",
                )
                purged = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Purge",
                )
                await session.commit()
                return soft_deleted.conversation_id, purged.conversation_id

        soft_deleted_id, purged_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        delete_response = client.delete(f"/api/v1/conversations/{soft_deleted_id}", headers=headers)
        purge_response = client.delete(f"/api/v1/conversations/{purged_id}/purge", headers=headers)

        assert delete_response.status_code == 200
        assert purge_response.status_code == 200
        assert terminate_program_scope.await_args_list == [
            call(soft_deleted_id, executor_ids=None),
            call(purged_id, executor_ids=None),
        ]
        assert send_to_user.await_args_list == [
            call(
                "user@example.com",
                {
                    "type": "sidebar_conversation_removed",
                    "conversation_id": soft_deleted_id,
                    "revision": ANY,
                },
            ),
            call(
                "user@example.com",
                {
                    "type": "sidebar_conversation_removed",
                    "conversation_id": purged_id,
                    "revision": ANY,
                },
            ),
        ]


def test_managed_fork_emits_sidebar_upsert_for_new_conversation(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        send_sidebar_update = AsyncMock()
        app.state.ws_manager = SimpleNamespace(send_sidebar_update_to_owner=send_sidebar_update)
        app.state.providers.guardrails.record_events = AsyncMock(
            return_value=SimpleNamespace(ok=True, count=1, first_seq=1, last_seq=1)
        )
        app.state.turn_scheduler = SimpleNamespace(
            active_turn_id=lambda _conversation_id: None,
            running_turn_state=lambda _conversation_id: None,
        )

        async def _seed() -> str:
            await _seed_user_and_agent(app, email="owner@example.com")
            async with app.state.session_factory() as session:
                controller = await create_conversation(
                    session,
                    user_email="owner@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Controller",
                )
                target = await create_conversation(
                    session,
                    user_email="owner@example.com",
                    agent_id="agent-chat",
                    context_type="agent_work",
                    context_data={"kind": "agent_work", "target_agent_id": "agent-chat"},
                    title="Managed target",
                )
                target_session = await create_session(
                    session,
                    target.conversation_id,
                    "owner@example.com",
                    "agent-chat",
                    session_id="target-session",
                    intaris_session_id="target-session",
                )
                await update_conversation_active_session(
                    session, target.conversation_id, target_session.session_id
                )
                await create_managed_conversation_link(
                    session,
                    user_email="owner@example.com",
                    controller_agent_id="agent-chat",
                    controller_conversation_id=controller.conversation_id,
                    controller_session_id="controller-session",
                    target_agent_id="agent-chat",
                    target_conversation_id=target.conversation_id,
                    target_session_id=target_session.session_id,
                    title="Managed target",
                )
                await session.commit()
                return target.conversation_id

        target_conversation_id = client.portal.call(_seed)

        async def _fork_into_new_conversation(**_kwargs: object) -> tuple[object, object, bool]:
            from cognis.core.session import _to_conversation_model, _to_session_model

            async with app.state.session_factory() as session:
                fork = await create_conversation(
                    session,
                    user_email="owner@example.com",
                    agent_id="agent-chat",
                    context_type="agent_work",
                    title="Managed target (fork)",
                )
                fork_session = await create_session(
                    session,
                    fork.conversation_id,
                    "owner@example.com",
                    "agent-chat",
                    session_id="fork-session",
                    intaris_session_id="fork-session",
                )
                await update_conversation_active_session(
                    session, fork.conversation_id, "fork-session"
                )
                await session.commit()
                return _to_conversation_model(fork), _to_session_model(fork_session), True

        app.state.session_manager.fork_into_new_conversation = AsyncMock(
            side_effect=_fork_into_new_conversation
        )
        headers = _auth_headers(app, email="owner@example.com")

        response = client.post(
            f"/api/v1/conversations/{target_conversation_id}/managed/fork",
            headers=headers,
            json={},
        )

        assert response.status_code == 200
        forked_conversation_id = response.json()["conversation_id"]
        _assert_sidebar_upsert_call(send_sidebar_update, forked_conversation_id)


def test_conversation_deliverable_detail_is_owner_scoped(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                for email in ("owner@example.com", "other@example.com"):
                    await create_user(
                        session,
                        email=email,
                        name=email.split("@")[0].title(),
                        password_hash=app.state.password_hasher.hash("password123"),
                        role="user",
                    )
                await create_agent(
                    session,
                    agent_id="agent-chat",
                    owner_email="owner@example.com",
                    name="Agent",
                    status="active",
                )
                conversation = await create_conversation(
                    session,
                    user_email="owner@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Deliverable conversation",
                )
                await create_session(
                    session,
                    conversation_id=conversation.conversation_id,
                    user_email="owner@example.com",
                    agent_id="agent-chat",
                    session_id="sess_deliverable_route",
                )
                deliverable = await create_deliverable(
                    session,
                    conversation_id=conversation.conversation_id,
                    session_id="sess_deliverable_route",
                    turn_id="turn-deliverable",
                    content="Fallback content",
                    format="rich",
                    title="Rich report",
                    target=None,
                    outputs={},
                    rich={"blocks": [{"type": "markdown", "content": "# Report"}]},
                    artifact_store=app.state.artifact_store,
                )
                await session.commit()
                return deliverable.deliverable_id

        deliverable_id = client.portal.call(_seed)

        owner_response = client.get(
            f"/api/v1/deliverables/{deliverable_id}",
            headers=_auth_headers(app, email="owner@example.com"),
        )
        other_response = client.get(
            f"/api/v1/deliverables/{deliverable_id}",
            headers=_auth_headers(app, email="other@example.com"),
        )

        assert owner_response.status_code == 200
        assert owner_response.json()["deliverable_id"] == deliverable_id
        assert owner_response.json()["rich_payload"]["blocks"][0]["content"] == "# Report"
        assert other_response.status_code == 404


def test_conversation_deliverable_detail_allows_a_managed_descendant_from_its_controller(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> tuple[str, str]:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="owner@example.com",
                    name="Owner",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="agent-controller",
                    owner_email="owner@example.com",
                    name="Controller",
                    status="active",
                )
                await create_agent(
                    session,
                    agent_id="agent-child",
                    owner_email="owner@example.com",
                    name="Child",
                    status="active",
                )
                controller = await create_conversation(
                    session,
                    user_email="owner@example.com",
                    agent_id="agent-controller",
                    context_type="web",
                )
                child = await create_conversation(
                    session,
                    user_email="owner@example.com",
                    agent_id="agent-child",
                    context_type="agent_work",
                )
                await create_managed_conversation_link(
                    session,
                    user_email="owner@example.com",
                    controller_agent_id="agent-controller",
                    controller_conversation_id=controller.conversation_id,
                    controller_session_id="sess-controller",
                    target_agent_id="agent-child",
                    target_conversation_id=child.conversation_id,
                    target_session_id="sess-child",
                    title="Child",
                )
                deliverable = await create_deliverable(
                    session,
                    conversation_id=child.conversation_id,
                    turn_id="turn-child",
                    content="Child deliverable",
                    title="Child result",
                    artifact_store=app.state.artifact_store,
                )
                await session.commit()
                return controller.conversation_id, deliverable.deliverable_id

        controller_conversation_id, deliverable_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="owner@example.com")

        unscoped_response = client.get(
            f"/api/v1/deliverables/{deliverable_id}",
            headers=headers,
        )
        controller_response = client.get(
            f"/api/v1/deliverables/{deliverable_id}",
            params={"accessor_conversation_id": controller_conversation_id},
            headers=headers,
        )
        view_response = client.get(
            f"/api/v1/deliverables/{deliverable_id}/view",
            params={"accessor_conversation_id": controller_conversation_id},
            headers=headers,
        )

        assert unscoped_response.status_code == 404
        assert controller_response.status_code == 200
        assert controller_response.json()["deliverable_id"] == deliverable_id
        assert controller_response.json()["content"] == "Child deliverable"
        assert view_response.status_code == 200


def test_slash_command_suggestions_route_returns_dispatcher_items(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="user@example.com",
                    name="User",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="agent-chat",
                    owner_email="user@example.com",
                    name="Agent",
                    status="active",
                )
                conversation = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Suggestions conversation",
                )
                await create_session(
                    session,
                    session_id="sess-suggestions",
                    conversation_id=conversation.conversation_id,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    status="active",
                )
                conversation.active_session_id = "sess-suggestions"
                await session.commit()
                return conversation.conversation_id

        class _Dispatcher:
            def __init__(self) -> None:
                self.calls: list[dict[str, object]] = []

            async def suggest(self, command_input: str, **kwargs: object) -> list[object]:
                self.calls.append({"command_input": command_input, **kwargs})
                return [
                    SimpleNamespace(
                        kind="parameter",
                        command="/skill",
                        value="cognis-coding",
                        label="Cognis Coding",
                        description="Coding guidance",
                        insert_text="/skill cognis-coding",
                        suffix="none",
                        badges=["loaded"],
                    )
                ]

        dispatcher = _Dispatcher()
        app.state.command_dispatcher = dispatcher
        conversation_id = client.portal.call(_seed)

        response = client.get(
            f"/api/v1/conversations/{conversation_id}/slash-command-suggestions",
            params={"input": "/skill cog", "limit": 5},
            headers=_auth_headers(app, email="user@example.com"),
        )

        assert response.status_code == 200
        assert response.json() == {
            "items": [
                {
                    "kind": "parameter",
                    "command": "/skill",
                    "value": "cognis-coding",
                    "label": "Cognis Coding",
                    "description": "Coding guidance",
                    "insert_text": "/skill cognis-coding",
                    "suffix": "none",
                    "badges": ["loaded"],
                },
            ]
        }
        assert dispatcher.calls[0]["command_input"] == "/skill cog"
        assert dispatcher.calls[0]["limit"] == 5


def test_conversation_detail_can_skip_legacy_state_snapshot(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="user@example.com",
                    name="User",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="agent-chat",
                    owner_email="user@example.com",
                    name="Agent",
                    status="active",
                )
                conversation = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Lightweight detail",
                )
                await session.commit()
                return conversation.conversation_id

        snapshot_for_conversation = AsyncMock(return_value=None)
        monkeypatch.setattr(  # type: ignore[attr-defined]
            conversations_routes,
            "snapshot_for_conversation",
            snapshot_for_conversation,
        )
        conversation_id = client.portal.call(_seed)

        response = client.get(
            f"/api/v1/conversations/{conversation_id}",
            params={"include_state": "false"},
            headers=_auth_headers(app, email="user@example.com"),
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["conversation_id"] == conversation_id
        assert payload["conversation_state"] is None
        snapshot_for_conversation.assert_not_awaited()


def test_conversation_detail_attention_summary_is_opt_in_and_payload_free(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> str:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="user@example.com",
                    name="User",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="agent-chat",
                    owner_email="user@example.com",
                    name="Agent",
                    status="active",
                )
                conversation = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Attention detail",
                )
                await session.commit()
            await app.state.notification_service.create(
                notification_type="escalation",
                user_email="user@example.com",
                conversation_id=conversation.conversation_id,
                notification_id="detail-attention",
                payload={
                    "tool_name": "deploy",
                    "arguments_display": {"token": "must-not-leak"},
                    "reasoning": "must-not-leak",
                },
            )
            return conversation.conversation_id

        conversation_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")
        default_response = client.get(
            f"/api/v1/conversations/{conversation_id}",
            params={"include_state": "false"},
            headers=headers,
        )
        projected_response = client.get(
            f"/api/v1/conversations/{conversation_id}",
            params={
                "include_state": "false",
                "include_attention_actions": "true",
            },
            headers=headers,
        )

        assert default_response.status_code == 200
        assert default_response.json()["attention_actions"] == []
        assert projected_response.status_code == 200
        summaries = projected_response.json()["attention_actions"]
        assert len(summaries) == 1
        assert summaries[0]["action_id"] == "detail-attention"
        assert "payload" not in summaries[0]
        assert "must-not-leak" not in projected_response.text


def test_conversation_open_can_skip_legacy_state_snapshot(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> None:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="user@example.com",
                    name="User",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="agent-chat",
                    owner_email="user@example.com",
                    name="Agent",
                    status="active",
                )
                await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-chat",
                    context_type="web",
                    title="Lightweight open",
                )
                await session.commit()

        snapshot_for_conversation = AsyncMock(return_value=None)
        monkeypatch.setattr(  # type: ignore[attr-defined]
            conversations_routes,
            "snapshot_for_conversation",
            snapshot_for_conversation,
        )
        client.portal.call(_seed)

        response = client.post(
            "/api/v1/conversations/open",
            json={
                "agent_id": "agent-chat",
                "context_type": "web",
                "include_state": False,
            },
            headers=_auth_headers(app, email="user@example.com"),
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["agent_id"] == "agent-chat"
        assert payload["conversation_state"] is None
        snapshot_for_conversation.assert_not_awaited()


# ---------------------------------------------------------------------------
# Global last-opened key tests (Issue 3 — PWA conversation-first restore)
# ---------------------------------------------------------------------------


def test_remember_chat_last_opened_writes_global_key(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    """_remember_chat_last_opened must write the agent-agnostic global key."""
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _run() -> dict[str, Any] | None:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="user@example.com",
                    name="User",
                    password_hash=app.state.password_hasher.hash("pw"),
                    role="user",
                )
                await _remember_chat_last_opened(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-a",
                    context_type="web",
                    agent_profile_id=None,
                    conversation_id="conv-123",
                    opened_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
                await session.commit()
                return await get_user_ui_state_value(
                    session, "user@example.com", _CHAT_LAST_OPENED_GLOBAL_STATE_KEY
                )

        state = client.portal.call(_run)
        assert state is not None
        assert state["conversation_id"] == "conv-123"
        assert state["agent_id"] == "agent-a"
        assert state["context_type"] == "web"


def test_open_conversation_global_key_fallback(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    """open_conversation must restore the last-opened conversation via the global key
    even when the request's agent_id differs from the conversation's agent."""
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)

        async def _seed() -> tuple[str, str]:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="user@example.com",
                    name="User",
                    password_hash=app.state.password_hasher.hash("pw"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="agent-a",
                    owner_email="user@example.com",
                    name="Agent A",
                    status="active",
                )
                await create_agent(
                    session,
                    agent_id="agent-b",
                    owner_email="user@example.com",
                    name="Agent B",
                    status="active",
                )
                # Conversation belongs to agent-b
                conv = await create_conversation(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-b",
                    context_type="web",
                    title="Last opened",
                )
                # Write global key pointing at agent-b's conversation
                await _remember_chat_last_opened(
                    session,
                    user_email="user@example.com",
                    agent_id="agent-b",
                    context_type="web",
                    agent_profile_id=None,
                    conversation_id=conv.conversation_id,
                    opened_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
                await session.commit()
                return conv.conversation_id, "agent-a"

        conv_id, requesting_agent = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        # Request with agent-a — no agent-a conversations exist, but the global
        # key points at agent-b's conversation. The endpoint should return it.
        response = client.post(
            "/api/v1/conversations/open",
            json={"agent_id": requesting_agent, "context_type": "web"},
            headers=headers,
        )

        assert response.status_code == 200
        assert response.json()["conversation_id"] == conv_id


# ---------------------------------------------------------------------------
# Compaction projection tests (Issue 4B — rotation/context_seed markers)
# ---------------------------------------------------------------------------
