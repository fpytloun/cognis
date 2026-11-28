from __future__ import annotations

import pytest

from cognis.core.content_refs import authorize_supersedes_target
from cognis.core.deliverable_reads import readable_deliverables
from cognis.core.document_people import PersonGrantRequest, set_person
from cognis.store.models import DeliverableRow
from cognis.store.queries import (
    create_conversation,
    create_deliverable,
    create_user,
    get_deliverable_lineage_head,
    get_deliverable_lineage_summaries,
    update_deliverable_status,
)
from tests.unit.test_artifact_virtual_deliverable_refs import _seed_managed_deliverables
from tests.unit.test_deliverable_revisions import _chat_conversation, _write_chat
from tests.unit.test_managed_descendant_deliverable_security import _DENIED_CASES, _prepare_case


@pytest.mark.parametrize(
    "case",
    [
        case
        for case in _DENIED_CASES
        # HTTP derives the agent from the verified accessor, not caller input.
        if case.name not in {"mismatched_controller_agent", "mismatched_controller_conversation"}
    ],
    ids=lambda case: case.name,
)
async def test_grouped_read_preserves_managed_denials(task_continuation_db, case):
    await _prepare_case(task_continuation_db, case)
    async with task_continuation_db() as session:
        assert (
            await readable_deliverables(
                session,
                [case.deliverable_id],
                case.user_email,
                accessor_conversation_id=case.conversation_id,
            )
            == {}
        )


async def test_grouped_read_requires_managed_accessor_and_does_not_leak_unknown_ids(
    task_continuation_db,
):
    await _seed_managed_deliverables(task_continuation_db)
    async with task_continuation_db() as session:
        assert (
            await readable_deliverables(
                session, ["dlv_child"], "owner@example.com", allow_unscoped_ref=True
            )
            == {}
        )
        readable = await readable_deliverables(
            session,
            ["dlv_child", "dlv_child", "dlv_grandchild", "dlv_other"],
            "owner@example.com",
            accessor_conversation_id="conv-controller",
        )
        assert set(readable) == {"dlv_child", "dlv_grandchild"}


async def test_managed_child_revision_of_a_regular_document_follows_its_visibility(
    task_continuation_db,
):
    """A dashboard revised by a managed child stays readable at its new head.

    Regression: the owner's follow view of a regular document showed
    "Source unavailable" once a managed child published the next revision.
    """
    factory = task_continuation_db
    await _seed_managed_deliverables(factory)
    async with factory() as session:
        # The managed child's agent also has a regular chat with the owner.
        await create_conversation(
            session, "owner@example.com", "agent-child", "agent_direct", conversation_id="conv-own"
        )
        await session.commit()

    async def publish(deliverable_id: str, conversation_id: str, target: str | None) -> None:
        async with factory() as session:
            if target is not None:
                # The same revision authority write_deliverable applies.
                await authorize_supersedes_target(
                    session,
                    target,
                    user_email="owner@example.com",
                    accessor_conversation_id=conversation_id,
                    accessor_agent_id="agent-child",
                )
            await create_deliverable(
                session,
                deliverable_id=deliverable_id,
                conversation_id=conversation_id,
                turn_id=f"turn-{deliverable_id}",
                content=deliverable_id,
                title="Dashboard",
                artifact_store=factory.artifact_store,
                published_owner_email="owner@example.com",
                supersedes_deliverable_id=target,
            )
            await session.commit()

    await publish("dlv_regular", "conv-own", None)
    await publish("dlv_managed_revision", "conv-child", "dlv_regular")
    # A managed-origin document stays fenced until a regular chat publishes it.
    await publish("dlv_managed_origin_revision", "conv-child", "dlv_child")
    await publish("dlv_published_revision", "conv-own", "dlv_managed_origin_revision")
    await publish("dlv_later_managed_revision", "conv-child", "dlv_published_revision")

    async with factory() as session:
        heads = [
            await get_deliverable_lineage_head(session, lineage)
            for lineage in ("dlv_regular", "dlv_child")
        ]
        readable = await readable_deliverables(
            session,
            [
                "dlv_regular",
                "dlv_managed_revision",
                "dlv_child",
                "dlv_managed_origin_revision",
                "dlv_published_revision",
                "dlv_later_managed_revision",
            ],
            "owner@example.com",
            allow_unscoped_ref=True,
        )

    assert [head.deliverable_id for head in heads if head] == [
        "dlv_managed_revision",
        "dlv_later_managed_revision",
    ]
    # Once a regular chat has published the document, the owner reads its whole history,
    # including the revisions a managed child wrote before that.
    assert {id: read.kind for id, read in readable.items()} == {
        "dlv_regular": "owned",
        "dlv_managed_revision": "owned",
        "dlv_child": "owned",
        "dlv_managed_origin_revision": "owned",
        "dlv_published_revision": "owned",
        "dlv_later_managed_revision": "owned",
    }

    # Grantees keep the strict fence: a managed-origin revision can neither be shared
    # directly nor become readable to anyone else through a later grant.
    async with factory() as session:
        await create_user(session, "reader@example.com", name="Reader", password_hash="!")
        with pytest.raises(LookupError):
            await set_person(
                session,
                "owner@example.com",
                "deliverable",
                "dlv_managed_origin_revision",
                PersonGrantRequest(principal_email="reader@example.com", expected_version=0),
            )
        for revision in ("dlv_managed_revision", "dlv_later_managed_revision"):
            await set_person(
                session,
                "owner@example.com",
                "deliverable",
                revision,
                PersonGrantRequest(principal_email="reader@example.com", expected_version=0),
            )
        await session.commit()
    async with factory() as session:
        shared = await readable_deliverables(
            session,
            [
                "dlv_regular",
                "dlv_managed_revision",
                "dlv_child",
                "dlv_managed_origin_revision",
                "dlv_published_revision",
                "dlv_later_managed_revision",
            ],
            "reader@example.com",
        )
    assert {id: read.kind for id, read in shared.items()} == {
        "dlv_regular": "project",
        "dlv_managed_revision": "project",
        "dlv_published_revision": "project",
        "dlv_later_managed_revision": "project",
    }


async def test_owner_history_stays_fenced_until_a_regular_chat_publishes_the_document(
    task_continuation_db,
):
    """The old-revision viewer needs its data: "Source unavailable" on every block.

    Regression: revisions 1-3 of a finance document were written by a managed child and
    revisions 4-5 by regular chats. The Library listed and opened revisions 1-3, but the
    data and details reads treated them as fenced managed outputs.
    """
    factory = task_continuation_db
    await _seed_managed_deliverables(factory)
    async with factory() as session:
        await create_conversation(
            session, "owner@example.com", "agent-child", "agent_direct", conversation_id="conv-own"
        )
        await session.commit()

    async def publish(deliverable_id: str, conversation_id: str, target: str | None) -> None:
        async with factory() as session:
            if target is not None:
                await authorize_supersedes_target(
                    session,
                    target,
                    user_email="owner@example.com",
                    accessor_conversation_id=conversation_id,
                    accessor_agent_id="agent-child",
                )
            await create_deliverable(
                session,
                deliverable_id=deliverable_id,
                conversation_id=conversation_id,
                turn_id=f"turn-{deliverable_id}",
                content=deliverable_id,
                title="Finance",
                artifact_store=factory.artifact_store,
                published_owner_email="owner@example.com",
                supersedes_deliverable_id=target,
            )
            await session.commit()

    await publish("dlv_fin_1", "conv-child", None)
    await publish("dlv_fin_2", "conv-child", "dlv_fin_1")
    ids = ["dlv_fin_1", "dlv_fin_2", "dlv_fin_3"]

    async def read(caller: str = "owner@example.com") -> dict[str, str]:
        async with factory() as session:
            return {
                id: item.kind
                for id, item in (await readable_deliverables(session, ids, caller)).items()
            }

    assert await read() == {}
    await publish("dlv_fin_3", "conv-own", "dlv_fin_2")
    assert await read() == {"dlv_fin_1": "owned", "dlv_fin_2": "owned", "dlv_fin_3": "owned"}
    async with factory() as session:
        await create_user(session, "reader@example.com", name="Reader", password_hash="!")
        await session.commit()
    assert await read("reader@example.com") == {}


async def test_a_workflow_draft_does_not_publish_a_managed_document(task_continuation_db):
    """A step-run draft has no conversation, so it must not count as a regular chat publication."""
    factory = task_continuation_db
    await _seed_managed_deliverables(factory)
    async with factory() as session:
        await create_deliverable(
            session,
            deliverable_id="dlv_draft_1",
            conversation_id="conv-child",
            turn_id="turn-draft-1",
            content="managed origin",
            title="Draft",
            artifact_store=factory.artifact_store,
            published_owner_email="owner@example.com",
        )
        await create_deliverable(
            session,
            deliverable_id="dlv_draft_2",
            step_run_id="sr-owner",
            content="workflow draft",
            title="Draft",
            artifact_store=factory.artifact_store,
            supersedes_deliverable_id="dlv_draft_1",
        )
        await session.commit()
    async with factory() as session:
        assert await readable_deliverables(session, ["dlv_draft_1"], "owner@example.com") == {}


async def test_batch_lineages_keep_distinct_heads_counts_and_legacy_fallback(task_continuation_db):
    factory = task_continuation_db
    await _chat_conversation(factory)
    a1 = await _write_chat(factory, content="A1")
    a2 = await _write_chat(factory, content="A2", supersedes=a1.deliverable_id)
    a3 = await _write_chat(factory, content="A3", supersedes=a2.deliverable_id)
    b1 = await _write_chat(factory, content="B1")
    b2 = await _write_chat(factory, content="B2", supersedes=b1.deliverable_id)
    legacy = await _write_chat(factory, content="Legacy")
    no_live_head = await _write_chat(factory, content="Rejected")
    async with factory() as session:
        await update_deliverable_status(session, a3.deliverable_id, status="rejected")
        await update_deliverable_status(session, no_live_head.deliverable_id, status="rejected")
        row = await session.get(DeliverableRow, legacy.deliverable_id)
        row.lineage_id = None
        await session.commit()
    ids = [row.deliverable_id for row in (a1, a2, a3, b1, b2, legacy, no_live_head)]
    async with factory() as session:
        rows = [await session.get(DeliverableRow, id) for id in ids]
        summaries = await get_deliverable_lineage_summaries(session, rows)
    for revision in (a1, a2, a3):
        summary = summaries[revision.deliverable_id]
        assert summary.lineage_id == a1.deliverable_id
        assert summary.latest_deliverable_id == a2.deliverable_id
        assert (summary.latest_revision, summary.revision_count) == (2, 2)
    for revision in (b1, b2):
        summary = summaries[revision.deliverable_id]
        assert summary.lineage_id == b1.deliverable_id
        assert summary.latest_deliverable_id == b2.deliverable_id
        assert (summary.latest_revision, summary.revision_count) == (2, 2)
    for revision in (legacy, no_live_head):
        summary = summaries[revision.deliverable_id]
        assert summary.lineage_id == summary.latest_deliverable_id == revision.deliverable_id
        assert (summary.latest_revision, summary.revision_count) == (1, 1)
