"""Lifecycle (ILM) rules for stored content: typed rules, exact evaluation, the planner.

A rule is a condition tree plus one action. A person's rule (level ``user``)
matches only that person's content; an instance rule (admin) matches everyone's
and is ``enforced`` (always applies) or ``default`` (applies when none of the
person's rules matches). This module is pure: no I/O. The rule service
(:mod:`cognis.core.content_lifecycle_rule_service`) loads candidate facts with the
SQL superset from :mod:`cognis.core.content_lifecycle_facts`, plans here and acts
only through :class:`cognis.core.content_lifecycle.ContentLifecycleService`.

Precedence (decision Q1) for each candidate: every matching enforced instance
rule applies and a person cannot exempt from it (an enforced ``keep`` exempts from
everything, like a legal hold); then the person's rules in their order, where the
first match decides; if none matches, the first matching default instance rule
decides. For revision thinning the kept set is the intersection of the deciding
rule's and every applicable enforced rule's keep sets.

Safety: the planner never selects a head revision or held content (a restored
rule deletion); in-use content is left
to the lifecycle service, which refuses it. A regex that times out leaves the
candidate undecided: nothing happens to it in that pass, so a slow ``keep`` rule
can never let another rule act.
"""

from __future__ import annotations

import fnmatch
import functools
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import regex  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cognis.core.content_labels import LABEL_KEY_PATTERN

RuleLevel = Literal["user", "instance"]
RuleMode = Literal["enforced", "default"]
RuleState = Literal["disabled", "monitor", "active"]
ActionType = Literal["trash_revisions", "trash_documents", "expire_temporary", "keep"]
RemovalAction = Literal["trash_revisions", "trash_documents", "expire_temporary"]

MAX_DEPTH = 4
MAX_LEAVES = 32
MAX_PATTERN_LENGTH = 256
MAX_VALUE_LENGTH = 256
MAX_LIST_VALUES = 100
REGEX_INPUT_LIMIT = 1024
REGEX_TIMEOUT_SECONDS = 0.01
MIN_UPLOAD_AGE = timedelta(hours=1)
MAX_DURATION = timedelta(days=36_500)
# Instance rules that trash whole documents spend this long in monitor first (Q17).
INSTANCE_MONITOR_PERIOD = timedelta(days=7)

_LABEL_KEY = re.compile(LABEL_KEY_PATTERN)
_DURATION = re.compile(r"^([1-9][0-9]{0,5})([mhdw])$")
_DURATION_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
_GLOB_SPECIALS = frozenset("*?[")

FieldType = Literal["enum", "mime", "text", "ref", "owner", "label", "number", "age", "flag"]
FIELDS: Mapping[str, FieldType] = {
    "content_kind": "enum",
    "purpose": "enum",
    "kind": "enum",
    "format": "enum",
    "presentation": "enum",
    "status": "enum",
    "mime_type": "mime",
    "filename": "text",
    "title": "text",
    "project_id": "ref",
    "conversation_id": "ref",
    "owner_agent_id": "ref",
    "author_agent_id": "ref",
    "author_email": "ref",
    "origin": "ref",
    "owner_email": "owner",
    "size_bytes": "number",
    "total_bytes": "number",
    "stored_bytes": "number",
    "revision_count": "number",
    "revision_number": "number",
    "created_age": "age",
    "modified_age": "age",
    "access_age": "age",
    "is_shared": "flag",
    "has_public_link": "flag",
    "is_favorite": "flag",
    "in_project": "flag",
    "chat_attachment": "flag",
}
OPERATORS: Mapping[FieldType, frozenset[str]] = {
    "enum": frozenset({"eq", "ne", "in", "not_in"}),
    "mime": frozenset({"eq", "in", "glob"}),
    "text": frozenset({"eq", "in", "glob", "regex"}),
    "ref": frozenset({"eq", "in", "not_in", "exists"}),
    "owner": frozenset({"eq", "in", "glob", "regex"}),
    "label": frozenset({"exists", "missing", "eq", "in", "glob", "regex"}),
    "number": frozenset({"lt", "le", "gt", "ge", "between"}),
    "age": frozenset({"older_than", "newer_than"}),
    "flag": frozenset({"eq"}),
}
_CASE_FOLDING_TYPES = frozenset({"mime", "text", "owner", "label"})
_AGE_COLUMNS = {
    "created_age": "created_at",
    "modified_age": "modified_at",
    "access_age": "accessed_at",
}

LeafOperator = Literal[
    "eq",
    "ne",
    "in",
    "not_in",
    "exists",
    "missing",
    "glob",
    "regex",
    "lt",
    "le",
    "gt",
    "ge",
    "between",
    "older_than",
    "newer_than",
]


def parse_duration(value: str) -> timedelta:
    """``90d``, ``6h``, ``30m`` or ``2w`` as a timedelta; raises ValueError otherwise."""
    found = _DURATION.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        raise ValueError(
            f"Invalid duration {value!r}: use a whole number with m, h, d or w, e.g. 90d."
        )
    duration = timedelta(**{_DURATION_UNITS[found.group(2)]: int(found.group(1))})
    if duration > MAX_DURATION:
        raise ValueError(f"Duration {value!r} is longer than 100 years.")
    return duration


def field_type(name: str) -> FieldType | None:
    """The type of a condition field; ``label.<key>`` fields are labels."""
    if name.startswith("label."):
        return "label" if _LABEL_KEY.fullmatch(name[6:]) else None
    return FIELDS.get(name)


@functools.lru_cache(maxsize=512)
def compiled_pattern(pattern: str, case_insensitive: bool) -> Any:
    """A regex leaf's pattern, compiled once (validated when the rule is saved)."""
    return regex.compile(pattern, regex.IGNORECASE if case_insensitive else 0)


class ConditionLeaf(BaseModel):
    """One comparison of a content field; see ``FIELDS`` and ``OPERATORS``."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, max_length=80)
    op: LeafOperator
    value: bool | int | str | list[int] | list[str] | None = None
    case_insensitive: bool = False

    @model_validator(mode="after")
    def _check(self) -> ConditionLeaf:
        kind = field_type(self.field)
        if kind is None:
            raise ValueError(f"Unknown condition field {self.field!r}.")
        if self.op not in OPERATORS[kind]:
            allowed = ", ".join(sorted(OPERATORS[kind]))
            raise ValueError(f"Field {self.field!r} supports: {allowed}.")
        if self.case_insensitive and kind not in _CASE_FOLDING_TYPES:
            raise ValueError(f"Field {self.field!r} has no case-insensitive comparison.")
        value = self.value
        if self.op in ("exists", "missing"):
            if value is not None:
                raise ValueError(f"Operator {self.op!r} takes no value.")
        elif kind == "flag":
            if not isinstance(value, bool):
                raise ValueError(f"Field {self.field!r} compares with true or false.")
        elif self.op in ("in", "not_in"):
            texts = (
                [item for item in value if isinstance(item, str)] if isinstance(value, list) else []
            )
            if (
                not isinstance(value, list)
                or not 1 <= len(value) <= MAX_LIST_VALUES
                or len(texts) != len(value)
            ):
                raise ValueError(f"Operator {self.op!r} takes 1 to {MAX_LIST_VALUES} text values.")
            if any(len(item) > MAX_VALUE_LENGTH for item in texts):
                raise ValueError(f"Values are at most {MAX_VALUE_LENGTH} characters.")
        elif self.op in ("older_than", "newer_than"):
            if not isinstance(value, str):
                raise ValueError(f"Operator {self.op!r} takes a duration such as 90d.")
            parse_duration(value)
        elif self.op == "between":
            if (
                not isinstance(value, list)
                or len(value) != 2
                or not all(isinstance(item, int) and not isinstance(item, bool) for item in value)
                or not 0 <= int(value[0]) <= int(value[1])
            ):
                raise ValueError("Operator 'between' takes [low, high] with 0 <= low <= high.")
        elif kind == "number":
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"Operator {self.op!r} takes a whole number of at least 0.")
        else:
            if not isinstance(value, str) or not value:
                raise ValueError(f"Operator {self.op!r} takes a text value.")
            limit = MAX_PATTERN_LENGTH if self.op in ("glob", "regex") else MAX_VALUE_LENGTH
            if len(value) > limit:
                raise ValueError(f"Values of {self.op!r} are at most {limit} characters.")
            if self.op == "regex":
                try:
                    compiled_pattern(value, self.case_insensitive)
                except regex.error as exc:
                    raise ValueError(
                        f"Invalid regular expression at position {exc.pos}: {exc.msg}."
                    ) from exc
        return self


class ConditionAll(BaseModel):
    """Every condition holds."""

    model_config = ConfigDict(extra="forbid")

    all: list[Condition] = Field(min_length=1, max_length=MAX_LEAVES)


class ConditionAny(BaseModel):
    """At least one condition holds."""

    model_config = ConfigDict(extra="forbid")

    any: list[Condition] = Field(min_length=1, max_length=MAX_LEAVES)


class ConditionNot(BaseModel):
    """The condition does not hold."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)

    not_: Condition = Field(alias="not")


Condition = ConditionAll | ConditionAny | ConditionNot | ConditionLeaf
for _model in (ConditionAll, ConditionAny, ConditionNot):
    _model.model_rebuild()


def iter_leaves(condition: Condition) -> Iterator[ConditionLeaf]:
    """Every leaf of a condition tree."""
    if isinstance(condition, ConditionLeaf):
        yield condition
    elif isinstance(condition, ConditionNot):
        yield from iter_leaves(condition.not_)
    else:
        for child in condition.all if isinstance(condition, ConditionAll) else condition.any:
            yield from iter_leaves(child)


def tree_depth(condition: Condition) -> int:
    """Groups (all, any, not) on the longest path from the root to a leaf."""
    if isinstance(condition, ConditionLeaf):
        return 0
    if isinstance(condition, ConditionNot):
        return 1 + tree_depth(condition.not_)
    children = condition.all if isinstance(condition, ConditionAll) else condition.any
    return 1 + max(tree_depth(child) for child in children)


def _top_level(condition: Condition) -> list[Condition]:
    return list(condition.all) if isinstance(condition, ConditionAll) else [condition]


def targets_chat_attachments(condition: Condition) -> bool:
    """Whether the tree requires ``chat_attachment`` to be true at its top level.

    Only such a rule may remove files attached to chats (decision Q14); for every
    other rule a chat attachment stays in use while its chat exists.
    """
    return any(
        isinstance(item, ConditionLeaf)
        and item.field == "chat_attachment"
        and item.op == "eq"
        and item.value is True
        for item in _top_level(condition)
    )


class TrashRevisionsAction(BaseModel):
    """Trash non-head revisions outside the keep set; the head always stays.

    The keep set is the newest ``keep_last`` revisions, every revision younger
    than ``keep_all_younger_than``, and the newest revision of each of the last
    ``daily_for`` days, ``weekly_for`` ISO weeks and ``monthly_for`` months,
    counted back from now in ``timezone`` (decision Q7: a person's rule with
    periods names the owner's zone, which the client takes from the person's
    settings; instance rules count in UTC and leave it unset).
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["trash_revisions"] = "trash_revisions"
    keep_last: int = Field(default=1, ge=1, le=10_000)
    keep_all_younger_than: str | None = None
    daily_for: int = Field(default=0, ge=0, le=3_660)
    weekly_for: int = Field(default=0, ge=0, le=520)
    monthly_for: int = Field(default=0, ge=0, le=1_200)
    timezone: str | None = Field(default=None, max_length=64)

    @field_validator("keep_all_younger_than")
    @classmethod
    def _duration(cls, value: str | None) -> str | None:
        if value is not None:
            parse_duration(value)
        return value

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(f"Unknown time zone {value!r}.") from exc
        return value

    @property
    def counts_periods(self) -> bool:
        """Whether calendar periods (and so a time zone) take part."""
        return bool(self.daily_for or self.weekly_for or self.monthly_for)


class TrashDocumentsAction(BaseModel):
    """Trash whole documents (every revision)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["trash_documents"] = "trash_documents"


class ExpireTemporaryAction(BaseModel):
    """End temporary uploads never attached to a sent message once ``older_than``."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["expire_temporary"] = "expire_temporary"
    older_than: str

    @field_validator("older_than")
    @classmethod
    def _minimum(cls, value: str) -> str:
        if parse_duration(value) < MIN_UPLOAD_AGE:
            raise ValueError("Uploads expire after at least 1 hour (1h).")
        return value


class KeepAction(BaseModel):
    """Keep matching content: exempts from default rules (and, enforced, from all)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["keep"] = "keep"


RuleAction = Annotated[
    TrashRevisionsAction | TrashDocumentsAction | ExpireTemporaryAction | KeepAction,
    Field(discriminator="type"),
]


def validate_rule_shape(
    level: RuleLevel, mode: RuleMode | None, conditions: Condition, action: Any
) -> None:
    """Checks that span fields; raises ValueError with a message for the caller."""
    leaves = list(iter_leaves(conditions))
    if len(leaves) > MAX_LEAVES:
        raise ValueError(f"A rule has at most {MAX_LEAVES} conditions.")
    if tree_depth(conditions) > MAX_DEPTH:
        raise ValueError(f"Condition groups nest at most {MAX_DEPTH} levels deep.")
    if level == "user":
        if mode is not None:
            raise ValueError("Only instance rules have a mode.")
        if any(leaf.field == "owner_email" for leaf in leaves):
            raise ValueError("owner_email is available in instance rules only.")
        if (
            isinstance(action, TrashRevisionsAction)
            and action.counts_periods
            and action.timezone is None
        ):
            raise ValueError("A person's rule counts days, weeks and months in their timezone.")
    else:
        if mode is None:
            raise ValueError("Instance rules are enforced or default.")
        if isinstance(action, TrashRevisionsAction) and action.timezone not in (None, "UTC"):
            raise ValueError("Instance rules count periods in UTC.")
    if targets_chat_attachments(conditions):
        if not isinstance(action, TrashDocumentsAction):
            raise ValueError("A rule for chat attachments trashes documents.")
        if not any(
            isinstance(item, ConditionLeaf)
            and item.field == "access_age"
            and item.op == "older_than"
            for item in _top_level(conditions)
        ):
            raise ValueError(
                "A rule for chat attachments also needs access_age older_than at its top level."
            )


class LifecycleRuleInput(BaseModel):
    """A rule as a person or admin writes it."""

    model_config = ConfigDict(extra="forbid")

    level: RuleLevel = "user"
    name: str = Field(min_length=1, max_length=120)
    mode: RuleMode | None = None
    state: RuleState = "monitor"
    conditions: Condition
    action: RuleAction

    @model_validator(mode="after")
    def _shape(self) -> LifecycleRuleInput:
        validate_rule_shape(self.level, self.mode, self.conditions, self.action)
        return self


def condition_json(condition: Condition) -> dict[str, Any]:
    """The stored and transported JSON form of a condition tree."""
    return condition.model_dump(mode="json", by_alias=True, exclude_defaults=True)


# ---------------------------------------------------------------------- facts


@dataclass(frozen=True, slots=True)
class ContentFacts:
    """What conditions see of one document (its head) or one temporary upload.

    Values come from the same SQL expressions the superset filter uses, so the
    exact evaluation and the SQL narrowing read identical inputs.
    """

    content_kind: str
    lineage_id: str
    head_id: str
    owner_email: str | None
    purpose: str | None = None
    kind: str | None = None
    format: str | None = None
    presentation: str | None = None
    status: str | None = None
    mime_type: str | None = None
    filename: str | None = None
    title: str | None = None
    project_id: str | None = None
    conversation_id: str | None = None
    owner_agent_id: str | None = None
    author_agent_id: str | None = None
    author_email: str | None = None
    origin: str | None = None
    size_bytes: int | None = None
    total_bytes: int | None = None
    stored_bytes: int | None = None
    revision_count: int | None = None
    revision_number: int | None = None
    created_at: datetime | None = None
    modified_at: datetime | None = None
    accessed_at: datetime | None = None
    is_shared: bool = False
    has_public_link: bool = False
    is_favorite: bool = False
    in_project: bool = False
    chat_attachment: bool = False
    labels: Mapping[str, str] = field(default_factory=dict)


class RegexTimeout(Exception):
    """A regex leaf did not finish within its time budget."""


def _text_matches(leaf: ConditionLeaf, value: str | None) -> bool:
    if value is None:
        return leaf.op in ("ne", "not_in")
    fold = leaf.case_insensitive
    subject = value.lower() if fold else value
    if leaf.op in ("eq", "ne"):
        expected = str(leaf.value)
        equal = subject == (expected.lower() if fold else expected)
        return equal if leaf.op == "eq" else not equal
    if leaf.op in ("in", "not_in"):
        options = {item.lower() if fold else item for item in leaf.value}  # type: ignore[union-attr]
        return (subject in options) == (leaf.op == "in")
    if leaf.op == "exists":
        return True
    if leaf.op == "glob":
        pattern = str(leaf.value)
        return fnmatch.fnmatchcase(subject, pattern.lower() if fold else pattern)
    if leaf.op == "regex":
        try:
            found = compiled_pattern(str(leaf.value), fold).search(
                value[:REGEX_INPUT_LIMIT], timeout=REGEX_TIMEOUT_SECONDS, concurrent=True
            )
        except TimeoutError as exc:
            raise RegexTimeout(leaf.field) from exc
        return found is not None
    raise AssertionError(f"unhandled text operator {leaf.op}")


def _leaf_matches(leaf: ConditionLeaf, facts: ContentFacts, now: datetime) -> bool:
    kind = field_type(leaf.field)
    if kind == "label":
        key = leaf.field[6:]
        if leaf.op == "exists":
            return key in facts.labels
        if leaf.op == "missing":
            return key not in facts.labels
        label = facts.labels.get(key)
        return label is not None and _text_matches(leaf, label)
    if kind == "flag":
        return bool(getattr(facts, leaf.field)) is leaf.value
    if kind == "age":
        stamp: datetime | None = getattr(facts, _AGE_COLUMNS[leaf.field])
        if stamp is None:
            return False
        cutoff = now - parse_duration(str(leaf.value))
        return stamp <= cutoff if leaf.op == "older_than" else stamp > cutoff
    if kind == "number":
        number: int | None = getattr(facts, leaf.field)
        if number is None:
            return False
        if leaf.op == "between":
            low, high = leaf.value  # type: ignore[misc]
            return int(low) <= number <= int(high)
        limit = int(leaf.value)  # type: ignore[arg-type]
        return {
            "lt": number < limit,
            "le": number <= limit,
            "gt": number > limit,
            "ge": number >= limit,
        }[leaf.op]
    return _text_matches(leaf, getattr(facts, leaf.field))


def evaluate(condition: Condition, facts: ContentFacts, now: datetime) -> bool:
    """The exact result of a condition tree; raises :class:`RegexTimeout`."""
    if isinstance(condition, ConditionLeaf):
        return _leaf_matches(condition, facts, now)
    if isinstance(condition, ConditionNot):
        return not evaluate(condition.not_, facts, now)
    if isinstance(condition, ConditionAll):
        return all(evaluate(child, facts, now) for child in condition.all)
    return any(evaluate(child, facts, now) for child in condition.any)


def owner_verdict(condition: Condition, owner_email: str) -> bool | None:
    """Three-valued result knowing only the owner: False when the rule can never
    match this person's content, None when other fields decide."""
    if isinstance(condition, ConditionLeaf):
        if condition.field != "owner_email":
            return None
        try:
            return _text_matches(condition, owner_email)
        except RegexTimeout:
            return None
    if isinstance(condition, ConditionNot):
        inner = owner_verdict(condition.not_, owner_email)
        return None if inner is None else not inner
    children = condition.all if isinstance(condition, ConditionAll) else condition.any
    verdicts = [owner_verdict(child, owner_email) for child in children]
    if isinstance(condition, ConditionAll):
        if False in verdicts:
            return False
        return True if all(item is True for item in verdicts) else None
    if True in verdicts:
        return True
    return False if all(item is False for item in verdicts) else None


# ---------------------------------------------------------------------- keep sets


@dataclass(frozen=True, slots=True)
class RevisionFacts:
    """One live revision of a document, as revision thinning sees it."""

    revision_id: str
    revision: int
    created_at: datetime
    original_bytes: int
    stored_bytes: int | None = None
    held_until: datetime | None = None
    # Rows the lifecycle service may trash on their own (an artifact row that is
    # attached or saved and not system-owned; every live deliverable revision).
    trashable: bool = True


def _newest_first(revisions: Sequence[RevisionFacts]) -> list[RevisionFacts]:
    return sorted(
        revisions, key=lambda item: (item.revision, item.created_at, item.revision_id), reverse=True
    )


def _month_index(day: date) -> int:
    return day.year * 12 + day.month - 1


def keep_revisions(
    action: TrashRevisionsAction, revisions: Sequence[RevisionFacts], now: datetime
) -> set[str]:
    """The revisions a thinning action keeps; the newest revision always stays."""
    ordered = _newest_first(revisions)
    keep = {item.revision_id for item in ordered[: max(action.keep_last, 1)]}
    if action.keep_all_younger_than is not None:
        cutoff = now - parse_duration(action.keep_all_younger_than)
        keep |= {item.revision_id for item in ordered if item.created_at > cutoff}
    zone = ZoneInfo(action.timezone or "UTC")
    today = now.astimezone(zone).date()

    def week_of(day: date) -> date:
        return day - timedelta(days=day.weekday())

    periods: list[tuple[Callable[[date], Any], set[Any]]] = [
        (lambda day: day, {today - timedelta(days=index) for index in range(action.daily_for)}),
        (week_of, {week_of(today) - timedelta(weeks=index) for index in range(action.weekly_for)}),
        (_month_index, {_month_index(today) - index for index in range(action.monthly_for)}),
    ]
    for bucket_of, wanted in periods:
        if not wanted:
            continue
        seen: set[Any] = set()
        for item in ordered:
            bucket = bucket_of(item.created_at.astimezone(zone).date())
            if bucket in wanted and bucket not in seen:
                seen.add(bucket)
                keep.add(item.revision_id)
    return keep


# ---------------------------------------------------------------------- planner


@dataclass(frozen=True, slots=True)
class RuleSpec:
    """The planner's snapshot of one rule."""

    rule_id: str
    level: RuleLevel
    owner_email: str | None
    mode: RuleMode | None
    state: RuleState
    position: int
    conditions: Condition
    action: TrashRevisionsAction | TrashDocumentsAction | ExpireTemporaryAction | KeepAction
    revision: int = 1

    @property
    def action_type(self) -> ActionType:
        """The action's type name."""
        return self.action.type

    def covers(self, facts: ContentFacts) -> bool:
        """Instance rules cover everyone's content, a person's rule only theirs."""
        return self.level == "instance" or (
            self.owner_email is not None and self.owner_email == facts.owner_email
        )


_DOCUMENT_ACTIONS = frozenset({"trash_documents", "trash_revisions", "keep"})
_UPLOAD_ACTIONS = frozenset({"expire_temporary", "keep"})


def relevant(rule: RuleSpec, *, upload: bool) -> bool:
    """Whether a rule takes part in precedence for documents or for uploads."""
    return rule.action_type in (_UPLOAD_ACTIONS if upload else _DOCUMENT_ACTIONS)


@dataclass(frozen=True, slots=True)
class RuleSet:
    """Rules in evaluation order: enforced, each person's own, then default."""

    enforced: tuple[RuleSpec, ...]
    by_owner: Mapping[str, tuple[RuleSpec, ...]]
    default: tuple[RuleSpec, ...]

    @classmethod
    def build(cls, rules: Sequence[RuleSpec]) -> RuleSet:
        """Order rules by level, mode and position."""
        ordered = sorted(rules, key=lambda rule: (rule.position, rule.rule_id))
        by_owner: dict[str, list[RuleSpec]] = {}
        for rule in ordered:
            if rule.level == "user" and rule.owner_email:
                by_owner.setdefault(rule.owner_email, []).append(rule)
        return cls(
            enforced=tuple(
                rule for rule in ordered if rule.level == "instance" and rule.mode == "enforced"
            ),
            by_owner={owner: tuple(items) for owner, items in by_owner.items()},
            default=tuple(
                rule for rule in ordered if rule.level == "instance" and rule.mode == "default"
            ),
        )

    def all(self) -> list[RuleSpec]:
        """Every rule once."""
        return [
            *self.enforced,
            *(rule for rules in self.by_owner.values() for rule in rules),
            *self.default,
        ]


@dataclass(frozen=True, slots=True)
class Candidate:
    """A document with its live revisions, or a temporary upload."""

    facts: ContentFacts
    upload: bool = False
    revisions: tuple[RevisionFacts, ...] = ()
    # The latest hold of the rows a document Trash would move: every revision that
    # is not in Trash, drafts and rejected ones included.
    held_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class PlannedItem:
    """One removal the planner selected and the rule it is attributed to."""

    rule_id: str
    action: RemovalAction
    content_kind: str
    lineage_id: str
    target_id: str
    owner_email: str | None
    original_bytes: int
    stored_bytes: int | None
    revision: int | None = None


@dataclass(slots=True)
class CandidatePlan:
    """The decision for one candidate.

    ``applied`` are the rules that matched and apply (enforced ones and the deciding
    one). ``held`` items were selected but are on hold. ``timed_out`` names the rule
    whose regex timed out; the candidate is then left alone.
    """

    applied: list[str] = field(default_factory=list)
    items: list[PlannedItem] = field(default_factory=list)
    held: list[PlannedItem] = field(default_factory=list)
    timed_out: str | None = None


def _held(until: datetime | None, now: datetime) -> bool:
    return until is not None and until > now


def plan_candidate(
    candidate: Candidate,
    rules: RuleSet,
    now: datetime,
    *,
    effective: Callable[[RuleSpec], bool],
) -> CandidatePlan:
    """Apply precedence and the actions of the rules ``effective`` admits.

    The sweep admits active rules; a monitor run and a preview admit one more
    rule as if it were active.
    """
    facts = candidate.facts
    upload = candidate.upload
    plan = CandidatePlan()

    def matches(rule: RuleSpec) -> bool:
        if not (relevant(rule, upload=upload) and rule.covers(facts) and effective(rule)):
            return False
        try:
            return evaluate(rule.conditions, facts, now)
        except RegexTimeout:
            plan.timed_out = rule.rule_id
            raise

    try:
        enforced = [rule for rule in rules.enforced if matches(rule)]
        deciding = next(
            (rule for rule in rules.by_owner.get(facts.owner_email or "", ()) if matches(rule)),
            None,
        )
        if deciding is None:
            deciding = next((rule for rule in rules.default if matches(rule)), None)
    except RegexTimeout:
        return plan
    applying = [*enforced, *([deciding] if deciding is not None else [])]
    plan.applied = [rule.rule_id for rule in applying]
    if any(rule.action_type == "keep" for rule in enforced):
        return plan
    if upload:
        due = [
            rule
            for rule in applying
            if isinstance(rule.action, ExpireTemporaryAction)
            and facts.created_at is not None
            and facts.created_at <= now - parse_duration(rule.action.older_than)
        ]
        if due:
            upload_item = PlannedItem(
                rule_id=due[0].rule_id,
                action="expire_temporary",
                content_kind=facts.content_kind,
                lineage_id=facts.lineage_id,
                target_id=facts.head_id,
                owner_email=facts.owner_email,
                original_bytes=int(facts.size_bytes or 0),
                stored_bytes=facts.stored_bytes,
            )
            (plan.held if _held(candidate.held_until, now) else plan.items).append(upload_item)
        return plan
    whole = [rule for rule in applying if rule.action_type == "trash_documents"]
    if whole:
        item = PlannedItem(
            rule_id=whole[0].rule_id,
            action="trash_documents",
            content_kind=facts.content_kind,
            lineage_id=facts.lineage_id,
            target_id=facts.head_id,
            owner_email=facts.owner_email,
            original_bytes=int(facts.total_bytes or 0),
            stored_bytes=facts.stored_bytes,
        )
        (plan.held if _held(candidate.held_until, now) else plan.items).append(item)
        return plan
    thinning = [
        (rule, keep_revisions(rule.action, candidate.revisions, now))
        for rule in applying
        if isinstance(rule.action, TrashRevisionsAction)
    ]
    if not thinning:
        return plan
    for revision in _newest_first(candidate.revisions):
        if revision.revision_id == facts.head_id or not revision.trashable:
            continue
        rule = next((rule for rule, kept in thinning if revision.revision_id not in kept), None)
        if rule is None:
            continue
        item = PlannedItem(
            rule_id=rule.rule_id,
            action="trash_revisions",
            content_kind=facts.content_kind,
            lineage_id=facts.lineage_id,
            target_id=revision.revision_id,
            owner_email=facts.owner_email,
            original_bytes=revision.original_bytes,
            stored_bytes=revision.stored_bytes,
            revision=revision.revision,
        )
        (plan.held if _held(revision.held_until, now) else plan.items).append(item)
    return plan


def utc(value: datetime) -> datetime:
    """A stored timestamp as an aware UTC datetime (SQLite returns naive UTC)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
