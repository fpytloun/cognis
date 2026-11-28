"""Stored step profiles: migration, bootstrap seeding, legacy import and replica refresh."""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from importlib import import_module

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import schema as sa_schema
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from cognis import json_codec as json
from cognis.api.models import StepProfileCreateRequest, StepProfileUpdateRequest
from cognis.bootstrap import run_schema_bootstrap
from cognis.core.management_access import ManagementActor
from cognis.core.step_profile_management import StepProfileManagement
from cognis.core.step_profiles import (
    DIRECT_DEFAULT_PROFILE_ID,
    SEED_STEP_PROFILES,
    SYSTEM_DEFAULT_PROFILE_ID,
    StepProfileRegistry,
    StepProfileUnavailableError,
)
from cognis.models.workflow import StepDefinition
from cognis.store.models import Agent as AgentRow
from cognis.store.models import Base, StepProfileRow, SystemAgentOverride
from cognis.store.models import Conversation as ConversationRow
from cognis.store.models import Schedule as ScheduleRow
from cognis.store.models import Task as TaskRow
from cognis.store.queries import (
    create_agent,
    create_conversation,
    create_schedule,
    create_task,
    create_user,
    create_workflow,
    get_setting,
    upsert_setting,
)
from cognis.store.step_profiles import read_step_profile_revision, seed_step_profiles

ADMIN = "admin@example.com"
OVERRIDES_KEY = "workflow.step_profile_overrides"
CUSTOM_KEY = "workflow.step_profiles_custom"


def _postgres_url() -> str | None:
    url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
    if not url:
        return None
    return make_url(url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)


@pytest_asyncio.fixture(
    params=[
        pytest.param("sqlite", id="sqlite"),
        pytest.param(
            "postgresql",
            id="postgresql",
            marks=pytest.mark.skipif(
                not os.environ.get("COGNIS_TEST_POSTGRES_URL"),
                reason="COGNIS_TEST_POSTGRES_URL is not configured",
            ),
        ),
    ]
)
async def engine(request: pytest.FixtureRequest, tmp_path) -> AsyncIterator[AsyncEngine]:
    if request.param == "sqlite":
        sqlite = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/profiles.db")
        try:
            yield sqlite
        finally:
            await sqlite.dispose()
        return
    url = _postgres_url()
    assert url is not None
    schema = f"step_profiles_{uuid.uuid4().hex}"
    admin = create_async_engine(url)
    scoped = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with admin.begin() as connection:
            await connection.execute(sa_schema.CreateSchema(schema))
        yield scoped
    finally:
        await scoped.dispose()
        async with admin.begin() as connection:
            await connection.execute(sa_schema.DropSchema(schema, cascade=True))
        await admin.dispose()


async def _rows(engine: AsyncEngine) -> dict[str, StepProfileRow]:
    async with async_sessionmaker(engine)() as session:
        rows = (await session.scalars(sa.select(StepProfileRow))).all()
        return {row.profile_id: row for row in rows}


async def _revision(engine: AsyncEngine) -> str:
    async with async_sessionmaker(engine)() as session:
        return await read_step_profile_revision(session)


async def _seed(engine: AsyncEngine) -> None:
    async with async_sessionmaker(engine)() as session:
        await seed_step_profiles(session)
        await session.commit()


def _seed_config(profile_id: str) -> dict[str, object]:
    return SEED_STEP_PROFILES[profile_id].config.model_dump(mode="json")


@pytest.mark.asyncio
async def test_bootstrap_seeds_system_profiles_idempotently(engine: AsyncEngine) -> None:
    await run_schema_bootstrap(engine)
    await run_schema_bootstrap(engine)
    await _seed(engine)
    first_revision = await _revision(engine)
    await _seed(engine)

    rows = await _rows(engine)
    assert set(rows) == set(SEED_STEP_PROFILES)
    for profile_id, row in rows.items():
        assert row.is_system and not row.customized
        assert row.config == _seed_config(profile_id)
    default = rows[SYSTEM_DEFAULT_PROFILE_ID].config
    assert default["all_tools"] is True
    assert {"source:local_mcp", "source:intaris_mcp", "manage_mcp", "memory_delete"} <= set(
        default["deferred"]
    )
    assert rows[DIRECT_DEFAULT_PROFILE_ID].config["agent_group_exposure"] == [
        "filesystem",
        "shell",
        "development",
        "web",
    ]
    assert first_revision != "0"
    # An unchanged store keeps its change token, so replicas do not reload.
    assert await _revision(engine) == first_revision


@pytest.mark.asyncio
async def test_bootstrap_resyncs_pristine_rows_and_keeps_customized_rows(
    engine: AsyncEngine,
) -> None:
    await run_schema_bootstrap(engine)
    await _seed(engine)
    async with async_sessionmaker(engine)() as session:
        pristine = await session.get(StepProfileRow, "system:review")
        customized = await session.get(StepProfileRow, "system:coding")
        assert pristine is not None and customized is not None
        pristine.config = {"matrix": {}}
        customized.config = {"matrix": {"web": ["read"]}}
        customized.customized = True
        await session.commit()
    before = await _revision(engine)

    await _seed(engine)

    rows = await _rows(engine)
    assert rows["system:review"].config == _seed_config("system:review")
    assert rows["system:coding"].config == {"matrix": {"web": ["read"]}}
    assert await _revision(engine) != before


@pytest.mark.asyncio
async def test_bootstrap_imports_legacy_settings_once(engine: AsyncEngine) -> None:
    await run_schema_bootstrap(engine)
    async with async_sessionmaker(engine)() as session:
        await upsert_setting(
            session,
            key=OVERRIDES_KEY,
            value={
                DIRECT_DEFAULT_PROFILE_ID: {
                    "name": "Edited direct",
                    "mode": "soft",
                    "config": {"matrix": {"lsp": ["read"]}},
                },
                "system:unknown": {"name": "Ignored", "mode": "soft", "config": {}},
            },
            category="workflow",
        )
        await upsert_setting(
            session,
            key=CUSTOM_KEY,
            value={
                "readonly-web": {
                    "name": "Read-only web",
                    "mode": "hard",
                    "config": {"tool_overrides": {"include": ["web_search"]}},
                },
                "broken": {"name": "Broken", "mode": "not-a-mode"},
                # The settings-backed API never bounded names.
                "long-name": {"name": "n" * 300, "mode": "soft", "config": {}},
            },
            category="workflow",
        )
        await session.commit()

    await _seed(engine)
    await _seed(engine)

    rows = await _rows(engine)
    direct = rows[DIRECT_DEFAULT_PROFILE_ID]
    assert direct.customized and direct.name == "Edited direct"
    # Legacy group keys are normalized and the ID-keyed core-group rule survives.
    assert direct.config["matrix"] == {"filesystem": ["read"]}
    assert direct.config["agent_group_exposure"] == ["filesystem", "shell", "development", "web"]
    custom = rows["readonly-web"]
    assert not custom.is_system and custom.mode == "hard"
    assert custom.config["tool_overrides"]["include"] == ["web_search"]
    assert "broken" not in rows and "system:unknown" not in rows
    assert rows["long-name"].name == "n" * 300
    async with async_sessionmaker(engine)() as session:
        assert await get_setting(session, OVERRIDES_KEY) is None
        assert await get_setting(session, CUSTOM_KEY) is None


@pytest.mark.asyncio
async def test_conflicting_legacy_edit_is_kept_beside_the_table_edit(engine: AsyncEngine) -> None:
    """Both releases edited one profile during a rollout: neither edit is lost."""

    await run_schema_bootstrap(engine)
    await _seed(engine)
    async with async_sessionmaker(engine)() as session:
        row = await session.get(StepProfileRow, "system:review")
        assert row is not None
        row.config = {"matrix": {"web": ["read"]}}
        row.customized = True
        await upsert_setting(
            session,
            key=OVERRIDES_KEY,
            value={
                "system:review": {
                    "name": "Review",
                    "mode": "soft",
                    "config": {"matrix": {"filesystem": ["read"]}},
                }
            },
            category="workflow",
        )
        await session.commit()

    await _seed(engine)
    await _seed(engine)

    rows = await _rows(engine)
    assert rows["system:review"].config == {"matrix": {"web": ["read"]}}
    copies = [row for profile_id, row in rows.items() if profile_id.startswith("legacy-")]
    assert len(copies) == 1
    assert not copies[0].is_system
    assert copies[0].config["matrix"] == {"filesystem": ["read"]}
    assert copies[0].name == "Review (pre-upgrade edit)"

    # A later rename through an old replica (same rules) is a distinct edit.
    async with async_sessionmaker(engine)() as session:
        await upsert_setting(
            session,
            key=OVERRIDES_KEY,
            value={
                "system:review": {
                    "name": "Renamed review",
                    "mode": "soft",
                    "config": {"matrix": {"filesystem": ["read"]}},
                }
            },
            category="workflow",
        )
        await session.commit()
    await _seed(engine)

    names = sorted(
        row.name
        for profile_id, row in (await _rows(engine)).items()
        if profile_id.startswith("legacy-")
    )
    assert names == ["Renamed review (pre-upgrade edit)", "Review (pre-upgrade edit)"]

    # An admin edits the first copy, then an old replica resubmits that same edit.
    first_copy = next(
        profile_id
        for profile_id, row in (await _rows(engine)).items()
        if row.name == "Review (pre-upgrade edit)"
    )
    async with async_sessionmaker(engine)() as session:
        edited = await session.get(StepProfileRow, first_copy)
        assert edited is not None
        edited.config = {"matrix": {}}
        await upsert_setting(
            session,
            key=CUSTOM_KEY,
            value={},
            category="workflow",
        )
        await upsert_setting(
            session,
            key=OVERRIDES_KEY,
            value={
                "system:review": {
                    "name": "Review",
                    "mode": "soft",
                    "config": {"matrix": {"filesystem": ["read"]}},
                }
            },
            category="workflow",
        )
        await session.commit()
    await _seed(engine)

    rows = await _rows(engine)
    assert rows[first_copy].config == {"matrix": {}}
    assert rows[f"{first_copy}-1"].config["matrix"] == {"filesystem": ["read"]}
    assert all(len(profile_id) <= 80 for profile_id in rows)


@pytest.mark.asyncio
async def test_registry_on_another_replica_observes_a_mutation(engine: AsyncEngine) -> None:
    await run_schema_bootstrap(engine)
    async with async_sessionmaker(engine)() as session:
        await create_user(session, email=ADMIN, name="Admin", role="admin", password_hash="x")
        await session.commit()
    await _seed(engine)
    factory = async_sessionmaker(engine)
    writer = StepProfileManagement(factory, await StepProfileRegistry.from_session_factory(factory))
    reader = await StepProfileRegistry.from_session_factory(factory)
    step = StepDefinition(name="work", type="run", prompt="", step_profile_id="readonly")
    # Not created yet: the reference fails clearly instead of meaning "no rules".
    with pytest.raises(StepProfileUnavailableError, match="'readonly' is no longer available"):
        reader.resolve_step_profile(step)

    snapshot = await writer.read()
    await writer.mutate(
        ManagementActor(ADMIN, "admin"),
        "create",
        "readonly",
        StepProfileCreateRequest(
            profile_id="readonly",
            name="Read only",
            mode="hard",
            config={"tool_overrides": {"include": ["read"]}},
        ),
        expected_revision=snapshot["revision"],
    )
    await reader.ensure_current()

    resolved = reader.resolve_step_profile(step)
    assert resolved.profile_id == "readonly"
    assert resolved.config.tool_overrides.include == ["read"]


@pytest.mark.asyncio
async def test_update_from_an_older_client_keeps_rules_it_does_not_send(
    engine: AsyncEngine,
) -> None:
    await run_schema_bootstrap(engine)
    async with async_sessionmaker(engine)() as session:
        await create_user(session, email=ADMIN, name="Admin", role="admin", password_hash="x")
        await session.commit()
    await _seed(engine)
    factory = async_sessionmaker(engine)
    management = StepProfileManagement(
        factory, await StepProfileRegistry.from_session_factory(factory)
    )
    seed = SEED_STEP_PROFILES[DIRECT_DEFAULT_PROFILE_ID].config.model_dump(mode="json")
    legacy_payload = {key: seed[key] for key in ("matrix", "tool_overrides", "allow_tool_search")}

    updated = await management.mutate(
        ManagementActor(ADMIN, "admin"),
        "update",
        DIRECT_DEFAULT_PROFILE_ID,
        StepProfileUpdateRequest(name="Direct", mode="soft", config=legacy_payload),
    )

    assert updated.has_override
    assert updated.config["agent_group_exposure"] == ["filesystem", "shell", "development", "web"]
    reset = await management.mutate(
        ManagementActor(ADMIN, "admin"), "reset", DIRECT_DEFAULT_PROFILE_ID
    )
    assert not reset.has_override and reset.name == "Direct default"


def _legacy_settings(sync: sa.Connection) -> dict[str, object]:
    rows = sync.execute(
        sa.text("SELECT key, value FROM settings WHERE key IN (:a, :b)"),
        {"a": OVERRIDES_KEY, "b": CUSTOM_KEY},
    ).all()
    return {key: json.loads(value) if isinstance(value, str) else value for key, value in rows}


@pytest.mark.asyncio
async def test_migration_downgrade_returns_profiles_to_legacy_settings() -> None:
    migration = import_module("cognis.store.migrations.versions.198_step_profiles_table")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

            def exercise(sync: sa.Connection) -> None:
                now = datetime.now(UTC)
                rows = [
                    ("custom-a", "Custom A", "hard", {"matrix": {}}, False, False),
                    ("system:review", "Review edited", "soft", {"matrix": {}}, True, True),
                    ("system:coding", "Coding", "soft", {"matrix": {}}, True, False),
                ]
                for profile_id, name, mode, config, is_system, customized in rows:
                    sync.execute(
                        sa.insert(StepProfileRow.__table__).values(
                            profile_id=profile_id,
                            name=name,
                            description="",
                            mode=mode,
                            config=config,
                            is_system=is_system,
                            customized=customized,
                            revision=1,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()  # bootstrap already created the table: no-op
                    migration.downgrade()
                assert not sa.inspect(sync).has_table("step_profiles")
                assert _legacy_settings(sync) == {
                    OVERRIDES_KEY: {
                        "system:review": {
                            "name": "Review edited",
                            "mode": "soft",
                            "config": {"matrix": {}},
                        }
                    },
                    CUSTOM_KEY: {
                        "custom-a": {"name": "Custom A", "mode": "hard", "config": {"matrix": {}}}
                    },
                }
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()
                assert sa.inspect(sync).has_table("step_profiles")

            await connection.run_sync(exercise)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("occupant", ["none", "legacy", "table"])
async def test_migration_downgrade_keeps_both_edits_of_one_profile(occupant: str) -> None:
    """Rollback after both releases edited one profile keeps both versions and every ID."""

    migration = import_module("cognis.store.migrations.versions.198_step_profiles_table")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    legacy_review = {"name": "Review", "mode": "soft", "config": {"matrix": {"web": ["read"]}}}
    stored_review = {
        "name": "Stored",
        "mode": "soft",
        "config": {"matrix": {"filesystem": ["read"]}},
    }
    archive_id = (
        "stored-system-review-"
        + hashlib.sha256(
            json.dumps(["system:review", stored_review], sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
    )
    # An archive from an earlier rollback that an admin has edited since; after
    # a re-upgrade it is a table custom profile that workflows may reference.
    earlier_archive = {"name": "Earlier archive", "mode": "hard", "config": {}}
    legacy_custom = {archive_id: earlier_archive} if occupant == "legacy" else {}
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

            def exercise(sync: sa.Connection) -> None:
                now = datetime.now(UTC)
                sync.execute(
                    sa.text(
                        "INSERT INTO settings (key, category, value, updated_at) "
                        "VALUES (:key, 'workflow', :value, :now)"
                    ),
                    {
                        "key": OVERRIDES_KEY,
                        "value": json.dumps({"system:review": legacy_review}),
                        "now": now,
                    },
                )
                if legacy_custom:
                    sync.execute(
                        sa.text(
                            "INSERT INTO settings (key, category, value, updated_at) "
                            "VALUES (:key, 'workflow', :value, :now)"
                        ),
                        {"key": CUSTOM_KEY, "value": json.dumps(legacy_custom), "now": now},
                    )
                table_rows = [
                    ("system:review", "Stored", "soft", {"matrix": {"filesystem": ["read"]}}, True),
                    ("system:default", "Stored", "soft", {"all_tools": True, "deferred": []}, True),
                ]
                if occupant == "table":
                    # Inserted after the conflicting row, so it is read after it too.
                    table_rows.append((archive_id, "Earlier archive", "hard", {}, False))
                for profile_id, name, mode, config, is_system in table_rows:
                    sync.execute(
                        sa.insert(StepProfileRow.__table__).values(
                            profile_id=profile_id,
                            name=name,
                            description="",
                            mode=mode,
                            config=config,
                            is_system=is_system,
                            customized=is_system,
                            revision=2,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                with Operations.context(MigrationContext.configure(sync)):
                    migration.downgrade()
                documents = _legacy_settings(sync)
                assert documents[OVERRIDES_KEY]["system:review"] == legacy_review
                assert documents[OVERRIDES_KEY]["system:default"]["config"] == {
                    "all_tools": True,
                    "deferred": [],
                }
                archived = {**stored_review, "name": "Stored (stored edit)"}
                if occupant != "none":
                    assert documents[CUSTOM_KEY] == {
                        archive_id: earlier_archive,
                        f"{archive_id}-1": archived,
                    }
                else:
                    assert documents[CUSTOM_KEY] == {archive_id: archived}

            await connection.run_sync(exercise)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("table_profile", [False, True], ids=["documents-only", "both-sources"])
async def test_migration_downgrade_keeps_documents_no_controller_imported(
    table_profile: bool,
) -> None:
    """Rolling back keeps profiles an old controller wrote that were never imported."""

    migration = import_module("cognis.store.migrations.versions.198_step_profiles_table")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    legacy_custom = {"keep-me": {"name": "Keep me", "mode": "soft", "config": {}}}
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

            def exercise(sync: sa.Connection) -> None:
                sync.execute(
                    sa.text(
                        "INSERT INTO settings (key, category, value, updated_at) "
                        "VALUES (:key, 'workflow', :value, :now)"
                    ),
                    {"key": CUSTOM_KEY, "value": json.dumps(legacy_custom), "now": datetime.now()},
                )
                expected = dict(legacy_custom)
                if table_profile:
                    now = datetime.now(UTC)
                    sync.execute(
                        sa.insert(StepProfileRow.__table__).values(
                            profile_id="table-only",
                            name="Table only",
                            description="",
                            mode="hard",
                            config={"matrix": {}},
                            is_system=False,
                            customized=False,
                            revision=1,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    expected["table-only"] = {
                        "name": "Table only",
                        "mode": "hard",
                        "config": {"matrix": {}},
                    }
                with Operations.context(MigrationContext.configure(sync)):
                    migration.downgrade()
                assert _legacy_settings(sync) == {CUSTOM_KEY: expected}

            await connection.run_sync(exercise)
    finally:
        await engine.dispose()


_REFERENCE_TABLES = ("tasks", "schedules", "conversations")


def _reference_columns(sync: sa.Connection) -> dict[str, bool]:
    inspector = sa.inspect(sync)
    return {
        table: "step_profile_id" in {column["name"] for column in inspector.get_columns(table)}
        for table in _REFERENCE_TABLES
    }


@pytest.mark.asyncio
async def test_reference_columns_bootstrap_and_migration_are_idempotent(
    engine: AsyncEngine,
) -> None:
    """Migration 200 and its bootstrap add nullable step_profile_id columns."""

    migration = import_module("cognis.store.migrations.versions.200_step_profile_references")
    async with engine.begin() as connection:
        for table in _REFERENCE_TABLES:
            # The previous schema: the tables exist without the new column.
            await connection.execute(sa.text(f"CREATE TABLE {table} (id VARCHAR PRIMARY KEY)"))
            await connection.execute(sa.text(f"INSERT INTO {table} (id) VALUES ('existing')"))

        def migrate(sync: sa.Connection) -> None:
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()
                migration.upgrade()
            assert _reference_columns(sync) == dict.fromkeys(_REFERENCE_TABLES, True)
            for table in _REFERENCE_TABLES:
                value = sync.execute(sa.text(f"SELECT step_profile_id FROM {table}")).scalar_one()
                assert value is None
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()
            assert _reference_columns(sync) == dict.fromkeys(_REFERENCE_TABLES, False)

        await connection.run_sync(migrate)

    from cognis.bootstrap import _ensure_step_profile_reference_columns

    async with engine.begin() as connection:
        await connection.run_sync(_ensure_step_profile_reference_columns)
        await connection.run_sync(_ensure_step_profile_reference_columns)
        assert await connection.run_sync(_reference_columns) == dict.fromkeys(
            _REFERENCE_TABLES, True
        )


async def _management(engine: AsyncEngine) -> StepProfileManagement:
    await run_schema_bootstrap(engine)
    factory = async_sessionmaker(engine)
    async with factory() as session:
        await create_user(session, email=ADMIN, name="Admin", role="admin", password_hash="x")
        await seed_step_profiles(session)
        await session.commit()
    return StepProfileManagement(factory, await StepProfileRegistry.from_session_factory(factory))


async def _create_custom(management: StepProfileManagement, profile_id: str) -> None:
    await management.mutate(
        ManagementActor(ADMIN, "admin"),
        "create",
        profile_id,
        StepProfileCreateRequest(
            profile_id=profile_id,
            name=profile_id,
            description=f"{profile_id} rules",
            mode="hard",
            config={"tool_overrides": {"include": ["read"]}},
        ),
    )


@pytest.mark.asyncio
async def test_profile_in_use_is_protected_and_can_move_to_a_replacement(
    engine: AsyncEngine,
) -> None:
    management = await _management(engine)
    await _create_custom(management, "in-use")
    await _create_custom(management, "spare")
    factory = async_sessionmaker(engine)
    async with factory() as session:
        await create_agent(
            session,
            agent_id="agent-1",
            owner_email=ADMIN,
            name="Agent",
            tools={"step_profile_id": "in-use", "tool_groups": []},
        )
        task = await create_task(
            session,
            created_by=ADMIN,
            agent_id="agent-1",
            title="Profiled",
            status="queued",
            step_profile_id="in-use",
        )
        done = await create_task(
            session,
            created_by=ADMIN,
            agent_id="agent-1",
            title="Finished",
            status="completed",
            step_profile_id="in-use",
        )
        schedule = await create_schedule(
            session,
            name="Nightly",
            interval_seconds=3600,
            schedule_type="interval",
            agent_id="agent-1",
            task_template={"title": "Nightly"},
            step_profile_id="in-use",
            created_by=ADMIN,
        )
        conversation = await create_conversation(session, ADMIN, "agent-1", "web")
        conversation.step_profile_id = "in-use"
        ids = {
            "task": task.task_id,
            "done": done.task_id,
            "schedule": schedule.schedule_id,
            "conversation": conversation.conversation_id,
        }
        await session.commit()

    listed = {item.profile_id: item for item in (await management.read())["profiles"]}
    assert listed["in-use"].usage == {"agents": 1, "tasks": 1, "schedules": 1, "conversations": 1}
    assert listed["spare"].usage == {}
    actor = ManagementActor(ADMIN, "admin")
    with pytest.raises(HTTPException) as blocked:
        await management.mutate(actor, "reset", "in-use")
    assert blocked.value.status_code == 409
    assert blocked.value.detail["details"]["replaceable"] is True
    assert blocked.value.detail["details"]["references"]["tasks"] == [ids["task"]]
    # Another admin learns that the profile is used, not which resources use it.
    other = await management.references(
        ManagementActor("other-admin@example.com", "admin"), "in-use"
    )
    assert other == {
        "counts": {"agents": 1, "tasks": 1, "schedules": 1, "conversations": 1},
        "references": {},
        "replaceable": True,
    }

    await management.mutate(actor, "reset", "in-use", replacement_profile_id="spare")

    async with factory() as session:
        assert await session.get(StepProfileRow, "in-use") is None
        agent = await session.get(AgentRow, "agent-1")
        assert agent is not None and agent.tools == {"step_profile_id": "spare", "tool_groups": []}
        assert (await session.get(TaskRow, ids["task"])).step_profile_id == "spare"
        # Finished tasks keep their historical reference.
        assert (await session.get(TaskRow, ids["done"])).step_profile_id == "in-use"
        assert (await session.get(ScheduleRow, ids["schedule"])).step_profile_id == "spare"
        moved = await session.get(ConversationRow, ids["conversation"])
        assert moved.step_profile_id == "spare"


@pytest.mark.asyncio
async def test_system_agent_overrides_and_archived_chats_count_and_move(
    engine: AsyncEngine,
) -> None:
    management = await _management(engine)
    await _create_custom(management, "in-use")
    await _create_custom(management, "spare")
    factory = async_sessionmaker(engine)
    async with factory() as session:
        session.add(
            SystemAgentOverride(
                override_id="ov-1",
                owner_email=ADMIN,
                agent_id="system:researcher",
                tools_override={"step_profile_id": "in-use", "disabled_tools": ["bash"]},
            )
        )
        await create_agent(session, agent_id="agent-1", owner_email=ADMIN, name="Agent")
        # An archived chat can be restored and would then run under the profile.
        archived = await create_conversation(session, ADMIN, "agent-1", "web")
        archived.status = "archived"
        archived.step_profile_id = "in-use"
        archived_id = archived.conversation_id
        gone = await create_conversation(session, ADMIN, "agent-1", "web")
        gone.status = "deleted"
        gone.step_profile_id = "in-use"
        await session.commit()

    listed = {item.profile_id: item for item in (await management.read())["profiles"]}
    assert listed["in-use"].usage == {"system_agent_overrides": 1, "conversations": 1}
    actor = ManagementActor(ADMIN, "admin")
    with pytest.raises(HTTPException) as blocked:
        await management.mutate(actor, "reset", "in-use")
    assert blocked.value.detail["details"]["references"] == {
        "system_agent_overrides": ["system:researcher"],
        "conversations": [archived_id],
    }

    await management.mutate(actor, "reset", "in-use", replacement_profile_id="spare")

    async with factory() as session:
        override = await session.get(SystemAgentOverride, "ov-1")
        assert override.tools_override == {"step_profile_id": "spare", "disabled_tools": ["bash"]}
        assert (await session.get(ConversationRow, archived_id)).step_profile_id == "spare"


@pytest.mark.asyncio
async def test_replacement_keeps_a_task_that_finished_after_the_deletion_scan(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cognis.core import step_profile_management

    management = await _management(engine)
    await _create_custom(management, "in-use")
    await _create_custom(management, "spare")
    async with async_sessionmaker(engine)() as session:
        await create_agent(session, agent_id="agent-1", owner_email=ADMIN, name="Agent")
        task = await create_task(
            session,
            created_by=ADMIN,
            agent_id="agent-1",
            title="Running",
            status="running",
            step_profile_id="in-use",
        )
        task_id = task.task_id
        await session.commit()
    scan = step_profile_management.find_step_profile_references

    async def scan_then_finish(session: AsyncSession) -> dict:
        found = await scan(session)
        # The task finishes between the scan and the replacement update.
        await session.execute(
            sa.update(TaskRow).where(TaskRow.task_id == task_id).values(status="completed")
        )
        return found

    monkeypatch.setattr(step_profile_management, "find_step_profile_references", scan_then_finish)

    await management.mutate(
        ManagementActor(ADMIN, "admin"), "reset", "in-use", replacement_profile_id="spare"
    )

    async with async_sessionmaker(engine)() as session:
        finished = await session.get(TaskRow, task_id)
        assert finished.status == "completed"
        assert finished.step_profile_id == "in-use"


@pytest.mark.asyncio
async def test_workflow_reference_blocks_deletion_even_with_a_replacement(
    engine: AsyncEngine,
) -> None:
    management = await _management(engine)
    await _create_custom(management, "pinned")
    await _create_custom(management, "spare")
    pinned_step = {"steps": [{"name": "s", "type": "run", "step_profile_id": "pinned"}]}
    async with async_sessionmaker(engine)() as session:
        await create_workflow(
            session, workflow_id="wf-1", name="Pinned", owner_email=ADMIN, definition=pinned_step
        )
        await create_agent(session, agent_id="agent-1", owner_email=ADMIN, name="Agent")
        await create_user(
            session, email="someone@example.com", name="Someone", role="user", password_hash="x"
        )
        # A paused task pinned a workflow revision that still names the profile,
        # although the workflow has since been edited not to.
        await create_task(
            session,
            created_by="someone@example.com",
            agent_id="agent-1",
            title="Paused",
            status="paused",
            workflow_state={"effective_workflow_definition": pinned_step},
        )
        # A chat continued from a task step keeps the step's profile; a
        # conversation's context data is its platform data (as the fork writes it).
        chat = await create_conversation(
            session,
            ADMIN,
            "agent-1",
            "web",
            context_data={"forked_from": "task_step", "step_profile_id": "pinned"},
        )
        chat_id = chat.conversation_id
        await session.commit()

    with pytest.raises(HTTPException) as blocked:
        await management.mutate(
            ManagementActor(ADMIN, "admin"), "reset", "pinned", replacement_profile_id="spare"
        )

    assert blocked.value.status_code == 409
    assert blocked.value.detail["details"] == {
        "counts": {"workflows": 1, "task_workflows": 1, "task_step_chats": 1},
        "references": {"workflows": ["wf-1"], "task_step_chats": [chat_id]},
        "replaceable": False,
    }


@pytest.mark.asyncio
async def test_duplicate_copies_every_rule_into_a_custom_profile(engine: AsyncEngine) -> None:
    management = await _management(engine)

    copied = await management.duplicate(
        ManagementActor(ADMIN, "admin"), DIRECT_DEFAULT_PROFILE_ID, "chat-copy", None
    )

    source = management.registry.get_definition(DIRECT_DEFAULT_PROFILE_ID)
    assert copied.profile_id == "chat-copy" and copied.is_custom and not copied.is_system
    assert copied.name == f"{source.name} copy"
    assert copied.description == source.description
    assert copied.mode == str(source.mode)
    assert copied.config == source.config.model_dump(mode="json")
    assert copied.config["agent_group_exposure"] == ["filesystem", "shell", "development", "web"]


@pytest.mark.asyncio
async def test_full_bootstrap_creates_reference_columns(engine: AsyncEngine) -> None:
    await run_schema_bootstrap(engine)
    await run_schema_bootstrap(engine)
    async with engine.connect() as connection:
        assert await connection.run_sync(_reference_columns) == dict.fromkeys(
            _REFERENCE_TABLES, True
        )
