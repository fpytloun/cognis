"""Disposable localhost acceptance fixture over the real Rich services/routes."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import secrets
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from cognis.api.middleware import AuthenticationMiddleware
from cognis.api.routes import artifacts, deliverables
from cognis.api.routes import feedback as feedback_routes
from cognis.api.websocket import handle_websocket
from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.cluster_signals import ClusterSignalService
from cognis.core.deliverable_authoring import resolve_deliverable_authoring
from cognis.core.deliverable_links import signed_deliverable_view_link
from cognis.core.deliverable_writes import write_deliverable_document
from cognis.core.document_watches import DocumentWatches
from cognis.core.evaluation_runtime import EvaluationRuntime
from cognis.core.events import EventBus
from cognis.core.feedback.agents import FeedbackAgents
from cognis.core.feedback.primitives import Actor, FeedbackError, Payloads, Tokens
from cognis.core.feedback.service import FeedbackService
from cognis.core.feedback.sources import Sources
from cognis.core.lineage_events import LineageEvents
from cognis.core.rich_actions import RichActions
from cognis.core.rich_data import RichDataService
from cognis.core.task_queue import TaskQueue, _row_to_task_model
from cognis.core.workflow_registry import WorkflowRegistry
from cognis.models import feedback as dto
from cognis.providers.auth.jwt import JWTAuthProvider
from cognis.rendering.deliverables import render_standalone_shell
from cognis.security import create_password_hasher
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import Agent, ArtifactRecordRow, Base, User
from cognis.store.queries import (
    create_conversation,
    get_artifact_lineage_head,
    update_task_status,
)

PORT = int(os.environ.get("COGNIS_RICH_LIVE_PORT", "8274"))
ROOT = Path(__file__).resolve().parents[2]
HISTORY = (ROOT / "tests/e2e/golden/coffee-purchases.csv").read_text()


class Mutation(BaseModel):
    """Bounded operations available only on the disposable fixture."""

    operation: Literal["reset", "deliver", "remove-alpha", "finish-action", "details-error"]


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cognis-coffee-acceptance-") as temporary:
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
        lineage = LineageEvents(bus, "coffee-acceptance")
        factory.configure(
            info={
                "rich_data_service": RichDataService(factory, store, runtime),
                "lineage_events": lineage,
            }
        )
        async with factory() as session:
            user = User(
                email="coffee-test@localhost.invalid", name="Coffee acceptance", role="user"
            )
            session.add(user)
            await session.flush()
            agent = Agent(
                agent_id="coffee-acceptance", owner_email=user.email, name="Coffee acceptance"
            )
            session.add(agent)
            await session.flush()
            conversation = await create_conversation(
                session, user.email, agent.agent_id, "agent_direct"
            )
            await session.commit()
        actor = ContentActor(user.email, agent.agent_id, conversation.conversation_id, None)

        async def artifact(
            content: bytes, filename: str, mime: str, previous: ArtifactRecordRow | None = None
        ) -> ArtifactRecordRow:
            supersedes = None
            if previous is not None:
                # The document chat and actions also write sources: follow the head.
                async with factory() as db:
                    head = await get_artifact_lineage_head(
                        db, previous.lineage_id or previous.artifact_id
                    )
                assert head is not None
                supersedes = head.artifact_id
            row, _ = await write_artifact_document(
                session_factory=factory,
                artifact_store=store,
                actor=actor,
                content=content,
                filename=filename,
                mime_type=mime,
                kind="file",
                purpose="artifact_write",
                supersedes=supersedes,
            )
            return row

        state_path = Path(
            os.environ.get(
                "COGNIS_RICH_COFFEE_STATE_PATH", str(ROOT / "tests/e2e/golden/coffee-state.json")
            )
        )
        state = json.loads(state_path.read_text())
        state_row = await artifact(
            json.dumps(state).encode(), "coffee-state.json", "application/json"
        )
        history_row = await artifact(HISTORY.encode(), "synthetic-purchases.csv", "text/csv")
        recipe = (
            (ROOT / "cognis/core/rich_assets/data-dashboard.md")
            .read_text()
            .split("```json\n", 1)[1]
            .split("```", 1)[0]
        )
        payload = json.loads(recipe)
        payload["data_sources"] = {
            "state": {"artifact": state_row.artifact_id},
            "history": {"artifact": history_row.artifact_id},
        }
        payload["params"]["period"]["default"] = ["2026-10-01", "2026-12-01"]
        payload["actions"] = payload.get("actions", {}) | {
            "check": {
                "label": "Check the ledger",
                "confirm": True,
                "inputs": {"grams": {"type": "number", "min": 1, "max": 5000, "default": 250}},
                "workflow": {
                    "steps": [
                        {
                            "name": "checked",
                            "type": "condition",
                            "condition": {"if": "{{ inputs.grams > 0 }}"},
                        }
                    ]
                },
            }
        }
        payload["blocks"].append({"type": "action", "title": "Ledger check", "run": "check"})
        payload["actions"]["rate"] = {
            "label": "Rate purchase",
            "inputs": {
                "purchase": {
                    "type": "enum",
                    "options": {"bind": "{{ data.history | map(attribute='id') | list }}"},
                },
                "stars": {"type": "number", "min": 1, "max": 5, "default": 4},
            },
            "workflow": {
                "steps": [
                    {
                        "name": "rated",
                        "type": "condition",
                        "condition": {"if": "{{ inputs.stars >= 1 }}"},
                    }
                ]
            },
        }
        payload["actions"]["upload_label"] = {
            "label": "Save coffee label",
            "inputs": {
                "photo": {
                    "type": "file",
                    "accept": ["image/*"],
                    "max_bytes": 6 * 1024 * 1024,
                    "max_files": 1,
                },
                "bought_myself": {"type": "boolean", "default": True},
            },
            "workflow": {
                "steps": [
                    {
                        "name": "received",
                        "type": "complete",
                        "complete": {
                            "summary": "Received synthetic label {{ inputs.photo[0].artifact_id }}",
                            "outputs": {"photo": "{{ inputs.photo[0].artifact_id }}"},
                        },
                    }
                ]
            },
        }
        for block in payload["blocks"]:
            if block["type"] == "data_table":
                block["row_action"] = {"run": "rate", "input": "purchase"}
        payload["blocks"].append({"type": "action", "title": "Coffee label", "run": "upload_label"})
        table_priorities_fixture = os.environ.get("COGNIS_RICH_TABLE_PRIORITIES_FIXTURE") == "1"
        row_actions_fixture = (
            os.environ.get("COGNIS_RICH_ROW_ACTION_FIXTURE") == "1" or table_priorities_fixture
        )
        if os.environ.get("COGNIS_RICH_RENDERER_FIXTURE") == "1" or row_actions_fixture:
            from io import BytesIO

            from PIL import Image, ImageDraw

            from tests.e2e.rich_renderer_fixture import renderer_payload

            photo = Image.new("RGB", (300, 400), "#eae3d4")
            ImageDraw.Draw(photo).text((40, 180), "LABEL PHOTO", fill="#3a2c21")
            image_bytes = BytesIO()
            photo.save(image_bytes, format="PNG")
            label = await artifact(image_bytes.getvalue(), "label.png", "image/png")
            if row_actions_fixture:
                payload["actions"]["rate"]["inputs"].update(
                    {
                        "stars": {
                            "type": "number",
                            "min": 1,
                            "max": 5,
                            "default": 4,
                            "display": "stars",
                        },
                        "cups": {"type": "number", "min": 1, "max": 5, "default": 2},
                        "roast": {
                            "type": "enum",
                            "options": ["Light", "Medium", "Dark"],
                            "default": "Medium",
                        },
                        "method": {
                            "type": "enum",
                            "options": [
                                "Espresso",
                                "Filter",
                                "French press",
                                "AeroPress",
                                "Cold brew",
                                "Moka",
                            ],
                            "default": "Filter",
                        },
                    }
                )
                state["rows"] = [
                    {
                        "id": index,
                        "product": product,
                        "label": label.artifact_id if index == 1 else None,
                        "roaster": "Synthetic studio roaster — single origin",
                        "origin": "Ethiopia · washed · seasonal lot",
                        "stars": 3 if index == 1 else 4,
                    }
                    for index, product in ((1, "Alpha"), (2, "Beta"))
                ]
                state_row = await artifact(
                    json.dumps(state).encode(),
                    "coffee-state.json",
                    "application/json",
                    state_row,
                )
                table = {
                    "type": "data_table",
                    "row_key": "id",
                    "columns": [
                        {"key": "id", "label": "ID"},
                        {"key": "product", "label": "Coffee"},
                        {
                            "key": "label",
                            "label": "Label",
                            "format": "image",
                            "images": [{"ref": label.artifact_id, "alt": "Coffee label"}],
                        },
                        {"key": "roaster", "label": "Roaster"},
                        {"key": "origin", "label": "Origin"},
                        {"key": "stars", "label": "Stars"},
                    ],
                    "rows": {"bind": "{{ data.state.rows }}"},
                }
                payload = {
                    "type": "dashboard",
                    "title": "Coffee row actions",
                    "data_sources": {
                        "state": {"artifact": state_row.artifact_id},
                        "history": {"artifact": history_row.artifact_id},
                    },
                    "actions": {
                        "rate": payload["actions"]["rate"],
                        "mark": {
                            "label": "Mark purchase",
                            "inputs": {
                                "purchase": payload["actions"]["rate"]["inputs"]["purchase"]
                            },
                            "workflow": {
                                "steps": [
                                    {
                                        "name": "marked",
                                        "type": "condition",
                                        "condition": {"if": "{{ inputs.purchase > 0 }}"},
                                    }
                                ]
                            },
                        },
                    },
                    "blocks": [
                        {"type": "metric", "title": "Purchases", "value": 2},
                        {"type": "metric", "title": "Rated", "value": 2},
                        copy.deepcopy(table)
                        | {
                            "title": "Purchases",
                            "row_action": {"run": "rate", "input": "purchase"},
                        },
                        copy.deepcopy(table) | {"title": "Without actions"},
                        {
                            "type": "table",
                            "title": "Plain table",
                            "row_key": "id",
                            "columns": [
                                {"key": "product", "label": "Coffee"},
                                {"key": "stars", "label": "Stars"},
                            ],
                            "rows": {"bind": "{{ data.state.rows }}"},
                            "row_action": {"run": "rate", "input": "purchase"},
                        },
                        {"type": "action", "title": "Rate a purchase", "run": "rate"},
                        copy.deepcopy(table)
                        | {
                            "title": "Direct actions",
                            "row_action": {"run": "mark", "input": "purchase"},
                        },
                    ],
                }
                if table_priorities_fixture:
                    payload["actions"]["rate"]["confirm"] = True
                    for row in state["rows"]:
                        row.update(
                            bought="2026-11-16",
                            process="Washed",
                            grams=250,
                            eur=12.50,
                            curator="Studio curator",
                            needs_review=row["id"] == 1,
                            stocked=row["id"] == 2,
                            bag_id=f"bag-8abc00{row['id']}",
                            product="Colombia Tumbaga" if row["id"] == 1 else "Kochere Natural",
                            roaster="Forge Coffee" if row["id"] == 1 else "Atlas Roastery",
                            external_batch="LOT-" + "0123456789" * 6,
                        )
                    state_row = await artifact(
                        json.dumps(state).encode(),
                        "coffee-state.json",
                        "application/json",
                        state_row,
                    )
                    table["columns"] = [
                        table["columns"][2] | {"priority": 1},
                        table["columns"][1] | {"priority": 1},
                        {"key": "bag_id", "label": "Bag", "priority": 2},
                        {"key": "bought", "label": "Bought", "priority": 2},
                        table["columns"][3] | {"priority": 2},
                        table["columns"][4] | {"priority": 3},
                        {"key": "process", "label": "Process", "priority": 2},
                        {"key": "grams", "label": "g", "priority": 2},
                        {"key": "eur", "label": "EUR", "priority": 2},
                        table["columns"][5] | {"label": "Rating", "priority": 1},
                        {"key": "curator", "label": "Curator", "priority": 3},
                        {
                            "key": "needs_review",
                            "label": "Needs review",
                            "format": "flag",
                            "priority": 2,
                        },
                    ]
                    table["row_action"] = {"run": "rate", "input": "purchase"}
                    overflow = copy.deepcopy(table)
                    for column in overflow["columns"]:
                        column.pop("priority", None)
                    overflow["columns"].append(
                        {"key": "external_batch", "label": "External batch identifier"}
                    )
                    payload["blocks"] = [
                        *payload["blocks"][:2],
                        payload["blocks"][4],
                        copy.deepcopy(table) | {"title": "Priority purchases"},
                        overflow | {"title": "All columns"},
                        {
                            "type": "data_table",
                            "title": "Boolean values",
                            "row_key": "id",
                            "columns": [
                                {"key": "stocked", "label": "Stocked"},
                                {"key": "needs_review", "label": "Needs review", "format": "flag"},
                            ],
                            "rows": {"bind": "{{ data.state.rows }}"},
                        },
                    ]
            else:
                payload = renderer_payload(
                    state_row.artifact_id, label.artifact_id, payload["actions"]
                )
        if os.environ.get("COGNIS_RICH_PAGES_FIXTURE") == "1":
            from tests.e2e.rich_pages_fixture import pages_payload

            payload = pages_payload(payload)
        if os.environ.get("RICH_DETAILS_FIXTURE") == "1":
            payload = {
                "title": "Coffee Details",
                "type": "report",
                "data_sources": {
                    "state": {"artifact": state_row.artifact_id},
                    "baseline": {
                        "artifact": state_row.artifact_id,
                        "pinned": state_row.artifact_id,
                    },
                },
                "actions": {"check": payload["actions"]["check"]},
                "blocks": [
                    {
                        "type": "metric",
                        "label": "Delivered grams",
                        "value": {"bind": "{{ data.state.accounting.delivered_g + 1 }}"},
                    }
                ],
            }
        chat_fixture = os.environ.get("COGNIS_RICH_CHAT_FIXTURE") == "1"
        if chat_fixture:
            from tests.e2e.rich_chat_fixture import CHAT_DECLARATION

            payload["chat"] = CHAT_DECLARATION
        authoring = await resolve_deliverable_authoring(
            {
                "action": "rich",
                "payload": payload,
            },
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
            turn_id="coffee-acceptance",
            step_run_id=None,
            authoring=authoring,
        )
        render_standalone_shell(document, media_base="", standalone_url="", pdf_url="")
        links = signed_deliverable_view_link(
            store, document.deliverable_id, base_url=f"http://127.0.0.1:{PORT}", ttl_seconds=3600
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
        app.include_router(feedback_routes.public_router)
        app.mount(
            "/_app",
            StaticFiles(directory=ROOT / "ui/build/_app", check_dir=False),
            name="app-assets",
        )

        @app.get("/feedback")
        async def feedback_page() -> FileResponse:
            return FileResponse(ROOT / "ui/build/index.html")

        app.add_api_websocket_route("/api/v1/ws", handle_websocket)
        app.state.session_factory, app.state.artifact_store = factory, store
        app.state.auth_provider, app.state.event_bus = auth, bus
        app.state.password_hasher = create_password_hasher()
        app.state.document_watches = DocumentWatches(factory, bus, store)
        app.add_middleware(AuthenticationMiddleware)
        # Deterministic condition steps need no executor or paid inference.
        from sqlalchemy import select

        from cognis.store.models import Task
        from tests.unit.test_workflow_deterministic_execution import _engine_runtime

        _, _, workflow_engine, _, _ = await _engine_runtime(root, database_engine=engine)
        workflow_engine._event_bus = bus
        registry = WorkflowRegistry(factory)
        queue = TaskQueue(
            session_factory=factory,
            workflow_engine=workflow_engine,
            workflow_registry=registry,
            event_bus=bus,
        )
        from unittest.mock import AsyncMock

        from cognis.api.routes.feedback import feedback_error_response

        sources = Sources(factory, store, Tokens(secrets.token_hex(32)), AsyncMock())
        packets = Payloads(factory, store)
        feedback = FeedbackService(
            sources, packets, FeedbackAgents(sources, packets, AsyncMock()), AsyncMock(), queue
        )
        app.state.feedback = feedback
        app.add_exception_handler(FeedbackError, feedback_error_response)
        app.state.rich_actions = RichActions(
            factory=factory,
            store=store,
            feedback=feedback,
            queue=queue,
            registry=registry,
            data=RichDataService(factory, store, runtime),
            bus=bus,
            cluster=ClusterSignalService(
                database_url=str(engine.url),
                controller_id="rich-coffee-fixture",
                session_factory=factory,
                event_bus=bus,
                scope_provider=None,
                enabled=False,
            ),
        )
        await app.state.rich_actions.start()

        async def finish_action() -> None:
            nonlocal state_row
            async with factory() as db:
                task = await db.scalar(
                    select(Task)
                    .where(Task.queue_name == "actions", Task.status == "ready")
                    .order_by(Task.created_at.desc())
                )
                assert task is not None
                assert await update_task_status(db, task.task_id, "running")
                await db.commit()
                await db.refresh(task)
                model = _row_to_task_model(task)
            workflow = await registry.get(model.workflow_id, owner_email=user.email)
            await workflow_engine.execute_workflow(model, workflow)
            if row_actions_fixture:
                from cognis.store.models import DeliverableActionRun

                async with factory() as db:
                    run = await db.scalar(
                        select(DeliverableActionRun).where(
                            DeliverableActionRun.task_id == model.task_id
                        )
                    )
                    assert run is not None
                    inputs = dict(run.inputs)
                for row in state["rows"]:
                    if row["id"] == inputs["purchase"]:
                        row["stars"] = inputs["stars"]
                state_row = await artifact(
                    json.dumps(state).encode(),
                    "coffee-state.json",
                    "application/json",
                    state_row,
                )
            elif chat_fixture:
                # The ledger check records the delivered grams, so the document changes live.
                state["accounting"]["delivered_g"] += 250
                state_row = await artifact(
                    json.dumps(state).encode(),
                    "coffee-state.json",
                    "application/json",
                    state_row,
                )

        scripted_chat = None
        if chat_fixture:
            from cognis.core.document_chat import DocumentChat
            from cognis.core.step_profiles import StepProfileRegistry
            from tests.e2e.rich_chat_fixture import ScriptedChat

            scripted_chat = ScriptedChat(factory, finish_action)
            app.state.document_chat = DocumentChat(
                factory=factory,
                store=store,
                actions=app.state.rich_actions,
                data=RichDataService(factory, store, runtime),
                public=feedback.public,
                scheduler=scripted_chat,
                transcript=scripted_chat.transcript,
                step_profiles=StepProfileRegistry(factory),
            )
            scripted_chat.tools = app.state.document_chat

        @app.post("/fixture/guest")
        async def guest_fixture() -> dict[str, str]:
            resolved = await sources.resolve(
                Actor.user(user.email),
                dto.ResolveSourceRequest(
                    source=dto.DocumentSourceRef(
                        kind="document", content_ref=document.deliverable_id
                    ),
                    context=dto.StandaloneFeedbackContext(kind="standalone"),
                ),
            )
            shares = []
            for allow_actions in (False, True):
                share = await feedback.public.create_share(
                    Actor.user(user.email),
                    resolved.subject_id,
                    dto.ShareRequest(
                        source=resolved.source,
                        expected_content_digest=resolved.content_digest,
                        allow_actions=allow_actions,
                        expires_at=datetime.now(UTC) + timedelta(hours=1),
                    ),
                )
                assert share.share_token is not None
                shares.append(share.share_token)
            return {
                "denied_url": f"http://127.0.0.1:{PORT}/feedback#{shares[0]}",
                "allowed_url": f"http://127.0.0.1:{PORT}/feedback#{shares[1]}",
            }

        @app.get("/fixture")
        async def fixture() -> dict[str, str]:
            return {
                "view_url": links.url,
                "deliverable_id": document.deliverable_id,
                "access_token": auth.sign_access_token(user.email, user.name, user.role),
            }

        @app.post("/fixture")
        async def mutate(body: Mutation) -> dict[str, str | int]:
            nonlocal state_row, history_row
            if body.operation == "details-error":
                state_row = await artifact(
                    b'{"accounting":{}}',
                    "coffee-state.json",
                    "application/json",
                    state_row,
                )
            elif body.operation == "reset":
                if scripted_chat is not None:
                    scripted_chat.items.clear()
                state["accounting"]["delivered_g"] = 0
                for row in state.get("rows", []):
                    row["stars"] = 3 if row["id"] == 1 else 4
                state_row = await artifact(
                    json.dumps(state).encode(),
                    "coffee-state.json",
                    "application/json",
                    state_row,
                )
                history_row = await artifact(
                    HISTORY.encode(), "synthetic-purchases.csv", "text/csv", history_row
                )
            elif body.operation == "deliver":
                state["accounting"]["delivered_g"] = 250
                state_row = await artifact(
                    json.dumps(state).encode(),
                    "coffee-state.json",
                    "application/json",
                    state_row,
                )
                history_row = await artifact(
                    (
                        HISTORY.replace(
                            "1,2026-11-01T12:00:00Z,Alpha,250,12.5",
                            "1,2026-11-01T12:00:00Z,Alpha,250,13",
                        )
                        + "4,2026-11-04T12:00:00Z,Alpha,500,25\n"
                    ).encode(),
                    "synthetic-purchases.csv",
                    "text/csv",
                    history_row,
                )
            elif body.operation == "remove-alpha":
                history_row = await artifact(
                    b"id,purchased_at,product,grams,price\n2,2026-11-02T12:00:00Z,Beta,500,20\n",
                    "synthetic-purchases.csv",
                    "text/csv",
                    history_row,
                )
            elif body.operation == "finish-action":
                await finish_action()
            return {
                "state_revision": state_row.artifact_id,
                "history_revision": history_row.artifact_id,
                "history_revision_number": history_row.revision,
            }

        try:
            await uvicorn.Server(
                uvicorn.Config(
                    app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False
                )
            ).serve()
        finally:
            if scripted_chat is not None:
                await scripted_chat.close()
            await app.state.rich_actions.close()
            await lineage.close()
            await runtime.close()
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
