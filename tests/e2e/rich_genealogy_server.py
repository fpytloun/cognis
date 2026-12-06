"""Disposable localhost fixture: a synthetic family tree over the real Rich routes.

    uv run python tests/e2e/rich_genealogy_server.py

Binds 127.0.0.1 only (COGNIS_RICH_GENEALOGY_PORT, default 8275), with temporary metadata,
storage and signing keys. GET /fixture returns the private view URL and a `cognis_session`
cookie value for the reader, whose own person the tree opens on. Build the standalone viewer first
(make build-standalone).
"""

from __future__ import annotations

import asyncio
import os
import secrets
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI

from cognis.api.middleware import AuthenticationMiddleware
from cognis.api.routes import artifacts, deliverables
from cognis.api.websocket import handle_websocket
from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.cluster_signals import ClusterSignalService
from cognis.core.deliverable_authoring import resolve_deliverable_authoring
from cognis.core.deliverable_writes import write_deliverable_document
from cognis.core.document_watches import DocumentWatches
from cognis.core.evaluation_runtime import EvaluationRuntime
from cognis.core.events import EventBus
from cognis.core.feedback.agents import FeedbackAgents
from cognis.core.feedback.primitives import Payloads, Tokens
from cognis.core.feedback.service import FeedbackService
from cognis.core.feedback.sources import Sources
from cognis.core.lineage_events import LineageEvents
from cognis.core.rich_actions import RichActions
from cognis.core.rich_data import RichDataService
from cognis.core.task_queue import TaskQueue
from cognis.core.workflow_registry import WorkflowRegistry
from cognis.providers.auth.jwt import JWTAuthProvider
from cognis.security import create_password_hasher
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, Base, User
from cognis.store.queries import create_browser_session, create_conversation
from tests.e2e.genealogy_fixture import (
    DOCUMENT_PURPOSE,
    PHOTO_PURPOSE,
    document_scan,
    generate,
    ledger,
    payload,
    portrait,
)

PORT = int(os.environ.get("COGNIS_RICH_GENEALOGY_PORT", "8275"))
READER = "reader@localhost.invalid"


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cognis-genealogy-acceptance-") as temporary:
        root = Path(temporary)
        engine = create_engine(f"sqlite+aiosqlite:///{root / 'metadata.db'}")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = create_session_factory(engine)
        store = ArtifactStore(
            ArtifactStoreConfig(
                path=str(root / "artifacts"),
                signing_secret=secrets.token_hex(32),
                base_url=f"http://127.0.0.1:{PORT}",
            )
        )
        runtime, bus = EvaluationRuntime(), EventBus()
        lineage = LineageEvents(bus, "genealogy-acceptance")
        data = RichDataService(factory, store, runtime)
        factory.configure(info={"rich_data_service": data, "lineage_events": lineage})
        async with factory() as session:
            user = User(email=READER, name="Synthetický čtenář", role="user")
            session.add(user)
            await session.flush()
            agent = Agent(agent_id="genealogy", owner_email=user.email, name="Genealogy")
            session.add(agent)
            await session.flush()
            conversation = await create_conversation(
                session, user.email, agent.agent_id, "agent_direct"
            )
            _browser, session_cookie = await create_browser_session(
                session,
                user_email=user.email,
                expires_at=datetime.now(UTC) + timedelta(hours=8),
                auth_version=user.auth_version or 0,
            )
            await session.commit()
        actor = ContentActor(user.email, agent.agent_id, conversation.conversation_id, None)

        async def artifact(content: bytes, filename: str, mime: str, purpose: str) -> str:
            row, _ = await write_artifact_document(
                session_factory=factory,
                artifact_store=store,
                actor=actor,
                content=content,
                filename=filename,
                mime_type=mime,
                kind="image" if mime.startswith("image/") else "file",
                purpose=purpose,
            )
            return row.artifact_id

        people, partners, reader = generate()
        photos: dict[str, list[str]] = {}
        # Roughly a fifth of the people have photos, some several; the reader's family does.
        for index, person in enumerate(people):
            count = 3 if person.id == reader else (1 if index % 5 == 0 else 0) + (index % 23 == 0)
            for variant in range(count):
                photos.setdefault(person.id, []).append(
                    await artifact(
                        portrait(person, variant),
                        f"{person.id}-{variant}.jpg",
                        "image/jpeg",
                        PHOTO_PURPOSE,
                    )
                )
        # The reader has two register PDFs, a letter scan and one file outside the grant.
        me = next(person for person in people if person.id == reader)
        documents = {
            reader: [
                (
                    await artifact(
                        document_scan("Křestní list", me, me.birth, pdf=True),
                        "krestni-list.pdf",
                        "application/pdf",
                        DOCUMENT_PURPOSE,
                    ),
                    "Křestní list",
                    str(me.birth),
                    "matrika",
                ),
                (
                    await artifact(
                        document_scan("Oddací list", me, me.birth + 24, pdf=True),
                        "oddaci-list.pdf",
                        "application/pdf",
                        DOCUMENT_PURPOSE,
                    ),
                    "Oddací list",
                    str(me.birth + 24),
                    "oddací list",
                ),
                (
                    await artifact(
                        document_scan("Dopis", me, me.birth + 30, pdf=False),
                        "dopis.jpg",
                        "image/jpeg",
                        DOCUMENT_PURPOSE,
                    ),
                    "Dopis sestře",
                    str(me.birth + 30),
                    "dopis",
                ),
                (
                    await artifact(
                        document_scan("Daňové přiznání", me, me.birth + 40, pdf=True),
                        "dane.pdf",
                        "application/pdf",
                        "private_tax",
                    ),
                    "Daňové přiznání",
                    str(me.birth + 40),
                    "úřední",
                ),
            ]
        }
        path = root / "ledger.duckdb"
        await asyncio.to_thread(ledger, path, people, partners, photos, {READER: reader}, documents)
        source = await artifact(
            path.read_bytes(), "rodokmen.duckdb", "application/vnd.duckdb", "artifact_write"
        )
        authoring = await resolve_deliverable_authoring(
            {"action": "rich", "payload": payload(source)},
            session_factory=factory,
            artifact_store=store,
            owner_email=user.email,
            agent_id=agent.agent_id,
            conversation_id=conversation.conversation_id,
        )
        document = await write_deliverable_document(
            session_factory=factory,
            artifact_store=store,
            actor=actor,
            turn_id="genealogy-acceptance",
            step_run_id=None,
            authoring=authoring,
        )
        key = ec.generate_private_key(ec.SECP256R1())
        private, public = root / "private.pem", root / "public.pem"
        private.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        public.write_bytes(
            key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        auth = JWTAuthProvider(private, public)
        app = FastAPI()
        app.state.serve_ui = True
        app.include_router(deliverables.router)
        app.include_router(artifacts.router)
        app.add_api_websocket_route("/api/v1/ws", handle_websocket)
        app.state.session_factory, app.state.artifact_store = factory, store
        app.state.auth_provider, app.state.event_bus = auth, bus
        app.state.password_hasher = create_password_hasher()
        app.state.document_watches = DocumentWatches(factory, bus, store)
        app.add_middleware(AuthenticationMiddleware)
        registry = WorkflowRegistry(factory)
        queue = TaskQueue(
            session_factory=factory,
            workflow_engine=AsyncMock(),
            workflow_registry=registry,
            event_bus=bus,
        )
        sources = Sources(factory, store, Tokens(secrets.token_hex(32)), AsyncMock())
        packets = Payloads(factory, store)
        feedback = FeedbackService(
            sources, packets, FeedbackAgents(sources, packets, AsyncMock()), AsyncMock(), queue
        )
        app.state.rich_actions = RichActions(
            factory=factory,
            store=store,
            feedback=feedback,
            queue=queue,
            registry=registry,
            data=data,
            bus=bus,
            cluster=ClusterSignalService(
                database_url=str(engine.url),
                controller_id="rich-genealogy-fixture",
                session_factory=factory,
                event_bus=bus,
                scope_provider=None,
                enabled=False,
            ),
        )
        await app.state.rich_actions.start()

        @app.get("/fixture")
        async def fixture() -> dict[str, str | int]:
            return {
                "view_url": f"http://127.0.0.1:{PORT}/api/v1/deliverables/{document.deliverable_id}/view",
                "deliverable_id": document.deliverable_id,
                "access_token": auth.sign_access_token(user.email, user.name, user.role),
                "session_cookie": session_cookie,
                "reader_person": reader,
                "people": len(people),
                "photos": sum(len(items) for items in photos.values()),
            }

        try:
            await uvicorn.Server(
                uvicorn.Config(
                    app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False
                )
            ).serve()
        finally:
            await app.state.rich_actions.close()
            await lineage.close()
            await runtime.close()
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
