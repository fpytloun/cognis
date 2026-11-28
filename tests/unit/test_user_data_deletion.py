"""Admin "delete user data" through the real route on SQLite with foreign keys on."""

from __future__ import annotations

import enum
import itertools
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from cognis.api.app import create_app
from cognis.core.user_deletion import (
    ATTRIBUTION_FOREIGN_KEYS,
    KEPT_ATTRIBUTION_COLUMNS,
    OWNER_COLUMNS_WITHOUT_FK,
    UserDeletionError,
    delete_user_data,
    user_columns,
)
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Base
from cognis.store.queries import create_user, disable_user

VICTIM = "victim@example.com"
OTHER = "other@example.com"
ADMIN = "admin@example.com"
_counter = itertools.count(1)


def _client(monkeypatch: Any, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")
    return TestClient(create_app())


async def _users(session: Any, *emails: str) -> None:
    for email in emails:
        role = "admin" if email == ADMIN else "user"
        await create_user(session, email=email, name=email, password_hash="hash", role=role)


def _admin(app: Any) -> dict[str, str]:
    token = app.state.auth_provider.sign_access_token(ADMIN, "Admin", "admin")
    return {"Authorization": f"Bearer {token}"}


def _allowed(table: sa.Table) -> dict[str, str]:
    """First value a simple ``col IN (...)`` or ``col = '...'`` check constraint accepts."""
    allowed: dict[str, str] = {}
    for constraint in table.constraints:
        if isinstance(constraint, sa.CheckConstraint):
            match = re.match(r"^(\w+) (?:IN \(|= )'([^']+)'", str(constraint.sqltext))
            if match:
                allowed[match.group(1)] = match.group(2)
    return allowed


def _value(column: sa.Column[Any]) -> Any:
    allowed = _allowed(column.table).get(column.name)
    if allowed is not None:
        return allowed
    kind = column.type
    if isinstance(kind, sa.Enum) and kind.enums:
        return kind.enums[0]
    python_type: Any
    try:
        python_type = kind.python_type
    except NotImplementedError:
        python_type = str
    if python_type is bool:
        return False
    if python_type is int:
        return next(_counter)
    if python_type is float:
        return 0.0
    if python_type is datetime:
        return datetime.now(UTC)
    if python_type is dict:
        return {}
    if python_type is list:
        return []
    if python_type is bytes:
        return b""
    if isinstance(python_type, type) and issubclass(python_type, enum.Enum):
        return next(iter(python_type))
    value = f"{column.table.name}.{column.name}.{next(_counter)}"
    length = getattr(kind, "length", None)
    # Keep the unique counter suffix when a sized column truncates the name.
    return value if not length or len(value) <= length else value[-length:]


async def _insert(
    conn: AsyncConnection,
    table: sa.Table,
    owner: str,
    created: dict[str, dict[str, Any]],
    overrides: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Insert one row with every user column set to ``owner``, creating parents first."""
    if table.name in created:
        return created[table.name]
    values: dict[str, Any] = dict(overrides.get(table.name, {}))
    for column in table.columns:
        if column.name in values:
            continue
        user_fk = any(fk.column.table.name == "users" for fk in column.foreign_keys)
        if user_fk or column.name in _names(table):
            values[column.name] = owner
            continue
        parent_fk = next((fk for fk in column.foreign_keys if fk.column.table is not table), None)
        if parent_fk is not None:
            if column.nullable:
                continue
            parent = await _insert(conn, parent_fk.column.table, owner, created, overrides)
            values[column.name] = parent[parent_fk.column.name]
            continue
        has_default = column.default is not None or column.server_default is not None
        constrained = column.name in _allowed(table)
        if column.nullable or (has_default and not column.primary_key and not constrained):
            continue
        if column.autoincrement is True and column.primary_key:
            continue
        values[column.name] = _value(column)
    result = await conn.execute(sa.insert(table).values(values))
    if result.inserted_primary_key:
        for column, key in zip(
            table.primary_key.columns, result.inserted_primary_key, strict=False
        ):
            values.setdefault(column.name, key)
    created[table.name] = values
    return values


def _names(table: sa.Table) -> set[str]:
    return {column.name for column in user_columns(table)}


def _user_tables() -> list[sa.Table]:
    return [
        table
        for table in Base.metadata.sorted_tables
        if table.name != "users" and not table.name.startswith("recording") and user_columns(table)
    ]


def test_every_user_identifying_column_is_classified() -> None:
    named = {"author_id", "actor_id", "principal_id", "user_id"}
    unclassified = [
        f"{table.name}.{column.name}"
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if ("email" in column.name or column.name.endswith("_by") or column.name in named)
        and column.name not in _names(table)
        and not table.name.startswith(("recording", "usage_"))
        and (table.name, column.name) != ("users", "email")
    ]
    assert unclassified == []
    stale = [
        key
        for key in OWNER_COLUMNS_WITHOUT_FK | KEPT_ATTRIBUTION_COLUMNS | ATTRIBUTION_FOREIGN_KEYS
        if key[0] not in Base.metadata.tables or key[1] not in Base.metadata.tables[key[0]].c
    ]
    assert stale == []


async def _assert_every_owned_row_is_removed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    async with factory() as session:
        await _users(session, VICTIM, OTHER, ADMIN)
        await session.commit()
    async with factory() as session:
        conn = await session.connection()
        created: dict[str, dict[str, Any]] = {}
        # One row in every table that names a user, all owned by the victim, except
        # a project of another user in which the victim's membership was revoked.
        overrides: dict[str, dict[str, Any]] = {
            "projects": {"owner_email": OTHER},
            "project_grants": {
                "grantee_user_email": VICTIM,
                "granted_by": OTHER,
                "revoked_at": datetime.now(UTC),
            },
        }
        for table in _user_tables():
            if not table.name.startswith("project"):
                await _insert(conn, table, VICTIM, created, overrides)
        tables = Base.metadata.tables
        await conn.execute(
            sa.update(tables["artifact_grants"]).values(agent_id=created["agents"]["agent_id"])
        )
        await _insert(conn, tables["project_grants"], VICTIM, created, overrides)
        # Feedback rows that name the subject only by value (no foreign key).
        subject_id = created["feedback_subjects"]["subject_id"]
        for name in ("feedback_audit", "feedback_preferences", "feedback_staging_items"):
            await conn.execute(sa.update(tables[name]).values(subject_id=subject_id))
        await conn.execute(
            sa.update(tables["feedback_anchor_mappings"]).values(target_subject_id=subject_id)
        )
        for table in Base.metadata.sorted_tables:
            if "project_id" in table.c and table.c.project_id.nullable:
                await conn.execute(sa.update(table).values(project_id=None))
        recording = await _insert(
            conn, tables["recordings"], VICTIM, created, {"recordings": {"owner_email": VICTIM}}
        )
        # One staged payload per feedback payload reference, plus an orphan.
        payload_ids = {
            row[column.name]
            for table_name, row in created.items()
            if table_name.startswith("feedback_")
            for column in tables[table_name].columns
            if column.name.endswith("payload_id") and row.get(column.name)
        } | {"fbp-orphan"}
        for payload_id in payload_ids:
            await conn.execute(
                sa.insert(tables["feedback_payloads"]).values(
                    payload_id=payload_id,
                    owner_id=VICTIM,
                    digest="d",
                    mime_type="application/json",
                    size_bytes=1,
                    adopted=True,
                    created_at=datetime.now(UTC),
                )
            )
        await disable_user(session, VICTIM, disabled_by=ADMIN)
        await session.commit()

    store = MagicMock()
    async with factory() as session:
        deleted = await delete_user_data(session, VICTIM, actor_email=ADMIN, artifact_store=store)
        await session.commit()
    assert deleted["agents"] == 1
    assert deleted["artifacts"] == 1
    assert deleted["recordings"] == 1
    deliverable = created["deliverables"]
    removed_objects = {call.args for call in store.delete_object.call_args_list}
    assert (
        "deliverables",
        deliverable.get("storage_object_id") or deliverable["deliverable_id"],
    ) in removed_objects

    leftovers: list[str] = []
    async with factory() as session:
        for table in Base.metadata.sorted_tables:
            for column in user_columns(table):
                if (table.name, column.name) in KEPT_ATTRIBUTION_COLUMNS:
                    continue
                count = await session.scalar(
                    sa.select(sa.func.count()).select_from(table).where(column == VICTIM)
                )
                if count:
                    leftovers.append(f"{table.name}.{column.name}")
        statuses = list(
            await session.scalars(
                sa.select(tables["artifacts"].c.status).where(
                    tables["artifacts"].c.owner_email == VICTIM
                )
            )
        )
        projects = await session.scalar(sa.select(sa.func.count()).select_from(tables["projects"]))
        recordings = await session.scalar(
            sa.select(sa.func.count())
            .select_from(tables["recordings"])
            .where(tables["recordings"].c.recording_id == recording["recording_id"])
        )
        still_referenced: set[str] = set()
        for table in Base.metadata.sorted_tables:
            if table.name.startswith("feedback_") and table.name != "feedback_payloads":
                for column in table.columns:
                    if column.name.endswith("payload_id"):
                        still_referenced |= set(await session.scalars(sa.select(column)))
        kept_payloads = set(
            await session.scalars(sa.select(tables["feedback_payloads"].c.payload_id))
        )
    # Payloads that surviving feedback rows read stay; the rest go with their bytes.
    assert kept_payloads == payload_ids & still_referenced
    assert ("feedback", "fbp-orphan") in removed_objects
    assert recordings == 0
    assert deleted["feedback_audit"] == 1
    # Tombstoned artifacts keep their owner until maintenance removes the bytes.
    assert leftovers == ["artifacts.owner_email"]
    assert statuses == ["deleted"]
    assert projects == 1


@pytest.mark.asyncio
async def test_delete_user_data_removes_every_owned_row_sqlite(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/delete.db")
    try:
        await _assert_every_owned_row_is_removed(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_user_data_removes_every_owned_row_postgres(
    postgres_migration_engine: AsyncEngine,
) -> None:
    await _assert_every_owned_row_is_removed(postgres_migration_engine)


def test_delete_user_data_refuses_while_others_depend(monkeypatch: Any, tmp_path: Path) -> None:
    from cognis.store.queries import create_agent, create_agent_grant

    with _client(monkeypatch, tmp_path) as client:
        app = client.app
        tables = Base.metadata.tables

        async def _seed() -> None:
            async with app.state.session_factory() as session:
                await _users(session, VICTIM, OTHER, ADMIN)
                await create_agent(
                    session, agent_id="victim-agent", owner_email=VICTIM, name="Agent"
                )
                await create_agent_grant(
                    session,
                    agent_id="victim-agent",
                    grantee_user_email=OTHER,
                    executor_scope="owner_executor",
                    granted_by=VICTIM,
                )
                now = datetime.now(UTC)
                conn = await session.connection()
                await conn.execute(
                    sa.insert(tables["projects"]).values(
                        project_id="proj-victim",
                        name="Victim project",
                        owner_email=VICTIM,
                        created_at=now,
                        updated_at=now,
                    )
                )
                await conn.execute(
                    sa.insert(tables["document_user_grants"]).values(
                        kind="artifact",
                        lineage_id="art-1",
                        principal_email=OTHER,
                        owner_email=VICTIM,
                        allow_comments=False,
                        allow_actions=False,
                        version=1,
                        revoked=False,
                        updated_at=now,
                    )
                )
                await disable_user(session, VICTIM, disabled_by=ADMIN)
                await session.commit()

        client.portal.call(_seed)
        response = client.delete(
            f"/api/v1/admin/users/{VICTIM}", params={"confirm": "true"}, headers=_admin(app)
        )
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "user_data_shared"
        assert error["details"]["blocking"] == {
            "owned_projects": 1,
            "document_grants": 1,
            "agent_grants": 1,
        }

        async def _still_there() -> tuple[int, int]:
            async with app.state.session_factory() as session:
                users = await session.scalar(
                    sa.select(sa.func.count())
                    .select_from(tables["users"])
                    .where(tables["users"].c.email == VICTIM)
                )
                agents = await session.scalar(
                    sa.select(sa.func.count())
                    .select_from(tables["agents"])
                    .where(tables["agents"].c.owner_email == VICTIM)
                )
            return int(users or 0), int(agents or 0)

        assert client.portal.call(_still_there) == (1, 1)


def test_delete_user_data_requires_a_disabled_user(monkeypatch: Any, tmp_path: Path) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> None:
            async with app.state.session_factory() as session:
                await _users(session, VICTIM, ADMIN)
                await session.commit()

        client.portal.call(_seed)
        response = client.delete(
            f"/api/v1/admin/users/{VICTIM}", params={"confirm": "true"}, headers=_admin(app)
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "user_not_disabled"


@pytest.mark.asyncio
async def test_project_draft_of_a_former_member_blocks_deletion(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/draft.db")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = create_session_factory(engine)
        tables = Base.metadata.tables
        async with factory() as session:
            await _users(session, VICTIM, OTHER, ADMIN)
            conn = await session.connection()
            created: dict[str, dict[str, Any]] = {}
            await _insert(
                conn,
                tables["document_drafts"],
                VICTIM,
                created,
                {"document_drafts": {"project_id": "proj-other"}},
            )
            await disable_user(session, VICTIM, disabled_by=ADMIN)
            await session.commit()
        async with factory() as session:
            with pytest.raises(UserDeletionError) as refused:
                await delete_user_data(
                    session, VICTIM, actor_email=ADMIN, artifact_store=MagicMock()
                )
        assert refused.value.details == {"blocking": {"project_document_drafts": 1}}
    finally:
        await engine.dispose()


def test_disabled_admin_data_can_be_deleted_but_the_last_active_admin_stays(
    monkeypatch: Any, tmp_path: Path
) -> None:
    with _client(monkeypatch, tmp_path) as client:
        app = client.app

        async def _seed() -> None:
            async with app.state.session_factory() as session:
                for email in (VICTIM, ADMIN):
                    await create_user(
                        session, email=email, name=email, password_hash="hash", role="admin"
                    )
                await disable_user(session, VICTIM, disabled_by=ADMIN)
                await session.commit()

        client.portal.call(_seed)
        # A disabled admin is not an active admin; removing it keeps the one active admin.
        response = client.delete(
            f"/api/v1/admin/users/{VICTIM}", params={"confirm": "true"}, headers=_admin(app)
        )
        assert response.status_code == 200, response.text
        # The remaining active admin is the only possible caller; it cannot remove itself.
        response = client.delete(
            f"/api/v1/admin/users/{ADMIN}", params={"confirm": "true"}, headers=_admin(app)
        )
        assert response.status_code == 400
        assert response.json()["error"]["message"] == "Cannot delete yourself"

        async def _admins() -> list[tuple[str, bool]]:
            users = Base.metadata.tables["users"]
            async with app.state.session_factory() as session:
                rows = await session.execute(
                    sa.select(users.c.email, users.c.is_active).where(users.c.role == "admin")
                )
            return [(email, bool(active)) for email, active in rows]

        assert client.portal.call(_admins) == [(ADMIN, True)]
