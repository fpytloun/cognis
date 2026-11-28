"""Coffee Lab fixtures for the local Lumen stack; no HTTP or login path."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import urlparse

from coffee import TITLE, actions, payload, write_fixture
from sqlalchemy import select

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.config import load_config
from cognis.core.artifact_authoring import save_human_artifact
from cognis.core.workflow_management import create_user_workflow, update_user_workflow
from cognis.ownership import SYSTEM_USER_EMAIL
from cognis.store import queries
from cognis.store.database import create_engine, create_session_factory
from cognis.store.models import ArtifactRecordRow, DeliverableRow, WorkflowRow


async def main() -> None:
    """Reset synthetic sources in their existing lineages and publish the local view."""
    from seed import AGENT, CONVERSATION, OWNER, PROJECT, RUNTIME, SESSION

    manifest = json.loads((RUNTIME / "manifest.json").read_text())
    base = manifest["base_url"]
    if (
        urlparse(base).hostname not in {"127.0.0.1", "localhost", "::1"}
        or manifest["users"]["owner_email"] != OWNER
    ):
        raise ValueError("Coffee fixtures require the isolated Lumen runtime.")
    config = load_config()
    store = ArtifactStore(
        ArtifactStoreConfig(
            path=str(config.artifact_path),
            max_size_bytes=config.artifact_max_size_bytes,
        )
    )
    engine = create_engine(config.database_url)
    factory = create_session_factory(engine)
    directory = RUNTIME / "coffee-data"
    write_fixture(directory)
    refs: dict[str, str] = {}
    heads: dict[str, str] = {}
    workflows: dict[str, str] = {}
    try:
        # Deterministic actions still pass real Intaris admission. The local mock
        # supplies classifications, never a controller approval or policy bypass.
        async with factory() as db:
            provider = await queries.get_llm_provider(db, "local-openai-compatible")
            if provider is None or provider.config["api_base"] != "http://mock-llm:8090/v1":
                raise ValueError("Coffee fixtures require the isolated mock-only provider.")
            models = provider.config["models"]
            policy_model = "coffee-policy-model"
            label_model = "coffee-label-model"
            missing = {policy_model, label_model} - {model["model_id"] for model in models}
            if missing:
                chat = next(model for model in models if model["model_id"] == "mock-model")
                await queries.update_llm_provider(
                    db,
                    provider.provider_id,
                    config={
                        **provider.config,
                        "models": [
                            *models,
                            *(
                                {
                                    **chat,
                                    "model_id": model_id,
                                    "name": model_id,
                                    "supports_structured_output": True,
                                    "supports_vision": model_id == label_model,
                                }
                                for model_id in sorted(missing)
                            ),
                        ],
                    },
                )
            await queries.upsert_model_routing(
                db,
                task_type="intaris_evaluation",
                provider_id=provider.provider_id,
                model=policy_model,
                owner_email=SYSTEM_USER_EMAIL,
            )
            await queries.upsert_model_routing(
                db,
                task_type="attachment_analysis",
                provider_id=provider.provider_id,
                model=label_model,
                owner_email=OWNER,
            )
            await db.commit()
        for key, name, mime in (
            *((f"label_{i}", f"label-{i}.png", "image/png") for i in range(1, 5)),
            ("icon", "icon.svg", "image/svg+xml"),
            ("state", "state.json", "application/json"),
            ("purchases", "purchases.parquet", "application/vnd.apache.parquet"),
            ("brews", "brews.csv", "text/csv"),
            ("ratings", "ratings.json", "application/json"),
            ("benchmarks", "benchmarks.duckdb", "application/vnd.duckdb"),
            ("roasters", "roasters.sqlite", "application/vnd.sqlite3"),
        ):
            if key == "purchases":
                write_fixture(directory, [refs[f"label_{i}"] for i in range(1, 5)])
            content = (directory / name).read_bytes()
            async with factory() as db:
                head = await db.scalar(
                    select(ArtifactRecordRow)
                    .where(
                        ArtifactRecordRow.owner_email == OWNER,
                        ArtifactRecordRow.project_id == PROJECT,
                        ArtifactRecordRow.filename == name,
                        ArtifactRecordRow.deleted_at.is_(None),
                    )
                    .order_by(ArtifactRecordRow.revision.desc())
                    .limit(1)
                )
            if head and head.content_hash == hashlib.sha256(content).hexdigest():
                ref = head.artifact_id
            else:
                ref = await save_human_artifact(
                    factory,
                    store,
                    OWNER,
                    filename=name,
                    mime_type=mime,
                    content=content,
                    project_id=PROJECT,
                    agent_ids=[AGENT],
                    supersedes=head.artifact_id if head else None,
                    is_upload=True,
                )
            heads[key] = ref
            refs[key] = (
                ref
                if key.startswith("label_") or key == "icon" or not head
                else head.lineage_id or head.artifact_id
            )
        definition = payload(refs)
        for key, action in actions().items():
            if "workflow" not in action:
                continue
            body = {
                "name": f"Lumen Coffee Lab · {action['label']}",
                "description": "Synthetic demo only; fixed artifact targets and CAS-protected writes.",
                **action["workflow"],
            }
            async with factory() as db:
                existing = await db.scalar(
                    select(WorkflowRow).where(
                        WorkflowRow.owner_email == OWNER, WorkflowRow.name == body["name"]
                    )
                )
            if existing:
                workflow = await update_user_workflow(
                    session_factory=factory,
                    workflow_id=existing.workflow_id,
                    owner_email=OWNER,
                    payload=body,
                )
            else:
                workflow = await create_user_workflow(
                    session_factory=factory, owner_email=OWNER, payload=body
                )
            workflows[key] = workflow.workflow_id
            definition["actions"][key]["workflow"] = workflow.workflow_id
        async with factory() as db:
            previous = await db.scalar(
                select(DeliverableRow)
                .where(
                    DeliverableRow.conversation_id == CONVERSATION,
                    DeliverableRow.title == TITLE,
                    DeliverableRow.status.in_(["approved", "buffered"]),
                )
                .order_by(DeliverableRow.revision.desc())
                .limit(1)
            )
            document = await queries.create_deliverable(
                db,
                conversation_id=CONVERSATION,
                session_id=SESSION,
                project_id=PROJECT,
                content="Lumen's synthetic, living coffee ledger.",
                title=TITLE,
                format="rich",
                rich=definition,
                artifact_store=store,
                published_owner_email=OWNER,
                supersedes_deliverable_id=previous.deliverable_id if previous else None,
            )
            await db.commit()
        summary: dict[str, Any] = {
            "base_url": base,
            "project_id": PROJECT,
            "artifacts": refs,
            "heads": heads,
            "workflows": workflows,
            "deliverable_id": document.deliverable_id,
            "view_url": f"{base}/api/v1/deliverables/{document.deliverable_id}/view",
        }
        (RUNTIME / "coffee.json").write_text(json.dumps(summary, indent=2) + "\n")
        print(f"Seeded local Coffee Lab: {summary['view_url']}")
    finally:
        await engine.dispose()
