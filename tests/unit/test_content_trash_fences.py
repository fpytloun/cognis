"""Every writer of a new use and a Trash of what it names never both commit (PostgreSQL).

Each test pauses a Trash after its in-use check, while it holds its locks, and
starts the writer: the writer must wait and then fail, because the content went to
Trash. Where the writer can hold its transaction open, the other order runs too:
the Trash waits for the writer and is then refused as in use.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from cognis.core import content_lifecycle
from cognis.core.audio_jobs import AudioJobService
from cognis.core.content_lifecycle import ContentInUseError
from cognis.core.feedback.primitives import FeedbackError, Tokens
from cognis.core.feedback.sources import Sources
from cognis.core.speech_models import AudioJobCreate
from cognis.models import feedback as dto
from cognis.store.document_locks import ContentUnavailableError
from cognis.store.models import KnowledgebaseArtifactRow, KnowledgebaseIndexJobRow
from cognis.store.queries import (
    attach_artifact_to_knowledgebase,
    create_knowledgebase,
    create_schedule,
    create_workflow,
    enqueue_retry_knowledgebase_job,
    mark_artifacts_attached,
)
from tests.unit.content_trash_env import AGENT, CHAT, OWNER, person, postgres_env
from tests.unit.test_feedback_runtime import OWNER as ACTION_OWNER
from tests.unit.test_feedback_runtime import harness  # noqa: F401 - fixture
from tests.unit.test_rich_actions_runtime import actions, endpoint, publish  # noqa: F401


@pytest.fixture
async def pg_env(tmp_path):
    # SQLite takes a database-wide writer lock instead of row and advisory locks.
    async with postgres_env(tmp_path) as env:
        yield env


async def _blocked(task: asyncio.Task, seconds: float = 0.5) -> bool:
    done, _ = await asyncio.wait({task}, timeout=seconds)
    return not done


async def _write_during_trash(
    env: Any,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    ref: str,
    write: Callable[[], Awaitable[Any]],
    *,
    actor: Any = None,
    reached: asyncio.Event | None = None,
    **trash: Any,
) -> asyncio.Task:
    """Start ``write`` while a Trash of ``ref`` holds its locks; return the finished write.

    ``reached`` is set by a slow writer once it is about to take its locks. Asserts
    that the write waited for the Trash and that the Trash committed.
    """
    locked, release = asyncio.Event(), asyncio.Event()
    check = content_lifecycle.content_uses

    async def paused_check(*args: Any, **kwargs: Any) -> Any:
        uses = await check(*args, **kwargs)
        locked.set()
        await release.wait()
        return uses

    monkeypatch.setattr(content_lifecycle, "content_uses", paused_check)
    trashing = asyncio.create_task(env.service.trash(actor or person(), kind, ref, **trash))
    writing: asyncio.Task | None = None
    try:
        await asyncio.wait_for(locked.wait(), timeout=10)
        writing = asyncio.create_task(write())
        if reached is not None:
            await asyncio.wait_for(reached.wait(), timeout=10)
        waited = await _blocked(writing)
    finally:
        # Never leave the Trash holding its locks, even when an assertion fails.
        release.set()
    await asyncio.wait_for(trashing, timeout=15)
    monkeypatch.undo()
    assert waited, "the writer did not wait for the Trash"
    assert writing is not None
    await asyncio.wait({writing}, timeout=15)
    return writing


async def _trash_during_write(
    env: Any, kind: str, ref: str, write: Callable[[Any], Awaitable[Any]]
):
    """Run a Trash of ``ref`` while ``write`` holds its uncommitted transaction."""
    async with env.factory() as session:
        await write(session)
        trashing = asyncio.create_task(env.service.trash(person(), kind, ref))
        try:
            waited = await _blocked(trashing)
        finally:
            await session.commit()
    assert waited, "the Trash did not wait for the writer"
    with pytest.raises(ContentInUseError):
        await asyncio.wait_for(trashing, timeout=15)
    assert await env.status(ref) != "trashed"


async def _schedule(session: Any, lineage: str) -> Any:
    return await create_schedule(
        session,
        name="Watch the report",
        schedule_type="interval",
        interval_seconds=3600,
        agent_id=AGENT,
        task_template={},
        created_by=OWNER,
        precheck=True,
        trigger_lineages=[lineage],
    )


async def test_a_schedule_trigger_and_a_trash_never_both_commit(pg_env, monkeypatch):
    env = pg_env
    report = await env.document(title="Watched")

    async def schedule() -> None:
        async with env.factory() as session:
            await _schedule(session, report)
            await session.commit()

    write = await _write_during_trash(env, monkeypatch, "deliverable", report, schedule)
    with pytest.raises(ContentUnavailableError, match=report):
        write.result()
    assert await env.status(report) == "trashed"

    other = await env.document(title="Watched too")
    await _trash_during_write(env, "deliverable", other, lambda session: _schedule(session, other))


async def test_a_knowledgebase_retry_and_a_trash_never_both_commit(pg_env, monkeypatch):
    env = pg_env
    first = await env.file(content=b"# v1", mime="text/markdown", kind="file")
    second = await env.file(content=b"# v2", mime="text/markdown", kind="file")
    async with env.factory() as session:
        kb = await create_knowledgebase(session, owner_email=OWNER, name="Notes")
        for ref in (first, second):
            # The second file replaces the first as the same source.
            await attach_artifact_to_knowledgebase(
                session,
                owner_email=OWNER,
                knowledgebase_id=kb.knowledgebase_id,
                artifact_id=ref,
                source_path="notes.md",
            )
        await session.commit()
        old_job = await session.scalar(
            sa.select(KnowledgebaseIndexJobRow.job_id).where(
                KnowledgebaseIndexJobRow.artifact_id == first
            )
        )
    assert old_job is not None

    async def retry(session: Any) -> Any:
        return await enqueue_retry_knowledgebase_job(
            session, owner_email=OWNER, knowledgebase_id=kb.knowledgebase_id, job_id=old_job
        )

    async def retry_and_commit() -> Any:
        async with env.factory() as session:
            job = await retry(session)
            await session.commit()
            return job

    # The first file is no longer the source, so it may go to Trash; retrying its
    # old job must then not make it the source again.
    write = await _write_during_trash(env, monkeypatch, "artifact", first, retry_and_commit)
    assert write.result() is None
    assert await env.status(first) == "trashed"
    async with env.factory() as session:
        source = await session.scalar(
            sa.select(KnowledgebaseArtifactRow).where(
                KnowledgebaseArtifactRow.knowledgebase_id == kb.knowledgebase_id
            )
        )
        assert source is not None and source.pending_artifact_id == second

    # A retry that commits first makes the file the source again: Trash is refused.
    await env.service.restore(person(), (await _trash_id(env, first)))
    await _trash_during_write(env, "artifact", first, retry)


async def test_a_knowledgebase_source_and_a_trash_never_both_commit(pg_env, monkeypatch):
    env = pg_env
    async with env.factory() as session:
        kb = await create_knowledgebase(session, owner_email=OWNER, name="Docs")
        await session.commit()

    async def attach(session: Any, ref: str) -> Any:
        return await attach_artifact_to_knowledgebase(
            session, owner_email=OWNER, knowledgebase_id=kb.knowledgebase_id, artifact_id=ref
        )

    late = await env.file(content=b"# late", mime="text/markdown", kind="file")

    async def attach_and_commit() -> Any:
        async with env.factory() as session:
            source = await attach(session, late)
            await session.commit()
            return source

    write = await _write_during_trash(env, monkeypatch, "artifact", late, attach_and_commit)
    assert write.result() is None
    assert await env.status(late) == "trashed"

    early = await env.file(content=b"# early", mime="text/markdown", kind="file")
    await _trash_during_write(env, "artifact", early, lambda session: attach(session, early))


async def _trash_id(env: Any, ref: str) -> str:
    from cognis.store.models import ArtifactRecordRow

    async with env.factory() as session:
        row = await session.get(ArtifactRecordRow, ref)
        assert row is not None and row.trash_id is not None
        return row.trash_id


async def test_a_chat_attachment_and_a_trash_never_both_commit(pg_env, monkeypatch):
    env = pg_env
    reused = await env.file(content=b"notes", mime="text/plain", kind="file", conversation_id=CHAT)

    async def attach(session: Any) -> int:
        return await mark_artifacts_attached(
            session, [reused], owner_email=OWNER, conversation_id=CHAT
        )

    async def attach_and_commit() -> int:
        async with env.factory() as session:
            count = await attach(session)
            await session.commit()
            return count

    write = await _write_during_trash(env, monkeypatch, "artifact", reused, attach_and_commit)
    # Chat sending treats a short count as "attachment no longer available".
    assert write.result() == 0
    assert await env.status(reused) == "trashed"

    # A library file from no chat at all: the attachment itself records the chat.
    again = await env.file(content=b"more", mime="text/plain", kind="file")

    async def attach_again(session: Any) -> int:
        return await mark_artifacts_attached(
            session, [again], owner_email=OWNER, conversation_id=CHAT
        )

    await _trash_during_write(env, "artifact", again, attach_again)


async def test_a_comment_subject_and_a_trash_of_its_revision_never_both_commit(pg_env, monkeypatch):
    env = pg_env
    first = await env.document(content="# First")
    await env.document(content="# Second", supersedes=first)
    sources = Sources(env.factory, env.store, Tokens("fence-test-secret"), AsyncMock())
    evidence = await sources.document(
        OWNER, dto.DocumentSourceRef(kind="document", content_ref=first)
    )

    write = await _write_during_trash(
        env,
        monkeypatch,
        "deliverable",
        first,
        lambda: sources.subject_for(evidence),
        scope="revision",
    )
    with pytest.raises(FeedbackError) as raised:
        write.result()
    assert raised.value.status == 404
    assert await env.status(first) == "trashed"


async def test_a_workflow_save_and_a_trash_never_both_commit(pg_env, monkeypatch):
    env = pg_env

    def definition(ref: str) -> dict:
        return {
            "name": "Publish the file",
            "steps": [
                {"name": "publish", "type": "tool_call", "tool_call": {"args": {"ref": ref}}}
            ],
        }

    named = await env.file(content=b"data", mime="text/plain", kind="file")

    async def save(session: Any, ref: str, workflow_id: str) -> Any:
        return await create_workflow(
            session,
            workflow_id=workflow_id,
            name="Publish the file",
            definition=definition(ref),
            owner_email=OWNER,
        )

    async def save_and_commit() -> None:
        async with env.factory() as session:
            await save(session, named, "wf-late")
            await session.commit()

    write = await _write_during_trash(env, monkeypatch, "artifact", named, save_and_commit)
    with pytest.raises(ContentUnavailableError, match=named):
        write.result()
    assert await env.status(named) == "trashed"

    other = await env.file(content=b"data", mime="text/plain", kind="file")
    await _trash_during_write(env, "artifact", other, lambda s: save(s, other, "wf-first"))
    # A generated chat message file has a shorter ID; it is held and counted alike.
    message = await env.file("att_message_" + "a" * 24, content=b"text", mime="text/plain")
    await _trash_during_write(env, "artifact", message, lambda s: save(s, message, "wf-msg"))


async def test_an_audio_job_and_a_trash_of_its_source_never_both_commit(pg_env, monkeypatch):
    env = pg_env
    report = await env.document(content="# Read me aloud\n\nA short text.")
    audio = AudioJobService(SimpleNamespace(sessions=env.factory, artifacts=env.store))
    request = AudioJobCreate(content_ref=report, idempotency_key="narrate")

    write = await _write_during_trash(
        env, monkeypatch, "deliverable", report, lambda: audio.create(OWNER, request)
    )
    with pytest.raises(PermissionError):
        write.result()
    assert await env.status(report) == "trashed"


async def test_a_link_committing_first_keeps_a_replaced_draft(pg_env):
    from cognis.store.models import Task
    from cognis.store.queries import create_deliverable, create_step_run, create_task

    env = pg_env
    async with env.factory() as session:
        await create_task(session, task_id="task-d", created_by=OWNER, agent_id=AGENT, title="D")
        await create_step_run(
            session,
            step_run_id="sr-d",
            task_id="task-d",
            step_name="write",
            step_type="direct",
            agent_id=AGENT,
        )
        draft = await create_deliverable(
            session, step_run_id="sr-d", content="# First", artifact_store=env.store
        )
        await create_deliverable(
            session, step_run_id="sr-d", content="# Second", artifact_store=env.store
        )
        await session.execute(
            sa.update(Task).where(Task.task_id == "task-d").values(status="completed")
        )
        await session.commit()
    assert await env.status(draft.deliverable_id) == "superseded"

    async with env.factory() as session:
        await create_deliverable(
            session,
            conversation_id=CHAT,
            content=f"See [the draft](/api/v1/deliverables/{draft.deliverable_id})",
            artifact_store=env.store,
            published_owner_email=OWNER,
        )
        sweep = asyncio.create_task(env.service.run_once())
        try:
            waited = await _blocked(sweep)
        finally:
            await session.commit()
    assert waited, "the draft sweep did not wait for the link"
    assert (await asyncio.wait_for(sweep, timeout=15)).released_drafts == 0
    assert await env.status(draft.deliverable_id) == "superseded"


async def _step_draft(env: Any, step_run_id: str, content: str) -> str:
    """Write a draft of ``step_run_id`` (its task and step are created once)."""
    from cognis.store.models import StepRun
    from cognis.store.queries import create_deliverable, create_step_run, create_task

    async with env.factory() as session:
        if await session.get(StepRun, step_run_id) is None:
            await create_task(
                session, task_id=f"task-{step_run_id}", created_by=OWNER, agent_id=AGENT, title="T"
            )
            await create_step_run(
                session,
                step_run_id=step_run_id,
                task_id=f"task-{step_run_id}",
                step_name="write",
                step_type="direct",
                agent_id=AGENT,
            )
        row = await create_deliverable(
            session, step_run_id=step_run_id, content=content, artifact_store=env.store
        )
        await session.commit()
        return row.deliverable_id


async def test_a_link_and_a_draft_replacement_never_lose_the_draft(pg_env):
    from cognis.store.models import Task
    from cognis.store.queries import create_deliverable

    env = pg_env
    draft = await _step_draft(env, "sr-l", "# First")
    async with env.factory() as session:
        # The link is written while the draft is still its step's current output.
        await create_deliverable(
            session,
            conversation_id=CHAT,
            content=f"See [the draft](/api/v1/deliverables/{draft})",
            artifact_store=env.store,
            published_owner_email=OWNER,
        )
        replacing = asyncio.create_task(_step_draft(env, "sr-l", "# Second"))
        try:
            waited = await _blocked(replacing)
        finally:
            await session.commit()
    await asyncio.wait_for(replacing, timeout=15)
    assert waited, "replacing the draft did not wait for the link"
    async with env.factory() as session:
        await session.execute(
            sa.update(Task).where(Task.task_id == "task-sr-l").values(status="completed")
        )
        await session.commit()
    assert (await env.service.run_once()).released_drafts == 0
    assert await env.status(draft) == "superseded"


async def _revise_at_once(
    monkeypatch: pytest.MonkeyPatch,
    first: Callable[[], Awaitable[str]],
    second: Callable[[], Awaitable[str]],
) -> list[Any]:
    """Run ``second`` while ``first`` holds its own document and waits to hold its links."""
    from cognis.core import content_references

    paused, resume = asyncio.Event(), asyncio.Event()
    hold = content_references.hold_content

    async def pausing_hold(*args: Any, **kwargs: Any) -> list[str]:
        if not paused.is_set():
            paused.set()
            await resume.wait()
        return await hold(*args, **kwargs)

    monkeypatch.setattr(content_references, "hold_content", pausing_hold)
    revising_first = asyncio.create_task(first())
    try:
        await asyncio.wait_for(paused.wait(), timeout=10)
        revising_second = asyncio.create_task(second())
        await asyncio.wait({revising_second}, timeout=1)
    finally:
        resume.set()
    results = await asyncio.wait_for(
        asyncio.gather(revising_first, revising_second, return_exceptions=True), timeout=20
    )
    monkeypatch.undo()
    return results


async def test_documents_that_link_to_each_other_can_be_revised_at_once(pg_env, monkeypatch):
    env = pg_env
    first = await env.document(title="First")
    second = await env.document(title="Second")
    results = await _revise_at_once(
        monkeypatch,
        lambda: env.document(
            content=f"See [second](/api/v1/deliverables/{second})", supersedes=first
        ),
        lambda: env.document(
            content=f"See [first](/api/v1/deliverables/{first})", supersedes=second
        ),
    )
    assert all(isinstance(result, str) for result in results), results

    # Step outputs whose first drafts were replaced: those drafts are their lineage
    # roots, which each step's next write locks.
    roots = {}
    for step_run_id in ("sr-x", "sr-y"):
        roots[step_run_id] = await _step_draft(env, step_run_id, "# First")
        await _step_draft(env, step_run_id, "# Second")
    results = await _revise_at_once(
        monkeypatch,
        lambda: _step_draft(env, "sr-x", f"See [y](/api/v1/deliverables/{roots['sr-y']})"),
        lambda: _step_draft(env, "sr-y", f"See [x](/api/v1/deliverables/{roots['sr-x']})"),
    )
    assert all(isinstance(result, str) for result in results), results


async def test_an_action_run_and_a_trash_of_its_document_never_both_commit(
    actions,  # noqa: F811
    monkeypatch,
):
    from cognis.core import rich_actions
    from cognis.core.content_lifecycle import ContentLifecycleService
    from cognis.store.models import DeliverableActionRun

    h, _service, client = actions
    if h.engine.dialect.name != "postgresql":
        pytest.skip("SQLite takes a database-wide writer lock instead of advisory locks")
    document = await publish(h)
    headers = {"x-test-user": ACTION_OWNER}
    # The first run creates the document's comment subject and admits normally.
    first = await client.post(endpoint(document), headers=headers, json={"idempotency_key": "a"})
    assert first.status_code == 200, first.text
    env = SimpleNamespace(
        service=ContentLifecycleService(
            session_factory=h.factory, artifact_store=h.store, purpose_checker=None
        )
    )

    reached = asyncio.Event()
    lock = rich_actions.lock_act_authority

    async def reaching_lock(*args: Any, **kwargs: Any) -> None:
        # Admission is about to lock the document; it read it as live before.
        reached.set()
        await lock(*args, **kwargs)

    async def run() -> Any:
        monkeypatch.setattr(rich_actions, "lock_act_authority", reaching_lock)
        return await client.post(endpoint(document), headers=headers, json={"idempotency_key": "b"})

    write = await _write_during_trash(
        env,
        monkeypatch,
        "deliverable",
        document.deliverable_id,
        run,
        actor=person(ACTION_OWNER),
        reached=reached,
    )
    # Admission re-checks the document under its lock: it is gone (or changed).
    assert write.result().status_code in (404, 409), write.result().text
    async with h.factory() as session:
        runs = await session.scalar(sa.select(sa.func.count()).select_from(DeliverableActionRun))
    assert runs == 1


async def test_an_action_upload_is_adopted_or_expires_never_both(
    actions,  # noqa: F811
    monkeypatch,
):
    from datetime import UTC, datetime, timedelta

    from cognis.core import artifact_maintenance, rich_actions
    from cognis.store.models import ArtifactRecordRow, DeliverableActionRun
    from tests.unit.test_rich_action_files import file_document, upload, upload_url

    h, _service, client = actions
    if h.engine.dialect.name != "postgresql":
        pytest.skip("SQLite takes a database-wide writer lock instead of row locks")
    document = await file_document(h)
    headers = {"x-test-user": ACTION_OWNER}
    uploaded = await upload(client, upload_url(document), headers, "label")
    assert uploaded.status_code == 200, uploaded.text
    ref = uploaded.json()["artifact_id"]

    # Expiry runs as if a day had passed: it locks the upload, then pauses.
    locked, release = asyncio.Event(), asyncio.Event()
    check = artifact_maintenance.content_uses

    async def paused_check(*args: Any, **kwargs: Any) -> Any:
        uses = await check(*args, **kwargs)
        locked.set()
        await release.wait()
        return uses

    async def expire() -> list[str]:
        async with h.factory() as session:
            row = await session.get(ArtifactRecordRow, ref)
            assert row is not None
            kept = await artifact_maintenance.expire_unused_uploads(
                session, [row], now=datetime.now(UTC) + timedelta(days=2)
            )
            await session.commit()
            return kept

    reached = asyncio.Event()
    lock = rich_actions.lock_act_authority

    async def reaching_lock(*args: Any, **kwargs: Any) -> None:
        reached.set()
        await lock(*args, **kwargs)

    monkeypatch.setattr(artifact_maintenance, "content_uses", paused_check)
    monkeypatch.setattr(rich_actions, "lock_act_authority", reaching_lock)
    expiry = asyncio.create_task(expire())
    try:
        await asyncio.wait_for(locked.wait(), timeout=10)
        run = asyncio.create_task(
            client.post(
                endpoint(document),
                headers=headers,
                json={"idempotency_key": "label", "inputs": {"photo": [ref]}},
            )
        )
        await asyncio.wait_for(reached.wait(), timeout=10)
        # Admission validated the upload while it was still unexpired and now
        # waits to adopt it.
        waited = await _blocked(run)
    finally:
        release.set()
    assert await asyncio.wait_for(expiry, timeout=15) == []
    response = await asyncio.wait_for(run, timeout=15)
    assert waited
    assert response.status_code == 409, response.text
    assert "upload_unavailable" in response.text
    async with h.factory() as session:
        assert (await session.get(ArtifactRecordRow, ref)).status == "deleted"
        runs = await session.scalar(sa.select(sa.func.count()).select_from(DeliverableActionRun))
    assert runs == 0
