"""Shared fixture for Trash tests: people, a project, a chat, files and documents."""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from PIL import Image
from sqlalchemy import schema as sa_schema
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.core.content_dependencies import RichPurposeChecker
from cognis.core.content_lifecycle import ContentLifecycleService, LifecycleActor
from cognis.store.content_trash_schema import mark_chat_attachments_backfilled_if_new
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, Base, DeliverableRow
from cognis.store.queries import (
    create_agent,
    create_artifact_record,
    create_conversation,
    create_deliverable,
    create_project,
    create_project_grant,
    create_user,
)

OWNER = "owner@example.com"
MANAGER = "manager@example.com"
MEMBER = "member@example.com"
OTHER = "other@example.com"
AGENT = "author"
OTHER_AGENT = "other-author"
PROJECT = "proj-trash"
CHAT = "chat-trash"
OTHER_CHAT = "chat-other"


def png(width: int = 2, height: int = 3) -> bytes:
    """A small decodable PNG."""
    output = BytesIO()
    Image.new("RGB", (width, height), color="white").save(output, format="PNG")
    return output.getvalue()


def art_id() -> str:
    """A fresh artifact ID in the canonical shape."""
    return f"art_{uuid.uuid4().hex}"


def person(email: str = OWNER) -> LifecycleActor:
    """A person acting in the UI."""
    return LifecycleActor(kind="person", email=email)


def agent(email: str = OWNER, agent_id: str = AGENT, conversation_id: str = CHAT) -> LifecycleActor:
    """An agent acting for ``email`` in its chat."""
    return LifecycleActor(
        kind="agent", email=email, agent_id=agent_id, conversation_id=conversation_id
    )


def rule(email: str | None = OWNER, *, level: str = "user") -> LifecycleActor:
    """A lifecycle rule of ``email`` (user level) or of the instance."""
    return LifecycleActor(
        kind="rule",
        email=email,
        rule_id="rule_1",
        run_id="run_1",
        rule_level=level,  # type: ignore[arg-type]
    )


@dataclass
class TrashEnv:
    """Database, store and service of one test."""

    factory: Any
    store: ArtifactStore
    service: ContentLifecycleService

    async def file(
        self,
        ref: str | None = None,
        *,
        owner: str = OWNER,
        content: bytes | None = None,
        mime: str = "image/png",
        kind: str = "image",
        purpose: str = "artifact_write",
        status: str = "attached",
        conversation_id: str | None = None,
        message_role: str | None = None,
        project_id: str | None = None,
        lineage_id: str | None = None,
        revision: int = 1,
        supersedes: str | None = None,
        owner_agent_id: str | None = AGENT,
    ) -> str:
        """Store bytes and create an artifact row; returns its ID."""
        ref = ref or art_id()
        content = png() if content is None else content
        filename = f"{ref}.{'png' if mime == 'image/png' else 'bin'}"
        stored = await self.store.async_save("artifacts", ref, filename, content, mime, owner)
        async with self.factory() as session:
            await create_artifact_record(
                session,
                artifact_id=ref,
                namespace="artifacts",
                object_id=ref,
                filename=filename,
                owner_email=owner,
                owner_agent_id=owner_agent_id,
                purpose=purpose,
                kind=kind,
                mime_type=mime,
                size_bytes=len(content),
                stored_bytes=stored,
                status=status,
                conversation_id=conversation_id,
                message_role=message_role,
                content_hash=hashlib.sha256(content).hexdigest(),
                lineage_id=lineage_id or ref,
                revision=revision,
                supersedes_artifact_id=supersedes,
                project_id=project_id,
            )
            await session.commit()
        return ref

    async def document(
        self,
        *,
        content: str = "# Report",
        rich: dict[str, Any] | None = None,
        title: str = "Report",
        conversation_id: str = CHAT,
        supersedes: str | None = None,
        owner: str = OWNER,
        project_id: str | None = None,
    ) -> str:
        """Publish a deliverable revision through the real write path."""
        async with self.factory() as session:
            row = await create_deliverable(
                session,
                conversation_id=conversation_id,
                content=content,
                format="rich" if rich is not None else "markdown",
                rich=rich,
                title=title,
                artifact_store=self.store,
                published_owner_email=owner,
                media_owner_email=owner,
                supersedes_deliverable_id=supersedes,
                project_id=project_id,
            )
            row.status = "delivered"
            await session.commit()
            return row.deliverable_id

    async def status(self, ref: str) -> str:
        """Current status of an artifact or deliverable row (``gone`` when reaped)."""
        from cognis.store.models import ArtifactRecordRow

        model: Any = DeliverableRow if ref.startswith("dlv_") else ArtifactRecordRow
        async with self.factory() as session:
            row = await session.get(model, ref)
            return "gone" if row is None else str(row.status)


async def build_env(
    tmp_path: Path, *, store: ArtifactStore | None = None, engine: Any = None
) -> TrashEnv:
    """Seed people, agents, a project with roles and two chats."""
    engine = engine or create_engine(f"sqlite+aiosqlite:///{tmp_path}/trash.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # As on a new installation: no earlier chat attachments to backfill.
        await conn.run_sync(mark_chat_attachments_backfilled_if_new)
    factory = create_session_factory(engine)
    store = store or ArtifactStore(
        ArtifactStoreConfig(
            path=str(tmp_path / "files"),
            base_url="http://trash.test",
            signing_secret="trash-test-signing-secret",
        )
    )
    async with factory() as session:
        for email in (OWNER, MANAGER, MEMBER, OTHER):
            await create_user(session, email=email, name=email, password_hash="test")
        await create_agent(session, agent_id=AGENT, owner_email=OWNER, name="Author")
        await create_agent(session, agent_id=OTHER_AGENT, owner_email=OTHER, name="Other")
        await session.execute(sa.update(Agent).values(status="active"))
        await create_project(session, project_id=PROJECT, owner_email=OWNER, name="Trash project")
        await create_project_grant(
            session,
            project_id=PROJECT,
            granted_by=OWNER,
            grantee_user_email=MANAGER,
            permission="manager",
        )
        await create_project_grant(
            session,
            project_id=PROJECT,
            granted_by=OWNER,
            grantee_user_email=MEMBER,
            permission="member",
        )
        await create_conversation(
            session,
            conversation_id=CHAT,
            user_email=OWNER,
            agent_id=AGENT,
            context_type="web",
            project_id=PROJECT,
            visibility="project",
            title="Trash chat",
        )
        await create_conversation(
            session,
            conversation_id=OTHER_CHAT,
            user_email=OTHER,
            agent_id=OTHER_AGENT,
            context_type="web",
            title="Other chat",
        )
        await session.commit()
    factory.artifact_store = store
    service = ContentLifecycleService(
        session_factory=factory,
        artifact_store=store,
        purpose_checker=RichPurposeChecker(factory, store, None),
    )
    return TrashEnv(factory=factory, store=store, service=service)


@asynccontextmanager
async def postgres_env(tmp_path: Path) -> AsyncIterator[TrashEnv]:
    """A seeded environment in a throwaway PostgreSQL schema."""
    database_url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
    url = make_url(database_url).set(drivername="postgresql+asyncpg")
    schema = f"trash_{uuid.uuid4().hex}"
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(sa_schema.CreateSchema(schema))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        yield await build_env(tmp_path, engine=engine)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(sa_schema.DropSchema(schema, cascade=True))
        await admin.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
async def trash_env(request, tmp_path: Path):
    """A seeded SQLite or PostgreSQL database with a filesystem store."""
    if request.param == "sqlite":
        yield await build_env(tmp_path)
        return
    async with postgres_env(tmp_path) as env:
        yield env
