"""Task-level step profiles through the REST API."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

from cognis.store.queries import (
    create_agent,
    create_conversation,
    create_session,
    create_step_run,
    create_task,
    create_user,
)
from tests.unit.test_api_stage7 import _auth_headers, _create_test_client


def test_task_step_profile_is_validated_persisted_and_cleared(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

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
                    agent_id="agent-1",
                    owner_email="user@example.com",
                    name="Agent 1",
                    status="active",
                )
                await session.commit()

        client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")
        base = {"agent_id": "agent-1", "title": "Profiled task", "draft": True}

        unknown = client.post(
            "/api/v1/tasks", headers=headers, json={**base, "step_profile_id": "missing"}
        )
        assert unknown.status_code == 400
        assert "missing" in unknown.text

        created = client.post(
            "/api/v1/tasks",
            headers=headers,
            json={**base, "step_profile_id": "system:research"},
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["task_id"]
        assert created.json()["step_profile_id"] == "system:research"
        fetched = client.get(f"/api/v1/tasks/{task_id}", headers=headers)
        assert fetched.json()["step_profile_id"] == "system:research"

        cleared = client.patch(
            f"/api/v1/tasks/{task_id}", headers=headers, json={"step_profile_id": None}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["step_profile_id"] is None


def test_continuing_a_step_whose_profile_was_deleted_is_refused(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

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
                    agent_id="agent-1",
                    owner_email="user@example.com",
                    name="Agent 1",
                    status="active",
                )
                task = await create_task(
                    session,
                    created_by="user@example.com",
                    agent_id="agent-1",
                    title="Finished",
                    status="completed",
                )
                conversation = await create_conversation(
                    session, "user@example.com", "agent-1", "task"
                )
                step_session = await create_session(
                    session, conversation.conversation_id, "user@example.com", "agent-1"
                )
                step_run = await create_step_run(
                    session,
                    task_id=task.task_id,
                    step_name="work",
                    step_type="run",
                    agent_id="agent-1",
                    conversation_id=conversation.conversation_id,
                    # The profile this step ran under was deleted afterwards.
                    runtime_info={"step_profile_id": "deleted-profile"},
                    status="completed",
                )
                step_run.session_id = step_session.session_id
                await session.commit()
                return f"/api/v1/tasks/{task.task_id}/steps/{step_run.step_run_id}/chat"

        path = client.portal.call(_seed)
        fork = AsyncMock()
        monkeypatch.setattr(app.state.session_manager, "fork_into_new_conversation", fork)

        response = client.post(path, headers=_auth_headers(app, email="user@example.com"))

    assert response.status_code == 400
    assert "deleted-profile" in response.text
    fork.assert_not_awaited()
