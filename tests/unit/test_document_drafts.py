"""Private authoring through controller tools and both supported schema paths."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.bootstrap import run_schema_bootstrap
from cognis.core.artifact_maintenance import ArtifactMaintenanceService
from cognis.core.evaluation_runtime import EvaluationRuntime
from cognis.core.events import Event, EventBus, EventType
from cognis.core.lineage_events import LineageEvents
from cognis.core.rich_data import RichDataService
from cognis.core.tool_arguments import validate_tool_arguments
from cognis.core.tool_router import ToolRouter
from cognis.models.tool import ToolResult
from cognis.store.database import create_session_factory
from cognis.store.models import ArtifactRecordRow, DeliverableRow, DocumentDraftRow
from cognis.store.project_queries import upsert_project_agent
from cognis.store.queries import (
    create_agent,
    create_conversation,
    create_project,
    create_user,
    set_conversation_status,
)
from cognis.tools.builtin.artifact_tools import ARTIFACT_WRITE_TOOL, handle_artifact_tool


@pytest.fixture(params=["sqlite", "postgresql"])
async def drafts_env(tmp_path, request):
    admin = None
    schema = "drafts_" + uuid.uuid4().hex
    if request.param == "postgresql":
        url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("requires disposable COGNIS_TEST_POSTGRES_URL")
        admin = create_async_engine(url)
        async with admin.begin() as db:
            await db.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/drafts.db")
    try:
        await run_schema_bootstrap(engine)
        factory = create_session_factory(engine)
        async with factory() as db:
            await create_user(db, "drafts@example.com", name="Author", password_hash="x")
            await create_agent(
                db,
                agent_id="author",
                owner_email="drafts@example.com",
                name="Author",
                status="active",
            )
            await create_conversation(
                db, "drafts@example.com", "author", "web", conversation_id="chat"
            )
            await db.commit()
        store = ArtifactStore(ArtifactStoreConfig(path=str(tmp_path / "objects")))
        yield SimpleNamespace(engine=engine, factory=factory, store=store)
    finally:
        await engine.dispose()
        if admin:
            async with admin.begin() as db:
                await db.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


async def tool(env, name, args, **scope):
    return await handle_artifact_tool(
        name,
        args,
        llm=None,
        artifact_store=env.store,
        session_factory=env.factory,
        user_email="drafts@example.com",
        runtime_metadata={"agent_id": "author", "conversation_id": "chat", **scope},
    )


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("rich", [False, True])
@pytest.mark.parametrize("form", ["edits", "wrapped_edits", "json_patch", "envelope", "diff"])
async def test_artifact_write_patch_forms(drafts_env, draft, rich, form):
    env = drafts_env
    old = "No push, deployment or live ..."
    new = "No push or deployment was ..."
    payload = {"title": "Status", "blocks": [{"type": "markdown", "content": old}]}
    content = json.dumps(payload) if rich else old + "\n"
    made = await tool(
        env,
        "artifact_write",
        {
            "filename": "report.json" if rich else "notes.txt",
            "mime_type": "application/vnd.cognis.rich+json" if rich else "text/plain",
            "content": content,
            "draft": draft,
        },
    )
    assert not made.is_error, made.output
    base = made.metadata["artifact_id"]
    edits = [{"old_string": old, "new_string": new}]
    forms = {
        "edits": {"edits": edits},
        "wrapped_edits": {"patch": {"edits": edits}},
        "json_patch": {"patch": [{"op": "replace", "path": "/blocks/0/content", "value": new}]},
        "envelope": {
            "patch": f"*** Begin Patch\n*** Update File: ignored.txt\n@@\n-{old}\n+{new}\n*** End Patch\n"
        },
        "diff": {"patch": f"--- a/ignored.txt\n+++ b/ignored.txt\n@@ -1 +1 @@\n-{old}\n+{new}\n"},
    }
    arguments = {"supersedes": base, **({"expected_version": 1} if draft else {}), **forms[form]}
    assert (
        validate_tool_arguments("artifact_write", arguments, schema=ARTIFACT_WRITE_TOOL.parameters)
        is None
    )
    changed = await tool(env, "artifact_write", arguments)
    rejected = (rich and form in {"envelope", "diff"}) or (not rich and form == "json_patch")
    if rejected:
        assert changed.is_error
        assert changed.metadata["path"] == "$.patch"
        assert (
            "JSON documents accept edits" if rich else "Text documents accept literal edits"
        ) in changed.metadata["message"]
        ref = base
    else:
        assert not changed.is_error, changed.output
        assert changed.metadata["draft_version" if draft else "revision"] == 2
        ref = changed.metadata["artifact_id"]
    read = await tool(env, "artifact_get_content", {"artifact_id": ref})
    assert not read.is_error, read.output
    expected = old if rejected else new
    if rich:
        assert read.metadata["content"]["blocks"][0]["content"] == expected
    else:
        assert read.metadata["content"] == expected + "\n"
    if rejected:
        assert read.metadata["draft_version" if draft else "revision"] == 1


@pytest.mark.parametrize("rich", [False, True])
async def test_patch_starts_a_draft_from_a_published_revision(drafts_env, rich):
    env = drafts_env
    old, new = "Day 1 unrated", "Day 1 rated"
    payload = {"title": "Calendar", "blocks": [{"type": "markdown", "content": old}]}
    published = await tool(
        env,
        "artifact_write",
        {
            "filename": "calendar.json" if rich else "calendar.txt",
            "mime_type": "application/vnd.cognis.rich+json" if rich else "text/plain",
            "content": json.dumps(payload) if rich else old + "\n",
        },
    )
    assert not published.is_error, published.output
    base = published.metadata["artifact_id"]
    assert base.startswith("dlv_" if rich else "art_")

    invalid = {
        "supersedes": base,
        "draft": True,
        "edits": [{"old_string": "absent", "new_string": "x"}],
    }
    rejected = await tool(env, "artifact_write", invalid)
    assert rejected.is_error
    async with env.factory() as db:
        assert await db.scalar(sa.select(sa.func.count()).select_from(DocumentDraftRow)) == 0

    patch = (
        {"patch": [{"op": "replace", "path": "/blocks/0/content", "value": new}]}
        if rich
        else {"edits": [{"old_string": old, "new_string": new}]}
    )
    arguments = {"supersedes": base, "draft": True, **patch}
    assert (
        validate_tool_arguments("artifact_write", arguments, schema=ARTIFACT_WRITE_TOOL.parameters)
        is None
    )
    drafted = await tool(env, "artifact_write", arguments)
    assert not drafted.is_error, drafted.output
    assert drafted.metadata["draft_version"] == 1
    assert drafted.metadata["base_revision_id"] == base
    assert drafted.metadata["base_is_head"] is True
    read = await tool(env, "artifact_get_content", {"artifact_id": drafted.metadata["artifact_id"]})
    assert not read.is_error, read.output
    if rich:
        assert read.metadata["content"]["blocks"][0]["content"] == new
    else:
        assert read.metadata["content"] == new + "\n"
    # The published revision is unchanged until the draft is published.
    head = await tool(env, "artifact_get_content", {"artifact_id": base})
    assert (
        head.metadata["content"]["blocks"][0]["content"] if rich else head.metadata["content"]
    ) == (old if rich else old + "\n")


@pytest.mark.parametrize("draft", [False, True])
async def test_json_literal_edits_count_all_string_values_and_are_atomic(drafts_env, draft):
    env = drafts_env
    payload = {
        "title": "Repeated",
        "blocks": [
            {"type": "markdown", "content": "Repeated"},
            {"type": "markdown", "content": 'A "quoted"\nline'},
        ],
    }
    made = await tool(
        env,
        "artifact_write",
        {
            "filename": "report.json",
            "mime_type": "application/vnd.cognis.rich+json",
            "draft": draft,
            "content": json.dumps(payload),
        },
    )
    assert not made.is_error, made.output
    base = made.metadata["artifact_id"]
    for edits, index in [
        ([{"old_string": "Repeated", "new_string": "Changed"}], 0),
        (
            [
                {"old_string": 'A "quoted"\nline', "new_string": "Changed"},
                {"old_string": "not present", "new_string": "Never"},
            ],
            1,
        ),
        ([{"old_string": "content", "new_string": "key must not match"}], 0),
    ]:
        rejected = await tool(env, "artifact_write", {"supersedes": base, "edits": edits})
        assert rejected.is_error, rejected.output
        assert rejected.metadata["path"] == f"$.edits[{index}]"
        assert "JSON documents accept edits" in rejected.metadata["message"]
        read = await tool(env, "artifact_get_content", {"artifact_id": base, "latest": True})
        assert read.metadata["content"]["title"] == "Repeated"
        assert read.metadata["content"]["blocks"] == [
            {"type": "markdown", "content": "Repeated"},
            {"type": "markdown", "content": 'A "quoted"\nline'},
        ]
        assert read.metadata["draft_version" if draft else "revision"] == 1
    changed = await tool(
        env,
        "artifact_write",
        {
            "supersedes": base,
            "edits": [
                {"old_string": "Repeated", "new_string": "Done", "replace_all": True},
                {"old_string": 'A "quoted"\nline', "new_string": 'B "quoted"\nline'},
            ],
        },
    )
    assert not changed.is_error, changed.output
    read = await tool(env, "artifact_get_content", {"artifact_id": changed.metadata["artifact_id"]})
    assert read.metadata["content"]["title"] == "Done"
    assert read.metadata["content"]["blocks"] == [
        {"type": "markdown", "content": "Done"},
        {"type": "markdown", "content": 'B "quoted"\nline'},
    ]


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize(
    ("content", "body", "expected"),
    [
        ("old", "-old\n+new\n", "new"),
        ("old", "+new\n", "old\nnew"),
        ("old\nold", "-old\n+new\n", "new\nold"),
    ],
)
async def test_envelope_patch_preserves_unterminated_text(
    drafts_env, draft, content, body, expected
):
    made = await tool(
        drafts_env, "artifact_write", {"filename": "notes.txt", "content": content, "draft": draft}
    )
    assert not made.is_error, made.output
    changed = await tool(
        drafts_env,
        "artifact_write",
        {
            "supersedes": made.metadata["artifact_id"],
            "patch": f"*** Begin Patch\n*** Update File: notes.txt\n@@\n{body}*** End Patch\n",
        },
    )
    assert not changed.is_error, changed.output
    read = await tool(
        drafts_env, "artifact_get_content", {"artifact_id": changed.metadata["artifact_id"]}
    )
    assert read.metadata["content"] == expected


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize(
    "patch",
    [
        "*** Begin Patch\n*** Delete File: ignored.txt\n*** End Patch\n",
        "*** Begin Patch\n*** Update File: one\n@@\n-old\n+new\n"
        "*** Update File: two\n@@\n-old\n+new\n*** End Patch\n",
        "*** Begin Patch\n*** Update File: one\n@@\n-old\n+new\n",
        "--- a/one\n+++ b/one\n@@ -1 +1 @@\n-wrong\n+new\n",
    ],
)
async def test_text_patch_rejections_preserve_base(drafts_env, draft, patch):
    made = await tool(
        drafts_env, "artifact_write", {"filename": "notes.txt", "content": "old\n", "draft": draft}
    )
    base = made.metadata["artifact_id"]
    rejected = await tool(drafts_env, "artifact_write", {"supersedes": base, "patch": patch})
    assert rejected.is_error
    assert rejected.metadata["path"] == "$.patch"
    assert "Text documents accept literal edits" in rejected.metadata["message"]
    read = await tool(drafts_env, "artifact_get_content", {"artifact_id": base, "latest": True})
    assert read.metadata["content"] == "old\n"
    assert read.metadata["draft_version" if draft else "revision"] == 1


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("@@ -0,0 +1 @@", "x\na\nb\n"),
        ("@@ -1,0 +2 @@", "a\nx\nb\n"),
        ("@@ -2,0 +3 @@", "a\nb\nx\n"),
    ],
)
async def test_unified_diff_insertions_use_old_range_boundary(drafts_env, draft, header, expected):
    made = await tool(
        drafts_env, "artifact_write", {"filename": "notes.txt", "content": "a\nb\n", "draft": draft}
    )
    assert not made.is_error, made.output
    changed = await tool(
        drafts_env,
        "artifact_write",
        {
            "supersedes": made.metadata["artifact_id"],
            "patch": f"--- a/notes.txt\n+++ b/notes.txt\n{header}\n+x\n",
        },
    )
    assert not changed.is_error, changed.output
    assert changed.metadata["draft_version" if draft else "revision"] == 2
    read = await tool(
        drafts_env, "artifact_get_content", {"artifact_id": changed.metadata["artifact_id"]}
    )
    assert read.metadata["content"] == expected


@pytest.mark.parametrize("draft", [False, True])
async def test_json_literal_edit_growth_is_bounded(drafts_env, draft):
    payload = {"title": "Bounded", "blocks": [{"type": "markdown", "content": "x" * 10_000}]}
    made = await tool(
        drafts_env,
        "artifact_write",
        {
            "filename": "report.json",
            "mime_type": "application/vnd.cognis.rich+json",
            "content": json.dumps(payload),
            "draft": draft,
        },
    )
    assert not made.is_error, made.output
    base = made.metadata["artifact_id"]
    rejected = await tool(
        drafts_env,
        "artifact_write",
        {
            "supersedes": base,
            "edits": [{"old_string": "x", "new_string": '"' * 100, "replace_all": True}],
        },
    )
    assert rejected.is_error
    assert rejected.metadata["path"] == "$.edits[0]"
    assert "byte budget" in rejected.metadata["message"]
    read = await tool(drafts_env, "artifact_get_content", {"artifact_id": base, "latest": True})
    assert read.metadata["content"]["title"] == "Bounded"
    assert read.metadata["content"]["blocks"] == [{"type": "markdown", "content": "x" * 10_000}]
    assert read.metadata["draft_version" if draft else "revision"] == 1


async def test_live_rich_draft_announces_only_its_published_revision(
    drafts_env: SimpleNamespace,
) -> None:
    env = drafts_env
    source = await tool(
        env,
        "artifact_write",
        {
            "filename": "stock.json",
            "content": '{"stock":40}',
            "mime_type": "application/json",
        },
    )
    assert not source.is_error, source.output
    runtime = EvaluationRuntime()
    bus = EventBus()
    publisher = LineageEvents(bus, "draft-integration")
    service = RichDataService(env.factory, env.store, runtime)
    env.factory.configure(info={"lineage_events": publisher, "rich_data_service": service})
    events: asyncio.Queue[Event] = asyncio.Queue()

    async def receive(event: Event) -> None:
        events.put_nowait(event)

    bus.subscribe(EventType.CLUSTER_SCOPE_INVALIDATED, receive)
    try:
        made = await tool(
            env,
            "artifact_write",
            {
                "filename": "dashboard.json",
                "mime_type": "application/vnd.cognis.rich+json",
                "draft": True,
                "content": json.dumps(
                    {
                        "title": "Stock",
                        "data_sources": {"state": {"artifact": source.metadata["artifact_id"]}},
                        "blocks": [
                            {
                                "type": "metric",
                                "label": "Stock",
                                "value": {"bind": "{{ data.state.stock }}"},
                            }
                        ],
                    }
                ),
            },
        )
        assert not made.is_error, made.output
        draft = made.metadata["artifact_id"]
        assert draft.startswith("drf_")
        assert events.empty()
        edited = await tool(
            env,
            "artifact_write",
            {
                "supersedes": draft,
                "expected_version": 1,
                "patch": [{"op": "replace", "path": "/title", "value": "Updated stock"}],
            },
        )
        assert not edited.is_error, edited.output
        assert edited.metadata["draft_version"] == 2
        assert events.empty()
        preview = await tool(env, "artifact_read", {"artifact_id": draft, "rendered": True})
        assert preview.metadata.get("rendered_preview") is True, preview.output
        assert preview.metadata["draft_version"] == 2
        assert events.empty()
        async with env.factory() as session:
            assert await session.scalar(sa.select(sa.func.count()).select_from(DeliverableRow)) == 0
            assert (
                await session.scalar(sa.select(sa.func.count()).select_from(ArtifactRecordRow)) == 1
            )
        published = await tool(
            env,
            "artifact_write",
            {"supersedes": draft, "expected_version": 2, "publish": True},
        )
        assert not published.is_error, published.output
        assert published.metadata["revision"] == 1
        event = await asyncio.wait_for(events.get(), 1)
        assert event.data["scope"]["lineage_id"] == published.metadata["lineage_id"]
        assert event.data["revision"] == published.metadata["artifact_id"]
        replay = await tool(env, "artifact_write", {"supersedes": draft, "publish": True})
        assert not replay.is_error, replay.output
        assert replay.metadata["artifact_id"] == published.metadata["artifact_id"]
        await publisher.close()
        assert events.empty()
        changed = await tool(
            env,
            "artifact_write",
            {
                "supersedes": source.metadata["artifact_id"],
                "filename": "stock.json",
                "mime_type": "application/json",
                "content": '{"stock":50}',
            },
        )
        assert not changed.is_error, changed.output
        event = await asyncio.wait_for(events.get(), 1)
        assert event.data["scope"]["lineage_id"] == source.metadata["lineage_id"]
        assert event.data["revision"] == changed.metadata["artifact_id"]
        await publisher.close()
        assert events.empty()
    finally:
        await publisher.close()
        await runtime.close()


async def test_draft_owner_budget_serializes_concurrent_conversations(drafts_env, monkeypatch):
    from cognis.core import document_drafts

    env = drafts_env
    monkeypatch.setattr(document_drafts, "DRAFT_MAX_PER_OWNER", 1)
    async with env.factory() as db:
        await create_conversation(
            db, "drafts@example.com", "author", "web", conversation_id="other-chat"
        )
        await db.commit()
    results = await asyncio.gather(
        *(
            tool(
                env,
                "artifact_write",
                {"filename": "working.txt", "content": conv, "draft": True},
                conversation_id=conv,
            )
            for conv in ("chat", "other-chat")
        )
    )
    assert sum(not result.is_error for result in results) == 1
    assert (
        sum(result.is_error and result.metadata["reason"] == "draft_limit" for result in results)
        == 1
    )


async def test_draft_retention_is_last_edit_and_conversation_owned(drafts_env):
    env = drafts_env
    made = await tool(
        env, "artifact_write", {"filename": "state.json", "content": "{}", "draft": True}
    )
    assert not made.is_error, made.output
    draft = made.metadata["artifact_id"]
    before = await tool(env, "artifact_get_metadata", {"artifact_id": draft})
    assert before.metadata["expires_at"] == made.metadata["expires_at"]
    edit = await tool(env, "artifact_write", {"supersedes": draft, "content": '{"ok":true}'})
    assert not edit.is_error, edit.output
    assert edit.metadata["expires_at"] > before.metadata["expires_at"]
    wrong = await tool(
        env, "artifact_write", {"supersedes": draft, "expected_version": 1, "content": "{}"}
    )
    assert wrong.is_error
    assert (
        await tool(env, "artifact_read", {"artifact_id": draft}, conversation_id="different")
    ).is_error
    async with env.factory() as db:
        await db.execute(
            sa.update(DocumentDraftRow).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await db.commit()
    expired = await tool(env, "artifact_get_content", {"artifact_id": draft})
    assert expired.is_error
    assert "draft expired" in expired.output
    await ArtifactMaintenanceService(
        session_factory=env.factory, artifact_store=env.store
    ).run_once()
    async with env.factory() as db:
        assert await db.get(DocumentDraftRow, draft) is None
    made = await tool(
        env, "artifact_write", {"filename": "state.json", "content": "{}", "draft": True}
    )
    async with env.factory() as db:
        await set_conversation_status(db, "chat", "deleted")
        await db.commit()
        assert await db.get(DocumentDraftRow, made.metadata["artifact_id"]) is None


async def test_draft_schema_bootstrap_migration_preserves_populated_row(drafts_env, monkeypatch):
    env = drafts_env
    made = await tool(
        env, "artifact_write", {"filename": "state.json", "content": "{}", "draft": True}
    )
    assert not made.is_error, made.output
    draft = made.metadata["artifact_id"]
    migration = importlib.import_module("cognis.store.migrations.versions.191_document_drafts")

    def migrate(db, operation):
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(db)))
        getattr(migration, operation)()

    await run_schema_bootstrap(env.engine)
    await run_schema_bootstrap(env.engine)
    async with env.engine.begin() as db:
        await db.run_sync(lambda conn: migrate(conn, "upgrade"))
    read = await tool(env, "artifact_get_content", {"artifact_id": draft})
    assert read.metadata["content"] == {}
    assert read.metadata["draft_version"] == 1
    async with env.engine.begin() as db:
        await db.run_sync(lambda conn: migrate(conn, "downgrade"))
        await db.run_sync(lambda conn: migrate(conn, "upgrade"))
        await db.run_sync(lambda conn: migrate(conn, "upgrade"))
        columns = await db.run_sync(lambda conn: sa.inspect(conn).get_columns("document_drafts"))
        indexes = await db.run_sync(lambda conn: sa.inspect(conn).get_indexes("document_drafts"))
    assert {c["name"] for c in columns} == {
        "draft_id",
        "kind",
        "owner_email",
        "agent_id",
        "conversation_id",
        "base_lineage_id",
        "base_revision_id",
        "project_id",
        "filename",
        "mime_type",
        "content",
        "version",
        "updated_at",
        "expires_at",
    }
    assert all(
        not c["nullable"]
        for c in columns
        if c["name"]
        not in {
            "base_lineage_id",
            "base_revision_id",
            "project_id",
        }
    )
    assert {i["name"] for i in indexes} == {
        "ix_document_drafts_owner",
        "ix_document_drafts_expires",
    }
    async with env.engine.begin() as db:
        await db.run_sync(lambda conn: migrate(conn, "downgrade"))
    await run_schema_bootstrap(env.engine)
    await run_schema_bootstrap(env.engine)


async def test_owner_agent_drafts_and_patches_its_project_dashboard_from_another_project(
    drafts_env,
):
    """The 2026-11-27 incident: drafts and patches of an owned dashboard from another project."""
    env = drafts_env
    async with env.factory() as db:
        finance = await create_project(db, owner_email="drafts@example.com", name="Finance")
        other = await create_project(db, owner_email="drafts@example.com", name="Other")
        await upsert_project_agent(
            db, project_id=finance.project_id, agent_id="author", added_by="drafts@example.com"
        )
        for conversation_id, project in (("finance-chat", finance), ("other-chat", other)):
            await create_conversation(
                db,
                "drafts@example.com",
                "author",
                "web",
                conversation_id=conversation_id,
                project_id=project.project_id,
                visibility="project",
            )
        await db.commit()
    payload = {"title": "Auta", "blocks": [{"type": "markdown", "content": "Costs"}]}
    made = await tool(
        env,
        "artifact_write",
        {
            "filename": "auta.json",
            "mime_type": "application/vnd.cognis.rich+json",
            "draft": True,
            "content": json.dumps(payload),
        },
        conversation_id="finance-chat",
    )
    assert not made.is_error, made.output
    first = await tool(
        env,
        "artifact_write",
        {"supersedes": made.metadata["artifact_id"], "expected_version": 1, "publish": True},
        conversation_id="finance-chat",
    )
    assert not first.is_error, first.output
    head = first.metadata["artifact_id"]
    assert head.startswith("dlv_") and first.metadata["project_id"] == finance.project_id

    draft = await tool(
        env,
        "artifact_write",
        {
            "supersedes": head,
            "draft": True,
            "content": json.dumps({**payload, "title": "Auta (pinned colours)"}),
        },
        conversation_id="other-chat",
    )
    assert not draft.is_error, draft.output
    second = await tool(
        env,
        "artifact_write",
        {"supersedes": draft.metadata["artifact_id"], "expected_version": 1, "publish": True},
        conversation_id="other-chat",
    )
    assert not second.is_error, second.output
    patched = await tool(
        env,
        "artifact_write",
        {
            "supersedes": second.metadata["artifact_id"],
            "patch": [{"op": "replace", "path": "/blocks/0/content", "value": "Costs by car"}],
        },
        conversation_id="other-chat",
    )
    assert not patched.is_error, patched.output
    assert [
        (result.metadata["revision"], result.metadata["project_id"]) for result in (second, patched)
    ] == [(2, finance.project_id), (3, finance.project_id)]
    read = await tool(
        env,
        "artifact_get_content",
        {"artifact_id": head, "latest": True},
        conversation_id="other-chat",
    )
    assert not read.is_error, read.output
    assert read.metadata["content"]["title"] == "Auta (pinned colours)"
    assert read.metadata["content"]["blocks"][0]["content"] == "Costs by car"


async def test_executor_draft_publish_and_save_are_private(drafts_env):
    import base64

    env = drafts_env
    # Invoke the same result finalization and save preparation used by the router,
    # with real persistence and no executor transport mock.
    router = ToolRouter.__new__(ToolRouter)
    router.artifact_store = env.store
    router._session_factory = env.factory
    session = SimpleNamespace(
        user_email="drafts@example.com", agent_id="author", conversation_id="chat", session_id=None
    )
    result = ToolResult(
        output="staged",
        attachments=[
            {
                "filename": "local.json",
                "mime_type": "application/json",
                "content_b64": base64.b64encode(b'{"value":1}').decode(),
            }
        ],
    )
    made = await router._materialize_inline_attachments(
        result, session, "artifact_publish", arguments={"draft": True}
    )
    assert not made.is_error, made.output
    assert not made.attachments
    draft = made.metadata["artifact_id"]
    assert draft.startswith("drf_")
    for name, arguments in (
        ("artifact_list_recent", {"limit": 20}),
        ("artifact_search", {"query": "local", "limit": 20}),
    ):
        listed = await tool(env, name, arguments)
        assert not listed.is_error, listed.output
        assert draft not in listed.output
    shared = await tool(env, "artifact_share", {"artifact_id": draft, "action": "get"})
    assert shared.is_error
    read = await tool(env, "artifact_get_content", {"artifact_id": draft})
    assert read.metadata["content"] == {"value": 1}
    content, mime, filename = await router._load_binary_content_ref(
        draft, session.user_email, accessor_agent_id="author", accessor_conversation_id="chat"
    )
    assert (json.loads(content), mime, filename) == ({"value": 1}, "application/json", "local.json")
    rejected = await tool(
        env,
        "artifact_write",
        {
            "filename": "published.md",
            "content": f"[private]({draft})",
        },
    )
    assert rejected.is_error
    discarded = await tool(env, "artifact_write", {"supersedes": draft, "discard": True})
    assert discarded.metadata["discarded"]
