"""Library storage statistics through the HTTP boundary, on SQLite and PostgreSQL.

Every expected number below is computed by hand from the fixture rows.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, time, timedelta

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request
from sqlalchemy import schema as sa_schema
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.api.authentication import AuthenticatedUser
from cognis.api.routes.library import router
from cognis.core.storage_stats import StorageStatsService, StorageViewer
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import (
    ArtifactRecordRow,
    Base,
    Conversation,
    DeliverableRow,
    ManagedConversationLink,
    ProjectGrantRow,
)
from cognis.store.queries import create_agent, create_project, create_project_grant, create_user

OWNER = "alice@example.com"
MEMBER = "bob@example.com"
STRANGER = "carol@example.com"
ADMIN = "admin@example.com"
PROJECT = "proj-storage"
# Titles the instance admin must never receive: everything not owned by the admin.
FOREIGN_TITLES = (
    "Stranger secret.pdf",
    "Stranger plan",
    "Fenced child output",
    "Release plan",
    "art_a3.bin",
)


def _days_ago(days: int) -> datetime:
    today = datetime.now(UTC).date() - timedelta(days=days)
    return datetime.combine(today, time(12), tzinfo=UTC)


def _artifact(
    artifact_id: str,
    size: int,
    *,
    owner: str = OWNER,
    lineage: str | None = None,
    revision: int = 1,
    supersedes: str | None = None,
    status: str = "attached",
    purpose: str = "artifact_write",
    mime: str = "text/markdown",
    project: str | None = None,
    days_ago: int = 0,
    deleted: bool = False,
) -> ArtifactRecordRow:
    return ArtifactRecordRow(
        artifact_id=artifact_id,
        namespace="artifacts",
        object_id=artifact_id,
        filename=f"{artifact_id}.bin",
        owner_email=owner,
        purpose=purpose,
        kind="file",
        mime_type=mime,
        size_bytes=size,
        status=status,
        lineage_id=lineage,
        revision=revision,
        supersedes_artifact_id=supersedes,
        project_id=project,
        created_at=_days_ago(days_ago),
        updated_at=_days_ago(days_ago),
        deleted_at=_days_ago(days_ago) if deleted else None,
    )


def _deliverable(
    deliverable_id: str,
    content: int,
    *,
    rich: int | None = None,
    outputs: int | None = None,
    owner: str = OWNER,
    lineage: str | None = None,
    revision: int = 1,
    supersedes: str | None = None,
    status: str = "delivered",
    fmt: str = "rich",
    project: str | None = None,
    conversation: str | None = None,
    title: str = "Document",
    days_ago: int = 0,
) -> DeliverableRow:
    return DeliverableRow(
        deliverable_id=deliverable_id,
        owner_email=owner,
        conversation_id=conversation,
        lineage_id=lineage,
        revision=revision,
        supersedes_deliverable_id=supersedes,
        project_id=project,
        storage_object_id=deliverable_id,
        content_mime="text/markdown",
        content_size=content,
        content_hash="0" * 64,
        rich_size=rich,
        outputs_size=outputs,
        format=fmt,
        title=title,
        status=status,
        created_at=_days_ago(days_ago),
        updated_at=_days_ago(days_ago),
    )


async def _seed(factory) -> None:
    async with factory() as session:
        for email in (OWNER, MEMBER, STRANGER, ADMIN):
            await create_user(session, email=email, name=email, password_hash="test")
        await create_agent(session, agent_id="agent-1", owner_email=OWNER, name="Storage agent")
        await create_project(session, project_id=PROJECT, owner_email=OWNER, name="Storage project")
        await create_project_grant(
            session,
            project_id=PROJECT,
            granted_by=OWNER,
            grantee_user_email=MEMBER,
            permission="viewer",
        )
        session.add_all(
            [
                Conversation(
                    conversation_id="controller",
                    user_email=OWNER,
                    agent_id="agent-1",
                    context_type="web",
                ),
                Conversation(
                    conversation_id="managed-target",
                    user_email=OWNER,
                    agent_id="agent-1",
                    context_type="agent_work",
                ),
            ]
        )
        await session.flush()
        session.add(
            ManagedConversationLink(
                link_id="mconv_storage",
                user_email=OWNER,
                controller_agent_id="agent-1",
                controller_conversation_id="controller",
                target_agent_id="agent-1",
                target_conversation_id="managed-target",
                conversation_state="open",
                turn_state="idle",
                notify_on_completion=False,
            )
        )
        session.add_all(
            [
                # Owner's file document A: three revisions, 100 + 300 + 500.
                _artifact("art_a1", 100, lineage="art_a1", project=PROJECT, days_ago=2),
                _artifact(
                    "art_a2",
                    300,
                    lineage="art_a1",
                    revision=2,
                    supersedes="art_a1",
                    project=PROJECT,
                    days_ago=1,
                ),
                _artifact(
                    "art_a3",
                    500,
                    lineage="art_a1",
                    revision=3,
                    supersedes="art_a2",
                    project=PROJECT,
                ),
                _artifact(
                    "art_tmp", 50, status="temporary", purpose="chat_input", mime="image/png"
                ),
                _artifact(
                    "art_seg", 700, purpose="recording_segment", mime="audio/webm", days_ago=1
                ),
                # Not counted: tombstone, soft-deleted row, deliverable mirror row.
                _artifact("art_gone", 10_000, status="deleted"),
                _artifact("art_softdel", 20_000, deleted=True),
                _artifact("dlv_x2", 1_500, purpose="conversation_deliverable", project=PROJECT),
                # Owner's deliverable X: 1000 + 2000 and 1500 + 2500 + 500.
                _deliverable("dlv_x1", 1_000, rich=2_000, project=PROJECT, days_ago=2),
                _deliverable(
                    "dlv_x2",
                    1_500,
                    rich=2_500,
                    outputs=500,
                    lineage="dlv_x1",
                    supersedes="dlv_x1",
                    revision=2,
                    project=PROJECT,
                    title="Release plan",
                ),
                _deliverable("dlv_old", 9_999, status="superseded", project=PROJECT),
                # A replaced draft of revision 2: not live, so never counted.
                _deliverable(
                    "dlv_x2_draft",
                    8_888,
                    lineage="dlv_x1",
                    revision=2,
                    status="superseded",
                    project=PROJECT,
                ),
                # A managed child's output in the project: counted, but members cannot read it.
                _deliverable(
                    "dlv_managed",
                    200,
                    fmt="markdown",
                    project=PROJECT,
                    conversation="managed-target",
                    title="Fenced child output",
                    days_ago=1,
                ),
                _artifact("art_s1", 4_000, owner=STRANGER, mime="application/pdf"),
                _deliverable("dlv_s1", 600, owner=STRANGER, fmt="markdown", title="Stranger plan"),
                _artifact("art_admin", 80, owner=ADMIN, mime="text/plain"),
            ]
        )
        stranger_file = await session.get(ArtifactRecordRow, "art_s1")
        assert stranger_file is not None
        stranger_file.filename = "Stranger secret.pdf"
        admin_file = await session.get(ArtifactRecordRow, "art_admin")
        assert admin_file is not None
        admin_file.filename = "Admin notes.txt"
        await session.commit()


@pytest.fixture(params=["sqlite", "postgresql"])
async def storage_db(request, tmp_path):
    if request.param == "sqlite":
        engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/storage.db")
        admin = None
        schema = None
    else:
        database_url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
        if not database_url:
            pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
        url = make_url(database_url).set(drivername="postgresql+asyncpg")
        schema = f"storage_{uuid.uuid4().hex}"
        admin = create_async_engine(url)
        async with admin.begin() as connection:
            await connection.execute(sa_schema.CreateSchema(schema))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = create_session_factory(engine)
        await _seed(factory)
        yield factory
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(sa_schema.DropSchema(schema, cascade=True))
            await admin.dispose()


@pytest.fixture
async def client(storage_db):
    app = FastAPI()
    app.state.session_factory = storage_db
    app.state.storage_stats = StorageStatsService(storage_db)
    app.include_router(router)

    @app.middleware("http")
    async def identity(request: Request, call_next):
        if email := request.headers.get("x-user"):
            request.state.user = AuthenticatedUser(
                email=email, role="admin" if email == ADMIN else "user"
            )
        return await call_next(request)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://storage.test"
    ) as http:
        yield http


async def _get(client, path: str, user: str, **params):
    return await client.get(
        f"/api/v1/library/storage/{path}", params=params, headers={"x-user": user}
    )


def _categories(body: dict) -> dict[str, tuple[int, int]]:
    return {row["category"]: (row["objects"], row["original_bytes"]) for row in body["categories"]}


async def test_summary_totals_per_scope(client):
    mine = (await _get(client, "summary", OWNER)).json()
    assert mine["scope"] == "mine"
    assert _categories(mine) == {"head": (4, 5_900), "older": (3, 3_400), "temporary": (1, 50)}
    assert (mine["objects"], mine["original_bytes"]) == (8, 9_350)
    assert mine["computed_at"]

    project = (await _get(client, "summary", MEMBER, scope=f"project:{PROJECT}")).json()
    assert project["scope"] == f"project:{PROJECT}"
    assert _categories(project) == {"head": (3, 5_200), "older": (3, 3_400), "temporary": (0, 0)}

    instance = (await _get(client, "summary", ADMIN, scope="instance")).json()
    assert _categories(instance) == {
        "head": (7, 10_580),
        "older": (3, 3_400),
        "temporary": (1, 50),
    }
    assert instance["original_bytes"] == 14_030


async def test_saved_artifacts_count_like_attached_ones(storage_db, client):
    # A saved artifact (for example a rendered video) is a live Library document.
    async with storage_db() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == "art_seg")
            .values(status="saved")
        )
        await session.commit()

    mine = (await _get(client, "summary", OWNER)).json()

    assert (mine["objects"], mine["original_bytes"]) == (8, 9_350)


async def test_breakdowns_sum_to_the_scope_total(client):
    async def rows(user: str, dimension: str, scope: str = "mine") -> dict:
        response = await _get(client, "breakdown", user, scope=scope, dimension=dimension)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["other"] is None
        return {
            row["key"]: (row["objects"], row["original_bytes"], row["label"])
            for row in body["rows"]
        }

    assert await rows(OWNER, "kind") == {
        "deliverable": (3, 7_700, None),
        "artifact": (5, 1_650, None),
    }
    assert await rows(OWNER, "purpose") == {
        None: (3, 7_700, None),
        "artifact_write": (3, 900, None),
        "recording_segment": (1, 700, None),
        "chat_input": (1, 50, None),
    }
    # A Rich deliverable counts as one Rich document; others count as their content type.
    assert await rows(OWNER, "mime") == {
        "application/vnd.cognis.rich+json": (2, 7_500, None),
        "text/markdown": (4, 1_100, None),
        "audio/webm": (1, 700, None),
        "image/png": (1, 50, None),
    }
    assert await rows(OWNER, "project") == {
        PROJECT: (6, 8_600, "Storage project"),
        None: (2, 750, None),
    }
    assert await rows(ADMIN, "owner", "instance") == {
        OWNER: (8, 9_350, None),
        STRANGER: (2, 4_600, None),
        ADMIN: (1, 80, None),
    }
    # An admin sees the project's size but not the name of a project they cannot read.
    assert (await rows(ADMIN, "project", "instance"))[PROJECT] == (6, 8_600, None)


async def test_breakdown_folds_values_beyond_the_top_twenty(storage_db, client):
    async with storage_db() as session:
        session.add_all(
            [
                _artifact(f"art_many_{index}", 1, owner=MEMBER, mime=f"application/x-{index}")
                for index in range(22)
            ]
        )
        await session.commit()
    body = (await _get(client, "breakdown", MEMBER, dimension="mime")).json()
    assert len(body["rows"]) == 20
    assert body["other"] == {"keys": 2, "objects": 2, "original_bytes": 2, "stored_bytes": 0}


async def test_owner_breakdown_reports_stored_bytes_of_measured_rows(storage_db, client):
    # The inventory measured the owner's artifacts and one stranger deliverable only.
    async with storage_db() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.owner_email == OWNER)
            .values(stored_bytes=100)
        )
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.owner_email == STRANGER)
            .values(stored_bytes=1_000)
        )
        await session.commit()
    owner_artifacts = (await _get(client, "breakdown", OWNER, dimension="kind")).json()
    artifacts = next(row for row in owner_artifacts["rows"] if row["key"] == "artifact")
    stranger_deliverables = (await _get(client, "breakdown", STRANGER, dimension="kind")).json()
    deliverables = [row for row in stranger_deliverables["rows"] if row["key"] == "deliverable"]

    body = (await _get(client, "breakdown", ADMIN, scope="instance", dimension="owner")).json()

    stored = {row["key"]: row["stored_bytes"] for row in body["rows"]}
    assert stored == {
        OWNER: 100 * artifacts["objects"],
        STRANGER: 1_000 * sum(row["objects"] for row in deliverables),
        ADMIN: 0,
    }
    assert stored[OWNER] == 500


async def test_lineages_list_documents_with_all_their_revisions(client):
    biggest = (await _get(client, "lineages", OWNER)).json()
    assert [
        (
            item["kind"],
            item["id"],
            item["lineage_id"],
            item["title"],
            item["revision_count"],
            item["head_bytes"],
            item["original_bytes"],
        )
        for item in biggest["items"]
    ] == [
        ("deliverable", "dlv_x2", "dlv_x1", "Release plan", 2, 4_500, 7_500),
        ("artifact", "art_a3", "art_a1", "art_a3.bin", 3, 500, 900),
        ("deliverable", "dlv_managed", "dlv_managed", "Fenced child output", 1, 200, 200),
    ]
    first = biggest["items"][1]
    assert first["first_created_at"] < first["last_created_at"]
    # Explicit UTC on both databases; SQLite returns naive timestamps.
    assert first["first_created_at"].endswith("Z")
    assert first["last_created_at"].endswith("Z")

    heavy = (await _get(client, "lineages", OWNER, order="revision_count")).json()
    assert [(item["id"], item["revision_count"]) for item in heavy["items"]] == [
        ("art_a3", 3),
        ("dlv_x2", 2),
    ]
    limited = (await _get(client, "lineages", OWNER, limit=1)).json()
    assert [item["id"] for item in limited["items"]] == ["dlv_x2"]


async def test_project_lists_respect_the_read_predicate(client):
    member = (await _get(client, "lineages", MEMBER, scope=f"project:{PROJECT}")).json()
    assert [item["id"] for item in member["items"]] == ["dlv_x2", "art_a3"]
    assert "Fenced child output" not in str(member)
    owner = (await _get(client, "lineages", OWNER, scope=f"project:{PROJECT}")).json()
    assert [item["id"] for item in owner["items"]] == ["dlv_x2", "art_a3", "dlv_managed"]


async def test_cached_project_lists_drop_documents_the_viewer_can_no_longer_read(
    storage_db, client
):
    listed = (await _get(client, "lineages", MEMBER, scope=f"project:{PROJECT}")).json()
    assert [item["id"] for item in listed["items"]] == ["dlv_x2", "art_a3"]
    # The document leaves the project (its chat became private); the member keeps the role.
    async with storage_db() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.lineage_id == "art_a1")
            .values(project_id=None)
        )
        await session.commit()
    cached = (await _get(client, "lineages", MEMBER, scope=f"project:{PROJECT}")).json()
    assert cached["computed_at"] == listed["computed_at"]
    assert [item["id"] for item in cached["items"]] == ["dlv_x2"]
    assert "art_a3" not in str(cached)


async def test_cached_lists_drop_deleted_documents(storage_db, client):
    for user, scope in ((MEMBER, f"project:{PROJECT}"), (OWNER, "mine")):
        listed = (await _get(client, "lineages", user, scope=scope)).json()
        assert "art_a3" in [item["id"] for item in listed["items"]]
    async with storage_db() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == "art_a3")
            .values(status="deleted", deleted_at=datetime.now(UTC))
        )
        await session.commit()
    for user, scope in ((MEMBER, f"project:{PROJECT}"), (OWNER, "mine")):
        cached = (await _get(client, "lineages", user, scope=scope)).json()
        assert "art_a3" not in str(cached), scope
        assert "art_a3.bin" not in str(cached), scope


async def test_cached_breakdowns_name_only_projects_the_viewer_can_read_now(storage_db, client):
    async with storage_db() as session:
        await create_project_grant(
            session,
            project_id=PROJECT,
            granted_by=OWNER,
            grantee_user_email=ADMIN,
            permission="viewer",
        )
        await session.commit()

    async def project_row() -> tuple[dict, str]:
        body = (
            await _get(client, "breakdown", ADMIN, scope="instance", dimension="project")
        ).json()
        row = next(row for row in body["rows"] if row["key"] == PROJECT)
        return row, body["computed_at"]

    named, computed_at = await project_row()
    assert (named["label"], named["original_bytes"]) == ("Storage project", 8_600)
    async with storage_db() as session:
        await session.execute(
            sa.update(ProjectGrantRow)
            .where(ProjectGrantRow.grantee_user_email == ADMIN)
            .values(revoked_at=datetime.now(UTC))
        )
        await session.commit()
    unnamed, cached_at = await project_row()
    assert cached_at == computed_at
    assert (unnamed["label"], unnamed["original_bytes"]) == (None, 8_600)


async def test_instance_scope_shows_owners_and_sizes_but_no_foreign_titles(client):
    response = await _get(client, "lineages", ADMIN, scope="instance")
    assert response.status_code == 200
    items = response.json()["items"]
    assert [(item["id"], item["owner_email"], item["title"]) for item in items] == [
        ("dlv_x2", OWNER, None),
        ("art_s1", STRANGER, None),
        ("art_a3", OWNER, None),
        ("dlv_s1", STRANGER, None),
        ("dlv_managed", OWNER, None),
        ("art_admin", ADMIN, "Admin notes.txt"),
    ]
    for path, params in (
        ("summary", {}),
        ("lineages", {"order": "revision_count"}),
        ("breakdown", {"dimension": "owner"}),
        ("breakdown", {"dimension": "project"}),
        ("growth", {}),
    ):
        text = (await _get(client, path, ADMIN, scope="instance", **params)).text
        assert not any(title in text for title in FOREIGN_TITLES), path


async def test_scope_authorization(client):
    for path, params in (
        ("summary", {}),
        ("breakdown", {"dimension": "kind"}),
        ("lineages", {}),
        ("growth", {}),
    ):
        assert (
            await client.get(f"/api/v1/library/storage/{path}", params=params)
        ).status_code == 401
        denied = await _get(client, path, OWNER, scope="instance", **params)
        assert denied.status_code == 403
        assert denied.json()["detail"]["code"] == "forbidden"
        # No project role, including for an instance admin.
        for user in (STRANGER, ADMIN):
            hidden = await _get(client, path, user, scope=f"project:{PROJECT}", **params)
            assert hidden.status_code == 404
        assert (
            await _get(client, path, OWNER, scope="project:missing", **params)
        ).status_code == 404
        for scope in ("everything", "project:", "Mine"):
            invalid = await _get(client, path, OWNER, scope=scope, **params)
            assert invalid.status_code == 400
            assert invalid.json()["detail"]["code"] == "invalid_scope"
    for scope in ("mine", f"project:{PROJECT}"):
        owners = await _get(client, "breakdown", OWNER, scope=scope, dimension="owner")
        assert owners.status_code == 400
        assert owners.json()["detail"]["code"] == "invalid_dimension"


async def test_growth_adds_bytes_per_utc_day(client):
    body = (await _get(client, "growth", OWNER, days=3)).json()
    today = datetime.now(UTC).date()
    assert [(row["day"], row["objects"], row["original_bytes"]) for row in body["days"]] == [
        ((today - timedelta(days=2)).isoformat(), 2, 3_100),
        ((today - timedelta(days=1)).isoformat(), 3, 1_200),
        (today.isoformat(), 3, 5_050),
    ]
    week = (await _get(client, "growth", OWNER, days=7)).json()["days"]
    assert len(week) == 7
    assert sum(row["original_bytes"] for row in week) == 9_350
    assert (await _get(client, "growth", OWNER, days=0)).status_code == 422


async def test_library_items_carry_their_document_totals(client):
    async def item(user: str, kind: str, ref: str) -> dict:
        response = await client.get(f"/api/v1/library/items/{kind}/{ref}", headers={"x-user": user})
        assert response.status_code == 200, response.text
        return response.json()

    for user in (OWNER, MEMBER):
        files = await item(user, "artifact", "art_a3")
        assert (files["revision_count"], files["lineage_original_bytes"]) == (3, 900)
    older = await item(OWNER, "artifact", "art_a1")
    assert (older["revision_count"], older["lineage_original_bytes"]) == (3, 900)
    report = await item(OWNER, "deliverable", "dlv_x2")
    assert (report["revision_count"], report["lineage_original_bytes"]) == (2, 7_500)
    upload = await item(OWNER, "artifact", "art_tmp")
    assert (upload["revision_count"], upload["lineage_original_bytes"]) == (None, None)
    # A superseded draft is not a revision of the document, though it shares its lineage.
    draft = await item(OWNER, "deliverable", "dlv_x2_draft")
    assert (draft["revision_count"], draft["lineage_original_bytes"]) == (None, None)
    page = await client.get(
        "/api/v1/library/items", params={"kind": "deliverable"}, headers={"x-user": OWNER}
    )
    assert {
        row["id"]: (row["revision_count"], row["lineage_original_bytes"])
        for row in page.json()["items"]
    } == {"dlv_x2": (2, 7_500), "dlv_managed": (1, 200)}


async def test_document_totals_count_only_revisions_the_viewer_can_read(storage_db, client):
    # A managed child wrote revision 1; a regular chat published revision 2 in the project.
    async with storage_db() as session:
        session.add_all(
            [
                _deliverable(
                    "dlv_m1",
                    300,
                    project=PROJECT,
                    conversation="managed-target",
                    title="Mixed history",
                ),
                _deliverable(
                    "dlv_m2",
                    400,
                    lineage="dlv_m1",
                    revision=2,
                    supersedes="dlv_m1",
                    project=PROJECT,
                    title="Mixed history",
                ),
            ]
        )
        await session.commit()

    async def totals(user: str) -> tuple[int, int]:
        response = await client.get(
            "/api/v1/library/items/deliverable/dlv_m2", headers={"x-user": user}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        return body["revision_count"], body["lineage_original_bytes"]

    assert await totals(OWNER) == (2, 700)
    assert await totals(MEMBER) == (1, 400)
    listed = (await _get(client, "lineages", MEMBER, scope=f"project:{PROJECT}")).json()
    mixed = next(item for item in listed["items"] if item["id"] == "dlv_m2")
    assert (mixed["revision_count"], mixed["original_bytes"]) == (1, 400)


async def test_results_are_reused_for_sixty_seconds(storage_db):
    now = [1_000.0]
    service = StorageStatsService(storage_db, clock=lambda: now[0])
    viewer = StorageViewer(email=OWNER, is_admin=False)
    first = await service.summary(viewer, "mine")
    async with storage_db() as session:
        session.add(_artifact("art_new", 1_000))
        await session.commit()
    now[0] += 59
    cached = await service.summary(viewer, "mine")
    assert (cached.original_bytes, cached.computed_at) == (9_350, first.computed_at)
    now[0] += 2
    fresh = await service.summary(viewer, "mine")
    assert fresh.original_bytes == 10_350
    assert fresh.computed_at > first.computed_at


async def test_cached_results_never_skip_scope_authorization(storage_db, client):
    assert (await _get(client, "summary", MEMBER, scope=f"project:{PROJECT}")).status_code == 200
    async with storage_db() as session:
        await session.execute(
            sa.update(ProjectGrantRow)
            .where(ProjectGrantRow.grantee_user_email == MEMBER)
            .values(revoked_at=datetime.now(UTC))
        )
        await session.commit()
    assert (await _get(client, "summary", MEMBER, scope=f"project:{PROJECT}")).status_code == 404
