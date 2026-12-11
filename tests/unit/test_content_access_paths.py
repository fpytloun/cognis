"""Every content-serving route and agent tool decides whether a read counts as access.

The classification tests fail when a new GET route under the content prefixes or a
new tool that takes a document reference appears without a decision, so a read path
cannot silently skip recording. The behaviour tests run real routes and tools with a
running :class:`ContentAccessRecorder` and check what lands in ``content_access``.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.routing import APIRoute

from cognis.api.app import create_app
from cognis.api.authentication import AuthenticatedUser
from cognis.api.routes.artifact_documents import router as artifact_documents_router
from cognis.api.routes.artifacts import router as artifacts_router
from cognis.api.routes.deliverables import router as deliverables_router
from cognis.api.routes.library import router as library_router
from cognis.api.runtime_support import static_tool_definitions
from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.bootstrap import run_schema_bootstrap
from cognis.core.content_access import ContentAccessRecorder
from cognis.core.deliverable_links import signed_deliverable_view_link
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import ContentAccessRow
from cognis.store.queries import create_deliverable, get_artifact_record
from tests.unit.test_artifact_revisions import OUTSIDER, OWNER, _seed, _tool

CONTENT_PREFIXES = (
    "/api/v1/artifacts",
    "/api/v1/deliverables",
    "/api/v1/library",
    "/api/v1/feedback",
    "/api/v1/public/feedback",
)

# GET routes that serve document content to a person, an agent or a link holder.
RECORDING_ROUTES = {
    "/api/v1/artifacts/{artifact_id}/bytes",
    "/api/v1/artifacts/{artifact_id}/signed-url",
    "/api/v1/artifacts/{artifact_id}/text-preview",
    "/api/v1/artifacts/latest/{artifact_id}/{mode}",
    "/api/v1/library/artifacts/{ref}/edit",
    "/api/v1/library/deliverables/{ref}/content",
    "/api/v1/deliverables/{deliverable_id}",
    "/api/v1/deliverables/{deliverable_id}/details",
    "/api/v1/deliverables/{deliverable_id}/data",
    "/api/v1/deliverables/{deliverable_id}/definition",
    "/api/v1/deliverables/{deliverable_id}/events",
    "/api/v1/deliverables/{deliverable_id}/view",
    "/api/v1/deliverables/{deliverable_id}/media/{media_key}",
    "/api/v1/deliverables/{deliverable_id}/custom-sources/{artifact_id}",
    "/api/v1/deliverables/{deliverable_id}/custom-assets/{artifact_id}",
    "/api/v1/deliverables/{deliverable_id}/map-tiles/{z}/{x}/{y}.png",
    "/api/v1/deliverables/{deliverable_id}/download.pdf",
    "/api/v1/deliverables/{deliverable_id}/download.html",
    "/api/v1/deliverables/{deliverable_id}/download.md",
    "/api/v1/deliverables/{deliverable_id}/download-live.html",
    "/api/v1/deliverables/share/{token}/view",
    "/api/v1/deliverables/share/{token}/details",
    "/api/v1/deliverables/share/{token}/data",
    "/api/v1/deliverables/share/{token}/definition",
    "/api/v1/deliverables/share/{token}/events",
    "/api/v1/deliverables/share/{token}/media/{media_key}",
    "/api/v1/deliverables/share/{token}/custom-sources/{artifact_id}",
    "/api/v1/deliverables/share/{token}/custom-assets/{artifact_id}",
    "/api/v1/deliverables/share/{token}/map-tiles/{z}/{x}/{y}.png",
    "/api/v1/deliverables/share/{token}/download.pdf",
    "/api/v1/deliverables/share/{token}/download.html",
    "/api/v1/deliverables/share/{token}/download.md",
    "/api/v1/deliverables/share/{token}/download",
    "/api/v1/public/feedback/definition",
    "/api/v1/public/feedback/details",
    "/api/v1/public/feedback/data",
    "/api/v1/public/feedback/custom-sources/{artifact_id}",
    "/api/v1/public/feedback/custom-assets/{artifact_id}",
    "/api/v1/public/feedback/events",
    "/api/v1/public/feedback/source",
    "/api/v1/public/feedback/source/bytes",
    "/api/v1/public/feedback/source/download",
    "/api/v1/public/feedback/viewer",
    # Issue a signed URL for an action input; issuing counts.
    "/api/v1/deliverables/{deliverable_id}/action-runs/{run_id}/files/{artifact_id}",
    "/api/v1/public/feedback/action-runs/{run_id}/files/{artifact_id}",
}

# GET routes that never count: lists, metadata, comments, chats, action audits,
# redirects to a recording route, URL issuance whose download records, and stats.
NOT_RECORDING_ROUTES = {
    "/api/v1/artifacts/upload/limits",
    "/api/v1/artifacts/{artifact_id}/revisions",
    # Signed URLs count when they are issued (signed-url, artifact_get_url, tool
    # transfers, data_sql sources); fetching them is the transfer, often by an executor.
    "/api/v1/artifacts/content/{namespace}/{object_id}/{filename:path}",
    "/api/v1/artifacts/view/{namespace}/{object_id}/{filename:path}",
    "/api/v1/artifacts/virtual/deliverables/{deliverable_id}/{filename:path}",
    # Redirects to /deliverables/share/{token}/view or serves the head through it.
    "/api/v1/artifacts/virtual/deliverables/view/{deliverable_id}/{filename:path}",
    "/api/v1/deliverables/s/{token}",
    "/api/v1/deliverables/standalone-assets/{asset_path:path}",
    "/api/v1/deliverables/custom-frame",
    "/api/v1/deliverables/{deliverable_id}/revisions",
    "/api/v1/deliverables/{deliverable_id}/viewer-context",
    "/api/v1/deliverables/{deliverable_id}/chat",
    "/api/v1/deliverables/{deliverable_id}/chat/snapshot",
    "/api/v1/deliverables/{deliverable_id}/chat/sync",
    "/api/v1/deliverables/{deliverable_id}/chat/timeline",
    "/api/v1/deliverables/{deliverable_id}/action-runs",
    "/api/v1/deliverables/{deliverable_id}/action-runs/{run_id}",
    "/api/v1/library/items",
    "/api/v1/library/items/{kind}/{ref}",
    "/api/v1/library/items/{kind}/{ref}/people",
    "/api/v1/library/items/{kind}/{ref}/sharing",
    "/api/v1/library/groups",
    "/api/v1/library/agents",
    "/api/v1/library/storage/summary",
    "/api/v1/library/storage/breakdown",
    "/api/v1/library/storage/lineages",
    "/api/v1/library/storage/growth",
    "/api/v1/library/trash",
    "/api/v1/library/items/{kind}/{ref}/deletion-impact",
    "/api/v1/feedback/subjects/{subject_id}/threads",
    "/api/v1/feedback/threads/{thread_id}",
    "/api/v1/feedback/subjects/{subject_id}/summary",
    "/api/v1/feedback/subjects/{subject_id}/history",
    "/api/v1/feedback/anchors/{anchor_id}/mapping",
    "/api/v1/feedback/drafts/{draft_key}",
    "/api/v1/feedback/conversations/{conversation_id}/staging",
    "/api/v1/feedback/submissions/by-creation-key/{creation_key}/receipt",
    "/api/v1/feedback/submissions/{submission_id}",
    "/api/v1/feedback/submissions/{submission_id}/results",
    "/api/v1/feedback/subjects/{subject_id}/grants",
    "/api/v1/feedback/subjects/{subject_id}/public-shares",
    "/api/v1/feedback/public-shares/{share_id}/link",
    "/api/v1/feedback/captures/{capture_id}",
    "/api/v1/feedback/captures/{capture_id}/pixels",
    "/api/v1/public/feedback/action-runs",
    "/api/v1/public/feedback/action-runs/{run_id}",
    "/api/v1/public/feedback/chat",
    "/api/v1/public/feedback/audio/source",
    "/api/v1/public/feedback/audio/estimates",
    "/api/v1/public/feedback/audio/{job_id}",
    "/api/v1/public/feedback/threads",
    "/api/v1/public/feedback/threads/{thread_id}",
    "/api/v1/public/feedback/outcomes",
    "/api/v1/public/feedback/captures/{capture_id}",
    "/api/v1/public/feedback/captures/{capture_id}/pixels",
}

# Non-GET routes under the same prefixes. Only document chat hands content to
# someone (the admitted turn reads the document); the rest write, share, comment
# (anchoring text of an already opened view) or upload.
RECORDING_WRITE_ROUTES = {
    "POST /api/v1/deliverables/{deliverable_id}/chat/messages",
    "POST /api/v1/public/feedback/chat/messages",
}
NOT_RECORDING_WRITE_ROUTES = {
    "POST /api/v1/artifacts/{artifact_id}/share",
    "POST /api/v1/artifacts/upload",
    "POST /api/v1/feedback/sources/resolve",
    "POST /api/v1/feedback/sources/text",
    "POST /api/v1/feedback/threads",
    "POST /api/v1/feedback/threads/{thread_id}/entries",
    "PUT /api/v1/feedback/entries/{entry_id}",
    "POST /api/v1/feedback/threads/{thread_id}/resolution",
    "POST /api/v1/feedback/threads/{thread_id}/moderation",
    "POST /api/v1/feedback/threads/{thread_id}/reattach",
    "PUT /api/v1/feedback/subjects/{subject_id}/preferred-followup",
    "PUT /api/v1/feedback/drafts/{draft_key}",
    "DELETE /api/v1/feedback/drafts/{draft_key}",
    "PUT /api/v1/feedback/conversations/{conversation_id}/staging/{entry_id}",
    "DELETE /api/v1/feedback/conversations/{conversation_id}/staging/{entry_id}",
    "POST /api/v1/feedback/destinations",
    "POST /api/v1/feedback/preflights",
    "POST /api/v1/feedback/submissions",
    "POST /api/v1/feedback/submissions/{submission_id}/check-delivery",
    "POST /api/v1/feedback/submissions/{submission_id}/children",
    "PUT /api/v1/feedback/subjects/{subject_id}/grants",
    "POST /api/v1/feedback/subjects/{subject_id}/public-shares",
    "PUT /api/v1/feedback/public-shares/{share_id}",
    "DELETE /api/v1/feedback/public-shares/{share_id}",
    "POST /api/v1/feedback/public-shares/{share_id}/outcomes",
    "POST /api/v1/feedback/captures",
    "PUT /api/v1/feedback/captures/{capture_id}/pixels",
    "POST /api/v1/public/feedback/actions/{name}/uploads/{input_name}",
    "POST /api/v1/public/feedback/actions/{name}/runs",
    "POST /api/v1/public/feedback/exchange",
    "POST /api/v1/public/feedback/guest-sessions",
    "POST /api/v1/public/feedback/audio",
    "POST /api/v1/public/feedback/sources/resolve",
    "POST /api/v1/public/feedback/sources/text",
    "POST /api/v1/public/feedback/threads",
    "POST /api/v1/public/feedback/threads/{thread_id}/entries",
    "PUT /api/v1/public/feedback/entries/{entry_id}",
    "POST /api/v1/public/feedback/captures",
    "PUT /api/v1/public/feedback/captures/{capture_id}/pixels",
    "PUT /api/v1/library/items/{kind}/{ref}/people",
    "POST /api/v1/library/artifacts",
    "POST /api/v1/library/artifacts/upload",
    "POST /api/v1/library/artifacts/{ref}/revisions",
    "PUT /api/v1/library/items/{kind}/{ref}/sharing",
    "POST /api/v1/library/items/{kind}/{ref}/public-link",
    "POST /api/v1/library/comment-counts",
    "PUT /api/v1/library/items/{kind}/{ref}/favorite",
    "PUT /api/v1/library/items/{kind}/{ref}/labels",
    "POST /api/v1/library/items/{kind}/{ref}/trash",
    "POST /api/v1/library/trash/{trash_id}/restore",
    "DELETE /api/v1/library/trash/{trash_id}",
    "POST /api/v1/deliverables/{deliverable_id}/actions/{name}/uploads/{input_name}",
    "POST /api/v1/deliverables/{deliverable_id}/actions/{name}/runs",
    "POST /api/v1/deliverables/{deliverable_id}/defaults",
    "POST /api/v1/deliverables/{deliverable_id}/share-link",
}

# Tools that take a document reference and hand its content to the agent.
RECORDING_TOOLS = {
    "artifact_read",
    "artifact_get_content",
    "artifact_get_url",
    "data_sql",
    "read_task_deliverable",
    "speech_transcribe",
    "video_analyze",
    # Executor transfers resolve their source bytes through the tool router.
    "artifact_save",
    # Writes the document's source and evaluated data into a page the agent opens.
    "deliverable_custom_preview",
}
# Tools that take a document reference without reading its content: metadata,
# writes, presentation, sharing, other stores (Mnemory) and byte copies at write time.
NOT_RECORDING_TOOLS = {
    "artifact_get_metadata",
    "artifact_search",
    "artifact_list_recent",
    "artifact_write",
    "artifact_share",
    "artifact_set_labels",
    # Trash, restore, deletion, lifecycle rules and storage statistics work on
    # metadata and whole stored objects; none hands content to the agent.
    "artifact_delete",
    "artifact_restore",
    "artifact_trash_list",
    "artifact_lifecycle_rule",
    "artifact_storage_summary",
    "attach_artifact",
    "write_deliverable",
    "list_tasks",
    "agent_conversation_create",
    "agent_conversation_create_channel",
    "agent_conversation_send",
    "send_channel_message",
    "set_project_avatar",
    "skill_asset_write",
    "memory_save_artifact",
    "memory_get_artifact",
    "memory_get_artifact_url",
    "memory_list_artifacts",
    "memory_delete_artifact",
    # Knowledgebase attachment and indexing are system reads; chunks are derived copies.
    "knowledgebase_attach_artifact",
    "knowledgebase_attach_artifacts",
    "knowledgebase_detach_artifact",
    "knowledgebase_list_artifacts",
    "knowledgebase_reindex_artifact",
    # Document actions start the owner's workflow and report run status, as their REST
    # routes do; the document's own content is not handed to the agent.
    "deliverable_action_run",
    "deliverable_action_get",
}
_REFERENCE_ARGUMENTS = {
    "artifact_id",
    "artifact_ids",
    "content_ref",
    "deliverable_id",
    "source_artifact_id",
    "sources",
}


def test_every_content_route_is_classified():
    routes = {
        route.path
        for route in create_app().routes
        if isinstance(route, APIRoute)
        and "GET" in route.methods
        and route.path.startswith(CONTENT_PREFIXES)
    }
    assert not RECORDING_ROUTES & NOT_RECORDING_ROUTES
    assert routes - RECORDING_ROUTES - NOT_RECORDING_ROUTES == set(), (
        "classify the new route: does it serve document content?"
    )
    assert (RECORDING_ROUTES | NOT_RECORDING_ROUTES) - routes == set()


def test_every_content_write_route_is_classified():
    routes = {
        f"{method} {route.path}"
        for route in create_app().routes
        if isinstance(route, APIRoute) and route.path.startswith(CONTENT_PREFIXES)
        for method in route.methods - {"GET", "HEAD"}
    }
    assert not RECORDING_WRITE_ROUTES & NOT_RECORDING_WRITE_ROUTES
    assert routes - RECORDING_WRITE_ROUTES - NOT_RECORDING_WRITE_ROUTES == set(), (
        "classify the new route: does it hand document content to someone?"
    )
    assert (RECORDING_WRITE_ROUTES | NOT_RECORDING_WRITE_ROUTES) - routes == set()


def test_every_tool_that_takes_a_document_is_classified():
    tools = {
        tool.name
        for tool in static_tool_definitions(knowledgebase_enabled=True)
        if set((tool.parameters or {}).get("properties", {})) & _REFERENCE_ARGUMENTS
        or "artifact" in tool.name
        or "deliverable" in tool.name
    }
    assert not RECORDING_TOOLS & NOT_RECORDING_TOOLS
    assert tools - RECORDING_TOOLS - NOT_RECORDING_TOOLS == set(), (
        "classify the new tool: does it read document content?"
    )


@pytest.fixture
async def content_env(tmp_path: Path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/access.db")
    await run_schema_bootstrap(engine)
    factory = create_session_factory(engine)
    store = ArtifactStore(
        ArtifactStoreConfig(
            path=str(tmp_path / "artifacts"),
            base_url="http://content.test",
            signing_secret="test-secret",
        )
    )
    async with factory() as session:
        await _seed(session)
        await session.commit()
    app = FastAPI()
    app.state.session_factory = factory
    app.state.artifact_store = store
    for router in (
        artifacts_router,
        library_router,
        artifact_documents_router,
        deliverables_router,
    ):
        app.include_router(router)

    @app.middleware("http")
    async def identity(request: Request, call_next):
        if email := request.headers.get("x-user"):
            request.state.user = AuthenticatedUser(email=email, role="user")
        return await call_next(request)

    recorder = ContentAccessRecorder(factory)
    await recorder.start()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://content.test"
        ) as http:
            yield factory, store, http, recorder
    finally:
        await recorder.stop()
        await engine.dispose()


async def _access(factory, recorder) -> dict[tuple[str, str], str]:
    await recorder.flush()
    async with factory() as session:
        rows = (await session.execute(sa.select(ContentAccessRow))).scalars().all()
    return {(row.kind, row.lineage_id): row.last_actor_kind for row in rows}


async def _document(factory, store) -> tuple[str, str]:
    """A two-revision artifact document; return (lineage, second revision)."""
    first = await _tool(
        factory,
        store,
        "artifact_write",
        {"filename": "notes.md", "content": "one"},
        user=OWNER,
        agent="butler",
        conv="conv_plain",
    )
    second = await _tool(
        factory,
        store,
        "artifact_write",
        {"supersedes": first.metadata["artifact_id"], "content": "two"},
        user=OWNER,
        agent="butler",
        conv="conv_plain",
    )
    assert not second.is_error, second.output
    return first.metadata["artifact_id"], second.metadata["artifact_id"]


async def _deliverable(factory, store) -> str:
    async with factory() as session:
        row = await create_deliverable(
            session,
            deliverable_id="dlv_access_paths",
            conversation_id="conv_plain",
            content="# Plan\n\nBody",
            title="Plan",
            artifact_store=store,
            published_owner_email=OWNER,
        )
        await session.commit()
        return row.deliverable_id


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/artifacts/{ref}/bytes",
        "/api/v1/artifacts/{ref}/text-preview",
        "/api/v1/artifacts/{ref}/signed-url",
        "/api/v1/library/artifacts/{ref}/edit",
    ],
)
async def test_person_reads_of_a_revision_count_for_the_document(content_env, path):
    factory, store, http, recorder = content_env
    lineage, revision = await _document(factory, store)

    response = await http.get(path.format(ref=revision), headers={"x-user": OWNER})

    assert response.status_code == 200, response.text
    assert await _access(factory, recorder) == {("artifact", lineage): "person"}


async def test_metadata_reads_and_denied_reads_record_nothing(content_env):
    factory, store, http, recorder = content_env
    _lineage, revision = await _document(factory, store)
    deliverable = await _deliverable(factory, store)

    for path in (
        "/api/v1/library/items",
        f"/api/v1/library/items/artifact/{revision}",
        f"/api/v1/library/items/deliverable/{deliverable}",
        f"/api/v1/artifacts/{revision}/revisions",
        f"/api/v1/deliverables/{deliverable}/revisions",
    ):
        response = await http.get(path, headers={"x-user": OWNER})
        assert response.status_code == 200, (path, response.text)
    denied = await http.get(f"/api/v1/artifacts/{revision}/bytes", headers={"x-user": OUTSIDER})
    assert denied.status_code == 404

    assert await _access(factory, recorder) == {}


async def test_signed_urls_count_when_issued_not_when_fetched(content_env):
    factory, store, http, recorder = content_env
    lineage, revision = await _document(factory, store)
    async with factory() as session:
        row = await get_artifact_record(session, revision)
    url = urlsplit(
        await store.async_get_public_url(
            row.namespace, row.object_id, row.filename, ttl_seconds=60, mode="download"
        )
    )

    downloaded = await http.get(f"{url.path}?{url.query}")

    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == b"two"
    assert await _access(factory, recorder) == {}
    issued = await http.get(f"/api/v1/artifacts/{revision}/signed-url", headers={"x-user": OWNER})
    assert issued.status_code == 200, issued.text
    assert await _access(factory, recorder) == {("artifact", lineage): "person"}


async def test_library_deliverable_content_counts_for_the_person(content_env):
    factory, store, http, recorder = content_env
    deliverable = await _deliverable(factory, store)

    content = await http.get(
        f"/api/v1/library/deliverables/{deliverable}/content", headers={"x-user": OWNER}
    )

    assert content.status_code == 200, content.text
    assert await _access(factory, recorder) == {("deliverable", deliverable): "person"}


@pytest.mark.parametrize("path", ["download.md", "download", "view", "details"])
async def test_share_link_reads_count_for_link_holders(content_env, path):
    factory, store, http, recorder = content_env
    deliverable = await _deliverable(factory, store)
    share = signed_deliverable_view_link(
        store, deliverable, base_url="http://content.test", ttl_seconds=60
    )
    token = share.url.rstrip("/").split("/")[-1]

    public = await http.get(f"/api/v1/deliverables/share/{token}/{path}")

    assert public.status_code == 200, public.text
    assert await _access(factory, recorder) == {("deliverable", deliverable): "public"}


async def test_agent_content_reads_count_and_metadata_tools_do_not(content_env):
    factory, store, _http, recorder = content_env
    lineage, revision = await _document(factory, store)

    async def tool(name: str, args: dict):
        result = await _tool(
            factory, store, name, args, user=OWNER, agent="butler", conv="conv_plain"
        )
        assert not result.is_error, (name, result.output)

    await tool("artifact_get_metadata", {"artifact_id": revision})
    await tool("artifact_search", {"query": "notes"})
    await tool("artifact_list_recent", {})
    assert await _access(factory, recorder) == {}

    await tool("artifact_get_content", {"artifact_id": revision})
    assert await _access(factory, recorder) == {("artifact", lineage): "agent"}


async def test_agent_read_tool_counts(content_env):
    factory, store, _http, recorder = content_env
    lineage, revision = await _document(factory, store)

    result = await _tool(
        factory,
        store,
        "artifact_read",
        {"artifact_id": revision},
        user=OWNER,
        agent="butler",
        conv="conv_plain",
    )

    assert not result.is_error, result.output
    assert await _access(factory, recorder) == {("artifact", lineage): "agent"}
