"""Lifecycle rules: validation, exact evaluation, keep sets and precedence (pure, fake clock).

Every expected value is written by hand from the rule semantics in the design.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from cognis.core.content_lifecycle_rules import (
    Candidate,
    Condition,
    ConditionLeaf,
    ContentFacts,
    LifecycleRuleInput,
    RegexTimeout,
    RevisionFacts,
    RuleSet,
    RuleSpec,
    TrashRevisionsAction,
    evaluate,
    keep_revisions,
    owner_verdict,
    plan_candidate,
    targets_chat_attachments,
)

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
ALICE = "alice@example.com"
BOB = "bob@example.com"


def facts(**overrides: Any) -> ContentFacts:
    base: dict[str, Any] = {
        "content_kind": "artifact",
        "lineage_id": "art_1",
        "head_id": "art_1",
        "owner_email": ALICE,
        "purpose": "artifact_write",
        "kind": "image",
        "status": "attached",
        "mime_type": "image/png",
        "filename": "Holiday.png",
        "origin": "agent",
        "size_bytes": 2048,
        "total_bytes": 4096,
        "stored_bytes": 1000,
        "revision_count": 2,
        "revision_number": 2,
        "created_at": NOW - timedelta(days=200),
        "modified_at": NOW - timedelta(days=100),
        "accessed_at": NOW - timedelta(days=90),
        "labels": {"project": "thesis"},
    }
    base.update(overrides)
    return ContentFacts(**base)


def leaf(field: str, op: str, value: Any = None, **extra: Any) -> dict[str, Any]:
    item = {"field": field, "op": op, **extra}
    if value is not None:
        item["value"] = value
    return item


def rule_input(conditions: dict[str, Any], action: dict[str, Any], **extra: Any) -> Any:
    return LifecycleRuleInput.model_validate(
        {"name": "Rule", "conditions": conditions, "action": action, **extra}
    )


def check(condition: dict[str, Any], **overrides: Any) -> bool:
    tree = TypeAdapter(Condition).validate_python(condition)
    return evaluate(tree, facts(**overrides), NOW)


# ---------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"conditions": leaf("colour", "eq", "red")}, "Unknown condition field"),
        ({"conditions": leaf("mime_type", "regex", "^image")}, "supports: eq, glob, in"),
        ({"conditions": leaf("title", "regex", "(?i)^thesis(")}, "at position 12"),
        ({"conditions": leaf("title", "regex", "a" * 257)}, "at most 256"),
        ({"conditions": leaf("owner_email", "eq", ALICE)}, "instance rules only"),
        ({"conditions": leaf("size_bytes", "between", [5, 1])}, "low <= high"),
        ({"conditions": leaf("size_bytes", "gt", -1)}, "at least 0"),
        ({"conditions": leaf("access_age", "older_than", "90x")}, "Invalid duration"),
        ({"conditions": leaf("label.Bad", "exists")}, "Unknown condition field"),
        ({"conditions": leaf("label.keep", "exists", "yes")}, "takes no value"),
        ({"conditions": leaf("is_shared", "eq", "true")}, "true or false"),
        ({"conditions": leaf("kind", "in", [])}, "1 to 100 text values"),
        ({"conditions": leaf("purpose", "eq", "x", case_insensitive=True)}, "case-insensitive"),
        ({"level": "instance", "conditions": leaf("kind", "eq", "image")}, "enforced or default"),
        ({"mode": "default", "conditions": leaf("kind", "eq", "image")}, "Only instance rules"),
        (
            {"conditions": {"not": {"not": {"not": {"not": {"not": leaf("kind", "eq", "a")}}}}}},
            "at most 4 levels",
        ),
        ({"conditions": {"any": [leaf("kind", "eq", str(i)) for i in range(33)]}}, "at most 32"),
        (
            {
                "conditions": leaf("kind", "eq", "image"),
                "action": {"type": "expire_temporary", "older_than": "30m"},
            },
            "at least 1 hour",
        ),
        (
            {
                "conditions": leaf("kind", "eq", "image"),
                "action": {"type": "trash_revisions", "timezone": "Mars/Base"},
            },
            "Unknown time zone",
        ),
        (
            {
                "level": "instance",
                "mode": "default",
                "conditions": leaf("kind", "eq", "image"),
                "action": {"type": "trash_revisions", "timezone": "Europe/Prague"},
            },
            "periods in UTC",
        ),
        (
            {
                "conditions": leaf("kind", "eq", "image"),
                "action": {"type": "trash_revisions", "monthly_for": 12},
            },
            "in their timezone",
        ),
        ({"conditions": leaf("access_age", "older_than", "999999w")}, "longer than 100 years"),
        (
            {
                "conditions": leaf("kind", "eq", "image"),
                "action": {"type": "expire_temporary", "older_than": "5300w"},
            },
            "longer than 100 years",
        ),
        (
            {"conditions": leaf("chat_attachment", "eq", True)},
            "access_age older_than",
        ),
        (
            {
                "conditions": {
                    "all": [
                        leaf("chat_attachment", "eq", True),
                        leaf("access_age", "older_than", "180d"),
                    ]
                },
                "action": {"type": "trash_revisions"},
            },
            "trashes documents",
        ),
    ],
)
def test_invalid_rules_are_refused_with_the_reason(data: dict[str, Any], message: str) -> None:
    payload = {"name": "Rule", "action": {"type": "trash_documents"}, **data}
    with pytest.raises(ValidationError) as error:
        LifecycleRuleInput.model_validate(payload)
    assert message in str(error.value)


def test_valid_rules_of_both_levels_round_trip() -> None:
    chat = rule_input(
        {"all": [leaf("chat_attachment", "eq", True), leaf("access_age", "older_than", "180d")]},
        {"type": "trash_documents"},
    )
    assert targets_chat_attachments(chat.conditions)
    nested = rule_input(
        {"any": [{"all": [leaf("chat_attachment", "eq", True)]}, leaf("kind", "eq", "x")]},
        {"type": "keep"},
    )
    # Only a top-level requirement targets chat attachments.
    assert not targets_chat_attachments(nested.conditions)
    instance = rule_input(
        {"not": leaf("owner_email", "glob", "*@example.com")},
        {"type": "trash_revisions", "keep_last": 3, "daily_for": 14, "monthly_for": 12},
        level="instance",
        mode="enforced",
    )
    dumped = instance.model_dump(mode="json", by_alias=True)
    assert dumped["conditions"] == {
        "not": {
            "field": "owner_email",
            "op": "glob",
            "value": "*@example.com",
            "case_insensitive": False,
        }
    }
    assert LifecycleRuleInput.model_validate(dumped) == instance


# ---------------------------------------------------------------------- evaluation


@pytest.mark.parametrize(
    ("condition", "overrides", "expected"),
    [
        (leaf("kind", "eq", "image"), {}, True),
        (leaf("kind", "eq", "image"), {"kind": None}, False),
        (leaf("kind", "ne", "image"), {"kind": None}, True),
        (leaf("kind", "ne", "image"), {}, False),
        (leaf("kind", "in", ["file", "image"]), {}, True),
        (leaf("kind", "not_in", ["file", "image"]), {"kind": None}, True),
        (leaf("project_id", "exists"), {}, False),
        (leaf("project_id", "exists"), {"project_id": "proj"}, True),
        (leaf("mime_type", "glob", "image/*"), {}, True),
        (leaf("mime_type", "glob", "IMAGE/*"), {}, False),
        (leaf("mime_type", "glob", "IMAGE/*", case_insensitive=True), {}, True),
        (leaf("filename", "eq", "holiday.png", case_insensitive=True), {}, True),
        (leaf("filename", "regex", r"^Holi"), {}, True),
        (leaf("filename", "regex", r"^holi"), {}, False),
        (leaf("filename", "regex", r"^holi", case_insensitive=True), {}, True),
        # Regex input is cut at 1,024 characters.
        (leaf("title", "regex", "END$"), {"title": "x" * 1020 + "END"}, True),
        (leaf("title", "regex", "END$"), {"title": "x" * 1022 + "END"}, False),
        (leaf("title", "regex", "x"), {"title": None}, False),
        (leaf("label.project", "exists"), {}, True),
        (leaf("label.keep", "missing"), {}, True),
        (leaf("label.project", "eq", "thesis"), {}, True),
        (leaf("label.project", "in", ["work"]), {}, False),
        (leaf("label.project", "glob", "the*"), {}, True),
        (leaf("label.project", "regex", "^THE", case_insensitive=True), {}, True),
        (leaf("label.other", "eq", "thesis"), {}, False),
        (leaf("size_bytes", "gt", 2048), {}, False),
        (leaf("size_bytes", "ge", 2048), {}, True),
        (leaf("size_bytes", "lt", 2049), {}, True),
        (leaf("stored_bytes", "le", 10), {"stored_bytes": None}, False),
        (leaf("total_bytes", "between", [4096, 4096]), {}, True),
        # older_than includes the boundary, newer_than excludes it.
        (leaf("access_age", "older_than", "90d"), {}, True),
        (leaf("access_age", "newer_than", "90d"), {}, False),
        (leaf("modified_age", "older_than", "2400h"), {}, True),
        (leaf("created_age", "older_than", "29w"), {}, False),
        (leaf("created_age", "older_than", "28w"), {}, True),
        (leaf("is_shared", "eq", False), {}, True),
        (leaf("is_favorite", "eq", True), {"is_favorite": True}, True),
        (leaf("chat_attachment", "eq", True), {}, False),
        (
            {"all": [leaf("kind", "eq", "image"), {"not": leaf("label.keep", "exists")}]},
            {},
            True,
        ),
        (
            {"all": [leaf("kind", "eq", "image"), {"not": leaf("label.project", "exists")}]},
            {},
            False,
        ),
        ({"any": [leaf("kind", "eq", "file"), leaf("purpose", "eq", "artifact_write")]}, {}, True),
        ({"not": {"any": [leaf("kind", "eq", "file"), leaf("kind", "eq", "x")]}}, {}, True),
    ],
)
def test_conditions_evaluate_exactly(
    condition: dict[str, Any], overrides: dict[str, Any], expected: bool
) -> None:
    assert check(condition, **overrides) is expected


def test_a_slow_regex_times_out_instead_of_blocking() -> None:
    with pytest.raises(RegexTimeout):
        check(leaf("title", "regex", "(x+x+)+y"), title="x" * 1000)


@pytest.mark.parametrize(
    ("condition", "owner", "expected"),
    [
        (leaf("kind", "eq", "image"), ALICE, None),
        (leaf("owner_email", "eq", ALICE), ALICE, True),
        (leaf("owner_email", "eq", ALICE), BOB, False),
        ({"all": [leaf("owner_email", "in", [BOB]), leaf("kind", "eq", "x")]}, ALICE, False),
        ({"any": [leaf("owner_email", "eq", BOB), leaf("kind", "eq", "x")]}, ALICE, None),
        ({"not": leaf("owner_email", "glob", "alice@*")}, ALICE, False),
    ],
)
def test_owner_verdict_decides_only_from_owner_conditions(
    condition: dict[str, Any], owner: str, expected: bool | None
) -> None:
    spec = rule_input(condition, {"type": "keep"}, level="instance", mode="default")
    assert owner_verdict(spec.conditions, owner) is expected


# ---------------------------------------------------------------------- keep sets


def revision(ref: str, number: int, at: datetime, **extra: Any) -> RevisionFacts:
    return RevisionFacts(
        revision_id=ref, revision=number, created_at=at, original_bytes=10, **extra
    )


def utc(day: int, hour: int, minute: int = 0, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def test_daily_periods_follow_the_rule_time_zone() -> None:
    revisions = [
        revision("r1", 1, utc(30, 22, 30, month=11)),  # Prague: 30 Nov 23:30
        revision("r2", 2, utc(30, 23, 30, month=11)),  # Prague: 1 Dec 00:30
        revision("r3", 3, utc(2, 8)),
        revision("r4", 4, utc(2, 9)),
    ]
    prague = TrashRevisionsAction(daily_for=2, timezone="Europe/Prague")
    assert keep_revisions(prague, revisions, NOW) == {"r4", "r2"}
    assert keep_revisions(TrashRevisionsAction(daily_for=2), revisions, NOW) == {"r4"}


def test_weekly_periods_start_on_monday_in_the_rule_time_zone() -> None:
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)  # Wednesday
    revisions = [
        revision("sat", 1, datetime(2026, 12, 5, 10, 0, tzinfo=UTC)),
        revision("sun", 2, datetime(2026, 12, 6, 23, 30, tzinfo=UTC)),  # Prague: Mon 7 Dec
        revision("head", 3, datetime(2026, 12, 9, 8, 0, tzinfo=UTC)),
    ]
    prague = TrashRevisionsAction(weekly_for=2, timezone="Europe/Prague")
    # Prague weeks: 7-13 Dec keeps head (newest); 30 Nov-6 Dec keeps sat.
    assert keep_revisions(prague, revisions, now) == {"head", "sat"}
    # UTC weeks: 7-13 Dec keeps head; 30 Nov-6 Dec keeps sun (newer than sat).
    assert keep_revisions(TrashRevisionsAction(weekly_for=2), revisions, now) == {"head", "sun"}


def test_monthly_periods_and_counts() -> None:
    revisions = [
        revision("oct", 1, datetime(2026, 10, 31, 23, 30, tzinfo=UTC)),  # Prague: 1 Nov
        revision("nov", 2, datetime(2026, 11, 2, 10, 0, tzinfo=UTC)),
        revision("dec", 3, datetime(2026, 12, 1, 10, 0, tzinfo=UTC)),
    ]
    prague = TrashRevisionsAction(monthly_for=2, timezone="Europe/Prague")
    assert keep_revisions(prague, revisions, NOW) == {"dec", "nov"}
    three = TrashRevisionsAction(monthly_for=3, timezone="Europe/Prague")
    # October has no revision in Prague time; November keeps its newest only.
    assert keep_revisions(three, revisions, NOW) == {"dec", "nov"}
    assert keep_revisions(TrashRevisionsAction(monthly_for=3), revisions, NOW) == {
        "dec",
        "nov",
        "oct",
    }


def test_keep_last_and_keep_all_younger_than() -> None:
    revisions = [revision(f"r{n}", n, NOW - timedelta(hours=30 - n)) for n in range(1, 8)]
    assert keep_revisions(TrashRevisionsAction(keep_last=3), revisions, NOW) == {"r7", "r6", "r5"}
    # Younger than 25 hours: created 30 - n hours ago with 30 - n < 25, so n > 5.
    younger = TrashRevisionsAction(keep_last=1, keep_all_younger_than="25h")
    assert keep_revisions(younger, revisions, NOW) == {"r7", "r6"}


# ---------------------------------------------------------------------- planner


def spec(
    rule_id: str,
    conditions: dict[str, Any],
    action: dict[str, Any],
    *,
    level: str = "user",
    mode: str | None = None,
    owner: str | None = ALICE,
    state: str = "active",
    position: int = 0,
) -> RuleSpec:
    data = rule_input(conditions, action, level=level, mode=mode)
    return RuleSpec(
        rule_id=rule_id,
        level=data.level,
        owner_email=owner if level == "user" else None,
        mode=data.mode,
        state=state,  # type: ignore[arg-type]
        position=position,
        conditions=data.conditions,
        action=data.action,
    )


def instance(rule_id: str, mode: str, conditions: dict, action: dict, **extra: Any) -> RuleSpec:
    return spec(rule_id, conditions, action, level="instance", mode=mode, owner=None, **extra)


TRASH = {"type": "trash_documents"}
KEEP = {"type": "keep"}
IMAGES = leaf("kind", "eq", "image")
THESIS = leaf("label.project", "eq", "thesis")
OLD = {"all": [IMAGES, leaf("access_age", "older_than", "30d")]}


def document(**overrides: Any) -> Candidate:
    revisions = tuple(revision(f"art_{n}", n, NOW - timedelta(days=100 - n)) for n in range(1, 6))
    held = overrides.pop("held_until", None)
    return Candidate(
        facts=facts(head_id="art_5", revision_number=5, revision_count=5, **overrides),
        revisions=revisions,
        held_until=held,
    )


def plan(candidate: Candidate, rules: list[RuleSpec], **extra: Any) -> Any:
    return plan_candidate(
        candidate,
        RuleSet.build(rules),
        NOW,
        effective=extra.pop("effective", lambda rule: rule.state == "active"),
    )


def removed(result: Any) -> list[tuple[str, str]]:
    return [(item.rule_id, item.target_id) for item in result.items]


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        # A default rule decides when the person has no matching rule.
        ([instance("D", "default", OLD, TRASH)], [("D", "art_5")]),
        # A person's keep exempts from a default rule ...
        (
            [instance("D", "default", OLD, TRASH), spec("U", THESIS, KEEP)],
            [],
        ),
        # ... but never from an enforced one.
        (
            [instance("E", "enforced", OLD, TRASH), spec("U", THESIS, KEEP)],
            [("E", "art_5")],
        ),
        # An enforced keep holds against every rule.
        (
            [instance("E", "enforced", THESIS, KEEP), spec("U", IMAGES, TRASH)],
            [],
        ),
        # The first matching person's rule decides.
        (
            [spec("U1", THESIS, KEEP, position=0), spec("U2", IMAGES, TRASH, position=1)],
            [],
        ),
        (
            [spec("U1", THESIS, KEEP, position=1), spec("U2", IMAGES, TRASH, position=0)],
            [("U2", "art_5")],
        ),
        # A person's rule never covers someone else's content.
        ([spec("U", IMAGES, TRASH, owner=BOB)], []),
        # A rule in monitor does not act.
        ([spec("U", IMAGES, TRASH, state="monitor")], []),
    ],
)
def test_precedence(rules: list[RuleSpec], expected: list[tuple[str, str]]) -> None:
    assert removed(plan(document(), rules)) == expected


def test_a_monitored_rule_is_planned_as_if_active() -> None:
    rules = [instance("D", "default", OLD, TRASH), spec("M", IMAGES, KEEP, state="monitor")]
    assert removed(plan(document(), rules)) == [("D", "art_5")]
    hypothetical = plan(
        document(), rules, effective=lambda rule: rule.state == "active" or rule.rule_id == "M"
    )
    assert hypothetical.applied == ["M"]
    assert removed(hypothetical) == []


def test_revision_thinning_keeps_the_intersection_of_keep_sets() -> None:
    enforced = instance("E", "enforced", IMAGES, {"type": "trash_revisions", "keep_last": 3})
    lenient = spec("U", IMAGES, {"type": "trash_revisions", "keep_last": 4})
    strict = spec("U", IMAGES, {"type": "trash_revisions", "keep_last": 2})
    assert removed(plan(document(), [enforced, lenient])) == [("E", "art_2"), ("E", "art_1")]
    assert removed(plan(document(), [enforced, strict])) == [
        ("U", "art_3"),
        ("E", "art_2"),
        ("E", "art_1"),
    ]
    # A person's keep leaves only the enforced keep set.
    assert removed(plan(document(), [enforced, spec("K", IMAGES, KEEP)])) == [
        ("E", "art_2"),
        ("E", "art_1"),
    ]


def test_holds_and_regex_timeouts_protect_content() -> None:
    trash = [spec("U", IMAGES, TRASH)]
    # Age protects nothing on its own: a rule that selects new content removes it.
    assert removed(plan(document(modified_at=NOW - timedelta(minutes=5)), trash)) == [
        ("U", "art_5")
    ]
    held = plan(document(held_until=NOW + timedelta(days=1)), trash)
    assert (removed(held), [item.target_id for item in held.held]) == ([], ["art_5"])
    assert removed(plan(document(held_until=NOW - timedelta(seconds=1)), trash)) == [("U", "art_5")]
    slow_keep = spec("K", leaf("title", "regex", "(x+x+)+y"), KEEP, position=0)
    timed_out = plan(document(title="x" * 1000), [slow_keep, spec("U", IMAGES, TRASH, position=1)])
    assert (removed(timed_out), timed_out.timed_out) == ([], "K")
    # Thinning skips held revisions and the head, whatever their age.
    young = Candidate(
        facts=facts(head_id="r3"),
        revisions=(
            revision("r1", 1, NOW - timedelta(days=30), held_until=NOW + timedelta(days=2)),
            revision("r2", 2, NOW - timedelta(days=3)),
            revision("r3", 3, NOW - timedelta(days=2)),
        ),
    )
    thinned = plan(young, [spec("U", IMAGES, {"type": "trash_revisions"})])
    assert (removed(thinned), [item.target_id for item in thinned.held]) == (
        [("U", "r2")],
        ["r1"],
    )


def test_uploads_expire_only_through_expire_temporary() -> None:
    upload = Candidate(
        facts=facts(status="temporary", created_at=NOW - timedelta(hours=7), revision_count=1),
        upload=True,
    )
    expire = instance(
        "X",
        "enforced",
        leaf("purpose", "eq", "artifact_write"),
        {
            "type": "expire_temporary",
            "older_than": "6h",
        },
    )
    assert removed(plan(upload, [expire, spec("U", IMAGES, TRASH)])) == [("X", "art_1")]
    held = plan(replace(upload, held_until=NOW + timedelta(hours=1)), [expire])
    assert (removed(held), [item.target_id for item in held.held]) == ([], ["art_1"])
    later = instance("X", "enforced", IMAGES, {"type": "expire_temporary", "older_than": "8h"})
    assert removed(plan(upload, [later])) == []
    # Documents never expire.
    assert removed(plan(document(), [expire])) == []


def test_protected_content_is_never_selected() -> None:
    """Head, held and non-trashable revisions never appear in a removal set."""
    rng = random.Random(20261205)
    actions = [
        TRASH,
        KEEP,
        {"type": "trash_revisions", "keep_last": 1},
        {"type": "trash_revisions", "keep_last": 2, "daily_for": 3, "timezone": "UTC"},
    ]
    for _ in range(400):
        count = rng.randint(1, 8)
        revisions = tuple(
            revision(
                f"r{n}",
                n,
                NOW - timedelta(days=rng.randint(0, 60)),
                held_until=NOW + timedelta(days=1) if rng.random() < 0.2 else None,
                trashable=rng.random() > 0.1,
            )
            for n in range(1, count + 1)
        )
        head = revisions[-1]
        held_until = NOW + timedelta(days=1) if rng.random() < 0.2 else None
        candidate = Candidate(
            facts=facts(
                head_id=head.revision_id,
                modified_at=head.created_at,
                kind=rng.choice(["image", "file"]),
            ),
            revisions=revisions,
            held_until=held_until,
        )
        rules = [
            spec(
                f"R{n}",
                rng.choice([IMAGES, THESIS, leaf("kind", "eq", "file")]),
                rng.choice(actions),
                level=level,
                mode=None if level == "user" else rng.choice(["enforced", "default"]),
                owner=ALICE if level == "user" else None,
                position=n,
            )
            for n, level in enumerate(rng.choice(["user", "instance"]) for _ in range(3))
        ]
        result = plan(candidate, rules)
        by_id = {item.revision_id: item for item in revisions}
        for item in result.items:
            if item.action == "trash_documents":
                assert held_until is None
                continue
            assert item.target_id != head.revision_id
            chosen = by_id[item.target_id]
            assert chosen.held_until is None and chosen.trashable


def test_a_leaf_without_value_has_a_stable_shape() -> None:
    assert ConditionLeaf(field="label.keep", op="exists").model_dump(exclude_defaults=True) == {
        "field": "label.keep",
        "op": "exists",
    }
