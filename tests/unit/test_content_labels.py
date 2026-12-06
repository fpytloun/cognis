"""Document labels and last access: Library API, agent tools and the access-age breakdown."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request

from cognis.api.authentication import AuthenticatedUser
from cognis.api.routes.library import router as library_router
from cognis.core.content_access import TRACKING_STARTED_KEY
from cognis.core.content_labels import EMPTY_LABELS_VERSION
from cognis.store.models import ContentAccessRow, ContentLabelRow, Setting
from tests.unit.test_artifact_revisions import OUTSIDER, OWNER, VIEWER, WIFE, _tool, env
from tests.unit.test_library_storage import ADMIN, MEMBER, PROJECT, _get, client, storage_db
from tests.unit.test_library_storage import OWNER as STORAGE_OWNER

__all__ = ["client", "env", "storage_db"]


async def _write(factory, store, args: dict, *, user=OWNER, agent="butler", conv="conv_shared"):
    return await _tool(factory, store, "artifact_write", args, user=user, agent=agent, conv=conv)


async def _metadata(factory, store, ref: str, *, user=OWNER, agent="butler", conv="conv_shared"):
    result = await _tool(
        factory,
        store,
        "artifact_get_metadata",
        {"artifact_id": ref},
        user=user,
        agent=agent,
        conv=conv,
    )
    assert not result.is_error, result.output
    return result.metadata


async def _set_labels(
    factory, store, args: dict, *, user=OWNER, agent="butler", conv="conv_shared"
):
    return await _tool(
        factory, store, "artifact_set_labels", args, user=user, agent=agent, conv=conv
    )


async def test_agents_label_documents_on_write_and_replace_them_with_a_version(env):
    factory, store = env
    first = await _write(
        factory,
        store,
        {"filename": "notes.md", "content": "one", "labels": {"app": "journal"}},
    )
    assert not first.is_error, first.output
    second = await _write(
        factory,
        store,
        {"supersedes": first.metadata["artifact_id"], "content": "two", "labels": {"keep": "yes"}},
    )
    assert not second.is_error, second.output

    # Labels belong to the document: every revision reports the same merged set.
    for ref in (first.metadata["artifact_id"], second.metadata["artifact_id"]):
        meta = await _metadata(factory, store, ref)
        assert meta["labels"] == {"app": "journal", "keep": "yes"}
    version = meta["labels_version"]

    replaced = await _set_labels(
        factory,
        store,
        {
            "content_ref": first.metadata["artifact_id"],
            "labels": {"app": "diary"},
            "expected_version": version,
        },
    )
    assert not replaced.is_error, replaced.output
    assert replaced.metadata["labels"] == {"app": "diary"}

    stale = await _set_labels(
        factory,
        store,
        {
            "content_ref": second.metadata["artifact_id"],
            "labels": {},
            "expected_version": version,
        },
    )
    assert stale.is_error
    assert stale.metadata["error"] == "labels_version_conflict"
    assert stale.metadata["labels"] == {"app": "diary"}

    cleared = await _set_labels(
        factory,
        store,
        {
            "content_ref": second.metadata["artifact_id"],
            "labels": {},
            "expected_version": stale.metadata["labels_version"],
        },
    )
    assert not cleared.is_error, cleared.output
    assert cleared.metadata["labels_version"] == EMPTY_LABELS_VERSION
    async with factory() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(ContentLabelRow)) == 0


@pytest.mark.parametrize(
    "labels",
    [
        {"Keep": "yes"},
        {"9lives": "x"},
        {"app": "x" * 257},
        {f"k{n}": "v" for n in range(33)},
    ],
)
async def test_invalid_labels_are_refused_before_anything_is_written(env, labels):
    factory, store = env
    result = await _write(factory, store, {"filename": "a.md", "content": "a", "labels": labels})
    assert result.is_error
    assert result.metadata["error"] == "invalid_labels"
    async with factory() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(ContentLabelRow)) == 0


async def test_drafts_take_no_labels(env):
    factory, store = env
    result = await _write(
        factory, store, {"filename": "a.md", "content": "a", "draft": True, "labels": {"a": "b"}}
    )
    assert result.is_error
    assert "publish" in result.output


async def test_agents_without_write_access_cannot_change_labels(env):
    factory, store = env
    made = await _write(factory, store, {"filename": "home.md", "content": "a"})
    ref = made.metadata["artifact_id"]
    args = {"content_ref": ref, "labels": {"a": "b"}, "expected_version": EMPTY_LABELS_VERSION}

    outsider = await _set_labels(
        factory, store, args, user=OUTSIDER, agent="outsider-bot", conv="conv_outsider"
    )
    assert outsider.is_error
    assert outsider.metadata["error"] == "labels_not_found"
    unassigned = await _set_labels(
        factory, store, args, user=OWNER, agent="private-bot", conv="conv_bot"
    )
    # The owner's own agent without access learns why (honest denial).
    assert unassigned.is_error
    assert unassigned.metadata["error"] == "labels_access_denied"
    async with factory() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(ContentLabelRow)) == 0

    # A project member's agent may revise the project document, so it may label it too.
    member = await _set_labels(factory, store, args, user=WIFE, conv="conv_wife")
    assert not member.is_error, member.output
    async with factory() as session:
        label = await session.scalar(sa.select(ContentLabelRow))
    assert (label.key, label.value, label.set_by_email, label.set_by_agent_id) == (
        "a",
        "b",
        WIFE,
        "butler",
    )


@pytest.mark.parametrize(("status", "labelled"), [("superseded", True), ("parked", False)])
async def test_agents_label_a_deliverable_only_while_its_revision_is_readable(
    env, status, labelled
):
    from cognis.store.models import DeliverableRow
    from cognis.store.queries import create_deliverable

    factory, store = env
    async with factory() as session:
        report = await create_deliverable(
            session,
            conversation_id="conv_shared",
            turn_id="labelled-report",
            published_owner_email=OWNER,
            content="Report",
            artifact_store=store,
        )
        report.status = "delivered"
        await session.commit()
        ref = report.deliverable_id
    args = {"content_ref": ref, "labels": {"a": "b"}, "expected_version": EMPTY_LABELS_VERSION}
    assert not (await _set_labels(factory, store, args)).is_error

    async with factory() as session:
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == ref)
            .values(status=status)
        )
        await session.commit()
    args = {"content_ref": ref, "labels": {}, "expected_version": (await _label_version(factory))}
    result = await _set_labels(factory, store, args)

    # A replaced revision stays labellable by its exact reference; a status no
    # read path lists hides the revision, so it cannot be labelled either.
    assert result.is_error is not labelled, result.output
    if not labelled:
        assert result.metadata["error"] == "labels_not_found"


async def _label_version(factory) -> str:
    from cognis.core.content_labels import labels_version

    async with factory() as session:
        rows = (await session.scalars(sa.select(ContentLabelRow))).all()
    return labels_version({row.key: row.value for row in rows})


@pytest.fixture
async def library(env):
    factory, store = env
    app = FastAPI()
    app.state.session_factory = factory
    app.state.artifact_store = store
    app.include_router(library_router)

    @app.middleware("http")
    async def identity(request: Request, call_next):
        if email := request.headers.get("x-user"):
            role = request.headers.get("x-role", "user")
            request.state.user = AuthenticatedUser(email=email, role=role)
        return await call_next(request)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://library.test"
    ) as http:
        yield factory, store, http


async def test_people_with_write_access_replace_labels_others_only_read_them(library):
    factory, store, http = library
    made = await _write(factory, store, {"filename": "plan.md", "content": "a"})
    ref = made.metadata["artifact_id"]
    url = f"/api/v1/library/items/artifact/{ref}/labels"

    item = await http.get(f"/api/v1/library/items/artifact/{ref}", headers={"x-user": OWNER})
    assert item.json()["labels"] == {}
    assert item.json()["last_accessed_at"] is None

    saved = await http.put(
        url,
        json={"labels": {"app": "planner"}, "expected_version": item.json()["labels_version"]},
        headers={"x-user": OWNER},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["labels"] == {"app": "planner"}

    stale = await http.put(
        url,
        json={"labels": {}, "expected_version": item.json()["labels_version"]},
        headers={"x-user": OWNER},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["details"]["labels"] == {"app": "planner"}

    invalid = await http.put(
        url,
        json={"labels": {"Bad Key": "x"}, "expected_version": saved.json()["labels_version"]},
        headers={"x-user": OWNER},
    )
    assert invalid.status_code == 400
    assert invalid.json()["detail"]["code"] == "invalid_labels"

    # Project viewers read the labels with the document but cannot change them.
    seen = await http.get(f"/api/v1/library/items/artifact/{ref}", headers={"x-user": VIEWER})
    assert seen.status_code == 200, seen.text
    assert seen.json()["labels"] == {"app": "planner"}
    denied = await http.put(
        url,
        json={"labels": {}, "expected_version": saved.json()["labels_version"]},
        headers={"x-user": VIEWER},
    )
    assert denied.status_code == 403
    hidden = await http.put(
        url,
        json={"labels": {}, "expected_version": saved.json()["labels_version"]},
        headers={"x-user": OUTSIDER},
    )
    assert hidden.status_code == 404
    # An owner whose account became a viewer account changes nothing.
    readonly_owner = await http.put(
        url,
        json={"labels": {}, "expected_version": saved.json()["labels_version"]},
        headers={"x-user": OWNER, "x-role": "viewer"},
    )
    assert readonly_owner.status_code == 403
    current = await http.get(f"/api/v1/library/items/artifact/{ref}", headers={"x-user": OWNER})
    assert current.json()["labels"] == {"app": "planner"}


async def test_library_items_report_when_the_document_was_last_opened(library):
    factory, store, http = library
    made = await _write(factory, store, {"filename": "plan.md", "content": "a"})
    ref = made.metadata["artifact_id"]
    opened = datetime(2026, 12, 1, 8, 30, tzinfo=UTC)
    async with factory() as session:
        session.add(
            ContentAccessRow(
                kind="artifact", lineage_id=ref, last_accessed_at=opened, last_actor_kind="person"
            )
        )
        await session.commit()
    item = await http.get(f"/api/v1/library/items/artifact/{ref}", headers={"x-user": OWNER})
    assert datetime.fromisoformat(item.json()["last_accessed_at"]) == opened


async def test_access_age_buckets_sum_to_the_scope_total(storage_db, client):
    now = datetime.now(UTC)
    async with storage_db() as session:
        session.add_all(
            [
                ContentAccessRow(
                    kind="artifact",
                    lineage_id="art_a1",
                    last_accessed_at=now - timedelta(days=10),
                    last_actor_kind="person",
                ),
                ContentAccessRow(
                    kind="deliverable",
                    lineage_id="dlv_x1",
                    last_accessed_at=now - timedelta(days=100),
                    last_actor_kind="agent",
                ),
                ContentAccessRow(
                    kind="artifact",
                    lineage_id="art_s1",
                    last_accessed_at=now - timedelta(days=400),
                    last_actor_kind="public",
                ),
                # Same lineage ID, other kind: never mixed up with the artifact document.
                ContentAccessRow(
                    kind="deliverable",
                    lineage_id="art_seg",
                    last_accessed_at=now,
                    last_actor_kind="person",
                ),
                Setting(
                    key=TRACKING_STARTED_KEY,
                    value="2026-11-01T00:00:00+00:00",
                    category="internal",
                ),
            ]
        )
        await session.commit()

    async def buckets(user: str, scope: str):
        response = await _get(client, "breakdown", user, scope=scope, dimension="access_age")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["access_tracking_started_at"].startswith("2026-11-01T00:00:00")
        return [(row["key"], row["objects"], row["original_bytes"]) for row in body["rows"]]

    assert await buckets(STORAGE_OWNER, "mine") == [
        ("30d", 3, 900),
        ("90d", 0, 0),
        ("365d", 2, 7_500),
        ("older", 0, 0),
        ("never", 3, 950),
    ]
    assert await buckets(MEMBER, f"project:{PROJECT}") == [
        ("30d", 3, 900),
        ("90d", 0, 0),
        ("365d", 2, 7_500),
        ("older", 0, 0),
        ("never", 1, 200),
    ]
    assert await buckets(ADMIN, "instance") == [
        ("30d", 3, 900),
        ("90d", 0, 0),
        ("365d", 2, 7_500),
        ("older", 1, 4_000),
        ("never", 5, 1_630),
    ]
