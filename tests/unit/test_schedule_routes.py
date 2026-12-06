from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from cognis.api.app import create_app
from cognis.api.routes.schedules import _row_to_response, _schedule_expiration
from cognis.store.models import Schedule
from cognis.store.queries import (
    attach_project_workflow,
    create_agent,
    create_artifact_record,
    create_project,
    create_schedule,
    create_task,
    create_user,
    create_workflow,
    get_task,
    update_schedule,
    update_schedule_fire_state,
)

JOURNAL = "art_" + "f" * 32


def _create_test_client(monkeypatch: object, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))  # type: ignore[attr-defined]
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")  # type: ignore[attr-defined]
    return TestClient(create_app())


def _auth_headers(app: object, *, email: str, role: str = "user") -> dict[str, str]:
    token = app.state.auth_provider.sign_access_token(email, email.split("@")[0].title(), role)  # type: ignore[attr-defined]
    return {"Authorization": f"Bearer {token}"}


def _schedule_row(**overrides: object) -> Schedule:
    values: dict[str, object] = {
        "schedule_id": "sched-test",
        "name": "Test schedule",
        "description": None,
        "schedule_type": "one_shot",
        "cron_expr": None,
        "interval_seconds": None,
        "one_shot_at": datetime(2025, 1, 1, 12, tzinfo=UTC),
        "timezone": "UTC",
        "agent_id": "agent-1",
        "agent_profile_id": None,
        "workflow_id": None,
        "project_id": None,
        "skill_id": None,
        "task_template": {},
        "enabled": True,
        "max_concurrent_runs": 1,
        "delete_after_run": False,
        "completion_mode_family": "default",
        "allow_silent_completion": False,
        "interaction_mode_override": "none",
        "last_fired_at": None,
        "next_fire_at": None,
        "last_run_status": None,
        "consecutive_errors": 0,
        "disabled_reason": None,
        "precheck": False,
        "consecutive_check_errors": 0,
        "idle_checks_since_run": 0,
        "created_by": "user@example.com",
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "updated_at": datetime(2025, 1, 1, tzinfo=UTC),
    }
    values.update(overrides)
    return Schedule(**values)


def test_schedule_expiration_applies_24_hour_grace_after_last_fire() -> None:
    now = datetime(2025, 1, 2, 12, tzinfo=UTC)
    last_fired_at = now - timedelta(hours=25)

    is_expired, grace_until = _schedule_expiration(
        _schedule_row(last_fired_at=last_fired_at),
        now,
    )

    assert is_expired is True
    assert grace_until == last_fired_at + timedelta(hours=24)


def test_schedule_expiration_keeps_recent_one_shot_visible() -> None:
    now = datetime(2025, 1, 2, 12, tzinfo=UTC)

    is_expired, grace_until = _schedule_expiration(
        _schedule_row(last_fired_at=now - timedelta(hours=23)),
        now,
    )

    assert is_expired is False
    assert grace_until == now + timedelta(hours=1)


def test_schedule_expiration_keeps_future_and_overdue_runs_active() -> None:
    now = datetime(2025, 1, 2, 12, tzinfo=UTC)

    future = _schedule_expiration(
        _schedule_row(schedule_type="interval", next_fire_at=now + timedelta(minutes=5)),
        now,
    )
    overdue = _schedule_expiration(
        _schedule_row(schedule_type="interval", next_fire_at=now - timedelta(minutes=5)),
        now,
    )

    assert future == (False, None)
    assert overdue == (False, None)


def test_schedule_expiration_does_not_hide_disabled_recurring_schedule() -> None:
    now = datetime(2025, 1, 2, 12, tzinfo=UTC)

    is_expired, grace_until = _schedule_expiration(
        _schedule_row(
            schedule_type="interval",
            interval_seconds=3600,
            enabled=False,
            last_fired_at=now - timedelta(days=7),
        ),
        now,
    )

    assert is_expired is False
    assert grace_until is None


def test_schedule_expiration_uses_past_one_shot_time_when_never_fired() -> None:
    now = datetime(2025, 1, 2, 12, tzinfo=UTC)
    one_shot_at = now - timedelta(hours=25)

    is_expired, grace_until = _schedule_expiration(
        _schedule_row(last_fired_at=None, one_shot_at=one_shot_at),
        now,
    )

    assert is_expired is True
    assert grace_until == one_shot_at + timedelta(hours=24)


def test_schedule_response_includes_expiration_fields() -> None:
    now = datetime(2025, 1, 2, 12, tzinfo=UTC)
    last_fired_at = now - timedelta(hours=25)

    response = _row_to_response(_schedule_row(last_fired_at=last_fired_at), now=now)

    assert response.is_expired is True
    assert response.expiration_grace_until == last_fired_at + timedelta(hours=24)


def test_schedule_response_keeps_active_latest_run_visible_after_grace() -> None:
    now = datetime(2025, 1, 2, 12, tzinfo=UTC)
    last_fired_at = now - timedelta(hours=25)

    response = _row_to_response(
        _schedule_row(last_fired_at=last_fired_at),
        latest_task_run=("running", last_fired_at),
        now=now,
    )

    assert response.is_expired is False
    assert response.expiration_grace_until is None
    assert response.last_run_status == "running"


def test_schedule_routes_report_latest_task_status(monkeypatch: object, tmp_path: Path) -> None:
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
                    agent_profiles={
                        "fast": {
                            "profile_id": "fast",
                            "description": "Fast responses",
                            "enabled": True,
                        }
                    },
                )
                schedule = await create_schedule(
                    session,
                    name="Heartbeat",
                    description=None,
                    schedule_type="interval",
                    interval_seconds=1800,
                    timezone="UTC",
                    agent_id="agent-1",
                    workflow_id=None,
                    task_template={},
                    created_by="user@example.com",
                )
                task = await create_task(
                    session,
                    created_by="user@example.com",
                    agent_id="agent-1",
                    title="Heartbeat run",
                    status="running",
                    source_type="scheduler",
                    source_ref=schedule.schedule_id,
                )
                await update_schedule_fire_state(
                    session,
                    schedule.schedule_id,
                    last_fired_at=task.created_at or datetime.now(UTC),
                    next_fire_at=None,
                    last_run_status="success",
                    consecutive_errors=0,
                )
                await session.commit()
                return schedule.schedule_id

        schedule_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        list_response = client.get("/api/v1/schedules", headers=headers)
        assert list_response.status_code == 200
        assert list_response.json()[0]["last_run_status"] == "running"

        detail_response = client.get(f"/api/v1/schedules/{schedule_id}", headers=headers)
        assert detail_response.status_code == 200
        assert detail_response.json()["last_run_status"] == "running"


def test_human_evaluation_round_trip_and_schedule_template(monkeypatch, tmp_path) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def seed() -> None:
            async with app.state.session_factory() as db:
                await create_user(
                    db,
                    email="owner@example.com",
                    name="Owner",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    db,
                    agent_id="agent-evaluation",
                    owner_email="owner@example.com",
                    name="Evaluation agent",
                    capabilities={"intaris_evaluation": "strict"},
                )
                await create_user(
                    db,
                    email="other@example.com",
                    name="Other",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="admin",
                )
                await db.commit()

        client.portal.call(seed)
        headers = _auth_headers(app, email="owner@example.com")
        updated = client.put(
            "/api/v1/agents/agent-evaluation",
            headers=headers,
            json={"capabilities": {"memory_backend": "none"}},
        )
        assert updated.status_code == 200
        assert updated.json()["capabilities"]["intaris_evaluation"] == "strict"
        invalid = client.put(
            "/api/v1/agents/agent-evaluation",
            headers=headers,
            json={"capabilities": {"intaris_evaluation": None}},
        )
        assert invalid.status_code == 400
        denied = client.put(
            "/api/v1/agents/agent-evaluation",
            headers=_auth_headers(app, email="other@example.com", role="admin"),
            json={"capabilities": {"intaris_evaluation": "legacy"}},
        )
        assert denied.status_code in (403, 404)
        created = client.post(
            "/api/v1/schedules",
            headers=headers,
            json={
                "name": "Evaluation canary",
                "agent_id": "agent-evaluation",
                "schedule_type": "cron",
                "cron_expr": "0 9 * * *",
                "enabled": False,
                "task_template": {
                    "title": "Canary",
                    "session_policy": {
                        "intaris_evaluation": "balanced",
                        "deny_policies": ["No push"],
                    },
                },
            },
        )
        assert created.status_code == 201
        schedule_id = created.json()["schedule_id"]
        assert created.json()["session_policy"]["intaris_evaluation"] == "balanced"
        retained = client.put(
            f"/api/v1/schedules/{schedule_id}", headers=headers, json={"name": "Renamed"}
        )
        assert retained.status_code == 200
        assert retained.json()["session_policy"]["intaris_evaluation"] == "balanced"
        cleared = client.put(
            f"/api/v1/schedules/{schedule_id}",
            headers=headers,
            json={"session_policy": {"intaris_evaluation": None, "deny_policies": ["No push"]}},
        )
        assert cleared.status_code == 200
        assert cleared.json()["session_policy"].get("intaris_evaluation") is None
        invalid_template = client.put(
            f"/api/v1/schedules/{schedule_id}",
            headers=headers,
            json={"task_template": {"session_policy": {"intaris_evaluation": "invalid-mode"}}},
        )
        assert invalid_template.status_code == 422


def test_schedule_create_rejects_other_user_workflow(monkeypatch: object, tmp_path: Path) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> None:
            async with app.state.session_factory() as session:
                await create_user(
                    session,
                    email="owner@example.com",
                    name="Owner",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_user(
                    session,
                    email="other@example.com",
                    name="Other",
                    password_hash=app.state.password_hasher.hash("password123"),
                    role="user",
                )
                await create_agent(
                    session,
                    agent_id="agent-1",
                    owner_email="owner@example.com",
                    name="Agent",
                    status="active",
                )
                await create_workflow(
                    session,
                    workflow_id="wf_other_schedule",
                    name="Other Schedule Workflow",
                    definition={
                        "workflow_id": "wf_other_schedule",
                        "name": "Other Schedule Workflow",
                        "steps": [{"name": "run", "type": "run"}],
                        "owner_email": "other@example.com",
                    },
                    is_system=False,
                    owner_email="other@example.com",
                )
                await session.commit()

        client.portal.call(_seed)

        response = client.post(
            "/api/v1/schedules",
            headers=_auth_headers(app, email="owner@example.com"),
            json={
                "name": "Schedule",
                "schedule_type": "cron",
                "cron_expr": "0 9 * * *",
                "agent_id": "agent-1",
                "workflow_id": "wf_other_schedule",
            },
        )

        assert response.status_code == 404


def test_schedule_agent_profile_round_trip(monkeypatch: object, tmp_path: Path) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> None:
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
                    agent_id="agent-1",
                    owner_email="owner@example.com",
                    name="Agent",
                    status="active",
                    agent_profiles={
                        "fast": {
                            "profile_id": "fast",
                            "description": "Fast responses",
                            "enabled": True,
                        },
                        "quality": {
                            "profile_id": "quality",
                            "description": "Quality responses",
                            "enabled": True,
                        },
                    },
                    default_agent_profile_id="fast",
                )
                await session.commit()

        client.portal.call(_seed)
        headers = _auth_headers(app, email="owner@example.com")

        create_response = client.post(
            "/api/v1/schedules",
            headers=headers,
            json={
                "name": "Profiled schedule",
                "schedule_type": "cron",
                "cron_expr": "0 9 * * *",
                "agent_id": "agent-1",
                "agent_profile_id": "fast",
                "task_template": {"title": "Profiled run"},
            },
        )
        assert create_response.status_code == 201
        schedule_id = create_response.json()["schedule_id"]
        assert create_response.json()["agent_profile_id"] == "fast"

        detail_response = client.get(f"/api/v1/schedules/{schedule_id}", headers=headers)
        assert detail_response.status_code == 200
        assert detail_response.json()["agent_profile_id"] == "fast"

        list_response = client.get("/api/v1/schedules", headers=headers)
        assert list_response.status_code == 200
        assert list_response.json()[0]["agent_profile_id"] == "fast"

        update_response = client.put(
            f"/api/v1/schedules/{schedule_id}",
            headers=headers,
            json={"agent_profile_id": "quality"},
        )
        assert update_response.status_code == 200
        assert update_response.json()["agent_profile_id"] == "quality"

        clear_response = client.put(
            f"/api/v1/schedules/{schedule_id}",
            headers=headers,
            json={"agent_profile_id": None},
        )
        assert clear_response.status_code == 200
        assert clear_response.json()["agent_profile_id"] is None


def test_schedule_precheck_round_trip(monkeypatch: object, tmp_path: Path) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> None:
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
                    agent_id="agent-1",
                    owner_email="owner@example.com",
                    name="Agent",
                    status="active",
                )
                await create_artifact_record(
                    session,
                    artifact_id=JOURNAL,
                    namespace="artifacts",
                    object_id=JOURNAL,
                    filename="journal.duckdb",
                    owner_email="owner@example.com",
                    owner_agent_id="agent-1",
                    purpose="artifact_write",
                    kind="file",
                    mime_type="application/x-duckdb",
                    size_bytes=1,
                    status="attached",
                    lineage_id=JOURNAL,
                )
                await session.commit()

        client.portal.call(_seed)
        headers = _auth_headers(app, email="owner@example.com")
        triggered = client.post(
            "/api/v1/schedules",
            headers=headers,
            json={
                "name": "Journal handler",
                "schedule_type": "trigger",
                "agent_id": "agent-1",
                "workflow_id": "system:general-task",
                "precheck": True,
                "trigger_lineages": [JOURNAL],
            },
        )
        assert triggered.status_code == 201
        assert {
            key: triggered.json()[key]
            for key in ("schedule_type", "next_fire_at", "trigger_lineages", "human_schedule")
        } == {
            "schedule_type": "trigger",
            "next_fire_at": None,
            "trigger_lineages": [JOURNAL],
            "human_schedule": "When its documents change",
        }
        # Triggers only request a precheck.
        without_precheck = client.put(
            f"/api/v1/schedules/{triggered.json()['schedule_id']}",
            headers=headers,
            json={"precheck": False},
        )
        assert without_precheck.status_code == 400
        # A rename from the edit form, which resends every timing field, keeps
        # the wake time a precheck set.
        wake = (datetime.now(UTC) + timedelta(minutes=25)).replace(microsecond=0)

        async def _wake_at() -> None:
            async with app.state.session_factory() as session:
                await update_schedule(session, triggered.json()["schedule_id"], next_fire_at=wake)
                await session.commit()

        client.portal.call(_wake_at)
        renamed = client.put(
            f"/api/v1/schedules/{triggered.json()['schedule_id']}",
            headers=headers,
            json={
                "name": "Journal handler (Lumi)",
                "description": None,
                "schedule_type": "trigger",
                "cron_expr": None,
                "interval_seconds": None,
                "one_shot_at": None,
                "timezone": triggered.json()["timezone"],
                "agent_id": "agent-1",
                "workflow_id": "system:general-task",
            },
        )
        assert renamed.status_code == 200
        # SQLite returns the stored UTC time without a zone.
        assert datetime.fromisoformat(renamed.json()["next_fire_at"]).replace(tzinfo=UTC) == wake
        # A conversion to a one-shot commits its own next fire with it, so a
        # check already moved to now cannot fire the one-shot early.
        one_shot_at = (datetime.now(UTC) + timedelta(hours=2)).replace(microsecond=0)
        wake = datetime.now(UTC) - timedelta(seconds=1)
        client.portal.call(_wake_at)
        converted = client.put(
            f"/api/v1/schedules/{triggered.json()['schedule_id']}",
            headers=headers,
            json={
                "schedule_type": "one_shot",
                "one_shot_at": one_shot_at.isoformat(),
                "trigger_lineages": [],
            },
        )
        assert converted.status_code == 200
        assert (
            datetime.fromisoformat(converted.json()["next_fire_at"]).replace(tzinfo=UTC)
            == one_shot_at
        )
        base = {
            "name": "Checked schedule",
            "schedule_type": "cron",
            "cron_expr": "0 9 * * *",
            "agent_id": "agent-1",
            "task_template": {"title": "Checked run"},
        }

        without_workflow = client.post(
            "/api/v1/schedules", headers=headers, json={**base, "precheck": True}
        )
        assert without_workflow.status_code == 400

        created = client.post(
            "/api/v1/schedules",
            headers=headers,
            json={**base, "workflow_id": "system:general-task", "precheck": True},
        )
        assert created.status_code == 201
        schedule = created.json()
        assert (schedule["precheck"], schedule["last_check_outcome"]) == (True, None)

        # null leaves the setting unchanged.
        unchanged = client.put(
            f"/api/v1/schedules/{schedule['schedule_id']}",
            headers=headers,
            json={"precheck": None},
        )
        assert unchanged.status_code == 200
        assert unchanged.json()["precheck"] is True

        disabled = client.put(
            f"/api/v1/schedules/{schedule['schedule_id']}",
            headers=headers,
            json={"precheck": False},
        )
        assert disabled.status_code == 200
        assert disabled.json()["precheck"] is False


def test_schedule_update_rejects_clearing_project_for_bound_workflow(
    monkeypatch: object, tmp_path: Path
) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> str:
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
                    agent_id="agent-1",
                    owner_email="owner@example.com",
                    name="Agent",
                    status="active",
                )
                project = await create_project(
                    session,
                    project_id="project-bound",
                    owner_email="owner@example.com",
                    name="Project",
                )
                await attach_project_workflow(session, project.project_id, "system:research")
                schedule = await create_schedule(
                    session,
                    created_by="owner@example.com",
                    agent_id="agent-1",
                    name="Schedule",
                    schedule_type="cron",
                    cron_expr="0 9 * * *",
                    task_template={"title": "Scheduled task"},
                    workflow_id="system:research",
                    project_id=project.project_id,
                )
                await session.commit()
                return schedule.schedule_id

        schedule_id = client.portal.call(_seed)

        response = client.put(
            f"/api/v1/schedules/{schedule_id}",
            headers=_auth_headers(app, email="owner@example.com"),
            json={"project_id": None},
        )

        assert response.status_code == 404


def test_schedule_routes_preserve_scheduler_failure_without_new_task(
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
                schedule = await create_schedule(
                    session,
                    name="Daily review",
                    description=None,
                    schedule_type="cron",
                    cron_expr="0 9 * * *",
                    timezone="UTC",
                    agent_id="agent-1",
                    workflow_id=None,
                    task_template={},
                    created_by="user@example.com",
                )
                await create_task(
                    session,
                    created_by="user@example.com",
                    agent_id="agent-1",
                    title="Previous run",
                    status="completed",
                    source_type="scheduler",
                    source_ref=schedule.schedule_id,
                )
                await update_schedule_fire_state(
                    session,
                    schedule.schedule_id,
                    last_fired_at=datetime.now(UTC) + timedelta(days=1),
                    next_fire_at=None,
                    last_run_status="failed",
                    consecutive_errors=1,
                )
                await session.commit()
                return schedule.schedule_id

        schedule_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        list_response = client.get("/api/v1/schedules", headers=headers)
        assert list_response.status_code == 200
        assert list_response.json()[0]["last_run_status"] == "failed"

        detail_response = client.get(f"/api/v1/schedules/{schedule_id}", headers=headers)
        assert detail_response.status_code == 200
        assert detail_response.json()["last_run_status"] == "failed"


def test_schedule_disable_response_keeps_latest_task_status(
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
                schedule = await create_schedule(
                    session,
                    name="Recurring check",
                    description=None,
                    schedule_type="interval",
                    interval_seconds=900,
                    timezone="UTC",
                    agent_id="agent-1",
                    workflow_id=None,
                    task_template={},
                    created_by="user@example.com",
                )
                task = await create_task(
                    session,
                    created_by="user@example.com",
                    agent_id="agent-1",
                    title="Active run",
                    status="running",
                    source_type="scheduler",
                    source_ref=schedule.schedule_id,
                )
                await update_schedule_fire_state(
                    session,
                    schedule.schedule_id,
                    last_fired_at=task.created_at or datetime.now(UTC),
                    next_fire_at=None,
                    last_run_status="success",
                    consecutive_errors=0,
                )
                await session.commit()
                return schedule.schedule_id

        schedule_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        disable_response = client.post(f"/api/v1/schedules/{schedule_id}/disable", headers=headers)
        assert disable_response.status_code == 200
        body = disable_response.json()
        assert body["enabled"] is False
        assert body["last_run_status"] == "running"


def test_schedule_status_ignores_other_users_tasks(monkeypatch: object, tmp_path: Path) -> None:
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
                await create_user(
                    session,
                    email="other@example.com",
                    name="Other User",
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
                await create_agent(
                    session,
                    agent_id="agent-2",
                    owner_email="other@example.com",
                    name="Agent 2",
                    status="active",
                )
                schedule = await create_schedule(
                    session,
                    name="Scoped status",
                    description=None,
                    schedule_type="interval",
                    interval_seconds=600,
                    timezone="UTC",
                    agent_id="agent-1",
                    workflow_id=None,
                    task_template={},
                    created_by="user@example.com",
                )
                task = await create_task(
                    session,
                    created_by="user@example.com",
                    agent_id="agent-1",
                    title="Owner task",
                    status="running",
                    source_type="scheduler",
                    source_ref=schedule.schedule_id,
                )
                await create_task(
                    session,
                    created_by="other@example.com",
                    agent_id="agent-2",
                    title="Foreign task",
                    status="failed",
                    source_type="scheduler",
                    source_ref=schedule.schedule_id,
                )
                await update_schedule_fire_state(
                    session,
                    schedule.schedule_id,
                    last_fired_at=task.created_at or datetime.now(UTC),
                    next_fire_at=None,
                    last_run_status="success",
                    consecutive_errors=0,
                )
                await session.commit()
                return schedule.schedule_id

        schedule_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        detail_response = client.get(f"/api/v1/schedules/{schedule_id}", headers=headers)
        assert detail_response.status_code == 200
        assert detail_response.json()["last_run_status"] == "running"


def test_schedule_list_filters_by_project(monkeypatch: object, tmp_path: Path) -> None:
    with _create_test_client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> tuple[str, str]:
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
                project_one = await create_project(
                    session,
                    project_id="project-one",
                    owner_email="user@example.com",
                    name="Project One",
                )
                project_two = await create_project(
                    session,
                    project_id="project-two",
                    owner_email="user@example.com",
                    name="Project Two",
                )
                first = await create_schedule(
                    session,
                    name="First schedule",
                    schedule_type="interval",
                    interval_seconds=600,
                    timezone="UTC",
                    agent_id="agent-1",
                    project_id=project_one.project_id,
                    task_template={},
                    next_fire_at=datetime.now(UTC) + timedelta(hours=1),
                    created_by="user@example.com",
                )
                await create_schedule(
                    session,
                    name="Second schedule",
                    schedule_type="interval",
                    interval_seconds=600,
                    timezone="UTC",
                    agent_id="agent-1",
                    project_id=project_two.project_id,
                    task_template={},
                    next_fire_at=datetime.now(UTC) + timedelta(hours=1),
                    created_by="user@example.com",
                )
                await session.commit()
                return project_one.project_id, first.schedule_id

        project_id, schedule_id = client.portal.call(_seed)

        response = client.get(
            "/api/v1/schedules",
            headers=_auth_headers(app, email="user@example.com"),
            params={"project_id": project_id},
        )

        assert response.status_code == 200
        body = response.json()
        assert [item["schedule_id"] for item in body] == [schedule_id]


def test_schedule_trigger_returns_created_task_id(monkeypatch: object, tmp_path: Path) -> None:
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
                schedule = await create_schedule(
                    session,
                    name="Manual trigger",
                    schedule_type="interval",
                    interval_seconds=600,
                    timezone="UTC",
                    agent_id="agent-1",
                    agent_profile_id="fast",
                    task_template={"title": "Triggered task"},
                    created_by="user@example.com",
                )
                await session.commit()
                return schedule.schedule_id

        schedule_id = client.portal.call(_seed)
        original_trigger_now = app.state.scheduler.trigger_now
        trigger_now_calls: list[str] = []

        async def _trigger_now(schedule_id: str) -> str | None:
            trigger_now_calls.append(schedule_id)
            return await original_trigger_now(schedule_id)

        async def _private_fire_must_not_run(_schedule_id: str) -> str | None:
            raise AssertionError("API manual trigger used _fire_schedule")

        app.state.scheduler.trigger_now = _trigger_now
        app.state.scheduler._fire_schedule = _private_fire_must_not_run

        response = client.post(
            f"/api/v1/schedules/{schedule_id}/trigger",
            headers=_auth_headers(app, email="user@example.com"),
        )

        assert response.status_code == 200
        body = response.json()
        assert body["task_id"].startswith("task_")
        assert body["schedule_id"] == schedule_id
        assert body["last_run_status"] in {"queued", "ready", "running"}
        assert trigger_now_calls == [schedule_id]

        async def _load_task_profile(task_id: str) -> str | None:
            async with app.state.session_factory() as session:
                task = await get_task(session, task_id)
                return task.agent_profile_id if task is not None else None

        assert client.portal.call(_load_task_profile, body["task_id"]) == "fast"


def test_project_response_counts_active_schedules(monkeypatch: object, tmp_path: Path) -> None:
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
                project = await create_project(
                    session,
                    project_id="project-counts",
                    owner_email="user@example.com",
                    name="Project Counts",
                )
                await create_schedule(
                    session,
                    name="Active schedule",
                    schedule_type="interval",
                    interval_seconds=600,
                    timezone="UTC",
                    agent_id="agent-1",
                    project_id=project.project_id,
                    task_template={},
                    next_fire_at=datetime.now(UTC) + timedelta(hours=1),
                    created_by="user@example.com",
                )
                await create_schedule(
                    session,
                    name="Expired one-shot",
                    schedule_type="one_shot",
                    one_shot_at=datetime.now(UTC) - timedelta(hours=1),
                    timezone="UTC",
                    agent_id="agent-1",
                    project_id=project.project_id,
                    task_template={},
                    next_fire_at=None,
                    created_by="user@example.com",
                )
                await create_schedule(
                    session,
                    name="Disabled schedule",
                    schedule_type="interval",
                    interval_seconds=600,
                    timezone="UTC",
                    agent_id="agent-1",
                    project_id=project.project_id,
                    task_template={},
                    enabled=False,
                    next_fire_at=datetime.now(UTC) + timedelta(hours=1),
                    created_by="user@example.com",
                )
                await session.commit()
                return project.project_id

        project_id = client.portal.call(_seed)
        headers = _auth_headers(app, email="user@example.com")

        list_response = client.get("/api/v1/projects", headers=headers)
        assert list_response.status_code == 200
        listed_project = next(
            item for item in list_response.json() if item["project_id"] == project_id
        )
        assert listed_project["active_schedule_count"] == 1

        detail_response = client.get(f"/api/v1/projects/{project_id}", headers=headers)
        assert detail_response.status_code == 200
        assert detail_response.json()["active_schedule_count"] == 1
