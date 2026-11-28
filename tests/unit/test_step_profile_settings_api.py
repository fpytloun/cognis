"""Step profile settings routes over HTTP: references, duplicate, delete with replacement."""

from __future__ import annotations

from pathlib import Path

from cognis.store.queries import create_agent, create_user
from cognis.store.step_profiles import seed_step_profiles
from tests.unit.test_mcp_servers import _auth_headers, _create_test_client

ADMIN = "admin@example.com"
OTHER_ADMIN = "other-admin@example.com"
BASE = "/api/v1/settings/step-profiles"


def test_profile_in_use_is_counted_for_every_admin_and_moved_on_delete(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> None:
            async with app.state.session_factory() as session:
                for email in (ADMIN, OTHER_ADMIN):
                    await create_user(
                        session,
                        email=email,
                        name=email,
                        password_hash=app.state.password_hasher.hash("password123"),
                        role="admin",
                    )
                await seed_step_profiles(session)
                await session.commit()

        client.portal.call(_seed)
        headers = _auth_headers(app, email=ADMIN, role="admin")
        other = _auth_headers(app, email=OTHER_ADMIN, role="admin")

        copied = client.post(
            f"{BASE}/system:research/duplicate",
            headers=headers,
            json={"profile_id": "research-copy", "name": "Research copy"},
        )
        assert copied.status_code == 200, copied.text
        assert copied.json()["is_custom"] is True

        async def _use() -> None:
            async with app.state.session_factory() as session:
                await create_agent(
                    session,
                    agent_id="agent-1",
                    owner_email=ADMIN,
                    name="Agent",
                    tools={"step_profile_id": "research-copy"},
                )
                await session.commit()

        client.portal.call(_use)

        owner_view = client.get(f"{BASE}/research-copy/references", headers=headers)
        other_view = client.get(f"{BASE}/research-copy/references", headers=other)
        assert owner_view.json() == {
            "profile_id": "research-copy",
            "counts": {"agents": 1},
            "references": {"agents": ["agent-1"]},
            "replaceable": True,
        }
        assert other_view.json() == {
            "profile_id": "research-copy",
            "counts": {"agents": 1},
            "references": {},
            "replaceable": True,
        }
        listed = {item["profile_id"]: item for item in client.get(BASE, headers=other).json()}
        assert listed["research-copy"]["usage"] == {"agents": 1}

        blocked = client.delete(f"{BASE}/research-copy", headers=other)
        assert blocked.status_code == 409
        assert "agent-1" not in blocked.text

        deleted = client.delete(
            f"{BASE}/research-copy",
            headers=headers,
            params={"replacement_profile_id": "system:review"},
        )
        assert deleted.status_code == 200, deleted.text
        agent = client.get("/api/v1/agents/agent-1", headers=headers).json()
        assert agent["tools"]["step_profile_id"] == "system:review"
