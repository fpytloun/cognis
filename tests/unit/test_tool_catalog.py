"""The tool catalog that step-profile editors pick tools from."""

from __future__ import annotations

from pathlib import Path

from cognis.models.tool import ToolSource
from cognis.store.queries import create_executor, create_user
from tests.unit.test_mcp_servers import _auth_headers, _create_test_client

OWNER = "owner@example.com"
OTHER = "other@example.com"


def test_catalog_lists_builtin_executor_mcp_and_skill_tools_once_by_stable_id(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> None:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email=OWNER,
                    name="Owner",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="admin",
                )
                executor = await create_executor(
                    session,
                    executor_id="owner_exec",
                    name="Owner Exec",
                    executor_type="websocket",
                    owner_email=OWNER,
                )
                observed = {
                    "name": "mcp_github__search_issues",
                    "description": "Search issues",
                    "parameters": {"type": "object", "properties": {}},
                    "source": ToolSource(
                        type="local_mcp",
                        server_id="srv_github",
                        server_name="github",
                        raw_tool_name="search_issues",
                    ).model_dump(mode="json"),
                    "category": "mcp",
                    "read_only": True,
                    "timeout_seconds": 30,
                    "non_bypassable": False,
                }
                # The same MCP tool observed twice is one catalog entry.
                executor.observed_tools = [observed, dict(observed)]
                await create_user(
                    session,
                    email=OTHER,
                    name="Other",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                private = await create_executor(
                    session,
                    executor_id="other_exec",
                    name="Other Exec",
                    executor_type="websocket",
                    owner_email=OTHER,
                )
                private.observed_tools = [
                    {
                        **observed,
                        "name": "mcp_payroll__export",
                        "source": ToolSource(
                            type="local_mcp",
                            server_id="srv_payroll",
                            server_name="payroll",
                            raw_tool_name="export",
                        ).model_dump(mode="json"),
                    }
                ]
                await session.commit()

        client.portal.call(_seed)
        headers = _auth_headers(app, email=OWNER, role="admin")
        skill = client.post(
            "/api/v1/skills",
            headers=headers,
            json={
                "name": "Notes",
                "instructions": "Summarize notes.",
                "tools": [
                    {
                        "name": "summarize",
                        "description": "Summarize the notes",
                        "read_only": True,
                    }
                ],
            },
        )
        assert skill.status_code == 201, skill.text
        skill_id = skill.json()["skill_id"]
        other_skill = client.post(
            "/api/v1/skills",
            headers=_auth_headers(app, email=OTHER),
            json={
                "name": "Payroll",
                "instructions": "Private.",
                "tools": [{"name": "payslips", "description": "Payslips", "read_only": True}],
            },
        )
        assert other_skill.status_code == 201, other_skill.text
        other_skill_id = other_skill.json()["skill_id"]

        response = client.get("/api/v1/tools/catalog", headers=headers)

    assert response.status_code == 200
    tool_ids = [tool["tool_id"] for tool in response.json()]
    assert len(tool_ids) == len(set(tool_ids))
    assert {
        "builtin:web_search",  # controller builtin
        "builtin:bash",  # executor-native
        "mcp:srv_github:search_issues",
        f"skill:{skill_id}:summarize",
    } <= set(tool_ids)
    # Another user's private executor tools and skills stay out, even for an admin.
    assert "mcp:srv_payroll:export" not in tool_ids
    assert f"skill:{other_skill_id}:payslips" not in tool_ids
