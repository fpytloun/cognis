"""Populated action metadata survives bootstrap and formal upgrades on both dialects."""

import importlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, inspect, select

from cognis.bootstrap import run_schema_bootstrap
from cognis.core.document_people import PersonGrantRequest, set_person
from cognis.models import feedback as dto
from cognis.store.feedback_models import FeedbackGuestSessionRow, FeedbackShareRow
from cognis.store.models import DeliverableActionRun, DocumentUserGrant, Task
from cognis.store.queries import create_task
from tests.unit.test_feedback_runtime import (
    OTHER,
    OWNER,
    Harness,
    harness,  # noqa: F401
)
from tests.unit.test_rich_actions_runtime import publish


@pytest.mark.asyncio
async def test_action_migration_bootstrap_preserves_populated_metadata(
    harness: Harness,  # noqa: F811
    monkeypatch,
):
    h = harness
    document = await publish(h)
    source = await h.service.sources.resolve(
        h.actor,
        dto.ResolveSourceRequest(
            source=dto.DocumentSourceRef(kind="document", content_ref=document.deliverable_id),
            context=dto.StandaloneFeedbackContext(kind="standalone"),
        ),
    )
    share = await h.service.public.create_share(
        h.actor,
        source.subject_id,
        dto.ShareRequest(
            source=source.source,
            expected_content_digest=source.content_digest,
            allow_comments=True,
            allow_actions=True,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ),
    )
    capability = await h.service.public.exchange(share.share_token)
    guest = await h.service.public.guest(
        capability.capability,
        dto.GuestSessionRequest(display_name="Signed-in collaborator"),
        verified_email=OTHER,
    )
    run_id = "run_" + uuid4().hex
    async with h.factory() as db:
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(
                principal_email=OTHER, expected_version=0, allow_comments=True, allow_actions=True
            ),
        )
        task = await create_task(
            db,
            agent_id=h.agent_id,
            created_by=OWNER,
            title="Record stock",
            source_type="deliverable_action",
            queue_name="actions",
        )
        await db.flush()
        db.add(
            DeliverableActionRun(
                run_id=run_id,
                lineage_id=document.lineage_id,
                deliverable_id=document.deliverable_id,
                action="record",
                triggered_by=f"user:{OTHER}",
                surface="link",
                share_id=share.share_id,
                inputs={"grams": 25},
                params={"unit": "grams"},
                status="completed",
                task_id=task.task_id,
                outcome_summary="Recorded 25 grams.",
            )
        )
        await db.commit()

    migration = importlib.import_module("cognis.store.migrations.versions.192_deliverable_actions")

    def migrate(connection, operation):
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        getattr(migration, operation)()

    async def snapshot():
        async with h.factory() as db:
            return [
                [dict(row) for row in (await db.execute(select(model.__table__))).mappings().all()]
                for model in (
                    DeliverableActionRun,
                    DocumentUserGrant,
                    FeedbackShareRow,
                    FeedbackGuestSessionRow,
                )
            ]

    before = await snapshot()
    async with h.engine.begin() as db:
        await db.run_sync(migrate, "upgrade")
        await db.run_sync(migrate, "upgrade")
    await run_schema_bootstrap(h.engine)
    await run_schema_bootstrap(h.engine)
    assert await snapshot() == before
    async with h.factory() as db:
        await db.execute(delete(Task).where(Task.task_id == task.task_id))
        await db.commit()
        retained = await db.get(DeliverableActionRun, run_id)
        assert retained.task_id is None
        assert retained.triggered_by == f"user:{OTHER}"
        assert retained.inputs == {"grams": 25}
        assert retained.outcome_summary == "Recorded 25 grams."

    async with h.engine.begin() as db:
        await db.run_sync(migrate, "downgrade")
    await run_schema_bootstrap(h.engine)
    await run_schema_bootstrap(h.engine)
    async with h.factory() as db:
        grant = await db.scalar(select(DocumentUserGrant))
        assert grant.allow_comments is True
        assert grant.allow_actions is False
        assert grant.version == 1
        restored_guest = await db.get(FeedbackGuestSessionRow, guest.guest_session_id)
        assert restored_guest.principal_email is None
        assert restored_guest.display_name == "Signed-in collaborator"
        restored_share = await db.get(FeedbackShareRow, share.share_id)
        assert restored_share.allow_comments is True
        assert restored_share.allow_actions is False
        assert restored_share.version == 1
    async with h.engine.begin() as db:
        foreign_keys = await db.run_sync(
            lambda connection: inspect(connection).get_foreign_keys("deliverable_action_runs")
        )
        assert {key["options"].get("ondelete") for key in foreign_keys} == {"SET NULL"}
        await db.run_sync(migrate, "downgrade")
        await db.run_sync(migrate, "upgrade")
        await db.run_sync(migrate, "upgrade")
