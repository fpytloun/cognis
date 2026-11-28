"""Conversation- and agent-level step profiles through the REST API."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

from cognis.store.queries import create_agent, create_conversation
from tests.unit.test_agent_routes_system import _auth_headers, _create_test_client, _seed_user

USER = "user@example.com"


def test_conversation_step_profile_is_validated_persisted_and_cleared(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        client.portal.call(_seed_user, client.app)

        async def _seed() -> str:
            async with client.app.state.session_factory() as session:
                await create_agent(session, agent_id="agent-1", owner_email=USER, name="Agent")
                row = await create_conversation(session, USER, "agent-1", "web")
                await session.commit()
                return row.conversation_id

        conversation_id = client.portal.call(_seed)
        headers = _auth_headers(client.app, email=USER)
        path = f"/api/v1/conversations/{conversation_id}"

        unknown = client.patch(path, headers=headers, json={"step_profile_id": "missing"})
        assert unknown.status_code == 400
        assert "missing" in unknown.text

        selected = client.patch(path, headers=headers, json={"step_profile_id": "system:research"})
        assert selected.status_code == 200, selected.text
        assert selected.json()["step_profile_id"] == "system:research"
        # Unrelated updates keep the selection.
        renamed = client.patch(path, headers=headers, json={"title": "Research chat"})
        assert renamed.json()["step_profile_id"] == "system:research"

        cleared = client.patch(path, headers=headers, json={"step_profile_id": None})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["step_profile_id"] is None


def test_agent_step_profile_must_name_an_existing_profile(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        client.portal.call(_seed_user, client.app)
        monkeypatch.setattr(
            client.app.state.providers.memory, "replace_bootstrap_identity", AsyncMock()
        )
        headers = _auth_headers(client.app, email=USER)
        payload = {
            "agent_id": "profiled-agent",
            "name": "Profiled",
            "status": "draft",
            "tools": {"step_profile_id": "missing"},
        }

        rejected = client.post("/api/v1/agents", headers=headers, json=payload)
        assert rejected.status_code == 400
        assert "missing" in rejected.text

        payload["tools"] = {"step_profile_id": "system:review"}
        created = client.post("/api/v1/agents", headers=headers, json=payload)
        assert created.status_code == 200, created.text
        assert created.json()["tools"]["step_profile_id"] == "system:review"

        payload["tools"] = {"step_profile_id": "gone"}
        updated = client.put("/api/v1/agents/profiled-agent", headers=headers, json=payload)
        assert updated.status_code == 400
        stored = client.get("/api/v1/agents/profiled-agent", headers=headers).json()
        assert stored["tools"]["step_profile_id"] == "system:review"
