"""Loops in the Ongoing work drawer: projection and owner controls through the real routes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from cognis.api.app import create_app
from cognis.store.models import Conversation, ConversationDriverRow
from cognis.store.queries import create_agent, create_conversation, create_session, create_user

OWNER = "user@example.com"
OTHER = "other@example.com"


def _client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")
    return TestClient(create_app())


def _headers(app: Any, email: str = OWNER, role: str = "user") -> dict[str, str]:
    token = app.state.auth_provider.sign_access_token(email, email.split("@")[0].title(), role)
    return {"Authorization": f"Bearer {token}"}


def _path(conversation_id: str, work_id: str, action: str) -> str:
    return f"/api/v1/conversations/{conversation_id}/background-work/loop/{work_id}/{action}"


async def _seed(app: Any) -> dict[str, str]:
    """Two chats of the owner, each with an active session."""
    async with app.state.session_factory() as db:
        for email in (OWNER, OTHER):
            await create_user(
                db,
                email=email,
                name=email.split("@")[0].title(),
                password_hash=app.state.password_hasher.hash("password123"),
                role="user",
            )
        await create_agent(db, agent_id="agent-chat", owner_email=OWNER, name="A", status="active")
        ids: dict[str, str] = {}
        for name in ("chat", "other_chat"):
            conversation = await create_conversation(
                db, user_email=OWNER, agent_id="agent-chat", context_type="web"
            )
            session = await create_session(db, conversation.conversation_id, OWNER, "agent-chat")
            conversation.active_session_id = session.session_id
            ids[name] = conversation.conversation_id
            ids[f"{name}_session"] = session.session_id
        await db.commit()
        return ids


async def _add_loop(
    app: Any, conversation_id: str, driver_id: str, *, status: str = "active", **fields: Any
) -> None:
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "driver_id": driver_id,
        "conversation_id": conversation_id,
        "owner_email": OWNER,
        "kind": "loop",
        "trigger": "interval",
        "prompt": f"check {driver_id}",
        "interval_seconds": 1800,
        "effective_interval_seconds": 1800,
        "status": status,
        "next_fire_at": now + timedelta(minutes=20) if status == "active" else None,
        "fire_seq": 3,
        "iterations": 3,
        "consecutive_errors": 0,
        "expires_at": now + timedelta(days=7),
        "created_at": now,
        "updated_at": now,
    }
    async with app.state.session_factory() as db:
        db.add(ConversationDriverRow(**{**values, **fields}))
        await db.commit()


def _add(client: TestClient, app: Any, conversation_id: str, driver_id: str, **fields: Any) -> None:
    # BlockingPortal.call forwards positional arguments only.
    client.portal.call(partial(_add_loop, app, conversation_id, driver_id, **fields))


async def _loop_row(app: Any, driver_id: str) -> ConversationDriverRow:
    async with app.state.session_factory() as db:
        row = await db.get(ConversationDriverRow, driver_id)
        assert row is not None
        return row


def _record_fires(monkeypatch: pytest.MonkeyPatch, app: Any) -> list[Any]:
    """Record loop fires at the turn scheduler's follow-up admission boundary."""
    fires: list[Any] = []

    async def admit(conversation_id: str, follow_up: Any) -> None:
        fires.append(follow_up)

    monkeypatch.setattr(app.state.turn_scheduler, "request_follow_up_turn", admit)
    return fires


def _loops(client: TestClient, app: Any) -> tuple[dict[str, dict[str, Any]], int]:
    response = client.get("/api/v1/conversations/background-work", headers=_headers(app))
    assert response.status_code == 200, response.text
    work = response.json()["background_work"]
    return (
        {item["work_id"]: item for item in work["items"] if item["kind"] == "loop"},
        work["active_count"],
    )


def test_projection_lists_active_loops_with_state_and_controls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        ids = client.portal.call(_seed, app)
        started = datetime.now(UTC)
        _add(client, app, ids["chat"], "loop_waiting0")
        _add(client, app, ids["chat"], "loop_running0", iteration_started_at=started)
        _add(client, app, ids["chat"], "loop_blocked0", last_outcome="deferred_blocked")
        _add(client, app, ids["chat"], "loop_failed00", status="failed")
        _add(client, app, ids["chat"], "loop_stopped0", status="stopped")

        loops, active_count = _loops(client, app)

        assert {work_id: item["status"] for work_id, item in loops.items()} == {
            "loop_waiting0": "waiting",
            "loop_running0": "running",
            "loop_blocked0": "blocked",
            "loop_failed00": "failed",
        }
        assert {work_id: item["actions"] for work_id, item in loops.items()} == {
            "loop_waiting0": ["stop", "run_now"],
            "loop_running0": ["stop"],
            "loop_blocked0": ["stop", "run_now"],
            "loop_failed00": ["stop", "run_now"],
        }
        waiting = loops["loop_waiting0"]
        assert waiting["title"] == "check loop_waiting0"
        assert waiting["subtitle"] == "every 30m · #3"
        assert waiting["controller_conversation_id"] == ids["chat"]
        assert waiting["controller_session_id"] == ids["chat_session"]
        assert waiting["session_id"] is None
        assert waiting["next_run_at"] is not None and waiting["expires_at"] is not None
        # Waiting, running and blocked loops are ongoing work; a failed loop is not.
        assert active_count == 3

        async def rotate() -> str:
            async with app.state.session_factory() as db:
                rotated = await create_session(
                    db, ids["chat"], OWNER, "agent-chat", previous_session_id=ids["chat_session"]
                )
                conversation = await db.get(Conversation, ids["chat"])
                assert conversation is not None
                conversation.active_session_id = rotated.session_id
                await db.commit()
                return str(rotated.session_id)

        rotated_session = client.portal.call(rotate)
        loops, _ = _loops(client, app)
        # Compaction rotated the chat's session; its loops follow the chat.
        assert loops["loop_waiting0"]["controller_session_id"] == rotated_session

        others = client.get(
            "/api/v1/conversations/background-work", headers=_headers(app, OTHER, role="admin")
        )
        assert [
            item for item in others.json()["background_work"]["items"] if item["kind"] == "loop"
        ] == []


def test_loop_actions_check_ownership_and_conversation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        fires = _record_fires(monkeypatch, app)
        ids = client.portal.call(_seed, app)
        client.portal.call(_add_loop, app, ids["chat"], "loop_owned000")

        for path, headers in (
            # Another user, even an admin, cannot control the owner's loop.
            (_path(ids["chat"], "loop_owned000", "stop"), _headers(app, OTHER, role="admin")),
            # A loop is controlled from its own chat only.
            (_path(ids["other_chat"], "loop_owned000", "stop"), _headers(app)),
            (_path(ids["chat"], "loop_missing0", "run_now"), _headers(app)),
        ):
            denied = client.post(path, headers=headers)
            assert denied.status_code == 404, denied.text
            assert denied.json()["error"]["code"] == "not_found"

        assert client.portal.call(_loop_row, app, "loop_owned000").status == "active"
        assert fires == []


def test_stop_ends_the_loop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        ids = client.portal.call(_seed, app)
        client.portal.call(_add_loop, app, ids["chat"], "loop_stopme00")

        response = client.post(_path(ids["chat"], "loop_stopme00", "stop"), headers=_headers(app))

        assert response.status_code == 200, response.text
        assert response.json() == {
            "kind": "loop",
            "work_id": "loop_stopme00",
            "action": "stop",
            "status": "stopped",
        }
        row = client.portal.call(_loop_row, app, "loop_stopme00")
        assert row.status == "stopped" and row.next_fire_at is None
        assert "loop_stopme00" not in _loops(client, app)[0]
        again = client.post(_path(ids["chat"], "loop_stopme00", "stop"), headers=_headers(app))
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "not_running"


def test_run_now_fires_the_loop_and_resumes_a_failed_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        fires = _record_fires(monkeypatch, app)
        ids = client.portal.call(_seed, app)
        _add(client, app, ids["chat"], "loop_runnow00")
        _add(client, app, ids["other_chat"], "loop_failed00", status="failed", consecutive_errors=3)

        async def fired(count: int) -> None:
            for _ in range(200):
                if len(fires) >= count:
                    return
                await asyncio.sleep(0.02)

        response = client.post(
            _path(ids["chat"], "loop_runnow00", "run_now"), headers=_headers(app)
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "waiting"
        client.portal.call(fired, 1)
        assert [(fire.driver_id, fire.fire_seq, fire.prompt) for fire in fires] == [
            ("loop_runnow00", 4, "check loop_runnow00")
        ]

        resumed = client.post(
            _path(ids["other_chat"], "loop_failed00", "run_now"), headers=_headers(app)
        )
        assert resumed.status_code == 200, resumed.text
        client.portal.call(fired, 2)
        assert fires[-1].driver_id == "loop_failed00"
        row = client.portal.call(_loop_row, app, "loop_failed00")
        assert row.status == "active" and row.consecutive_errors == 0


def test_run_now_while_an_iteration_runs_is_a_conflict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = cast(Any, client.app)
        fires = _record_fires(monkeypatch, app)
        ids = client.portal.call(_seed, app)
        _add(
            client,
            app,
            ids["chat"],
            "loop_busy0000",
            iteration_started_at=datetime.now(UTC),
            next_fire_at=None,
        )

        response = client.post(
            _path(ids["chat"], "loop_busy0000", "run_now"), headers=_headers(app)
        )

        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "running"
        assert fires == []
