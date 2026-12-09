"""Document writes through the real artifact tool and deliverable publication boundary."""

from __future__ import annotations

import asyncio
import importlib
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.core.agent_loop import (
    CONTROLLER_TOOL_SURFACE_DIRECT_CHAT,
    AgentLoop,
    PauseWaiter,
    SessionLock,
    StepContext,
)
from cognis.core.artifact_authoring import save_human_artifact
from cognis.core.artifact_sharing import manage_document_shares
from cognis.core.deliverable_authoring import resolve_deliverable_authoring
from cognis.core.document_people import PersonGrantRequest, set_person
from cognis.core.document_sharing import replace_explicit_shares
from cognis.core.events import EventBus
from cognis.core.project_access import change_conversation_project
from cognis.models.agent import AgentDefinition
from cognis.models.deliverable import DeliverableRevisionError
from cognis.models.session import ConversationContext, ConversationModel, SessionModel
from cognis.models.workflow import StepDefinition
from cognis.store.artifact_access_schema import ensure_artifact_access_schema
from cognis.store.document_write_schema import rollback_document_write_schema
from cognis.store.models import (
    AgentGrantRow,
    ArtifactGrantRow,
    ArtifactRecordRow,
    Base,
    Conversation,
    DeliverableRow,
)
from cognis.store.project_queries import (
    remove_project_agent,
    update_project_grant_permission,
    upsert_project_agent,
)
from cognis.store.queries import (
    create_agent,
    create_conversation,
    create_project,
    create_project_grant,
    create_session,
    create_user,
    revoke_project_grant,
    update_project,
)
from cognis.tools.builtin.artifact_tools import handle_artifact_tool

OWNER = "lineage@cognis.test"


@pytest.fixture(params=["sqlite", "postgres"])
async def lineage_env(tmp_path, request):
    url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
    if request.param == "postgres" and not url:
        pytest.skip("requires disposable COGNIS_TEST_POSTGRES_URL")
    admin = None
    schema = f"lineage_write_{uuid.uuid4().hex}"
    if request.param == "postgres":
        admin = create_async_engine(url)
        async with admin.begin() as connection:
            await connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/lineage.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    store = ArtifactStore(ArtifactStoreConfig(path=str(tmp_path / "payloads")))
    contexts = {}
    try:
        async with factory() as db:
            await create_user(db, OWNER, name="Owner", password_hash="test")
            for agent in ("author", "writer", "reader"):
                await create_agent(
                    db, agent_id=agent, owner_email=OWNER, name=agent, status="active"
                )
                conversation = await create_conversation(
                    db, OWNER, agent, "agent_direct", conversation_id=f"chat-{agent}"
                )
                session = await create_session(db, conversation.conversation_id, OWNER, agent)
                contexts[agent] = StepContext(
                    agent=AgentDefinition(
                        agent_id=agent, owner_email=OWNER, name=agent, status="active"
                    ),
                    conversation=ConversationModel(
                        conversation_id=conversation.conversation_id,
                        user_email=OWNER,
                        agent_id=agent,
                        context=ConversationContext(type=conversation.context_type),
                    ),
                    session=SessionModel.model_validate(session, from_attributes=True),
                    step_definition=StepDefinition(name="write", type="run", prompt=""),
                    controller_tool_surface=CONTROLLER_TOOL_SURFACE_DIRECT_CHAT,
                    turn_id=uuid.uuid4().hex,
                )
            project = await create_project(db, owner_email=OWNER, name="State")
            await upsert_project_agent(
                db, project_id=project.project_id, agent_id="author", added_by=OWNER
            )
            await db.commit()
        loop = AgentLoop(
            providers=SimpleNamespace(),
            session_manager=SimpleNamespace(session_factory=factory),
            session_cache=SimpleNamespace(),
            context_assembler=SimpleNamespace(),
            compaction_strategy=SimpleNamespace(),
            tool_router=SimpleNamespace(artifact_store=store),
            remember_queue=SimpleNamespace(),
            event_bus=EventBus(),
            session_lock=SessionLock(),
            pause_waiter=PauseWaiter(),
            session_factory=factory,
        )
        yield SimpleNamespace(
            factory=factory,
            engine=engine,
            store=store,
            contexts=contexts,
            loop=loop,
            project_id=project.project_id,
        )
    finally:
        await engine.dispose()
        if admin:
            async with admin.begin() as connection:
                await connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


async def publish(env, kind, agent, supersedes=None, project_id=None):
    ctx = env.contexts[agent]
    arguments = {"content": f"written by {agent}"}
    if supersedes:
        arguments["supersedes"] = supersedes
    if project_id:
        arguments["project_id"] = project_id
    if kind == "artifact":
        result = await handle_artifact_tool(
            "artifact_write",
            {**arguments, "filename": "state.txt"},
            llm=None,
            artifact_store=env.store,
            session_factory=env.factory,
            user_email=ctx.session.user_email,
            runtime_metadata={
                "agent_id": agent,
                "conversation_id": ctx.conversation.conversation_id,
                "session_id": ctx.session.session_id,
            },
        )
        if result.is_error:
            import json

            error = json.loads(result.output)
            raise DeliverableRevisionError(
                error["reason"],
                error["message"],
                latest_deliverable_id=error.get("latest_artifact_id"),
            )
        return result.metadata["artifact_id"]
    authoring = await resolve_deliverable_authoring(
        arguments,
        session_factory=env.factory,
        artifact_store=env.store,
        owner_email=ctx.session.user_email,
        conversation_id=ctx.conversation.conversation_id,
        agent_id=agent,
    )
    return (await env.loop._write_step_deliverable(ctx, authoring=authoring)).deliverable_id


async def share(env, kind, ref, readers, writers=()):
    async with env.factory() as db:
        model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
        await replace_explicit_shares(
            db, await db.get(model, ref), OWNER, list(readers), list(writers)
        )
        await db.commit()


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
@pytest.mark.parametrize("project", [False, True])
async def test_explicit_write_is_lineage_scoped_and_revoked_live(lineage_env, kind, project):
    env = lineage_env
    first = await publish(env, kind, "author", project_id=env.project_id if project else None)
    await share(env, kind, first, ["writer", "reader"], ["writer"])
    with pytest.raises(DeliverableRevisionError):
        await publish(env, kind, "reader", first)
    second = await publish(env, kind, "writer", first)
    async with env.factory() as db:
        model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
        head = await db.get(model, second)
        assert (head.owner_email, head.owner_agent_id, head.author_agent_id) == (
            OWNER,
            "author",
            "writer",
        )
        assert head.author_email == OWNER
        assert (head.lineage_id, head.revision, head.project_id) == (
            first,
            2,
            env.project_id if project else None,
        )
        for actor in ("author", "writer"):
            with pytest.raises(DeliverableRevisionError) as stale:
                await publish(env, kind, actor, first)
            assert stale.value.latest_deliverable_id == second
        # The write recipient is not allowed to reshare the revision it authored.
        with pytest.raises(ValueError):
            await manage_document_shares(
                db,
                content_ref=second,
                owner_email=OWNER,
                owner_agent_id="writer",
                action="grant",
                agent_id="reader",
                permission="write",
            )
    third = await publish(env, kind, "writer", second)
    # Revoke at an old revision; the same already-running session must lose write.
    await share(env, kind, first, ["writer", "reader"])
    with pytest.raises(DeliverableRevisionError):
        await publish(env, kind, "writer", third)
    async with env.factory() as db:
        permissions = set(
            await db.scalars(
                sa.select(ArtifactGrantRow.permission).where(
                    ArtifactGrantRow.agent_id == "writer", ArtifactGrantRow.source == "explicit"
                )
            )
        )
        assert permissions == {"read"}
    latest = await publish(env, kind, "author", third)
    assert latest != third


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_writing_null_owned_document_does_not_grant_ownership(lineage_env, kind):
    env = lineage_env
    if kind == "artifact":
        first = await save_human_artifact(
            env.factory,
            env.store,
            OWNER,
            content=b"human-owned state",
            filename="state.txt",
            mime_type="text/plain",
        )
    else:
        first = await publish(env, kind, "author")
        async with env.factory() as db:
            original = await db.get(DeliverableRow, first)
            mirror = await db.get(ArtifactRecordRow, first)
            original.owner_agent_id = mirror.owner_agent_id = None
            await db.commit()
    await share(env, kind, first, ["writer"], ["writer"])
    second = await publish(env, kind, "writer", first)
    model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
    async with env.factory() as db:
        assert (await db.get(model, second)).owner_agent_id is None
    async with env.engine.begin() as connection:
        await connection.run_sync(ensure_artifact_access_schema)
        await connection.run_sync(ensure_artifact_access_schema)
    async with env.factory() as db:
        head = await db.get(model, second)
        assert (head.owner_email, head.owner_agent_id, head.author_agent_id) == (
            OWNER,
            None,
            "writer",
        )
        assert (await db.get(model, first)).owner_agent_id is None
        assert (await db.get(ArtifactRecordRow, second)).owner_agent_id is None
        with pytest.raises(ValueError):
            await manage_document_shares(
                db,
                content_ref=second,
                owner_email=OWNER,
                owner_agent_id="writer",
                action="grant",
                agent_id="reader",
                permission="write",
            )
    await share(env, kind, first, ["writer"])
    with pytest.raises(DeliverableRevisionError) as denied:
        await publish(env, kind, "writer", second)
    assert denied.value.code == "supersedes_access_denied"
    assert "owned by the person, not an agent" in str(denied.value)


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
@pytest.mark.parametrize("same_session", [False, True])
async def test_same_head_has_only_one_successor(lineage_env, kind, same_session):
    env = lineage_env
    first = await publish(env, kind, "author")
    await share(env, kind, first, ["writer"], ["writer"])
    results = await asyncio.gather(
        publish(env, kind, "writer" if same_session else "author", first),
        publish(env, kind, "writer", first),
        return_exceptions=True,
    )
    winners = [value for value in results if isinstance(value, str)]
    losers = [value for value in results if isinstance(value, DeliverableRevisionError)]
    assert len(winners) == len(losers) == 1, results
    assert losers[0].latest_deliverable_id == winners[0]


async def test_artifact_revoke_during_storage_blocks_publication(lineage_env, monkeypatch):
    env = lineage_env
    first = await publish(env, "artifact", "author")
    await share(env, "artifact", first, ["writer"], ["writer"])
    save = env.store.async_save

    async def revoke_after_storage(*args, **kwargs):
        saved = await save(*args, **kwargs)
        await share(env, "artifact", first, ["writer"])
        return saved

    monkeypatch.setattr(env.store, "async_save", revoke_after_storage)
    with pytest.raises(DeliverableRevisionError):
        await publish(env, "artifact", "writer", first)
    async with env.factory() as db:
        rows = list(
            await db.scalars(
                sa.select(ArtifactRecordRow).where(ArtifactRecordRow.lineage_id == first)
            )
        )
        assert [row.artifact_id for row in rows] == [first]


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_project_grants_write_without_explicit_grant(lineage_env, kind):
    env = lineage_env
    first = await publish(env, kind, "author", project_id=env.project_id)
    async with env.factory() as db:
        await upsert_project_agent(db, project_id=env.project_id, agent_id="writer", added_by=OWNER)
        await db.commit()
    second = await publish(env, kind, "writer", first)
    async with env.factory() as db:
        assert not await db.scalar(
            sa.select(ArtifactGrantRow.agent_id).where(
                ArtifactGrantRow.agent_id == "writer", ArtifactGrantRow.source == "explicit"
            )
        )
    assert second != first


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_cross_user_project_author_keeps_original_lineage_grants(lineage_env, kind):
    env = lineage_env
    first = await publish(env, kind, "author", project_id=env.project_id)
    await share(env, kind, first, ["writer"], ["writer"])
    member = "member@cognis.test"
    async with env.factory() as db:
        await create_user(db, member, name="Member", password_hash="test")
        await create_agent(
            db, agent_id="member-agent", owner_email=member, name="Member", status="active"
        )
        await upsert_project_agent(
            db, project_id=env.project_id, agent_id="member-agent", added_by=OWNER
        )
        await create_project_grant(
            db,
            project_id=env.project_id,
            granted_by=OWNER,
            grantee_user_email=member,
            permission="member",
        )
        conversation = await create_conversation(
            db,
            member,
            "member-agent",
            "agent_direct",
            project_id=env.project_id,
            visibility="project",
        )
        session = await create_session(db, conversation.conversation_id, member, "member-agent")
        await db.commit()
        env.contexts["member-agent"] = StepContext(
            agent=AgentDefinition(agent_id="member-agent", owner_email=member, name="Member"),
            conversation=ConversationModel(
                conversation_id=conversation.conversation_id,
                user_email=member,
                agent_id="member-agent",
                project_id=env.project_id,
                visibility="project",
                context=ConversationContext(type=conversation.context_type),
            ),
            session=SessionModel.model_validate(session, from_attributes=True),
            step_definition=StepDefinition(name="write", type="run", prompt=""),
            controller_tool_surface=CONTROLLER_TOOL_SURFACE_DIRECT_CHAT,
            turn_id=uuid.uuid4().hex,
        )
    second = await publish(env, kind, "member-agent", first)
    async with env.factory() as db:
        model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
        row = await db.get(model, second)
        assert (row.owner_email, row.owner_agent_id, row.author_email, row.author_agent_id) == (
            OWNER,
            "author",
            member,
            "member-agent",
        )
        grant = await db.scalar(
            sa.select(ArtifactGrantRow).where(
                ArtifactGrantRow.owner_email == OWNER,
                ArtifactGrantRow.content_ref == second,
                ArtifactGrantRow.agent_id == "writer",
                ArtifactGrantRow.source == "explicit",
            )
        )
        assert grant is not None and grant.permission == "write"
    assert await publish(env, kind, "writer", second) != second


async def open_topic_chat(env, agent, conversation_id, project_id=None, user_email=OWNER):
    """Make ``agent`` act in a new web chat, optionally shared with a project."""
    async with env.factory() as db:
        await create_conversation(
            db,
            user_email,
            agent,
            "web",
            conversation_id=conversation_id,
            project_id=project_id,
            visibility="project" if project_id else "private",
        )
        session = await create_session(db, conversation_id, user_email, agent)
        await db.commit()
    env.contexts[agent] = StepContext(
        agent=AgentDefinition(agent_id=agent, owner_email=user_email, name=agent, status="active"),
        conversation=ConversationModel(
            conversation_id=conversation_id,
            user_email=user_email,
            agent_id=agent,
            project_id=project_id,
            visibility="project" if project_id else "private",
            context=ConversationContext(type="web"),
        ),
        session=SessionModel.model_validate(session, from_attributes=True),
        step_definition=StepDefinition(name="write", type="run", prompt=""),
        controller_tool_surface=CONTROLLER_TOOL_SURFACE_DIRECT_CHAT,
        turn_id=uuid.uuid4().hex,
    )


async def move_chat_to_project(env, agent, project_id):
    """Add the agent's current chat to a project, as the chat's project control does."""
    conversation = env.contexts[agent].conversation
    async with env.factory() as db:
        row = await db.get(Conversation, conversation.conversation_id)
        await change_conversation_project(db, row, project_id=project_id, user_email=OWNER)
        await db.commit()
    env.contexts[agent].conversation = conversation.model_copy(
        update={"project_id": project_id, "visibility": "project"}
    )


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_owner_agent_revises_own_document_after_person_share_and_project_move(
    lineage_env, kind
):
    env = lineage_env
    # ``writer`` is not assigned to the project; it authors in its own chat.
    await open_topic_chat(env, "writer", "topic-writer")
    first = await publish(env, kind, "writer")
    second = await publish(env, kind, "writer", first)
    async with env.factory() as db:
        await create_user(db, "person@cognis.test", name="Person", password_hash="test")
        await db.commit()
        await set_person(
            db,
            OWNER,
            kind,
            second,
            PersonGrantRequest(principal_email="person@cognis.test", expected_version=0),
        )
    await move_chat_to_project(env, "writer", env.project_id)
    model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
    async with env.factory() as db:
        assert (await db.get(model, second)).project_id == env.project_id

    third = await publish(env, kind, "writer", second)

    async with env.factory() as db:
        head = await db.get(model, third)
        assert (head.lineage_id, head.revision, head.project_id) == (first, 3, env.project_id)
        assert (head.owner_agent_id, head.author_agent_id) == ("writer", "writer")
    # Another unassigned agent of the same person, working in the same project
    # with a read grant, still cannot revise a document it does not own.
    await share(env, kind, third, ["reader"])
    await open_topic_chat(env, "reader", "topic-reader", project_id=env.project_id)
    with pytest.raises(DeliverableRevisionError) as denied:
        await publish(env, kind, "reader", third)
    assert denied.value.code == "supersedes_access_denied"


async def read_content(env, agent, ref, *, user_email=OWNER):
    ctx = env.contexts[agent]
    return await handle_artifact_tool(
        "artifact_get_content",
        {"artifact_id": ref},
        llm=None,
        artifact_store=env.store,
        session_factory=env.factory,
        user_email=user_email,
        runtime_metadata={
            "agent_id": agent,
            "conversation_id": ctx.conversation.conversation_id,
            "session_id": ctx.session.session_id,
        },
    )


async def list_recent(env, agent, **arguments):
    ctx = env.contexts[agent]
    result = await handle_artifact_tool(
        "artifact_list_recent",
        {"limit": 50, **arguments},
        llm=None,
        artifact_store=env.store,
        session_factory=env.factory,
        user_email=OWNER,
        runtime_metadata={
            "agent_id": agent,
            "conversation_id": ctx.conversation.conversation_id,
            "session_id": ctx.session.session_id,
        },
    )
    assert not result.is_error, result.output
    return {item["artifact_id"] for item in result.metadata["items"]}


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_document_access_matrix_is_independent_of_the_work_context(lineage_env, kind):
    """Owner agent, assigned agents and explicit shares; the 2026-11-27 incident included.

    ``author`` is assigned to the project; ``writer`` and ``reader`` are not.
    """
    env = lineage_env
    model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
    async with env.factory() as db:
        other = await create_project(db, owner_email=OWNER, name="Other")
        await db.commit()

    async def head_of(ref):
        async with env.factory() as db:
            row = await db.get(model, ref)
        return row.revision, row.project_id, row.owner_agent_id

    # ``writer`` (not assigned) writes in a shared project chat: the document joins the project.
    await open_topic_chat(env, "writer", "topic-writer", project_id=env.project_id)
    head = await publish(env, kind, "writer")
    assert await head_of(head) == (1, env.project_id, "writer")

    # 1. The owner agent reads and revises it from another project and from no project.
    for chat, project_id in (("writer-other", other.project_id), ("writer-private", None)):
        await open_topic_chat(env, "writer", chat, project_id=project_id)
        read = await read_content(env, "writer", head)
        assert not read.is_error, read.output
        assert read.metadata["content"] == "written by writer"
        head = await publish(env, kind, "writer", head)
    # A revision keeps the project of the document it supersedes.
    assert await head_of(head) == (3, env.project_id, "writer")

    # 2. The assigned agent reads and revises project documents from another project,
    #    its own and another agent's.
    await open_topic_chat(env, "author", "author-project", project_id=env.project_id)
    own = await publish(env, kind, "author")
    await open_topic_chat(env, "author", "author-other", project_id=other.project_id)
    for ref in (own, head):
        read = await read_content(env, "author", ref)
        assert not read.is_error, read.output
    own = await publish(env, kind, "author", own)
    head = await publish(env, kind, "author", head)
    assert await head_of(own) == (2, env.project_id, "author")
    assert await head_of(head) == (4, env.project_id, "writer")
    # Default listing keeps to the acting work's project and own documents; naming the
    # project lists all of its documents.
    assert own in await list_recent(env, "author")
    assert head not in await list_recent(env, "author")
    assert {own, head} <= await list_recent(env, "author", project_id=env.project_id)

    # 3. An unassigned agent of the same person is denied, and told why.
    await open_topic_chat(env, "reader", "reader-other", project_id=other.project_id)
    denied_read = await read_content(env, "reader", head)
    assert denied_read.is_error
    assert denied_read.output == (
        f"Access denied: {head} is owned by agent 'writer' in project {env.project_id} and "
        "agent 'reader' has no read access to it. Only its owner agent, an agent it is "
        f"shared with, or an agent assigned to project {env.project_id} can read it."
    )
    with pytest.raises(DeliverableRevisionError) as denied_write:
        await publish(env, kind, "reader", head)
    assert denied_write.value.code == "supersedes_access_denied"
    assert "has no revise access" in str(denied_write.value)

    # 4. An explicit read share reads but does not write; a write share does both.
    await share(env, kind, head, ["reader"])
    read = await read_content(env, "reader", head)
    assert not read.is_error, read.output
    with pytest.raises(DeliverableRevisionError) as read_only:
        await publish(env, kind, "reader", head)
    assert read_only.value.code == "supersedes_access_denied"
    assert "has a read-only share of it" in str(read_only.value)
    await share(env, kind, head, ["reader"], ["reader"])
    head = await publish(env, kind, "reader", head)
    assert await head_of(head) == (5, env.project_id, "writer")

    # 5. Another person never learns that the document exists.
    stranger = "stranger@cognis.test"
    async with env.factory() as db:
        await create_user(db, stranger, name="Stranger", password_hash="test")
        await create_agent(
            db, agent_id="writer-of-stranger", owner_email=stranger, name="S", status="active"
        )
        await db.commit()
    await open_topic_chat(env, "writer-of-stranger", "topic-stranger", user_email=stranger)
    foreign = await read_content(env, "writer-of-stranger", head, user_email=stranger)
    assert foreign.is_error and foreign.output == f"Artifact not found: {head}"
    with pytest.raises(DeliverableRevisionError) as foreign_write:
        await publish(env, kind, "writer-of-stranger", head)
    assert foreign_write.value.code == "supersedes_not_found"


async def test_data_sql_access_matrix(lineage_env):
    import json

    from cognis.core.artifact_revisions import ContentActor, write_artifact_document
    from cognis.core.evaluation_runtime import EvaluationRuntime
    from cognis.core.rich_data import RichDataService
    from cognis.core.tool_router import ToolRouter
    from cognis.models.agent import AgentPermissions
    from cognis.models.tool import ToolCall
    from cognis.tools.builtin.workflow import DATA_SQL_TOOL
    from cognis.tools.registry import RegisteredTool, ToolRegistry

    env = lineage_env
    member, outsider = "member@cognis.test", "outsider@cognis.test"
    async with env.factory() as db:
        other = await create_project(db, owner_email=OWNER, name="Other")
        for email, agent in ((member, "member-agent"), (outsider, "outsider-agent")):
            await create_user(db, email, name=email, password_hash="test")
            await create_agent(db, agent_id=agent, owner_email=email, name=agent, status="active")
            await upsert_project_agent(
                db, project_id=env.project_id, agent_id=agent, added_by=OWNER
            )
        await create_project_grant(
            db,
            project_id=env.project_id,
            granted_by=OWNER,
            grantee_user_email=member,
            permission="viewer",
        )
        await db.commit()

    await open_topic_chat(env, "writer", "sql-origin", project_id=env.project_id)
    origin = env.contexts["writer"].session
    source, _ = await write_artifact_document(
        session_factory=env.factory,
        artifact_store=env.store,
        actor=ContentActor(OWNER, "writer", origin.conversation_id, origin.session_id),
        content=b"amount\n10\n",
        filename="state.csv",
        mime_type="text/csv",
        kind="file",
        purpose="artifact_write",
    )
    assert source.project_id == env.project_id
    await open_topic_chat(env, "writer", "sql-owner-other", project_id=other.project_id)
    await open_topic_chat(env, "author", "sql-assigned-other", project_id=other.project_id)
    await open_topic_chat(env, "reader", "sql-share-other", project_id=other.project_id)
    await open_topic_chat(env, "member-agent", "sql-viewer", user_email=member)
    await open_topic_chat(env, "outsider-agent", "sql-outsider", user_email=outsider)

    runtime = EvaluationRuntime()
    service = RichDataService(env.factory, env.store, runtime)
    env.factory.configure(info={"rich_data_service": service})
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=DATA_SQL_TOOL))
    router = ToolRouter(
        guardrails=SimpleNamespace(), artifact_store=env.store, session_factory=env.factory
    )

    async def run(agent, *, commit=False, ref=source.artifact_id):
        ctx = env.contexts[agent]
        args = {"sources": {"state": ref}, "sql": "SELECT amount FROM state"}
        if commit:
            args.update(
                sql="UPDATE state SET amount = CAST(amount AS INTEGER) + 1", commit="Increment"
            )
        result = await router.execute(
            ToolCall(name="data_sql", call_id=uuid.uuid4().hex, arguments=args),
            ctx.session,
            ctx.agent.model_copy(
                update={"permissions": AgentPermissions(tool_permissions={"*": "allow"})}
            ),
            registry,
            executor=None,
        )
        return result.is_error, json.loads(
            (result.metadata or {}).get("_raw_output", result.output)
        )

    try:
        for agent, amount in (("writer", 10), ("author", 11)):
            error, read = await run(agent)
            assert not error and read["rows"] == [{"amount": str(amount)}]
            error, result = await run(agent, commit=True)
            assert not error, result
            assert result["revisions"]["state"]["revision"] == amount - 8
        error, denied = await run("reader")
        assert error and denied["code"] == "access_denied"
        assert "has no read access" in denied["message"]
        await share(env, "artifact", source.artifact_id, ["reader"])
        for agent, reason in (
            ("reader", "has a read-only share"),
            ("member-agent", "the acting person has no write role"),
        ):
            error, read = await run(agent)
            assert not error and read["rows"] == [{"amount": "12"}]
            error, denied = await run(agent, commit=True)
            assert error and denied["code"] == "access_denied"
            assert denied["message"].startswith("Access denied:") and reason in denied["message"]
        for commit in (False, True):
            error, hidden = await run("outsider-agent", commit=commit)
            assert error and hidden["code"] == "not_found"
            assert (error, hidden) == await run(
                "outsider-agent", commit=commit, ref="art_" + uuid.uuid4().hex
            )
    finally:
        await runtime.close()
        await service.close()


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_project_member_agents_are_capped_by_the_members_project_role(lineage_env, kind):
    """A project grant is the share; the member's role caps what its assigned agent may do."""
    env = lineage_env
    model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
    first = await publish(env, kind, "author", project_id=env.project_id)
    member, outsider = "member@cognis.test", "outsider@cognis.test"
    async with env.factory() as db:
        for email, agent in ((member, "member-agent"), (outsider, "outsider-agent")):
            await create_user(db, email, name=email, password_hash="test")
            await create_agent(db, agent_id=agent, owner_email=email, name=agent, status="active")
            await upsert_project_agent(
                db, project_id=env.project_id, agent_id=agent, added_by=OWNER
            )
        grant = await create_project_grant(
            db,
            project_id=env.project_id,
            granted_by=OWNER,
            grantee_user_email=member,
            permission="viewer",
        )
        members_own = await create_project(db, owner_email=member, name="Member's own")
        await db.commit()
    # The member's agent works in the member's own project, not in the document's.
    await open_topic_chat(
        env, "member-agent", "member-own", project_id=members_own.project_id, user_email=member
    )
    read = await read_content(env, "member-agent", first, user_email=member)
    assert not read.is_error, read.output
    with pytest.raises(DeliverableRevisionError) as viewer_write:
        await publish(env, kind, "member-agent", first)
    assert viewer_write.value.code == "supersedes_access_denied"
    assert str(viewer_write.value) == (
        f"Access denied: agent 'member-agent' is assigned to project {env.project_id} of "
        f"{first} but may not revise it: the acting person has no write role in its project "
        f"{env.project_id}."
    )
    async with env.factory() as db:
        await update_project_grant_permission(db, grant.grant_id, "member")
        await db.commit()
    second = await publish(env, kind, "member-agent", first)
    async with env.factory() as db:
        row = await db.get(model, second)
    assert (row.revision, row.project_id, row.owner_email, row.author_email) == (
        2,
        env.project_id,
        OWNER,
        member,
    )

    # An agent assigned to the project gives nothing to a person without a project grant.
    await open_topic_chat(env, "outsider-agent", "outsider-chat", user_email=outsider)
    hidden = await read_content(env, "outsider-agent", second, user_email=outsider)
    assert hidden.is_error and hidden.output == f"Artifact not found: {second}"
    with pytest.raises(DeliverableRevisionError) as outsider_write:
        await publish(env, kind, "outsider-agent", second)
    assert outsider_write.value.code == "supersedes_not_found"


async def read_as(env, ref, *, agent_id, conversation_id, session_id):
    return await handle_artifact_tool(
        "artifact_get_content",
        {"artifact_id": ref},
        llm=None,
        artifact_store=env.store,
        session_factory=env.factory,
        user_email=OWNER,
        runtime_metadata={
            "agent_id": agent_id,
            "conversation_id": conversation_id,
            "session_id": session_id,
        },
    )


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_assignment_keeps_shared_agent_and_specialist_restrictions(lineage_env, kind):
    env = lineage_env
    first = await publish(env, kind, "author", project_id=env.project_id)
    lender = "lender@cognis.test"
    async with env.factory() as db:
        other = await create_project(db, owner_email=OWNER, name="Other")
        await create_user(db, lender, name="Lender", password_hash="test")
        await create_agent(db, agent_id="lent", owner_email=lender, name="Lent", status="active")
        use_grant = AgentGrantRow(
            grant_id=f"grant_{uuid.uuid4().hex}",
            agent_id="lent",
            grantee_user_email=OWNER,
            granted_by=lender,
        )
        db.add(use_grant)
        await upsert_project_agent(
            db,
            project_id=env.project_id,
            agent_id="lent",
            added_by=lender,
            shared_with_members=True,
        )
        await db.commit()
    # An agent shared with the person reads the project's documents, from another project.
    await open_topic_chat(env, "lent", "lent-chat", project_id=other.project_id)
    ctx = env.contexts["lent"]
    reach = {
        "agent_id": "lent",
        "conversation_id": ctx.conversation.conversation_id,
        "session_id": ctx.session.session_id,
    }
    assert not (await read_as(env, first, **reach)).is_error
    # It owns a document of its lender, but acting for this person that gives nothing.
    async with env.factory() as db:
        lenders = await save_human_artifact(
            env.factory,
            env.store,
            lender,
            content=b"lender's own state",
            filename="lender.txt",
            mime_type="text/plain",
        )
        row = await db.get(ArtifactRecordRow, lenders)
        row.owner_agent_id = "lent"
        await db.commit()
    hidden = await read_as(env, lenders, **reach)
    assert hidden.is_error and hidden.output == f"Artifact not found: {lenders}"
    # With the direct use grant gone, assignment still lets the person use it in the project.
    async with env.factory() as db:
        (await db.get(AgentGrantRow, use_grant.grant_id)).revoked_at = datetime.now(UTC)
        await db.commit()
    assert not (await read_as(env, first, **reach)).is_error
    # Without the assignment either, it is just another agent and is told so.
    async with env.factory() as db:
        await remove_project_agent(db, env.project_id, "lent")
        await db.commit()
    unassigned = await read_as(env, first, **reach)
    assert unassigned.is_error and unassigned.output.startswith(f"Access denied: {first} is owned")
    with pytest.raises(DeliverableRevisionError) as unassigned_write:
        await publish(env, kind, "lent", first)
    assert unassigned_write.value.code == "supersedes_access_denied"

    # A specialist acts for its parent only within the parent's work project.
    for chat, project_id, allowed in (
        ("parent-project", env.project_id, True),
        ("parent-other", other.project_id, False),
    ):
        await open_topic_chat(env, "author", chat, project_id=project_id)
        parent = env.contexts["author"].session
        async with env.factory() as db:
            child = await create_session(
                db,
                chat,
                OWNER,
                "system:explore",
                parent_session_id=parent.session_id,
            )
            await db.commit()
        result = await read_as(
            env,
            first,
            agent_id="system:explore",
            conversation_id=chat,
            session_id=child.session_id,
        )
        assert result.is_error is not allowed, result.output


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_explicit_shares_are_capped_by_the_persons_project_role(lineage_env, kind):
    """A member's own project document, shared with another of the member's agents."""
    env = lineage_env
    member = "member@cognis.test"
    async with env.factory() as db:
        await create_user(db, member, name="Member", password_hash="test")
        for agent in ("member-author", "member-helper"):
            await create_agent(db, agent_id=agent, owner_email=member, name=agent, status="active")
        await upsert_project_agent(
            db, project_id=env.project_id, agent_id="member-author", added_by=OWNER
        )
        grant = await create_project_grant(
            db,
            project_id=env.project_id,
            granted_by=OWNER,
            grantee_user_email=member,
            permission="member",
        )
        await db.commit()
    await open_topic_chat(
        env, "member-author", "member-author-chat", project_id=env.project_id, user_email=member
    )
    first = await publish(env, kind, "member-author")
    async with env.factory() as db:
        model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
        await replace_explicit_shares(
            db, await db.get(model, first), member, ["member-helper"], ["member-helper"]
        )
        await db.commit()
    await open_topic_chat(env, "member-helper", "member-helper-chat", user_email=member)
    second = await publish(env, kind, "member-helper", first)

    # Downgraded to viewer: the write share no longer writes, but still reads.
    async with env.factory() as db:
        await update_project_grant_permission(db, grant.grant_id, "viewer")
        await db.commit()
    assert not (await read_content(env, "member-helper", second, user_email=member)).is_error
    with pytest.raises(DeliverableRevisionError) as capped:
        await publish(env, kind, "member-helper", second)
    assert capped.value.code == "supersedes_access_denied"
    assert str(capped.value) == (
        f"Access denied: agent 'member-helper' has a share of {second} but may not revise it: "
        f"the acting person has no write role in its project {env.project_id}."
    )

    # Without the project grant the share gives nothing at all.
    async with env.factory() as db:
        await revoke_project_grant(db, grant.grant_id)
        await db.commit()
    hidden = await read_content(env, "member-helper", second, user_email=member)
    assert hidden.is_error and hidden.output.startswith("Access denied: ")
    assert "written by member-helper" not in hidden.output


async def test_expired_artifacts_are_neither_read_nor_revised(lineage_env):
    env = lineage_env
    await open_topic_chat(env, "writer", "writer-private")
    first = await publish(env, "artifact", "writer")
    async with env.factory() as db:
        (await db.get(ArtifactRecordRow, first)).expires_at = datetime.now(UTC) - timedelta(
            minutes=1
        )
        await db.commit()
    read = await read_content(env, "writer", first)
    assert read.is_error and read.output == f"Artifact not found: {first}"
    with pytest.raises(DeliverableRevisionError) as expired:
        await publish(env, "artifact", "writer", first)
    assert expired.value.code == "supersedes_not_found"


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_project_chat_names_its_own_project_without_assignment(lineage_env, kind):
    env = lineage_env
    await open_topic_chat(env, "writer", "topic-writer", project_id=env.project_id)
    named = await publish(env, kind, "writer", project_id=env.project_id)
    implicit = await publish(env, kind, "writer")
    model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
    async with env.factory() as db:
        assert (await db.get(model, named)).project_id == env.project_id
        assert (await db.get(model, implicit)).project_id == env.project_id
        other = await create_project(db, owner_email=OWNER, name="Other")
        await db.commit()
    with pytest.raises(DeliverableRevisionError) as denied:
        await publish(env, kind, "writer", project_id=other.project_id)
    assert denied.value.code == "project_not_writable"
    async with env.factory() as db:
        await update_project(db, env.project_id, status="archived")
        await db.commit()
    with pytest.raises(DeliverableRevisionError) as archived:
        await publish(env, kind, "writer", project_id=env.project_id)
    assert archived.value.code == "project_not_writable"


@pytest.mark.parametrize("kind", ["artifact", "deliverable"])
async def test_owner_agent_revision_follows_person_project_write_role(lineage_env, kind):
    env = lineage_env
    member = "member@cognis.test"
    async with env.factory() as db:
        await create_user(db, member, name="Member", password_hash="test")
        await create_agent(
            db, agent_id="member-agent", owner_email=member, name="Member", status="active"
        )
        grant = await create_project_grant(
            db,
            project_id=env.project_id,
            granted_by=OWNER,
            grantee_user_email=member,
            permission="member",
        )
        await db.commit()
    await open_topic_chat(
        env, "member-agent", "topic-member", project_id=env.project_id, user_email=member
    )
    first = await publish(env, kind, "member-agent")
    second = await publish(env, kind, "member-agent", first)
    model = ArtifactRecordRow if kind == "artifact" else DeliverableRow
    async with env.factory() as db:
        assert (await db.get(model, second)).project_id == env.project_id
        await update_project_grant_permission(db, grant.grant_id, "viewer")
        await db.commit()
    with pytest.raises(DeliverableRevisionError) as denied:
        await publish(env, kind, "member-agent", second)
    assert denied.value.code == "supersedes_access_denied"
    assert str(denied.value) == (
        f"Access denied: agent 'member-agent' owns {second} but may not revise it: "
        f"the acting person has no write role in its project {env.project_id}."
    )


async def test_populated_write_schema_bootstrap_and_migration_converge(lineage_env):
    env = lineage_env
    artifact = await publish(env, "artifact", "author")
    deliverable = await publish(env, "deliverable", "author")
    await share(env, "artifact", artifact, ["reader"])
    await share(env, "deliverable", deliverable, ["reader"])
    async with env.engine.begin() as connection:
        await connection.run_sync(rollback_document_write_schema)

        def upgrade(sync):
            migration = importlib.import_module(
                "cognis.store.migrations.versions.190_document_write_access"
            )
            ensure_artifact_access_schema(sync)
            ensure_artifact_access_schema(sync)
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()
                migration.upgrade()
            for table in ("artifacts", "deliverables"):
                actual = {column["name"]: column for column in sa.inspect(sync).get_columns(table)}
                assert actual["author_email"]["nullable"] is True
                assert actual["author_agent_id"]["nullable"] is True
            actual = {
                column["name"]: column for column in sa.inspect(sync).get_columns("artifact_grants")
            }
            assert actual["permission"]["nullable"] is False

        await connection.run_sync(upgrade)
    async with env.factory() as db:
        for model, ref in ((ArtifactRecordRow, artifact), (DeliverableRow, deliverable)):
            row = await db.get(model, ref)
            assert (row.owner_agent_id, row.author_email) == ("author", OWNER)
        grants = list(
            await db.scalars(
                sa.select(ArtifactGrantRow).where(
                    ArtifactGrantRow.agent_id == "reader", ArtifactGrantRow.source == "explicit"
                )
            )
        )
        assert {row.content_ref for row in grants} == {artifact, deliverable}
        assert {row.permission for row in grants} == {"read"}
