"""ContentLifecycleService: nothing in use can be trashed, and Trash is restorable.

Every reference source of the design has a fixture here; the expected block is
written by hand, never derived from the code under test.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from cognis.core.artifact_maintenance import ArtifactMaintenanceService
from cognis.core.content_dependencies import RichPurposeChecker
from cognis.core.content_lifecycle import (
    CLOSED_ENTRY_RETENTION,
    ContentInUseError,
    ContentLifecycleError,
)
from cognis.models.deliverable import DeliverableRevisionError
from cognis.store.feedback_models import FeedbackSubjectRow
from cognis.store.models import (
    ArtifactGrantRow,
    ArtifactRecordRow,
    AudioJobRow,
    ContentLabelRow,
    ContentReferenceRow,
    ContentTrashRow,
    Conversation,
    DeliverableActionRun,
    DeliverableRow,
    DocumentFavorite,
    KnowledgebaseArtifactRow,
    KnowledgebaseRow,
    Schedule,
    Setting,
    StepRun,
    Task,
    VideoJobRow,
    WorkflowRow,
)
from tests.unit.content_trash_env import (
    AGENT,
    CHAT,
    MANAGER,
    MEMBER,
    OTHER,
    OTHER_AGENT,
    OTHER_CHAT,
    OWNER,
    PROJECT,
    agent,
    person,
    rule,
    trash_env,  # noqa: F401 - fixture
)


async def _add(env, *rows: Any) -> None:
    async with env.factory() as session:
        for row in rows:
            session.add(row)
            await session.flush()
        await session.commit()


async def _blocked(env, ref: str, actor=None, **kwargs) -> ContentInUseError:
    kind = "deliverable" if ref.startswith("dlv_") else "artifact"
    with pytest.raises(ContentInUseError) as caught:
        await env.service.trash(actor or person(), kind, ref, **kwargs)
    assert await env.status(ref) not in {"trashed", "deleted"}
    return caught.value


def _uses(error: ContentInUseError) -> set[tuple[str, str, str | None, str]]:
    return {(use.user_kind, use.ref_kind, use.user_id, use.target_id) for use in error.uses}


async def _forget_chat(env, conversation_id: str = CHAT) -> None:
    """Delete the chat, so its attachments no longer count (decision Q14)."""
    async with env.factory() as session:
        await session.execute(
            sa.update(Conversation)
            .where(Conversation.conversation_id == conversation_id)
            .values(status="deleted")
        )
        await session.commit()


# --------------------------------------------------------------- payload references


async def test_an_image_in_a_document_blocks_until_the_document_is_purged(trash_env):  # noqa: F811
    env = trash_env
    image = await env.file()
    report = await env.document(
        title="Quarterly report",
        rich={"type": "report", "blocks": [{"type": "figure", "media": {"ref": image}}]},
    )
    await _forget_chat(env)

    error = await _blocked(env, image)
    assert _uses(error) == {("document", "media", report, image)}
    assert error.status == 409 and error.code == "in_use"
    assert error.message == (
        f"{image} is in use and cannot be deleted. Used by: document 'Quarterly report' "
        f"({report}). Remove these uses first."
    )

    # The document itself can go; while it is in Trash it still protects the image.
    trashed = await env.service.trash(person(), "deliverable", report)
    assert await env.status(report) == "trashed"
    assert _uses(await _blocked(env, image)) == {("document", "media", report, image)}

    await env.service.purge_now(person(), trashed.entry.trash_id)
    assert await env.status(report) == "deleted"
    await env.service.trash(person(), "artifact", image)
    assert await env.status(image) == "trashed"


async def test_every_payload_reference_kind_blocks(trash_env):  # noqa: F811
    env = trash_env
    html = await env.file(content=b"<p>x</p>", mime="text/html", kind="file")
    pinned = await env.file(content=b"a\n1\n", mime="text/csv", kind="file")
    followed_root = await env.file(content=b"a\n1\n", mime="text/csv", kind="file")
    followed_head = await env.file(
        content=b"a\n2\n",
        mime="text/csv",
        kind="file",
        lineage_id=followed_root,
        revision=2,
        supersedes=followed_root,
    )
    embedded = await env.file()
    linked = await env.file()
    report = await env.document(
        rich={
            "type": "report",
            "blocks": [{"type": "custom", "title": "View", "source_artifact": html}],
            "data_sources": {
                "rows": {"artifact": followed_root},
                "fixed": {"artifact": pinned, "pinned": pinned},
            },
        },
        content=(
            f"![chart](/api/v1/artifacts/{embedded}/bytes?mode=view)\n"
            f"[download](/api/v1/artifacts/{linked}/bytes)"
        ),
    )
    assert _uses(await _blocked(env, html)) == {("document", "custom_source", report, html)}
    assert _uses(await _blocked(env, pinned)) == {("document", "data_pinned", report, pinned)}
    assert _uses(await _blocked(env, embedded)) == {("document", "url_embed", report, embedded)}
    # An unpinned source follows the head: the document cannot go, older revisions can.
    assert _uses(await _blocked(env, followed_root)) == {
        ("document", "data_follow", report, followed_root)
    }
    await env.service.trash(person(), "artifact", followed_root, scope="revision")
    assert (await env.status(followed_root), await env.status(followed_head)) == (
        "trashed",
        "attached",
    )

    # A plain link warns but does not block (decision Q15).
    impact = await env.service.deletion_impact(person(), "artifact", linked)
    assert [(use.ref_kind, use.blocking, use.user_id) for use in impact.links] == [
        ("url_link", False, report)
    ]
    assert impact.in_use == []
    await env.service.trash(person(), "artifact", linked)
    assert await env.status(linked) == "trashed"


async def test_a_document_followed_through_a_latest_link_cannot_go(trash_env):  # noqa: F811
    env = trash_env
    shown = await env.file()
    report = await env.document(content=f"![x](/api/v1/artifacts/latest/{shown}/view?exp=1&sig=s)")
    assert _uses(await _blocked(env, shown)) == {("document", "url_embed", report, shown)}


async def test_an_image_embedded_only_by_its_signed_url_blocks(trash_env):  # noqa: F811
    env = trash_env
    image = await env.file()
    url = env.store.get_public_url("artifacts", image, f"{image}.png", ttl_seconds=600, mode="view")
    report = await env.document(content=f"![chart]({url})")
    assert _uses(await _blocked(env, image)) == {("document", "url_embed", report, image)}


async def test_a_purpose_blocks_rules_and_gets_a_precise_check_for_people(trash_env):  # noqa: F811
    env = trash_env
    shown = await env.file(purpose="family_photo")
    spare = await env.file(purpose="family_photo")
    report = await env.document(
        rich={
            "type": "report",
            "blocks": [
                {
                    "type": "data_table",
                    "row_key": "name",
                    "rows": [{"name": "Ann", "photo": shown}],
                    "columns": [
                        {"key": "name", "label": "Name"},
                        {
                            "key": "photo",
                            "label": "Photo",
                            "format": "image",
                            "image_purpose": "family_photo",
                        },
                    ],
                }
            ],
        }
    )
    # Rules treat every artifact of the declared purpose as in use.
    for ref in (shown, spare):
        assert _uses(await _blocked(env, ref, rule())) == {("document", "purpose", report, ref)}
    # A person's delete searches the declaring document: only the shown photo is used.
    assert _uses(await _blocked(env, shown)) == {("document", "purpose", report, shown)}
    await env.service.trash(person(), "artifact", spare)
    assert await env.status(spare) == "trashed"


async def test_a_purpose_check_that_cannot_run_refuses(trash_env):  # noqa: F811
    env = trash_env
    table = await env.file(content=b"name,photo\nAnn,x\n", mime="text/csv", kind="file")
    photo = await env.file(purpose="family_photo")
    report = await env.document(
        rich={
            "type": "report",
            "data_sources": {"people": {"artifact": table}},
            "blocks": [
                {
                    "type": "data_table",
                    "row_key": "photo",
                    "columns": [
                        {
                            "key": "photo",
                            "label": "Photo",
                            "format": "image",
                            "image_purpose": "family_photo",
                        }
                    ],
                    "rows": {"query": "SELECT * FROM people"},
                }
            ],
        }
    )
    # No evaluation runtime: the data source cannot be searched, so the photo stays.
    assert _uses(await _blocked(env, photo)) == {("document", "purpose", report, photo)}

    class FoundNowhere:
        async def sources_containing(self, sources, needles):
            assert [row.artifact_id for row in sources] == [table]
            assert needles == [photo]
            return set()

    env.service._purpose_checker = RichPurposeChecker(env.factory, env.store, FoundNowhere())
    await env.service.trash(person(), "artifact", photo)
    assert await env.status(photo) == "trashed"


async def test_a_purpose_check_is_stale_when_the_data_changes_meanwhile(trash_env):  # noqa: F811
    env = trash_env
    table = await env.file(content=b"name,photo\nAnn,x\n", mime="text/csv", kind="file")
    photo = await env.file(purpose="family_photo")
    report = await env.document(
        rich={
            "type": "report",
            "data_sources": {"people": {"artifact": table}},
            "blocks": [
                {
                    "type": "data_table",
                    "row_key": "photo",
                    "columns": [
                        {
                            "key": "photo",
                            "label": "Photo",
                            "format": "image",
                            "image_purpose": "family_photo",
                        }
                    ],
                    "rows": {"query": "SELECT * FROM people"},
                }
            ],
        }
    )

    class NewDataAfterTheSearch:
        async def sources_containing(self, sources, needles):
            # Right after the search, the data gets a revision that shows the photo.
            await env.file(
                content=f"name,photo\nAnn,{photo}\n".encode(),
                mime="text/csv",
                kind="file",
                lineage_id=table,
                revision=2,
                supersedes=table,
            )
            return set()

    env.service._purpose_checker = RichPurposeChecker(
        env.factory, env.store, NewDataAfterTheSearch()
    )
    assert _uses(await _blocked(env, photo)) == {("document", "purpose", report, photo)}


def _declaring(table: str, purpose: str) -> dict[str, Any]:
    return {
        "type": "report",
        "data_sources": {"rows": {"artifact": table}},
        "blocks": [
            {
                "type": "data_table",
                "row_key": "photo",
                "columns": [
                    {"key": "photo", "label": "Photo", "format": "image", "image_purpose": purpose}
                ],
                "rows": {"query": "SELECT * FROM rows"},
            }
        ],
    }


async def test_each_declaring_document_is_judged_by_the_data_it_searched(
    trash_env,  # noqa: F811
    monkeypatch,
):
    from cognis.core import content_dependencies
    from cognis.core.content_dependencies import TrashSet, content_uses

    env = trash_env
    table = await env.file(content=b"photo\nx\n", mime="text/csv", kind="file")
    pet = await env.file(purpose="pets")
    plant = await env.file(purpose="plants")
    images = {"pets": pet, "plants": plant}
    documents = {
        await env.document(rich=_declaring(table, purpose), title=purpose): images[purpose]
        for purpose in images
    }
    loaded: list[str] = []
    load = content_dependencies.stored_payload

    async def loading(row, store):
        loaded.append(row.deliverable_id)
        if len(loaded) == 2:
            # Between the two documents the data gets a revision naming both images.
            await env.file(
                content=f"photo\n{pet}\n{plant}\n".encode(),
                mime="text/csv",
                kind="file",
                lineage_id=table,
                revision=2,
                supersedes=table,
            )
        return await load(row, store)

    class FindsNothing:
        async def sources_containing(self, sources, needles):
            return set()

    monkeypatch.setattr(content_dependencies, "stored_payload", loading)
    verdict = await RichPurposeChecker(env.factory, env.store, FindsNothing()).verify({pet, plant})
    async with env.factory() as session:
        uses = await content_uses(
            session, TrashSet(artifact_ids=frozenset({pet, plant})), purpose=verdict
        )
    # The document searched before the new data counts; the other searched it.
    first = loaded[0]
    assert {(use.user_id, use.target_id) for use in uses} == {(first, documents[first])}


# ------------------------------------------------------------- relational users


async def test_relational_users_block(trash_env):  # noqa: F811
    env = trash_env
    kb_file, pending_file, attachment, audio_part, video_request, action_file, named = [
        await env.file() for _ in range(7)
    ]
    # A comment thread anchored on an older revision of a two-revision file.
    commented = await env.file(content=b"v1", mime="text/plain", kind="file")
    commented_head = await env.file(
        content=b"v2",
        mime="text/plain",
        kind="file",
        lineage_id=commented,
        revision=2,
        supersedes=commented,
    )
    report = await env.document(title="Run output")
    other_report = await env.document(title="Triggered")
    await _add(
        env,
        KnowledgebaseRow(knowledgebase_id="kb_1", owner_email=OWNER, name="Notes"),
        KnowledgebaseArtifactRow(
            kb_artifact_id="kba_1", knowledgebase_id="kb_1", artifact_id=kb_file, status="indexed"
        ),
        KnowledgebaseArtifactRow(
            kb_artifact_id="kba_2",
            knowledgebase_id="kb_1",
            pending_artifact_id=pending_file,
            status="queued",
        ),
        Task(
            task_id="task_1", title="Weekly", created_by=OWNER, agent_id=AGENT, status="completed"
        ),
        StepRun(
            step_run_id="step_1",
            task_id="task_1",
            step_name="write",
            step_type="run",
            agent_id=AGENT,
            deliverable_id=report,
        ),
        Schedule(
            schedule_id="sch_1",
            name="On change",
            agent_id=AGENT,
            task_template={},
            created_by=OWNER,
            trigger_lineages=[other_report],
        ),
        AudioJobRow(
            job_id="audio_1",
            owner_email=OWNER,
            deliverable_id=other_report,
            idempotency_key="k",
            mode="narration",
            target_minutes=1,
            status="running",
            part_artifact_ids=[audio_part],
        ),
        VideoJobRow(
            job_id="video_1",
            owner_email=OWNER,
            agent_id=AGENT,
            conversation_id=CHAT,
            idempotency_key="k",
            request_hash="h",
            request_artifact_id=video_request,
            operation="generate",
            provider_id="p",
            model="m",
            binding={},
            attempt_id="a",
            estimated_microusd=1,
            budget_day="2026-12-05",
            input_artifact_ids=[],
            status="running",
        ),
        FeedbackSubjectRow(
            subject_id="fbs_1",
            source_key="key",
            owner_email=OWNER,
            source={"kind": "document", "content_ref": commented},
            content_digest="d",
            lineage_id=commented,
        ),
        WorkflowRow(
            workflow_id="wf_1",
            name="Uses a file",
            definition={"steps": [{"args": {"ref": named}}]},
            owner_email=OWNER,
        ),
    )
    run_id = str(uuid.uuid4())
    await _add(
        env,
        DeliverableActionRun(
            run_id=run_id,
            lineage_id=report,
            deliverable_id=report,
            action="upload",
            triggered_by=OWNER,
            surface="owner",
            inputs={"files": [{"artifact_id": action_file}]},
            params={},
        ),
    )
    async with env.factory() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == action_file)
            .values(purpose="action_input", source_anchor=f"{run_id}:files")
        )
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == attachment)
            .values(conversation_id=CHAT, message_role="user")
        )
        await session.commit()

    expected = {
        kb_file: {("knowledgebase", "knowledgebase", "kb_1", kb_file)},
        pending_file: {("knowledgebase", "knowledgebase", "kb_1", pending_file)},
        attachment: {("chat", "chat_attachment", CHAT, attachment)},
        audio_part: {("audio_job", "job", "audio_1", audio_part)},
        video_request: {("video_job", "job", "video_1", video_request)},
        action_file: {("document", "action_input", report, action_file)},
        named: {("workflow", "workflow_arg", "wf_1", named)},
    }
    for ref, uses in expected.items():
        assert _uses(await _blocked(env, ref)) == uses, ref
    # Comments protect the exact revision they are anchored on, not the document:
    # its threads turn read-only while it is in Trash and go with it at purge.
    assert _uses(await _blocked(env, commented, scope="revision")) == {
        ("feedback", "comments", "fbs_1", commented)
    }
    await env.service.trash(person(), "artifact", commented_head)
    assert await env.status(commented) == "trashed"
    # Step outputs of finished tasks stay protected (decision Q3).
    assert _uses(await _blocked(env, report)) == {("task", "step_output", "task_1", report)}
    assert _uses(await _blocked(env, other_report)) == {
        ("schedule", "trigger", "sch_1", other_report),
        ("audio_job", "job", "audio_1", other_report),
    }
    # Only a lifecycle rule that targets chat attachments may delete one (decision Q14).
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.trash(person(), "artifact", attachment, allow_chat_attachments=True)
    assert refused.value.code == "trash_forbidden"
    await env.service.trash(rule(), "artifact", attachment, allow_chat_attachments=True)
    assert await env.status(attachment) == "trashed"
    # Finished jobs and detached sources no longer count.
    async with env.factory() as session:
        await session.execute(sa.update(AudioJobRow).values(status="completed"))
        await session.execute(sa.update(KnowledgebaseArtifactRow).values(status="removed"))
        await session.commit()
    await env.service.trash(person(), "artifact", audio_part)
    await env.service.trash(person(), "artifact", kb_file)


async def test_an_agent_gets_the_same_block_and_another_persons_users_stay_anonymous(trash_env):  # noqa: F811
    env = trash_env
    shared = await env.file()
    await _add(
        env,
        KnowledgebaseRow(knowledgebase_id="kb_other", owner_email=OTHER, name="Private notes"),
        KnowledgebaseArtifactRow(
            kb_artifact_id="kba_other",
            knowledgebase_id="kb_other",
            artifact_id=shared,
            status="indexed",
        ),
    )
    with pytest.raises(ContentInUseError) as caught:
        await env.service.trash(agent(), "artifact", shared)
    (use,) = caught.value.uses
    assert (use.user_kind, use.user_id, use.title, use.owner_email) == (
        "knowledgebase",
        None,
        None,
        OTHER,
    )
    assert caught.value.message == (
        f"{shared} is in use and cannot be deleted. Used by: 1 knowledgebase of {OTHER}. "
        "Remove these uses first."
    )
    assert caught.value.details["in_use"][0]["owner_email"] == OTHER


async def test_a_project_manager_sees_documents_they_can_open_by_title(trash_env):  # noqa: F811
    env = trash_env
    image = await env.file(project_id=PROJECT)
    in_project = await env.document(
        title="Project report",
        project_id=PROJECT,
        rich={"type": "report", "blocks": [{"type": "figure", "media": {"ref": image}}]},
    )
    private = await env.document(
        title="Private notes",
        conversation_id=OTHER_CHAT,
        owner=OTHER,
        content=f"![x](/api/v1/artifacts/{image}/bytes)",
    )
    with pytest.raises(ContentInUseError) as caught:
        await env.service.trash(person(MANAGER), "artifact", image)
    assert caught.value.message == (
        f"{image} is in use and cannot be deleted. Used by: document 'Project report' "
        f"({in_project}), 1 document of {OTHER}. Remove these uses first."
    )
    assert private not in caught.value.message


# ------------------------------------------------------------------- authority


async def test_who_may_trash_restore_and_purge(trash_env):  # noqa: F811
    env = trash_env
    report = await env.document(project_id=PROJECT)
    for actor, code in (
        (person(MEMBER), "trash_forbidden"),
        (person(OTHER), "not_found"),
        (agent(OTHER, OTHER_AGENT, OTHER_CHAT), "not_found"),
    ):
        with pytest.raises(ContentLifecycleError) as refused:
            await env.service.trash(actor, "deliverable", report)
        assert refused.value.code == code
    # A project manager may trash and restore project documents, never purge them.
    trashed = await env.service.trash(person(MANAGER), "deliverable", report)
    assert trashed.entry.actor_email == MANAGER
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.purge_now(person(MANAGER), trashed.entry.trash_id)
    assert refused.value.code == "purge_forbidden"
    member_page = await env.service.list_trash(person(MEMBER))
    assert member_page.entries == []
    assert [
        entry.trash_id for entry in (await env.service.list_trash(person(MANAGER))).entries
    ] == [trashed.entry.trash_id]
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.restore(person(MEMBER), trashed.entry.trash_id)
    assert refused.value.code == "not_found"
    await env.service.restore(person(MANAGER), trashed.entry.trash_id)
    # The owner's agent may trash and restore, never purge.
    trashed = await env.service.trash(agent(), "deliverable", report)
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.purge_now(agent(), trashed.entry.trash_id)
    assert refused.value.code == "purge_forbidden"
    restored = await env.service.restore(agent(), trashed.entry.trash_id)
    assert restored.head_id == report


# ------------------------------------------------------------------ transitions


async def test_trash_and_restore_move_a_whole_document_and_its_mirror(trash_env):  # noqa: F811
    env = trash_env
    first = await env.document(content="# v1")
    second = await env.document(content="# v2", supersedes=first)
    async with env.factory() as session:
        modified = {
            row.deliverable_id: row.updated_at
            for row in await session.scalars(sa.select(DeliverableRow))
        }
    result = await env.service.trash(person(), "deliverable", second, reason="cleanup")
    assert sorted(item.id for item in result.items) == sorted([first, second])
    assert result.entry.item_count == 2 and result.entry.scope == "document"
    assert result.entry.purge_after - result.entry.trashed_at == timedelta(days=7)
    for ref in (first, second):
        assert await env.status(ref) == "trashed"
    async with env.factory() as session:
        mirrors = dict(
            (
                await session.execute(
                    sa.select(ArtifactRecordRow.artifact_id, ArtifactRecordRow.trash_id)
                )
            )
            .tuples()
            .all()
        )
    assert mirrors == {first: result.entry.trash_id, second: result.entry.trash_id}
    # Nobody writes a new revision onto a trashed head.
    with pytest.raises(DeliverableRevisionError):
        await env.document(content="# v3", supersedes=second)
    with pytest.raises(ContentLifecycleError) as again:
        await env.service.trash(person(), "deliverable", second)
    assert again.value.code == "already_in_trash"

    restored = await env.service.restore(person(), result.entry.trash_id)
    assert restored.head_id == second
    assert (await env.status(first), await env.status(second)) == ("delivered", "delivered")
    async with env.factory() as session:
        rows = list(await session.scalars(sa.select(DeliverableRow)))
        mirror_statuses = set(await session.scalars(sa.select(ArtifactRecordRow.status)))
        entry = await session.get(ContentTrashRow, result.entry.trash_id)
    # Trash is not a modification.
    assert {row.deliverable_id: row.updated_at for row in rows} == modified
    assert {row.trash_id for row in rows} == {None}
    assert mirror_statuses == {"attached"}
    assert (entry.state, entry.restored_by) == ("restored", OWNER)
    with pytest.raises(ContentLifecycleError) as twice:
        await env.service.restore(person(), result.entry.trash_id)
    assert twice.value.code == "entry_not_trashed"


async def test_single_revisions_can_go_but_never_the_head(trash_env):  # noqa: F811
    env = trash_env
    root = await env.file(content=b"v1", mime="text/plain", kind="file")
    middle = await env.file(
        content=b"v2", mime="text/plain", kind="file", lineage_id=root, revision=2, supersedes=root
    )
    head = await env.file(
        content=b"v3",
        mime="text/plain",
        kind="file",
        lineage_id=root,
        revision=3,
        supersedes=middle,
    )
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.trash(person(), "artifact", head, scope="revision")
    assert refused.value.code == "head_revision"
    revision = await env.service.trash(person(), "artifact", middle, scope="revision")
    assert [item.id for item in revision.items] == [middle]
    document = await env.service.trash(person(), "artifact", head)
    assert sorted(item.id for item in document.items) == sorted([root, head])
    # A revision cannot come back while its document is in Trash.
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.restore(person(), revision.entry.trash_id)
    assert refused.value.code == "document_in_trash"
    await env.service.restore(person(), document.entry.trash_id)
    restored = await env.service.restore(person(), revision.entry.trash_id)
    # A restored middle revision never competes with the head.
    assert restored.head_id == head


async def test_a_rejected_revision_can_go_on_its_own_and_invariants_hold(trash_env):  # noqa: F811
    from cognis.core.invariants import content_lifecycle as checks

    env = trash_env
    first = await env.document(content="# v1")
    second = await env.document(content="# v2", supersedes=first)
    async with env.factory() as session:
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == first)
            .values(status="rejected")
        )
        await session.commit()
    revision = await env.service.trash(person(), "deliverable", first, scope="revision")
    assert [item.id for item in revision.items] == [first]
    assert (await env.status(first), await env.status(second)) == ("trashed", "delivered")
    async with env.factory() as session:
        assert await checks.count_mirror_pair_mismatches(session) == 0
        assert await checks.count_trashed_rows_without_open_entry(session) == 0
        assert await checks.count_open_entries_without_rows(session) == 0
        # A deliverable trashed without its mirror is reported.
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == first)
            .values(status="attached")
        )
        await session.execute(
            sa.update(ContentTrashRow)
            .where(ContentTrashRow.trash_id == revision.entry.trash_id)
            .values(state="purged")
        )
        await session.commit()
        assert await checks.count_mirror_pair_mismatches(session) == 1
        assert await checks.count_trashed_rows_without_open_entry(session) == 1


async def test_exclusive_files_go_with_their_document_in_one_entry(trash_env):  # noqa: F811
    env = trash_env
    only_here = await env.file(content=b"<p>x</p>", mime="text/html", kind="file")
    shared = await env.file(content=b"<p>y</p>", mime="text/html", kind="file")
    report = await env.document(
        rich={
            "type": "report",
            "blocks": [
                {"type": "custom", "title": "A", "source_artifact": only_here},
                {"type": "custom", "title": "B", "source_artifact": shared},
            ],
        }
    )
    other = await env.document(
        rich={
            "type": "report",
            "blocks": [{"type": "custom", "title": "C", "source_artifact": shared}],
        }
    )
    impact = await env.service.deletion_impact(person(), "deliverable", report)
    assert [item.id for item in impact.exclusive_dependencies] == [only_here]
    result = await env.service.trash(
        person(),
        "deliverable",
        report,
        include_exclusive_dependencies=True,
        impact_digest=impact.impact_digest,
    )
    assert sorted(item.id for item in result.items) == sorted([report, only_here])
    assert (await env.status(only_here), await env.status(shared)) == ("trashed", "attached")
    assert _uses(await _blocked(env, shared)) == {
        ("document", "custom_source", report, shared),
        ("document", "custom_source", other, shared),
    }
    await env.service.restore(person(), result.entry.trash_id)
    assert (await env.status(report), await env.status(only_here)) == ("delivered", "attached")


async def test_a_changed_impact_is_refused(trash_env):  # noqa: F811
    env = trash_env
    report = await env.document()
    impact = await env.service.deletion_impact(person(), "deliverable", report)
    await env.document(content=f"[see](/api/v1/deliverables/{report}/view)")
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.trash(person(), "deliverable", report, impact_digest=impact.impact_digest)
    assert refused.value.code == "impact_changed"
    assert await env.status(report) == "delivered"


async def test_nothing_is_trashed_until_references_are_indexed(trash_env):  # noqa: F811
    env = trash_env
    report = await env.document()
    async with env.factory() as session:
        await session.execute(sa.update(DeliverableRow).values(references_version=None))
        await session.commit()
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.trash(person(), "deliverable", report)
    assert (refused.value.status, refused.value.code) == (503, "references_not_ready")
    report_run = await env.service.run_once()
    assert report_run.indexed == 1
    await env.service.trash(person(), "deliverable", report)


# ---------------------------------------------------------------------- purge


async def test_purge_waits_for_the_period_then_frees_targets_and_reaps_bytes(trash_env):  # noqa: F811
    env = trash_env
    html = await env.file(content=b"<p>x</p>", mime="text/html", kind="file")
    report = await env.document(
        rich={
            "type": "report",
            "blocks": [{"type": "custom", "title": "A", "source_artifact": html}],
        }
    )
    async with env.factory() as session:
        session.add(Setting(key="content.trash_retention_days", value=3, category="content"))
        session.add(DocumentFavorite(user_email=OWNER, kind="deliverable", lineage_id=report))
        session.add(ContentLabelRow(kind="deliverable", lineage_id=report, key="app", value="x"))
        session.add(
            ArtifactGrantRow(
                owner_email=OWNER, content_ref=report, agent_id=AGENT, source="explicit"
            )
        )
        session.add(
            FeedbackSubjectRow(
                subject_id="fbs_report",
                source_key="report",
                owner_email=OWNER,
                source={"kind": "document", "content_ref": report},
                content_digest="d",
                lineage_id=report,
            )
        )
        await session.commit()
    trashed = await env.service.trash(person(), "deliverable", report)
    due = trashed.entry.purge_after
    assert due - trashed.entry.trashed_at == timedelta(days=3)

    early = await env.service.run_once(now=due - timedelta(minutes=1))
    assert early.purged == 0 and await env.status(report) == "trashed"
    swept = await env.service.run_once(now=due + timedelta(minutes=1))
    assert swept.purged == 1
    assert await env.status(report) == "deleted"
    async with env.factory() as session:
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(ContentReferenceRow)) == 0
        )
        for model in (DocumentFavorite, ContentLabelRow, FeedbackSubjectRow):
            assert await session.scalar(sa.select(sa.func.count()).select_from(model)) == 0
        assert not await session.scalar(
            sa.select(sa.func.count()).where(ArtifactGrantRow.content_ref == report)
        )
        entry = await session.get(ContentTrashRow, trashed.entry.trash_id)
        assert entry.state == "purged"
    # Restore after purge is refused; the freed target can go now.
    with pytest.raises(ContentLifecycleError):
        await env.service.restore(person(), trashed.entry.trash_id)
    await env.service.trash(person(), "artifact", html)

    assert env.store.exists("deliverables", report, "content.md")
    await ArtifactMaintenanceService(
        session_factory=env.factory, artifact_store=env.store
    ).run_once()
    assert not env.store.exists("deliverables", report, "content.md")
    assert await env.status(report) == "gone"
    async with env.factory() as session:
        assert await session.get(ArtifactRecordRow, report) is None
    # The trashed html file still has its bytes: only purged rows are reaped.
    assert env.store.exists("artifacts", html, f"{html}.bin")

    forgotten = await env.service.run_once(now=due + CLOSED_ENTRY_RETENTION + timedelta(days=1))
    assert forgotten.expired_entries == 1


async def test_purge_rechecks_use_as_a_backstop(trash_env):  # noqa: F811
    env = trash_env
    sheet = await env.file(content=b"a\n", mime="text/csv", kind="file")
    trashed = await env.service.trash(person(), "artifact", sheet)
    # Something started using the content while it was in Trash.
    await _add(
        env,
        KnowledgebaseRow(knowledgebase_id="kb_late", owner_email=OWNER, name="Late"),
        KnowledgebaseArtifactRow(
            kb_artifact_id="kba_late",
            knowledgebase_id="kb_late",
            artifact_id=sheet,
            status="indexed",
        ),
    )
    report = await env.service.run_once(now=trashed.entry.purge_after + timedelta(seconds=1))
    assert (report.purged, report.blocked) == (0, 1)
    assert await env.status(sheet) == "trashed"
    with pytest.raises(ContentInUseError):
        await env.service.purge_now(person(), trashed.entry.trash_id)


async def test_a_blocked_entry_does_not_hold_back_later_purges(trash_env, monkeypatch):  # noqa: F811
    from cognis.core import content_lifecycle

    env = trash_env
    monkeypatch.setattr(content_lifecycle, "_PURGE_BATCH", 1)
    held = await env.file(content=b"a\n", mime="text/csv", kind="file")
    free = await env.file(content=b"b\n", mime="text/csv", kind="file")
    first = await env.service.trash(person(), "artifact", held)
    second = await env.service.trash(person(), "artifact", free)
    await _add(
        env,
        KnowledgebaseRow(knowledgebase_id="kb_held", owner_email=OWNER, name="Held"),
        KnowledgebaseArtifactRow(
            kb_artifact_id="kba_held",
            knowledgebase_id="kb_held",
            artifact_id=held,
            status="indexed",
        ),
    )
    assert first.entry.purge_after <= second.entry.purge_after
    report = await env.service.run_once(now=second.entry.purge_after + timedelta(seconds=1))
    assert (report.purged, report.blocked) == (1, 1)
    assert (await env.status(held), await env.status(free)) == ("trashed", "deleted")


async def test_running_video_jobs_protect_their_inputs(trash_env):  # noqa: F811
    from cognis.models.video import VideoReference, VideoRequest
    from cognis.store.video_jobs import VideoJobStore

    env = trash_env
    frame, spare, legacy_input = [await env.file() for _ in range(3)]
    store = VideoJobStore(env.factory)

    def job(job_id: str, inputs: list[str] | None) -> dict[str, Any]:
        return {
            "job_id": job_id,
            "owner_email": OWNER,
            "agent_id": AGENT,
            "conversation_id": CHAT,
            "idempotency_key": job_id,
            "request_hash": job_id,
            "request_artifact_id": f"art_request_{job_id}",
            "operation": "generate",
            "provider_id": "provider",
            "model": "model",
            "binding": {},
            "attempt_id": f"attempt_{job_id}",
            "estimated_microusd": 0,
            "cost_status": "unknown",
            "budget_day": "2026-12-05",
            "input_artifact_ids": inputs,
        }

    await store.create(job("vjob_frame", [frame]), daily_limit=None, active_limit=5)
    assert _uses(await _blocked(env, frame)) == {("video_job", "job", "vjob_frame", frame)}
    # An input that went to Trash after it was authorized fails the job's admission.
    await env.service.trash(person(), "artifact", spare)
    with pytest.raises(ValueError, match="Trash"):
        await store.create(job("vjob_spare", [spare]), daily_limit=None, active_limit=5)

    # A job queued before the index: its inputs are read from its stored request.
    request = VideoRequest(prompt="A cat", references=[VideoReference(artifact_id=legacy_input)])
    await env.store.async_save(
        "video_requests",
        "art_request_vjob_legacy",
        "request.json",
        request.model_dump_json().encode(),
        "application/json",
        OWNER,
    )
    await _add(env, VideoJobRow(**job("vjob_legacy", None), status="queued"))
    with pytest.raises(ContentLifecycleError) as refused:
        await env.service.trash(person(), "artifact", legacy_input)
    assert refused.value.code == "references_not_ready"
    assert (await env.service.run_once()).indexed == 1
    assert _uses(await _blocked(env, legacy_input)) == {
        ("video_job", "job", "vjob_legacy", legacy_input)
    }
    # A finished job no longer counts.
    async with env.factory() as session:
        await session.execute(sa.update(VideoJobRow).values(status="succeeded"))
        await session.commit()
    await env.service.trash(person(), "artifact", frame)
