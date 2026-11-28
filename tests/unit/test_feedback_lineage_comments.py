"""Comments belong to the document lineage and are placed on every revision when read."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.core.feedback.placement import Placer
from cognis.core.feedback.primitives import Actor, FeedbackError, digest
from cognis.core.library import document_comment_counts
from cognis.models import feedback as dto
from cognis.store import feedback_models as rows
from cognis.store.models import DeliverableRow
from cognis.store.queries import (
    create_deliverable,
    create_project,
    create_project_grant,
    revoke_project_grant,
)
from tests.unit.test_feedback_deliverable_lifecycle import workflow_output
from tests.unit.test_feedback_runtime import OTHER, OWNER, Harness, _running_packet
from tests.unit.test_feedback_runtime import harness as harness

THIRD = "feedback-outsider@test.invalid"
QUOTE = "failover is not automatic"
RISKS = "The primary link is fiber, but failover is not automatic today."


def payload(risks: str | None, plan: str = "Order a second uplink.") -> dict:
    blocks = [{"id": "plan", "type": "markdown", "content": plan}]
    if risks is not None:
        blocks.insert(0, {"id": "risks", "type": "markdown", "content": risks})
    return {"blocks": blocks}


async def revision(
    h: Harness, rich: dict, *, supersedes: str | None = None, project_id: str | None = None
) -> DeliverableRow:
    async with h.factory() as db:
        document = await create_deliverable(
            db,
            conversation_id=h.conversation_id,
            content="Testar data path",
            format="rich",
            rich=rich,
            artifact_store=h.store,
            supersedes_deliverable_id=supersedes,
            project_id=project_id,
        )
        await db.commit()
        return document


async def resolve(
    h: Harness, document: DeliverableRow, actor: Actor | None = None
) -> dto.ResolvedFeedbackSource:
    return await h.service.sources.resolve(
        actor or h.actor,
        dto.ResolveSourceRequest(
            source=dto.DocumentSourceRef(kind="document", content_ref=document.deliverable_id),
            context=dto.StandaloneFeedbackContext(kind="standalone"),
        ),
    )


async def comment_on_quote(
    h: Harness, source: dto.ResolvedFeedbackSource, actor: Actor | None = None
) -> dto.FeedbackThread:
    start = RISKS.index(QUOTE)
    return await h.service.threads.create(
        actor or h.actor,
        dto.ThreadCreateRequest(
            creation_key=uuid4().hex,
            context=source.context,
            anchor=dto.AnchorInput(
                source_token=source.source_token,
                content_digest=source.content_digest,
                locator=dto.RichLocator(
                    kind="rich",
                    block_id="risks",
                    identity="semantic",
                    field_path=["content"],
                    range=dto.TextRange(
                        representation="feedback-text-v1",
                        text_digest=digest(RISKS.encode()),
                        start=start,
                        end=start + len(QUOTE),
                        exact=QUOTE,
                        prefix=RISKS[:start][-12:],
                        suffix=RISKS[start + len(QUOTE) :][:7],
                    ),
                ),
            ),
            body="Is that acceptable?",
        ),
    )


async def listed(
    h: Harness, source: dto.ResolvedFeedbackSource, actor: Actor | None = None
) -> list[dto.FeedbackThread]:
    return (await h.service.threads.list(actor or h.actor, source.subject_id)).items


@pytest.mark.asyncio
async def test_unchanged_quote_is_anchored_on_the_next_revision(harness: Harness) -> None:
    h = harness
    first = await revision(h, payload(RISKS))
    thread = await comment_on_quote(h, await resolve(h, first))
    second = await revision(
        h,
        payload("A 5G uplink was added, but failover is not automatic yet."),
        supersedes=first.deliverable_id,
    )
    on_second = await resolve(h, second)

    [shown] = await listed(h, on_second)

    assert shown.thread_id == thread.thread_id and shown.state == "open"
    assert shown.placement is not None and shown.placement.status == "anchored"
    assert shown.placement.revision == 1
    anchor = shown.placement.anchor
    assert anchor is not None and anchor.source == on_second.source
    assert anchor.content_digest == on_second.content_digest
    assert isinstance(anchor.locator, dto.RichLocator) and anchor.locator.block_id == "risks"
    text = "A 5G uplink was added, but failover is not automatic yet."
    assert anchor.locator.range is not None
    assert (anchor.locator.range.start, anchor.locator.range.end) == (
        text.index(QUOTE),
        text.index(QUOTE) + len(QUOTE),
    )
    # The comment itself still points at the revision it was written on.
    assert shown.anchor.source.content_ref == first.deliverable_id
    # On its own revision nothing is re-placed.
    [original] = await listed(h, await resolve(h, first))
    assert original.placement is None


@pytest.mark.asyncio
async def test_quote_moved_to_another_block_follows_it_once(harness: Harness) -> None:
    h = harness
    first = await revision(h, payload(RISKS))
    await comment_on_quote(h, await resolve(h, first))
    moved = await revision(
        h,
        payload(None, plan=f"Today {QUOTE}; add a second uplink."),
        supersedes=first.deliverable_id,
    )
    [shown] = await listed(h, await resolve(h, moved))
    assert shown.placement is not None and shown.placement.status == "anchored"
    assert shown.placement.anchor is not None
    assert isinstance(shown.placement.anchor.locator, dto.RichLocator)
    assert shown.placement.anchor.locator.block_id == "plan"
    # Found twice elsewhere it is ambiguous, so it is outdated rather than guessed.
    twice = await revision(
        h,
        payload(None, plan=f"{QUOTE} here and {QUOTE} there."),
        supersedes=moved.deliverable_id,
    )
    [ambiguous] = await listed(h, await resolve(h, twice))
    assert ambiguous.placement is not None and ambiguous.placement.status == "outdated"


@pytest.mark.asyncio
async def test_removed_quote_is_outdated_and_names_its_revision(harness: Harness) -> None:
    h = harness
    first = await revision(h, payload(RISKS))
    await comment_on_quote(h, await resolve(h, first))
    second = await revision(
        h, payload("Failover is now automatic via VRRP."), supersedes=first.deliverable_id
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app()), base_url="http://feedback.test"
    ) as client:
        on_second = await resolve(h, second)
        response = await client.get(
            f"/api/v1/feedback/subjects/{on_second.subject_id}/threads",
            headers={"x-test-user": OWNER},
        )
    assert response.status_code == 200, response.text
    [shown] = response.json()["items"]
    assert shown["placement"] == {"status": "outdated", "anchor": None, "revision": 1}
    # The link to the original revision is the comment's own anchor.
    assert shown["anchor"]["source"]["content_ref"] == first.deliverable_id
    assert shown["anchor"]["locator"]["range"]["exact"] == QUOTE


@pytest.mark.asyncio
async def test_library_count_matches_panel_and_resolving_on_head_resolves_lineage(
    harness: Harness,
) -> None:
    h = harness
    first = await revision(h, payload(RISKS))
    on_first = await resolve(h, first)
    await comment_on_quote(h, on_first)
    second = await revision(h, payload("Failover is automatic."), supersedes=first.deliverable_id)
    on_second = await resolve(h, second)
    await h.thread(on_second, "Whole document note")

    threads = await listed(h, on_second)
    open_in_panel = sum(1 for thread in threads if thread.state == "open")
    async with h.factory() as db:
        counts = await document_comment_counts(db, OWNER, [second.deliverable_id])
    assert open_in_panel == counts[second.deliverable_id] == 2

    old = next(thread for thread in threads if thread.subject_id == on_first.subject_id)
    await h.service.threads.change_thread(
        h.actor,
        old.thread_id,
        dto.ResolutionRequest(expected_version=old.version, state="resolved", reason="Done"),
    )
    for source in (on_first, on_second):
        states = {thread.thread_id: thread.state for thread in await listed(h, source)}
        assert states[old.thread_id] == "resolved"
    async with h.factory() as db:
        counts = await document_comment_counts(db, OWNER, [second.deliverable_id])
    assert counts[second.deliverable_id] == 1


@pytest.mark.asyncio
async def test_project_member_sees_lineage_comments_while_the_grant_lasts(
    harness: Harness,
) -> None:
    h = harness
    async with h.factory() as db:
        project = await create_project(db, owner_email=OWNER, name="Testar")
        grant = await create_project_grant(
            db,
            project_id=project.project_id,
            granted_by=OWNER,
            grantee_user_email=OTHER,
            permission="viewer",
        )
        await db.commit()
    member = Actor.user(OTHER)
    first = await workflow_output(h, content=RISKS, project_id=project.project_id)
    on_first = await resolve(h, first, member)
    written = await h.service.threads.create(
        member,
        dto.ThreadCreateRequest(
            creation_key=uuid4().hex,
            context=on_first.context,
            anchor=dto.AnchorInput(
                source_token=on_first.source_token,
                content_digest=on_first.content_digest,
                locator=dto.WholeLocator(kind="whole"),
            ),
            body="Member note",
        ),
    )
    second = await workflow_output(
        h,
        content="Failover is automatic.",
        project_id=project.project_id,
        supersedes=first.deliverable_id,
    )
    on_second = await resolve(h, second, member)
    [shown] = await listed(h, on_second, member)
    assert shown.thread_id == written.thread_id
    assert shown.placement is not None and shown.placement.status == "anchored"
    # Someone outside the project still cannot read the document or its comments.
    with pytest.raises(FeedbackError) as outside:
        await h.service.threads.list(Actor.user(THIRD), on_second.subject_id)
    assert outside.value.status == 404
    async with h.factory() as db:
        await revoke_project_grant(db, grant.grant_id)
        await db.commit()
    with pytest.raises(FeedbackError) as revoked:
        await h.service.threads.list(member, on_second.subject_id)
    assert revoked.value.status == 404


@pytest.mark.asyncio
async def test_share_guest_sees_only_its_link_comments_after_a_new_revision(
    harness: Harness,
) -> None:
    h = harness
    first = await revision(h, payload(RISKS))
    on_first = await resolve(h, first)
    await comment_on_quote(h, on_first)  # internal owner comment
    share = await h.service.public.create_share(
        h.actor,
        on_first.subject_id,
        dto.ShareRequest(
            source=on_first.source,
            expected_content_digest=on_first.content_digest,
            allow_comments=True,
            discussion="shared",
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ),
    )
    second = await revision(h, payload(RISKS), supersedes=first.deliverable_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app()), base_url="http://feedback.test"
    ) as client:
        exchange = await client.post(
            "/api/v1/public/feedback/exchange", json={"share_token": share.share_token}
        )
        assert exchange.status_code == 200, exchange.text
        assert exchange.json()["source"]["content_ref"] == second.deliverable_id
        guest, _ = await h.service.public.actor(exchange.json()["capability"], None)
        on_second = await resolve(h, second, guest)
        assert await listed(h, on_second, guest) == []
        # The guest cannot read the revision the link was created for any more.
        with pytest.raises(FeedbackError):
            await h.service.threads.list(guest, on_first.subject_id)


@pytest.mark.asyncio
async def test_sent_comment_travels_to_the_head_and_reports_its_placement_on_revision(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    first = await revision(h, payload(RISKS))
    on_first = await h.service.sources.resolve(
        h.actor,
        dto.ResolveSourceRequest(
            source=dto.DocumentSourceRef(kind="document", content_ref=first.deliverable_id),
            context=dto.ChatFeedbackContext(kind="chat", conversation_id=h.conversation_id),
        ),
    )
    thread = await comment_on_quote(h, on_first)
    second = await revision(
        h, payload("Failover is now automatic via VRRP."), supersedes=first.deliverable_id
    )
    receipt, scope, _ = await _running_packet(h, on_first, thread=thread)

    detail = await h.service.submissions.detail(h.actor, receipt.submission_id)
    [sent] = detail.manifest.sources
    assert sent.source.content_ref == second.deliverable_id
    [entry] = detail.manifest.entries
    assert entry.outdated and isinstance(entry.anchor.locator, dto.WholeLocator)
    assert entry.written_on is not None and entry.written_on.anchor_id == thread.anchor.anchor_id
    digest_text = h.service.submissions.comments_digest(detail.manifest)
    assert "in an earlier revision" in digest_text and first.deliverable_id in digest_text
    # The send stays in the history of the revision the comment was written on.
    history = await h.service.continuity.history(h.actor, on_first.subject_id, None, 100)
    assert [item.receipt.submission_id for item in history.items if item.receipt] == [
        receipt.submission_id
    ]

    # The agent revises the head: the restored quote is anchored, a further rewrite is not.
    restored = await revision(h, payload(RISKS), supersedes=second.deliverable_id)
    assert await h.service.agents.revision_placements(scope, restored.deliverable_id) == [
        {"comment_id": thread.thread_id, "status": "anchored"}
    ]
    rewritten = await revision(h, payload("No risks."), supersedes=restored.deliverable_id)
    assert await h.service.agents.revision_placements(scope, rewritten.deliverable_id) == [
        {"comment_id": thread.thread_id, "status": "outdated", "quote": QUOTE}
    ]

    # Disclosure revoked on the revision the comment was written on withdraws the packet,
    # even though the revision it was sent on is still disclosable.
    async with h.factory() as db:
        row = await db.get(rows.FeedbackSubmissionRow, receipt.submission_id)
        assert row is not None
    await h.service.agents.packet(scope, row.submission_id, row.manifest_hash)
    original_authorize = h.service.sources.authorize

    async def revoked_on_first(
        db: AsyncSession, actor: Actor, subject_id: str, capability: str = "read"
    ) -> tuple[Any, dto.FeedbackCapabilities]:
        subject, caps = await original_authorize(db, actor, subject_id, capability)
        if subject_id == on_first.subject_id:
            caps = caps.model_copy(update={"disclose": False})
        return subject, caps

    monkeypatch.setattr(h.service.sources, "authorize", revoked_on_first)
    with pytest.raises(FeedbackError) as revoked:
        await h.service.agents.packet(scope, row.submission_id, row.manifest_hash)
    assert revoked.value.code == "disclosure_revoked"


@pytest.mark.asyncio
async def test_revision_local_path_is_not_trusted_after_blocks_move(harness: Harness) -> None:
    h = harness
    # Blocks without authored ids are addressed by position, which changes between revisions.
    first = await revision(
        h,
        {"blocks": [{"type": "markdown", "content": RISKS}, {"type": "markdown", "content": "x"}]},
    )
    on_first = await resolve(h, first)
    [on_first_path] = [
        field
        for field, text in Placer(await h.service.sources.load(OWNER, on_first.source)).fields()
        if text == RISKS
    ]
    assert on_first_path.identity == "revision_local"
    start = RISKS.index(QUOTE)
    thread = await h.service.threads.create(
        h.actor,
        dto.ThreadCreateRequest(
            creation_key=uuid4().hex,
            context=on_first.context,
            anchor=dto.AnchorInput(
                source_token=on_first.source_token,
                content_digest=on_first.content_digest,
                locator=on_first_path.model_copy(
                    update={
                        "range": dto.TextRange(
                            representation="feedback-text-v1",
                            text_digest=digest(RISKS.encode()),
                            start=start,
                            end=start + len(QUOTE),
                            exact=QUOTE,
                            prefix="",
                            suffix="",
                        )
                    }
                ),
            ),
            body="Position-addressed",
        ),
    )
    # Revision 2 puts another block with the same quote at that position and keeps the original
    # further down: the quote is no longer unique, so it is outdated rather than misplaced.
    second = await revision(
        h,
        {
            "blocks": [
                {"type": "markdown", "content": f"Elsewhere {QUOTE} too."},
                {"type": "markdown", "content": RISKS},
            ]
        },
        supersedes=first.deliverable_id,
    )
    [shown] = await listed(h, await resolve(h, second))
    assert shown.thread_id == thread.thread_id
    assert shown.placement is not None and shown.placement.status == "outdated"
