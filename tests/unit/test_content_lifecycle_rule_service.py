"""Lifecycle rule service: rule store, monitor and activation, preview, and the sweep.

Every removal goes through ContentLifecycleService; anything in use, held, too
young or changed under the Trash locks is reported in the run, never forced.
Expected values are written by hand from the design's rules.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from cognis.core.content_access import ContentAccessRecorder, note_content_access
from cognis.core.content_dependencies import TrashSet, content_uses
from cognis.core.content_lifecycle import ContentLifecycleError
from cognis.core.content_lifecycle_rule_service import (
    ContentLifecycleRuleService,
    LifecyclePreviewRequest,
    LifecycleRuleError,
    RuleViewer,
    UseCount,
)
from cognis.core.content_lifecycle_rules import LifecycleRuleInput
from cognis.store.content_trash_schema import CHAT_ATTACHMENTS_BACKFILLED_KEY
from cognis.store.feedback_models import FeedbackSubjectRow
from cognis.store.models import (
    ArtifactRecordRow,
    ContentAccessRow,
    ContentLabelRow,
    ContentLifecycleRunRow,
    ContentTrashRow,
    DeliverableRow,
    DirectTurnRequestRow,
    Setting,
)
from cognis.store.queries import record_chat_attachments
from tests.unit.content_trash_env import (
    AGENT as AUTHOR,
)
from tests.unit.content_trash_env import (
    CHAT,
    MANAGER,
    OTHER,
    OTHER_CHAT,
    OWNER,
    agent,
    person,
    png,
    trash_env,  # noqa: F401 - fixture
)

MINE = RuleViewer(email=OWNER)
ADMIN = RuleViewer(email=MANAGER, is_admin=True)
AGENT = RuleViewer(email=OWNER, kind="agent")
IMAGES = {"field": "kind", "op": "eq", "value": "image"}
TRASH = {"type": "trash_documents"}
KEEP = {"type": "keep"}
PNG_BYTES = len(png())


class Clock:
    """A settable clock ahead of the real one, so fresh content is old enough."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


async def _setting(env: Any, key: str, value: Any) -> None:
    async with env.factory() as session:
        row = await session.get(Setting, key)
        if row is None:
            session.add(Setting(key=key, value=value, category=key.split(".")[0]))
        else:
            row.value = value
        await session.commit()


@pytest.fixture
async def rules(trash_env):  # noqa: F811
    clock = Clock(datetime.now(UTC) + timedelta(days=10))
    service = ContentLifecycleRuleService(
        session_factory=trash_env.factory,
        lifecycle=trash_env.service,
        clock=clock,
        page_size=2,
    )
    await _setting(trash_env, "content.lifecycle_enabled", True)
    return SimpleNamespace(env=trash_env, service=service, clock=clock)


def rule(conditions: dict[str, Any], action: dict[str, Any], **extra: Any) -> LifecycleRuleInput:
    return LifecycleRuleInput.model_validate(
        {"name": "Rule", "conditions": conditions, "action": action, **extra}
    )


async def _sweep(rules: Any) -> Any:
    rules.clock.now += timedelta(hours=2)
    return await rules.service.sweep()


async def _last_run(rules: Any, viewer: RuleViewer, rule_id: str) -> Any:
    return (await rules.service.list_runs(viewer, rule_id, limit=1)).runs[0]


async def _items(rules: Any, viewer: RuleViewer, run_id: str) -> list[tuple[str, str]]:
    page = await rules.service.run_items(viewer, run_id)
    return sorted((item.target_id, item.outcome) for item in page.items)


async def _label(env: Any, kind: str, lineage: str, key: str, value: str) -> None:
    async with env.factory() as session:
        session.add(ContentLabelRow(kind=kind, lineage_id=lineage, key=key, value=value))
        await session.commit()


async def _entries(env: Any, lineage: str) -> list[ContentTrashRow]:
    async with env.factory() as session:
        return list(
            await session.scalars(
                sa.select(ContentTrashRow).where(ContentTrashRow.lineage_id == lineage)
            )
        )


def _counts(run: Any) -> tuple[int, ...]:
    return (run.matched, run.planned, run.trashed, run.would_trash, run.skipped_in_use)


# ---------------------------------------------------------------------- monitor and act


async def test_monitor_records_and_active_trashes_through_the_service(rules):
    env, service = rules.env, rules.service
    image = await env.file()
    text = await env.file(kind="file", mime="text/plain", content=b"notes")
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="monitor"))
    assert (created.state, created.revision, created.editable) == ("monitor", 1, True)

    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.state, run.outcome) == ("monitor", "completed")
    assert _counts(run) == (1, 1, 0, 1, 0)
    assert run.bytes == PNG_BYTES
    assert await _items(rules, MINE, run.run_id) == [(image, "would_trash")]
    assert await env.status(image) == "attached"

    active = await service.update_rule(
        MINE, created.rule_id, rule(IMAGES, TRASH, state="active"), expected_revision=1
    )
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.state, _counts(run)) == ("active", (1, 1, 1, 0, 0))
    assert (await env.status(image), await env.status(text)) == ("trashed", "attached")
    (entry,) = await _entries(env, image)
    assert (entry.actor_kind, entry.rule_id, entry.run_id) == ("rule", active.rule_id, run.run_id)
    assert await _items(rules, MINE, run.run_id) == [(image, "trashed")]

    # A second sweep finds nothing left to do.
    await _sweep(rules)
    assert _counts(await _last_run(rules, MINE, created.rule_id)) == (0, 0, 0, 0, 0)


async def test_content_in_use_is_reported_blocked_and_never_trashed(rules):
    env, service = rules.env, rules.service
    shown = await env.file()
    photo = await env.file(purpose="family_photo")
    report = await env.document(
        rich={
            "type": "report",
            "blocks": [
                {"type": "figure", "media": {"ref": shown}},
                {
                    "type": "data_table",
                    "row_key": "name",
                    "rows": [{"name": "Ann"}],
                    "columns": [
                        {
                            "key": "photo",
                            "label": "Photo",
                            "format": "image",
                            "image_purpose": "family_photo",
                        }
                    ],
                },
            ],
        }
    )
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="monitor"))
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert _counts(run) == (2, 2, 0, 0, 2)
    assert await _items(rules, MINE, run.run_id) == sorted(
        [(shown, "blocked_in_use"), (photo, "blocked_in_use")]
    )

    await service.update_rule(
        MINE, created.rule_id, rule(IMAGES, TRASH, state="active"), expected_revision=1
    )
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert _counts(run) == (2, 2, 0, 0, 2)
    items = (await service.run_items(MINE, run.run_id)).items
    uses = {item.target_id: (item.outcome, item.reason, item.uses) for item in items}
    # A purpose declaration keeps every artifact of that purpose for rules (Q16).
    assert uses == {
        shown: (
            "blocked_in_use",
            "in_use",
            [UseCount(user_kind="document", ref_kind="media", count=1)],
        ),
        photo: (
            "blocked_in_use",
            "in_use",
            [UseCount(user_kind="document", ref_kind="purpose", count=1)],
        ),
    }
    assert (await env.status(shown), await env.status(photo)) == ("attached", "attached")
    assert await env.status(report) == "delivered"


async def test_only_a_rule_for_chat_attachments_removes_them(rules):
    env, service = rules.env, rules.service
    await _setting(
        env,
        "internal.content_access_tracking_started_at",
        (datetime.now(UTC) - timedelta(days=400)).isoformat(),
    )
    upload = await env.file(conversation_id=CHAT, message_role="user", purpose="chat_input")
    images = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))
    await _sweep(rules)
    run = await _last_run(rules, MINE, images.rule_id)
    (item,) = (await service.run_items(MINE, run.run_id)).items
    assert (item.target_id, item.outcome, item.uses) == (
        upload,
        "blocked_in_use",
        [UseCount(user_kind="chat", ref_kind="chat_attachment", count=1)],
    )

    chats = await service.create_rule(
        MINE,
        rule(
            {
                "all": [
                    {"field": "chat_attachment", "op": "eq", "value": True},
                    {"field": "access_age", "op": "older_than", "value": "7d"},
                ]
            },
            TRASH,
            state="active",
        ),
    )
    await service.reorder(MINE, "user", [chats.rule_id, images.rule_id])
    await _sweep(rules)
    run = await _last_run(rules, MINE, chats.rule_id)
    assert (run.trashed, await env.status(upload)) == (1, "trashed")
    # The entry records the explicit chat-attachment delete, so purge honours it.
    (entry,) = await _entries(env, upload)
    assert (entry.rule_id, entry.chat_attachments_allowed) == (chats.rule_id, True)


# ---------------------------------------------------------------------- rule store


async def test_instance_document_rules_spend_seven_days_in_monitor(rules):
    env, service, clock = rules.env, rules.service, rules.clock
    draft = rule(IMAGES, TRASH, level="instance", mode="default", state="active")
    with pytest.raises(LifecycleRuleError) as refused:
        await service.create_rule(ADMIN, draft)
    assert (refused.value.status, refused.value.code) == (409, "monitor_required")
    for viewer in (MINE, AGENT):
        with pytest.raises(LifecycleRuleError) as forbidden:
            await service.create_rule(viewer, draft.model_copy(update={"state": "monitor"}))
        assert forbidden.value.status == 403

    started = clock.now
    monitored = await service.create_rule(ADMIN, draft.model_copy(update={"state": "monitor"}))
    assert monitored.monitor_since == started
    assert monitored.activation_allowed_at == started + timedelta(days=7)
    clock.now = started + timedelta(days=6, hours=23)
    with pytest.raises(LifecycleRuleError) as early:
        await service.update_rule(ADMIN, monitored.rule_id, draft, expected_revision=1)
    assert early.value.details == {
        "activation_allowed_at": (started + timedelta(days=7)).isoformat()
    }
    clock.now = started + timedelta(days=7)
    active = await service.update_rule(ADMIN, monitored.rule_id, draft, expected_revision=1)
    assert (active.state, active.revision) == ("active", 2)

    # Changing what an active rule matches needs a new monitor period.
    broader = rule(
        {"field": "kind", "op": "in", "value": ["image", "file"]},
        TRASH,
        level="instance",
        mode="default",
        state="active",
    )
    with pytest.raises(LifecycleRuleError) as changed:
        await service.update_rule(ADMIN, active.rule_id, broader, expected_revision=2)
    assert changed.value.code == "monitor_required"
    enforced = draft.model_copy(update={"mode": "enforced"})
    with pytest.raises(LifecycleRuleError):
        await service.update_rule(ADMIN, active.rule_id, enforced, expected_revision=2)
    clock.now += timedelta(hours=1)
    remonitored = await service.update_rule(
        ADMIN,
        active.rule_id,
        enforced.model_copy(update={"state": "monitor"}),
        expected_revision=2,
    )
    assert (remonitored.state, remonitored.monitor_since) == ("monitor", clock.now)

    # Revision thinning by an instance rule needs no monitor period.
    thinning = await service.create_rule(
        ADMIN,
        rule(
            IMAGES, {"type": "trash_revisions"}, level="instance", mode="enforced", state="active"
        ),
    )
    assert thinning.state == "active"
    assert env is rules.env


async def test_default_and_enforced_instance_rules_against_a_persons_keep(rules):
    env, service, clock = rules.env, rules.service, rules.clock
    kept = await env.file()
    other = await env.file()
    await _label(env, "artifact", kept, "project", "thesis")
    await service.create_rule(
        MINE, rule({"field": "label.project", "op": "eq", "value": "thesis"}, KEEP, state="active")
    )
    draft = rule(IMAGES, TRASH, level="instance", mode="default", state="monitor")
    default = await service.create_rule(ADMIN, draft)
    clock.now += timedelta(days=7)
    default = await service.update_rule(
        ADMIN, default.rule_id, draft.model_copy(update={"state": "active"}), expected_revision=1
    )
    await _sweep(rules)
    assert (await env.status(kept), await env.status(other)) == ("attached", "trashed")

    enforced = draft.model_copy(update={"mode": "enforced"})
    moved = await service.update_rule(ADMIN, default.rule_id, enforced, expected_revision=2)
    await _sweep(rules)
    run = await _last_run(rules, ADMIN, moved.rule_id)
    # In monitor, the enforced rule records that the person's keep would not hold.
    assert (run.state, run.would_trash, await env.status(kept)) == ("monitor", 1, "attached")
    clock.now += timedelta(days=7)
    await service.update_rule(
        ADMIN, moved.rule_id, enforced.model_copy(update={"state": "active"}), expected_revision=3
    )
    await _sweep(rules)
    assert await env.status(kept) == "trashed"


async def test_agents_cannot_skip_monitor_or_write_instance_rules(rules):
    service = rules.service
    # Every rule an agent creates starts in monitor, never active or disabled.
    for state in ("active", "disabled"):
        with pytest.raises(LifecycleRuleError) as refused:
            await service.create_rule(AGENT, rule(IMAGES, TRASH, state=state))
        assert refused.value.code == "monitor_required"
    created = await service.create_rule(AGENT, rule(IMAGES, TRASH, state="monitor"))
    active = rule(IMAGES, TRASH, state="active")
    with pytest.raises(LifecycleRuleError) as early:
        await service.update_rule(AGENT, created.rule_id, active, expected_revision=1)
    assert early.value.code == "monitor_required"
    await _sweep(rules)
    activated = await service.update_rule(AGENT, created.rule_id, active, expected_revision=1)
    assert activated.state == "active"
    # A person activates their own rule directly.
    direct = await service.create_rule(MINE, rule(IMAGES, KEEP, state="active"))
    assert direct.state == "active"


async def test_rules_are_private_compare_and_set_and_ordered(rules):
    service = rules.service
    first = await service.create_rule(MINE, rule(IMAGES, KEEP))
    second = await service.create_rule(MINE, rule(IMAGES, TRASH))
    assert (first.position, second.position) == (0, 1)
    other = RuleViewer(email=OTHER)
    for call in (
        service.get_rule(other, first.rule_id),
        service.get_rule(RuleViewer(email=OTHER, is_admin=True), first.rule_id),
        service.delete_rule(other, first.rule_id, expected_revision=1),
    ):
        with pytest.raises(LifecycleRuleError) as hidden:
            await call
        assert hidden.value.status == 404
    with pytest.raises(LifecycleRuleError) as stale:
        await service.update_rule(MINE, first.rule_id, rule(IMAGES, KEEP), expected_revision=7)
    assert (stale.value.code, stale.value.details) == ("revision_conflict", {"revision": 1})
    with pytest.raises(LifecycleRuleError) as partial:
        await service.reorder(MINE, "user", [second.rule_id])
    assert partial.value.code == "order_conflict"
    ordered = await service.reorder(MINE, "user", [second.rule_id, first.rule_id])
    assert [(view.rule_id, view.position, view.revision) for view in ordered] == [
        (second.rule_id, 0, 2),
        (first.rule_id, 1, 2),
    ]
    with pytest.raises(LifecycleRuleError):
        await service.update_rule(
            MINE,
            first.rule_id,
            rule(IMAGES, KEEP, level="instance", mode="default"),
            expected_revision=2,
        )
    await service.delete_rule(MINE, first.rule_id, expected_revision=2)
    assert [view.rule_id for view in await service.list_rules(MINE, "user")] == [second.rule_id]
    with pytest.raises(LifecycleRuleError) as listing:
        await service.list_rules(MINE, "instance")
    assert listing.value.status == 403


# ---------------------------------------------------------------------- preview


async def test_preview_equals_the_sweep_and_names_only_own_content(rules):
    env, service = rules.env, rules.service
    mine = await env.file()
    used = await env.file()
    await env.document(
        rich={"type": "report", "blocks": [{"type": "figure", "media": {"ref": used}}]}
    )
    theirs = await env.file(owner=OTHER, owner_agent_id=None)
    admins = await env.file(owner=MANAGER, owner_agent_id=None)
    created = await service.create_rule(
        ADMIN, rule(IMAGES, TRASH, level="instance", mode="default", state="monitor")
    )
    request = LifecyclePreviewRequest(rule_id=created.rule_id, scope="instance")
    preview = await service.preview(ADMIN, request)
    assert (preview.ready, preview.matched, preview.planned, preview.would_trash) == (
        True,
        4,
        4,
        3,
    )
    assert (preview.skipped_in_use, preview.original_bytes) == (1, 3 * PNG_BYTES)
    titles = {sample.target_id: (sample.decision, sample.title) for sample in preview.samples}
    assert titles == {
        mine: ("would_trash", None),
        used: ("in_use", None),
        theirs: ("would_trash", None),
        admins: ("would_trash", f"{admins}.png"),
    }
    assert sorted((g.owner_email, g.items, g.would_trash) for g in preview.groups) == [
        (MANAGER, 1, 1),
        (OTHER, 1, 1),
        (OWNER, 2, 1),
    ]

    personal = await service.preview(MINE, LifecyclePreviewRequest(rule_id=created.rule_id))
    assert (personal.planned, personal.would_trash, personal.skipped_in_use) == (2, 1, 1)
    assert {sample.target_id: sample.title for sample in personal.samples} == {
        mine: f"{mine}.png",
        used: f"{used}.png",
    }
    assert personal.groups == []
    with pytest.raises(LifecycleRuleError) as forbidden:
        await service.preview(MINE, request)
    assert forbidden.value.status == 403

    await _sweep(rules)
    run = await _last_run(rules, ADMIN, created.rule_id)
    assert (run.matched, run.planned, run.would_trash, run.skipped_in_use, run.bytes) == (
        preview.matched,
        preview.planned,
        preview.would_trash,
        preview.skipped_in_use,
        preview.original_bytes,
    )
    # The person sees the instance rule read-only, without who wrote it or its runs.
    (shown,) = await service.list_rules(MINE, "applicable")
    assert (shown.rule_id, shown.editable, shown.created_by, shown.last_run) == (
        created.rule_id,
        False,
        None,
        None,
    )
    assert shown.conditions is not None and not shown.conditions_redacted


async def test_a_draft_preview_writes_nothing_and_owner_conditions_stay_private(rules):
    env, service = rules.env, rules.service
    await env.file()
    draft = rule(IMAGES, TRASH)
    before = await service.list_rules(MINE, "user")
    preview = await service.preview(MINE, LifecyclePreviewRequest(rule=draft))
    assert (preview.rule_id, preview.would_trash, before) == (None, 1, [])
    assert await service.list_rules(MINE, "user") == []
    named = await service.create_rule(
        ADMIN,
        rule(
            {"all": [IMAGES, {"field": "owner_email", "op": "in", "value": [OWNER, OTHER]}]},
            KEEP,
            level="instance",
            mode="enforced",
            state="active",
        ),
    )
    (shown,) = await service.list_rules(MINE, "applicable")
    assert (shown.rule_id, shown.conditions, shown.conditions_redacted) == (
        named.rule_id,
        None,
        True,
    )
    assert await service.list_rules(RuleViewer(email=MANAGER), "applicable") == []


# ---------------------------------------------------------------------- sweep safety


async def test_sweep_is_capped_and_continues_next_time(rules):
    env, service = rules.env, rules.service
    await _setting(env, "content.lifecycle_max_trash_per_sweep", 2)
    images = [await env.file() for _ in range(3)]
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.outcome, run.trashed, run.capped) == ("capped", 2, 1)
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.outcome, run.trashed, run.capped) == ("completed", 1, 0)
    assert [await env.status(ref) for ref in images] == ["trashed"] * 3
    assert [len(await _entries(env, ref)) for ref in images] == [1, 1, 1]


async def test_a_restored_rule_deletion_is_held_and_new_content_is_not(rules):
    env, service = rules.env, rules.service
    image = await env.file()
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))
    await _sweep(rules)
    (entry,) = await _entries(env, image)
    await env.service.restore(person(), entry.trash_id)
    async with env.factory() as session:
        row = await session.get(ArtifactRecordRow, image)
        assert row is not None and row.retention_hold_until is not None
        hold = row.retention_hold_until.replace(tzinfo=UTC)
    assert timedelta(days=29) < hold - datetime.now(UTC) <= timedelta(days=30)
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.skipped_held, run.trashed) == (1, 0)
    assert await _items(rules, MINE, run.run_id) == [(image, "held")]
    # The hold binds rules only; the owner can still delete.
    await env.service.trash(person(), "artifact", image)

    # Age alone protects nothing: an hour-old image the rule selects is moved.
    fresh = await env.file()
    later = ContentLifecycleRuleService(
        session_factory=env.factory,
        lifecycle=env.service,
        clock=lambda: datetime.now(UTC) + timedelta(hours=1),
    )
    await later.sweep()
    assert await env.status(fresh) == "trashed"


async def test_regex_timeouts_are_counted_and_never_crash_a_sweep(rules):
    env, service = rules.env, rules.service
    slow = await env.file()
    plain = await env.file()
    async with env.factory() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == slow)
            .values(filename="x" * 1000)
        )
        await session.commit()
    created = await service.create_rule(
        MINE,
        rule(
            {"all": [IMAGES, {"field": "filename", "op": "regex", "value": "(x+x+)+y"}]},
            TRASH,
            state="active",
        ),
    )
    keep = await service.create_rule(MINE, rule(IMAGES, KEEP, state="active"))
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.regex_timeouts, run.trashed) == (1, 0)
    assert (await env.status(slow), await env.status(plain)) == ("attached", "attached")
    assert (await _last_run(rules, MINE, keep.rule_id)).matched == 1


async def test_rule_evaluation_never_counts_as_access(rules):
    env, service = rules.env, rules.service
    image = await env.file()
    opened = await env.file(kind="file", mime="text/plain", content=b"read me")
    recorder = ContentAccessRecorder(env.factory)
    await recorder.start()
    try:
        note_content_access("artifact", opened, "person")
        await service.create_rule(MINE, rule(IMAGES, TRASH, state="monitor"))
        await service.preview(MINE, LifecyclePreviewRequest(rule=rule(IMAGES, TRASH)))
        await _sweep(rules)
    finally:
        await recorder.stop()
    async with env.factory() as session:
        recorded = list(await session.scalars(sa.select(ContentAccessRow.lineage_id)))
    assert recorded == [opened]
    assert await env.status(image) == "attached"


async def test_temporary_uploads_expire_through_upload_expiry_unless_used(rules):
    env, service = rules.env, rules.service
    unused = await env.file(status="temporary", purpose="chat_input")
    used = await env.file(status="temporary", purpose="chat_input")
    async with env.factory() as session:
        session.add(
            FeedbackSubjectRow(
                subject_id=f"fsub_{uuid.uuid4().hex}",
                source_key=uuid.uuid4().hex,
                owner_email=OWNER,
                source={"content_ref": used},
                content_digest="0",
            )
        )
        await session.commit()
    created = await service.create_rule(
        ADMIN,
        rule(
            {"field": "purpose", "op": "eq", "value": "chat_input"},
            {"type": "expire_temporary", "older_than": "6h"},
            level="instance",
            mode="enforced",
            state="active",
        ),
    )
    await _sweep(rules)
    run = await _last_run(rules, ADMIN, created.rule_id)
    assert (run.trashed, run.skipped_in_use) == (1, 1)
    assert await _items(rules, ADMIN, run.run_id) == sorted(
        [(unused, "trashed"), (used, "blocked_in_use")]
    )
    assert (await env.status(unused), await env.status(used)) == ("deleted", "temporary")


async def test_revision_thinning_trashes_old_revisions_one_entry_each(rules):
    env, service = rules.env, rules.service
    root = await env.file(kind="file", mime="text/csv", content=b"a\n1\n")
    refs = [root]
    for number in range(2, 5):
        refs.append(
            await env.file(
                kind="file",
                mime="text/csv",
                content=f"a\n{number}\n".encode(),
                lineage_id=root,
                revision=number,
                supersedes=refs[-1],
            )
        )
    async with env.factory() as session:
        for days, ref in zip((40, 30, 20, 10), refs, strict=True):
            await session.execute(
                sa.update(ArtifactRecordRow)
                .where(ArtifactRecordRow.artifact_id == ref)
                .values(created_at=datetime.now(UTC) - timedelta(days=days))
            )
        await session.commit()
    created = await service.create_rule(
        MINE,
        rule(
            {"field": "mime_type", "op": "eq", "value": "text/csv"},
            {"type": "trash_revisions", "keep_last": 2, "timezone": "Europe/Prague"},
            state="active",
        ),
    )
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.matched, run.trashed) == (1, 2)
    assert [await env.status(ref) for ref in refs] == ["trashed", "trashed", "attached", "attached"]
    entries = await _entries(env, root)
    assert sorted((entry.scope, entry.item_count) for entry in entries) == [
        ("revision", 1),
        ("revision", 1),
    ]


async def test_a_chat_keeps_only_the_latest_revision_of_its_document(rules):
    env, service = rules.env, rules.service
    # An agent rewrites a database in its chat, and a person attached the first one.
    refs: list[str] = []
    for number in range(1, 4):
        refs.append(
            await env.file(
                kind="file",
                mime="application/octet-stream",
                content=f"db {number}".encode(),
                purpose="journal",
                conversation_id=CHAT,
                message_role="assistant",
                lineage_id=refs[0] if refs else None,
                revision=number,
                supersedes=refs[-1] if refs else None,
            )
        )
    async with env.factory() as session:
        await record_chat_attachments(session, OTHER_CHAT, [refs[0]])
        await session.commit()
    created = await service.create_rule(
        MINE,
        rule(
            {"field": "purpose", "op": "eq", "value": "journal"},
            {"type": "trash_revisions", "keep_last": 1},
            state="active",
        ),
    )
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    # The revision a person attached stays where that chat shows it.
    assert (run.trashed, run.skipped_in_use) == (1, 1)
    assert [await env.status(ref) for ref in refs] == ["attached", "trashed", "attached"]
    async with env.factory() as session:
        head = await content_uses(session, TrashSet(artifact_ids=frozenset({refs[2]})))
    assert [(use.user_kind, use.user_id) for use in head] == [("chat", CHAT)]


async def test_rules_leave_what_an_unfinished_turn_wrote(rules):
    env, service = rules.env, rules.service
    async with env.factory() as session:
        session.add(
            DirectTurnRequestRow(
                turn_id="turn-writing",
                conversation_id=CHAT,
                agent_id=AUTHOR,
                user_id=OWNER,
                idempotency_scope="user",
                idempotency_key="turn-writing",
                admission_hash="hash",
                payload_hash="hash",
                payload={},
                status="running",
                # The database clock runs ahead of the controller that writes.
                created_at=datetime.now(UTC) + timedelta(minutes=2),
            )
        )
        await session.commit()
    report = await env.document(title="Fresh report")
    created = await service.create_rule(
        MINE,
        rule({"field": "title", "op": "eq", "value": "Fresh report"}, TRASH, state="active"),
    )
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    (item,) = (await service.run_items(MINE, run.run_id)).items
    assert (item.outcome, item.uses) == (
        "blocked_in_use",
        [UseCount(user_kind="chat", ref_kind="turn_output", count=1)],
    )
    assert await env.status(report) == "delivered"

    # The agent may still remove its own output during the turn.
    assert (await env.service.deletion_impact(agent(), "deliverable", report)).in_use == []

    async with env.factory() as session:
        await session.execute(
            sa.update(DirectTurnRequestRow)
            .where(DirectTurnRequestRow.turn_id == "turn-writing")
            .values(status="completed")
        )
        await session.commit()
    await _sweep(rules)
    assert await env.status(report) == "trashed"


async def test_nothing_acts_until_deletes_are_ready(rules, monkeypatch):
    env, service = rules.env, rules.service
    image = await env.file()
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))

    async def not_ready(session: Any) -> None:
        raise ContentLifecycleError(503, "references_not_ready", "Not ready.")

    monkeypatch.setattr(env.service, "_require_index", not_ready)
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.outcome, run.skipped_not_ready, run.trashed) == ("not_ready", 1, 0)
    assert await _items(rules, MINE, run.run_id) == [(image, "not_ready")]
    monkeypatch.undo()

    report = await env.document()
    async with env.factory() as session:
        await session.execute(
            sa.update(DeliverableRow)
            .where(DeliverableRow.deliverable_id == report)
            .values(references_version=None)
        )
        await session.commit()
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.outcome, run.planned) == ("not_ready", 0)
    assert await env.status(image) == "attached"


async def test_nothing_acts_until_the_chat_attachments_backfill_completes(rules, monkeypatch):
    env, service = rules.env, rules.service
    image = await env.file()
    upload = await env.file(status="temporary", purpose="chat_input")
    async with env.factory() as session:
        await session.execute(
            sa.delete(Setting).where(Setting.key == CHAT_ATTACHMENTS_BACKFILLED_KEY)
        )
        await session.commit()
    images = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))
    uploads = await service.create_rule(
        ADMIN,
        rule(
            {"field": "purpose", "op": "eq", "value": "chat_input"},
            {"type": "expire_temporary", "older_than": "6h"},
            level="instance",
            mode="enforced",
            state="active",
        ),
    )
    preview = await service.preview(MINE, LifecyclePreviewRequest(rule_id=images.rule_id))
    # The temporary upload is no document: only expire_temporary takes it.
    assert (preview.ready, preview.would_trash) == (False, 1)
    await _sweep(rules)
    for viewer, rule_id in ((MINE, images.rule_id), (ADMIN, uploads.rule_id)):
        run = await _last_run(rules, viewer, rule_id)
        assert (run.outcome, run.planned, run.trashed) == ("not_ready", 0, 0)

    # Should the sweep act anyway, Trash and upload expiry refuse, and the run
    # records each refusal as not ready.
    monkeypatch.setattr("cognis.core.content_lifecycle_rule_service.deletes_ready", _always_ready)
    await _sweep(rules)
    run = await _last_run(rules, MINE, images.rule_id)
    assert (run.outcome, run.trashed, run.skipped_not_ready) == ("not_ready", 0, 1)
    page = await service.run_items(MINE, run.run_id)
    assert [(item.target_id, item.outcome, item.reason) for item in page.items] == [
        (image, "not_ready", "references_not_ready")
    ]
    # Without the document rule, upload expiry meets the gate itself.
    await service.update_rule(
        MINE, images.rule_id, rule(IMAGES, TRASH, state="disabled"), expected_revision=1
    )
    await _sweep(rules)
    run = await _last_run(rules, ADMIN, uploads.rule_id)
    assert (run.outcome, run.trashed, run.skipped_not_ready) == ("not_ready", 0, 1)
    page = await service.run_items(ADMIN, run.run_id)
    assert [(item.target_id, item.outcome, item.reason) for item in page.items] == [
        (upload, "not_ready", "references_not_ready")
    ]
    assert (await env.status(image), await env.status(upload)) == ("attached", "temporary")


async def _always_ready(session: Any) -> bool:
    return True


async def test_each_removal_is_planned_again_under_the_trash_locks(rules, monkeypatch):
    env, service = rules.env, rules.service
    image = await env.file()
    await service.create_rule(
        MINE, rule({"field": "label.keep", "op": "exists"}, KEEP, state="active")
    )
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))
    trash = env.service.trash

    async def labelled_meanwhile(*args: Any, **kwargs: Any) -> Any:
        # Between planning and the Trash, the owner labels the image to keep it.
        await _label(env, "artifact", image, "keep", "yes")
        return await trash(*args, **kwargs)

    monkeypatch.setattr(env.service, "trash", labelled_meanwhile)
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.skipped_changed, run.trashed) == (1, 0)
    page = await service.run_items(MINE, run.run_id)
    assert [(item.outcome, item.reason) for item in page.items] == [("changed", "plan_changed")]
    assert await env.status(image) == "attached"


async def test_due_sweeps_follow_the_settings(rules):
    env, service, clock = rules.env, rules.service, rules.clock
    await env.file()
    await service.create_rule(MINE, rule(IMAGES, TRASH, state="monitor"))
    await _setting(env, "content.lifecycle_enabled", False)
    assert (await service.run_due()).skipped == "disabled"
    await _setting(env, "content.lifecycle_enabled", True)
    assert (await service.run_due()).sweep_id is not None
    clock.now += timedelta(minutes=59)
    assert (await service.run_due()).skipped == "not_due"
    clock.now += timedelta(minutes=1)
    assert (await service.run_due()).sweep_id is not None


# ---------------------------------------------------------------------- review fixes


async def test_rules_never_remove_linked_content(rules):
    env, service = rules.env, rules.service
    linked = await env.file()
    await env.document(content=f"[download](/api/v1/artifacts/{linked}/bytes)")
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="monitor"))
    link = [UseCount(user_kind="document", ref_kind="url_link", count=1)]
    for _ in range(2):
        await _sweep(rules)
        run = await _last_run(rules, MINE, created.rule_id)
        assert (run.skipped_in_use, run.would_trash, run.trashed) == (1, 0, 0)
        (item,) = (await service.run_items(MINE, run.run_id)).items
        assert (item.target_id, item.outcome, item.uses) == (linked, "blocked_in_use", link)
        if run.state == "monitor":
            await service.update_rule(
                MINE, created.rule_id, rule(IMAGES, TRASH, state="active"), expected_revision=1
            )
    assert await env.status(linked) == "attached"
    # A person's delete only warns about the link.
    await env.service.trash(person(), "artifact", linked)
    assert await env.status(linked) == "trashed"


async def test_a_rule_changed_during_a_sweep_stops_its_removals(rules, monkeypatch):
    env, service = rules.env, rules.service
    image = await env.file()
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))
    trash = env.service.trash

    async def disabled_meanwhile(*args: Any, **kwargs: Any) -> Any:
        # After planning, the owner turns the rule off before the Trash runs.
        await service.update_rule(
            MINE, created.rule_id, rule(IMAGES, TRASH, state="disabled"), expected_revision=1
        )
        return await trash(*args, **kwargs)

    monkeypatch.setattr(env.service, "trash", disabled_meanwhile)
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.skipped_changed, run.trashed) == (1, 0)
    assert await env.status(image) == "attached"


async def test_thinning_counted_by_revisions_does_what_the_preview_showed(rules):
    env, service = rules.env, rules.service
    root = await env.file(kind="file", mime="text/csv", content=b"a\n1\n")
    refs = [root]
    for number in range(2, 5):
        refs.append(
            await env.file(
                kind="file",
                mime="text/csv",
                content=f"a\n{number}\n".encode(),
                lineage_id=root,
                revision=number,
                supersedes=refs[-1],
            )
        )
    draft = rule(
        {
            "all": [
                {"field": "mime_type", "op": "eq", "value": "text/csv"},
                {"field": "revision_count", "op": "gt", "value": 2},
            ]
        },
        {"type": "trash_revisions", "keep_last": 1},
        state="active",
    )
    preview = await service.preview(MINE, LifecyclePreviewRequest(rule=draft))
    assert (preview.planned, preview.would_trash) == (3, 3)
    created = await service.create_rule(MINE, draft)
    await _sweep(rules)
    run = await _last_run(rules, MINE, created.rule_id)
    assert (run.planned, run.trashed, run.skipped_changed) == (3, 3, 0)
    assert [await env.status(ref) for ref in refs] == ["trashed"] * 3 + ["attached"]


async def test_an_agent_works_with_instance_rules_only_for_an_admin(rules):
    service = rules.service
    created = await service.create_rule(
        ADMIN, rule(IMAGES, KEEP, level="instance", mode="default", state="active")
    )
    instance_draft = rule(IMAGES, TRASH, level="instance", mode="default")
    # An agent acting for someone who is not an admin: honest refusals, nothing changes.
    calls = [
        service.list_rules(AGENT, "applicable"),
        service.list_rules(AGENT, "instance"),
        service.get_rule(AGENT, created.rule_id),
        service.list_runs(AGENT, created.rule_id),
        service.preview(AGENT, LifecyclePreviewRequest(rule_id=created.rule_id)),
        service.preview(AGENT, LifecyclePreviewRequest(rule=instance_draft, scope="instance")),
        service.create_rule(AGENT, instance_draft),
        service.update_rule(AGENT, created.rule_id, instance_draft, expected_revision=1),
        service.delete_rule(AGENT, created.rule_id, expected_revision=1),
        service.reorder(AGENT, "instance", [created.rule_id]),
    ]
    for call in calls:
        with pytest.raises(LifecycleRuleError) as refused:
            await call
        assert (refused.value.status, refused.value.code) == (403, "forbidden")
        assert "not an admin" in refused.value.message
    assert [view.revision for view in await service.list_rules(ADMIN, "instance")] == [1]
    # Instance rules still apply to what the agent previews for its person.
    await rules.env.file()
    preview = await service.preview(AGENT, LifecyclePreviewRequest(rule=rule(IMAGES, TRASH)))
    assert (preview.matched, preview.would_trash) == (1, 1)


async def test_an_admins_agent_manages_instance_rules_under_the_agent_gates(rules):
    env, service, clock = rules.env, rules.service, rules.clock
    admin_agent = RuleViewer(email=MANAGER, is_admin=True, kind="agent")
    owners, others = await env.file(), await env.file(owner=OTHER, owner_agent_id=None)
    draft = rule(IMAGES, TRASH, level="instance", mode="default", state="active")
    with pytest.raises(LifecycleRuleError) as active:
        await service.create_rule(admin_agent, draft)
    assert active.value.code == "monitor_required"

    started = clock.now
    created = await service.create_rule(admin_agent, draft.model_copy(update={"state": "monitor"}))
    assert (created.level, created.mode, created.state, created.editable, created.created_by) == (
        "instance",
        "default",
        "monitor",
        True,
        MANAGER,
    )
    assert created.activation_allowed_at == started + timedelta(days=7)
    aggregate = await service.preview(
        admin_agent, LifecyclePreviewRequest(rule_id=created.rule_id, scope="instance")
    )
    assert aggregate.would_trash == 2
    assert sorted(group.owner_email for group in aggregate.groups) == [OTHER, OWNER]

    # A sweep has monitored it, but the 7 days of an instance document rule still hold.
    await _sweep(rules)
    with pytest.raises(LifecycleRuleError) as early:
        await service.update_rule(admin_agent, created.rule_id, draft, expected_revision=1)
    assert (early.value.code, early.value.details) == (
        "monitor_required",
        {"activation_allowed_at": (started + timedelta(days=7)).isoformat()},
    )
    clock.now = started + timedelta(days=7)
    activated = await service.update_rule(admin_agent, created.rule_id, draft, expected_revision=1)
    assert activated.state == "active"
    await _sweep(rules)
    assert (await env.status(owners), await env.status(others)) == ("trashed", "trashed")
    run = await _last_run(rules, admin_agent, created.rule_id)
    assert (run.state, run.trashed) == ("active", 2)

    # Without the 7-day rule, the agent still activates only what a sweep monitored.
    thinning = await service.create_rule(
        admin_agent,
        rule(IMAGES, {"type": "trash_revisions"}, level="instance", mode="enforced"),
    )
    thin_active = rule(
        IMAGES, {"type": "trash_revisions"}, level="instance", mode="enforced", state="active"
    )
    with pytest.raises(LifecycleRuleError) as unmonitored:
        await service.update_rule(admin_agent, thinning.rule_id, thin_active, expected_revision=1)
    assert unmonitored.value.code == "monitor_required"
    await _sweep(rules)
    assert (
        await service.update_rule(admin_agent, thinning.rule_id, thin_active, expected_revision=1)
    ).state == "active"
    ordered = await service.reorder(admin_agent, "instance", [thinning.rule_id, created.rule_id])
    assert [(view.rule_id, view.position, view.revision) for view in ordered] == [
        (thinning.rule_id, 0, 3),
        (created.rule_id, 1, 3),
    ]
    await service.delete_rule(admin_agent, thinning.rule_id, expected_revision=3)
    assert [view.rule_id for view in await service.list_rules(admin_agent, "instance")] == [
        created.rule_id
    ]


async def test_every_removal_names_a_run_recorded_before_it(rules, monkeypatch):
    env, service, clock = rules.env, rules.service, rules.clock
    image = await env.file()
    created = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))
    async with env.factory() as session:
        session.add(
            ContentLifecycleRunRow(
                run_id="lcrun_stale",
                sweep_id="lcs_stale",
                rule_id=created.rule_id,
                rule_revision=1,
                level="user",
                owner_email=OWNER,
                state="active",
                action="trash_documents",
                outcome="running",
                started_at=clock.now - timedelta(hours=7),
            )
        )
        await session.commit()
    seen: list[tuple[str, str]] = []
    trash = env.service.trash

    async def recorded_first(actor: Any, *args: Any, **kwargs: Any) -> Any:
        async with env.factory() as session:
            run = await session.get(ContentLifecycleRunRow, actor.run_id)
            seen.append((run.rule_id, run.outcome) if run is not None else ("", "missing"))
        return await trash(actor, *args, **kwargs)

    monkeypatch.setattr(env.service, "trash", recorded_first)
    await _sweep(rules)
    assert seen == [(created.rule_id, "running")]
    run = await _last_run(rules, MINE, created.rule_id)
    (entry,) = await _entries(env, image)
    assert (run.outcome, run.trashed, entry.run_id) == ("completed", 1, run.run_id)
    assert run.finished_at is not None
    async with env.factory() as session:
        stale = await session.get(ContentLifecycleRunRow, "lcrun_stale")
        assert stale is not None and stale.outcome == "interrupted"


async def test_a_chat_rule_edited_during_a_sweep_loses_its_chat_permission(rules, monkeypatch):
    env, service = rules.env, rules.service
    await _setting(
        env,
        "internal.content_access_tracking_started_at",
        (datetime.now(UTC) - timedelta(days=400)).isoformat(),
    )
    upload = await env.file(conversation_id=CHAT, message_role="user", purpose="chat_input")
    chats = await service.create_rule(
        MINE,
        rule(
            {
                "all": [
                    {"field": "chat_attachment", "op": "eq", "value": True},
                    {"field": "access_age", "op": "older_than", "value": "7d"},
                ]
            },
            TRASH,
            state="active",
        ),
    )
    trash = env.service.trash

    async def edited_meanwhile(*args: Any, **kwargs: Any) -> Any:
        # The owner replaces the chat conditions with one that still matches the file.
        await service.update_rule(
            MINE, chats.rule_id, rule(IMAGES, TRASH, state="active"), expected_revision=1
        )
        return await trash(*args, **kwargs)

    monkeypatch.setattr(env.service, "trash", edited_meanwhile)
    await _sweep(rules)
    run = await _last_run(rules, MINE, chats.rule_id)
    assert (run.trashed, run.skipped_changed) == (0, 1)
    assert await env.status(upload) == "attached"


async def test_a_document_linked_after_a_rule_trashed_it_is_never_purged(rules):
    env, service = rules.env, rules.service
    plan = await env.document(title="Plan")
    created = await service.create_rule(
        MINE,
        rule({"field": "content_kind", "op": "eq", "value": "deliverable"}, TRASH, state="active"),
    )
    await _sweep(rules)
    (entry,) = await _entries(env, plan)
    assert (entry.rule_id, await env.status(plan)) == (created.rule_id, "trashed")
    # A link committed while the rule's Trash was still open lands on trashed content.
    await env.document(title="Notes", content=f"See [the plan](/api/v1/deliverables/{plan})")
    due = entry.purge_after.replace(tzinfo=UTC) + timedelta(seconds=1)
    report = await env.service.run_once(now=due)
    assert (report.purged, report.blocked) == (0, 1)
    assert await env.status(plan) == "trashed"
    # A person deciding to delete it now is only warned about the link.
    await env.service.purge_now(person(), entry.trash_id)
    assert await env.status(plan) == "deleted"


async def test_a_removal_keeps_its_run_item_when_the_sweep_dies_right_after(rules, monkeypatch):
    env, service = rules.env, rules.service
    image = await env.file()
    upload = await env.file(status="temporary", purpose="chat_input")
    uploads = await service.create_rule(
        ADMIN,
        rule(
            {"field": "purpose", "op": "eq", "value": "chat_input"},
            {"type": "expire_temporary", "older_than": "6h"},
            level="instance",
            mode="enforced",
            state="active",
        ),
    )

    async def controller_stops(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("controller stopped")

    async def items_after_a_stop(viewer: RuleViewer, rule_id: str) -> list[tuple]:
        monkeypatch.setattr(service, "_save_runs", controller_stops)
        with pytest.raises(RuntimeError):
            await _sweep(rules)
        monkeypatch.undo()
        run = await _last_run(rules, viewer, rule_id)
        assert run.outcome == "running"
        page = await service.run_items(viewer, run.run_id)
        return [(item.target_id, item.outcome, item.trash_id) for item in page.items]

    # Upload expiry leaves no Trash entry: its run item is the only record.
    assert await items_after_a_stop(ADMIN, uploads.rule_id) == [(upload, "trashed", None)]
    assert await env.status(upload) == "deleted"
    await service.update_rule(
        ADMIN,
        uploads.rule_id,
        rule(
            {"field": "purpose", "op": "eq", "value": "chat_input"},
            {"type": "expire_temporary", "older_than": "6h"},
            level="instance",
            mode="enforced",
            state="disabled",
        ),
        expected_revision=1,
    )
    images = await service.create_rule(MINE, rule(IMAGES, TRASH, state="active"))
    found = await items_after_a_stop(MINE, images.rule_id)
    (entry,) = await _entries(env, image)
    assert found == [(image, "trashed", entry.trash_id)]
