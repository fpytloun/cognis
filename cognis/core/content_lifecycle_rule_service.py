"""Lifecycle rules: the rule store, previews, the run ledger and the periodic sweep.

:class:`ContentLifecycleRuleService` owns rule rows (create, update, delete and
order, each compare-and-set on ``revision``), previews and the run ledger, and
sweeps under the ``maintenance:content-lifecycle-rules`` lease. It is transport
neutral: HTTP routes and the agent tool adapt it and map
:class:`LifecycleRuleError` to their transport.

Every removal goes through :class:`cognis.core.content_lifecycle.ContentLifecycleService`
(``trash`` for documents and revisions, ``expire_uploads`` for temporary uploads)
with a guard that re-plans the candidate under the Trash locks. The service
refuses anything in use, held or no longer selected, and refuses everything
until the reference index and the chat attachments backfill are complete; each
refusal is recorded as the item's outcome, never forced. Monitor rules run the same planner and record what they would do.

A sweep reads candidates in keyset pages and never holds a database session while
it plans (in a worker thread, regex matching included) or while the lifecycle
service acts. Its reads are system reads and never count as document access.
Two replicas cannot sweep at once while the lease holds; if they do after a lease
loss, Trash refuses what the other already moved, so nothing is removed twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections import Counter as Tally
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import sqlalchemy as sa
from prometheus_client import Counter, Histogram
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.core.content_access import system_reads
from cognis.core.content_dependencies import ContentUse, TrashSet, content_uses
from cognis.core.content_lifecycle import (
    ContentInUseError,
    ContentLifecycleError,
    ContentLifecycleService,
    ContentUseItem,
    LifecycleActor,
)
from cognis.core.content_lifecycle_facts import (
    PAGE_SIZE,
    ContentKind,
    FactColumns,
    load_candidates,
    superset_clause,
    tracking_start,
)
from cognis.core.content_lifecycle_rules import (
    INSTANCE_MONITOR_PERIOD,
    Candidate,
    Condition,
    ContentFacts,
    ExpireTemporaryAction,
    LifecycleRuleInput,
    PlannedItem,
    RevisionFacts,
    RuleAction,
    RuleLevel,
    RuleMode,
    RuleSet,
    RuleSpec,
    RuleState,
    condition_json,
    iter_leaves,
    owner_verdict,
    parse_duration,
    plan_candidate,
    relevant,
    targets_chat_attachments,
    utc,
)
from cognis.core.content_references import chat_attachments_recorded, references_ready
from cognis.core.maintenance_lease import run_periodic_maintenance
from cognis.logging import get_logger
from cognis.store.content_liveness import DELIVERABLE_MIRROR_PURPOSE
from cognis.store.coordination import DatabaseLeaseStore
from cognis.store.models import (
    CONTENT_DELETED_STATUS,
    CONTENT_TRASHED_STATUS,
    ArtifactRecordRow,
    ContentLifecycleRuleRow,
    ContentLifecycleRunItemRow,
    ContentLifecycleRunRow,
    ContentReferenceRow,
    DeliverableRow,
)
from cognis.store.queries import get_setting_value

logger = get_logger(__name__)

ViewerKind = Literal["person", "agent"]
ListLevel = Literal["user", "instance", "applicable"]
PreviewScope = Literal["mine", "instance"]
ItemOutcome = Literal[
    "trashed", "would_trash", "blocked_in_use", "held", "not_ready", "changed", "failed"
]

LEASE_KEY = "maintenance:content-lifecycle-rules"
CHECK_INTERVAL_SECONDS = 300
RUN_RETENTION = timedelta(days=90)
# Stored outcome items per run besides trashed ones (those are bounded by the cap).
RUN_ITEM_LIMIT = 500
PREVIEW_SAMPLES = 50
MAX_RULES_PER_SCOPE = 50
# Uploads one expiry call locks and re-plans together.
UPLOAD_BATCH = 200
# A run still marked running after this long belongs to a sweep that never finished.
STALE_RUN = timedelta(hours=6)
_CLOSED = (CONTENT_TRASHED_STATUS, CONTENT_DELETED_STATUS)

ENABLED_KEY = "content.lifecycle_enabled"
SWEEP_MINUTES_KEY = "content.lifecycle_sweep_minutes"
MAX_TRASH_KEY = "content.lifecycle_max_trash_per_sweep"

LIFECYCLE_SWEEP_SECONDS = Histogram(
    "cognis_lifecycle_sweep_seconds",
    "Duration of one lifecycle rule sweep",
    labelnames=("outcome",),
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 300.0),
)
LIFECYCLE_RULE_MATCHES = Counter(
    "cognis_lifecycle_rule_matches_total",
    "Candidates a lifecycle rule matched and applied to",
    labelnames=("level", "mode", "state", "action"),
)
LIFECYCLE_RULE_TRASHED = Counter(
    "cognis_lifecycle_rule_trashed_total",
    "Documents, revisions and uploads a lifecycle rule removed",
    labelnames=("level", "mode", "action"),
)
LIFECYCLE_REGEX_TIMEOUTS = Counter(
    "cognis_lifecycle_regex_timeouts_total", "Regex conditions that timed out on a candidate"
)
LIFECYCLE_SWEEP_CAPPED = Counter(
    "cognis_lifecycle_sweep_capped_total", "Sweeps that stopped at the removal cap"
)

_CONDITION: TypeAdapter[Any] = TypeAdapter(Condition)
_ACTION: TypeAdapter[Any] = TypeAdapter(RuleAction)


class LifecycleRuleError(Exception):
    """A refused rule operation; ``status`` and ``code`` follow the HTTP contract."""

    def __init__(
        self, status: int, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True, slots=True)
class RuleViewer:
    """Who asks: a person, or an agent acting for ``email``.

    ``is_admin`` is the person's current instance role, resolved by the caller from
    the authenticated person (never from request or tool arguments). An agent works
    with instance rules only for an admin, and under the agent gates: it never
    creates an active rule and activates one only after a sweep monitored it.
    """

    email: str
    is_admin: bool = False
    kind: ViewerKind = "person"


@dataclass(frozen=True, slots=True)
class LifecycleSettings:
    """The instance switches a sweep reads."""

    enabled: bool
    sweep_minutes: int
    max_trash_per_sweep: int


class LifecycleRunView(BaseModel):
    """One rule's result in one sweep."""

    run_id: str
    sweep_id: str
    rule_id: str
    rule_revision: int
    state: Literal["monitor", "active"]
    action: str
    # running until the sweep finishes; interrupted when it never did.
    outcome: Literal["running", "completed", "capped", "not_ready", "interrupted"]
    started_at: datetime
    finished_at: datetime | None
    matched: int
    planned: int
    trashed: int
    would_trash: int
    bytes: int
    stored_bytes: int
    skipped_in_use: int
    skipped_held: int
    skipped_not_ready: int
    skipped_changed: int
    failed: int
    capped: int
    regex_timeouts: int
    items_truncated: int
    duration_ms: int


class UseCount(BaseModel):
    """Uses of one kind that kept an item; another person's documents are only counted.

    Rules treat every use as blocking, plain links (``url_link``) included.
    """

    user_kind: str
    ref_kind: str
    count: int


class LifecycleRunItemView(BaseModel):
    """One planned removal of a run and how it ended."""

    item_id: str
    run_id: str
    content_kind: ContentKind
    lineage_id: str
    target_id: str
    owner_email: str | None
    action: str
    outcome: ItemOutcome
    reason: str | None
    uses: list[UseCount]
    trash_id: str | None
    revision: int | None
    original_bytes: int
    created_at: datetime


class LifecycleRunPage(BaseModel):
    """Runs of a rule, newest first."""

    runs: list[LifecycleRunView]
    next_cursor: str | None


class LifecycleRunItemPage(BaseModel):
    """Outcome items of a run."""

    items: list[LifecycleRunItemView]
    next_cursor: str | None


class LifecycleRuleView(BaseModel):
    """A rule as its viewer may see it.

    ``editable`` is computed for the viewer. A person who is not an admin sees an
    instance rule read-only, without who wrote it or its runs; when its conditions
    name owners, they are withheld (``conditions_redacted``).
    """

    model_config = ConfigDict(populate_by_name=True)

    rule_id: str
    level: RuleLevel
    owner_email: str | None
    mode: RuleMode | None
    state: RuleState
    name: str
    position: int
    conditions: Condition | None
    conditions_redacted: bool = False
    action: RuleAction
    revision: int
    monitor_since: datetime | None
    # When an instance rule that trashes documents may become active (Q17).
    activation_allowed_at: datetime | None
    editable: bool
    created_by: str | None
    created_at: datetime
    updated_by: str | None
    updated_at: datetime
    last_run: LifecycleRunView | None = None
    # Removed by its runs since the first day of this month (UTC); null where runs
    # are not shown to the viewer.
    trashed_this_month: int | None = None


class LifecyclePreviewRequest(BaseModel):
    """A draft (``rule``), a saved rule (``rule_id``) or a draft of a saved rule (both)."""

    model_config = ConfigDict(extra="forbid")

    rule: LifecycleRuleInput | None = None
    rule_id: str | None = Field(default=None, max_length=64)
    scope: PreviewScope = "mine"

    @model_validator(mode="after")
    def _target(self) -> LifecyclePreviewRequest:
        if self.rule is None and self.rule_id is None:
            raise ValueError("Preview a rule draft, a saved rule_id, or both.")
        return self


class PreviewSample(BaseModel):
    """One planned removal and the decision for it; titles only of the viewer's content."""

    content_kind: ContentKind
    lineage_id: str
    target_id: str
    revision: int | None
    title: str | None
    owner_email: str | None
    action: str
    decision: Literal["would_trash", "in_use", "held"]
    original_bytes: int
    stored_bytes: int | None
    uses: list[UseCount]


class PreviewGroup(BaseModel):
    """Planned removals of one owner, kind and purpose (instance scope)."""

    owner_email: str | None
    content_kind: ContentKind
    purpose: str | None
    items: int
    would_trash: int
    original_bytes: int
    stored_bytes: int


class LifecycleRulePreview(BaseModel):
    """What a rule would do now if it were active; no writes.

    ``ready`` is false while the reference index or the chat attachments backfill is
    incomplete: in-use results are then provisional and a sweep would not act.
    """

    scope: PreviewScope
    rule_id: str | None
    computed_at: datetime
    ready: bool
    matched: int
    planned: int
    would_trash: int
    original_bytes: int
    stored_bytes: int
    skipped_in_use: int
    skipped_held: int
    regex_timeouts: int
    samples: list[PreviewSample]
    groups: list[PreviewGroup]


@dataclass(slots=True)
class SweepSummary:
    """What one sweep did, for logs and tests."""

    sweep_id: str | None = None
    skipped: str | None = None
    runs: int = 0
    trashed: int = 0
    capped: bool = False


# ---------------------------------------------------------------------- planning


@dataclass(slots=True)
class _Tally:
    matched: int = 0
    planned: int = 0
    trashed: int = 0
    would_trash: int = 0
    bytes: int = 0
    stored_bytes: int = 0
    in_use: int = 0
    held: int = 0
    not_ready: int = 0
    changed: int = 0
    failed: int = 0
    capped: int = 0
    timeouts: int = 0
    truncated: int = 0
    # Stored items other than removals, bounded by RUN_ITEM_LIMIT.
    kept_other: int = 0
    # The run the items belong to, the next item number, and items not saved yet
    # (a removal's item is written with the removal itself).
    run_id: str = ""
    next_index: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class _PagePlan:
    """The planner's result for one page: per rule what applied and what it selects."""

    facts: dict[tuple[str, str], ContentFacts] = field(default_factory=dict)
    revisions: dict[str, RevisionFacts] = field(default_factory=dict)
    matched: Tally[str] = field(default_factory=Tally)
    timeouts: Tally[str] = field(default_factory=Tally)
    items: list[PlannedItem] = field(default_factory=list)
    held: list[PlannedItem] = field(default_factory=list)


def _plan_page(
    candidates: Sequence[Candidate],
    rules: RuleSet,
    now: datetime,
    *,
    actual: bool,
    hypothetical: Sequence[str],
) -> _PagePlan:
    """Plan a page: the active rules (``actual``) and each hypothetical rule alone.

    A hypothetical rule is planned as if it were active, the other rules as they
    are; only what it is responsible for is kept. Pure and CPU-bound: the sweep
    runs it in a worker thread.
    """
    page = _PagePlan()
    by_id = {rule.rule_id: rule for rule in rules.all()}
    for candidate in candidates:
        facts = candidate.facts
        page.facts[(facts.content_kind, facts.lineage_id)] = facts
        page.revisions.update((item.revision_id, item) for item in candidate.revisions)
        timed_out: set[str] = set()
        if actual:
            plan = plan_candidate(
                candidate,
                rules,
                now,
                effective=lambda rule: rule.state == "active",
            )
            page.matched.update(plan.applied)
            page.items += plan.items
            page.held += plan.held
            if plan.timed_out:
                timed_out.add(plan.timed_out)
        for rule_id in hypothetical:
            rule = by_id[rule_id]
            if not (relevant(rule, upload=candidate.upload) and rule.covers(facts)):
                continue
            plan = plan_candidate(candidate, rules, now, effective=_active_or(rule_id))
            if rule_id in plan.applied:
                page.matched[rule_id] += 1
            page.items += [item for item in plan.items if item.rule_id == rule_id]
            page.held += [item for item in plan.held if item.rule_id == rule_id]
            if plan.timed_out:
                timed_out.add(plan.timed_out)
        page.timeouts.update(timed_out)
    return page


def _active_or(rule_id: str) -> Callable[[RuleSpec], bool]:
    """Active rules, and one more as if it were active."""

    def effective(rule: RuleSpec) -> bool:
        return rule.state == "active" or rule.rule_id == rule_id

    return effective


def _scope_clause(rule: RuleSpec, columns: FactColumns, now: datetime) -> Any:
    clause, _exact = superset_clause(rule.conditions, columns, now)
    if rule.level == "user":
        return sa.and_(columns["owner_email"] == rule.owner_email, clause)
    return clause


def _use_counts(uses: Iterable[ContentUse | ContentUseItem]) -> list[dict[str, Any]]:
    counted: Tally[tuple[str, str]] = Tally((use.user_kind, use.ref_kind) for use in uses)
    return [
        {"user_kind": user_kind, "ref_kind": ref_kind, "count": count}
        for (user_kind, ref_kind), count in sorted(counted.items())
    ]


def _item_key(item: PlannedItem) -> tuple[str, str, str]:
    return (item.action, item.content_kind, item.target_id)


async def _trash_sets(
    session: AsyncSession, items: Sequence[PlannedItem]
) -> dict[tuple[str, str, str], TrashSet]:
    """The rows each removal would move, as the lifecycle service plans them."""
    sets: dict[tuple[str, str, str], TrashSet] = {}
    documents: dict[str, set[str]] = {"artifact": set(), "deliverable": set()}
    for item in items:
        if item.action == "trash_documents":
            documents[item.content_kind].add(item.lineage_id)
    rows: dict[str, list[str]] = {}
    for kind, lineages in documents.items():
        if not lineages:
            continue
        model: Any = DeliverableRow if kind == "deliverable" else ArtifactRecordRow
        key = model.deliverable_id if kind == "deliverable" else model.artifact_id
        lineage = sa.func.coalesce(model.lineage_id, key)
        ordered = sorted(lineages)
        for start in range(0, len(ordered), 500):
            found = await session.execute(
                sa.select(lineage, key).where(
                    lineage.in_(ordered[start : start + 500]), model.status.not_in(_CLOSED)
                )
            )
            for lineage_id, ref in found.tuples():
                rows.setdefault(lineage_id, []).append(ref)
    deliverable_ids = sorted(
        {
            ref
            for item in items
            if item.content_kind == "deliverable"
            for ref in (
                rows.get(item.lineage_id, [])
                if item.action == "trash_documents"
                else [item.target_id]
            )
        }
    )
    mirrors: set[str] = set()
    for start in range(0, len(deliverable_ids), 500):
        mirrors |= set(
            await session.scalars(
                sa.select(ArtifactRecordRow.artifact_id).where(
                    ArtifactRecordRow.artifact_id.in_(deliverable_ids[start : start + 500]),
                    ArtifactRecordRow.purpose == DELIVERABLE_MIRROR_PURPOSE,
                    ArtifactRecordRow.status.not_in(_CLOSED),
                )
            )
        )
    for item in items:
        if item.action == "expire_temporary":
            target = TrashSet(
                artifact_ids=frozenset({item.target_id}),
                artifact_lineages=frozenset({item.lineage_id}),
            )
        elif item.action == "trash_revisions":
            ids = frozenset({item.target_id})
            target = (
                TrashSet(deliverable_ids=ids, artifact_ids=ids & mirrors)
                if item.content_kind == "deliverable"
                else TrashSet(artifact_ids=ids)
            )
        elif item.content_kind == "deliverable":
            ids = frozenset(rows.get(item.lineage_id, [item.target_id]))
            target = TrashSet(
                deliverable_ids=ids,
                artifact_ids=ids & mirrors,
                deliverable_lineages=frozenset({item.lineage_id}),
            )
        else:
            target = TrashSet(
                artifact_ids=frozenset(rows.get(item.lineage_id, [item.target_id])),
                artifact_lineages=frozenset({item.lineage_id}),
            )
        sets[_item_key(item)] = target
    return sets


async def assess_uses(
    session: AsyncSession, items: Sequence[PlannedItem], chat_rules: set[str]
) -> dict[tuple[str, str, str], list[ContentUse]]:
    """Uses of each planned removal, as a rule's Trash of it alone would see them.

    Every use keeps content from a rule, plain links included. Batched per page:
    one in-use check per kind of content and chat-attachment rule, then a
    single-item check only for removals another removal of the same batch
    references (uses from inside a batch do not count in a batched check).
    """
    sets = await _trash_sets(session, items)
    groups: dict[tuple[bool, str], list[PlannedItem]] = {}
    for item in items:
        # Chat attachments count as in use unless the rule targets them (Q14).
        chat = item.rule_id not in chat_rules
        groups.setdefault((chat, item.content_kind), []).append(item)
    found: dict[tuple[str, str, str], list[ContentUse]] = {}
    for (chat, kind), members in groups.items():
        union = TrashSet(
            artifact_ids=frozenset().union(*(sets[_item_key(m)].artifact_ids for m in members)),
            deliverable_ids=frozenset().union(
                *(sets[_item_key(m)].deliverable_ids for m in members)
            ),
            artifact_lineages=frozenset().union(
                *(sets[_item_key(m)].artifact_lineages for m in members)
            ),
            deliverable_lineages=frozenset().union(
                *(sets[_item_key(m)].deliverable_lineages for m in members)
            ),
        )
        owner_of: dict[str, tuple[str, str, str]] = {}
        for member in members:
            target = sets[_item_key(member)]
            for ref in (*target.ids, *target.lineages):
                owner_of[ref] = _item_key(member)
        for use in await content_uses(session, union, chat_attachments=chat, unfinished_turns=True):
            key = owner_of.get(use.target_id)
            if key is not None:
                found.setdefault(key, []).append(use)
        if kind != "deliverable" or not union.deliverable_ids:
            continue
        references = await session.execute(
            sa.select(
                ContentReferenceRow.source_id,
                ContentReferenceRow.target_id,
                ContentReferenceRow.target_lineage_id,
            ).where(
                ContentReferenceRow.source_id.in_(sorted(union.deliverable_ids)),
                sa.or_(
                    ContentReferenceRow.target_id.in_(sorted(union.ids)),
                    ContentReferenceRow.target_lineage_id.in_(sorted(union.lineages)),
                ),
            )
        )
        recheck: set[tuple[str, str, str]] = set()
        for source_id, target_id, lineage_id in references.tuples():
            for named in (target_id, lineage_id):
                referenced = owner_of.get(named) if named else None
                if (
                    referenced is not None
                    and referenced != owner_of.get(source_id)
                    and referenced not in found
                ):
                    recheck.add(referenced)
        for key in sorted(recheck):
            uses = await content_uses(
                session, sets[key], chat_attachments=chat, unfinished_turns=True
            )
            if uses:
                found[key] = uses
    return found


# ---------------------------------------------------------------------- rows and views


def _spec(row: ContentLifecycleRuleRow, *, state: RuleState | None = None) -> RuleSpec:
    return RuleSpec(
        rule_id=row.rule_id,
        level=row.level,  # type: ignore[arg-type]
        owner_email=row.owner_email,
        mode=row.mode,  # type: ignore[arg-type]
        state=state or row.state,  # type: ignore[arg-type]
        position=row.position,
        conditions=_CONDITION.validate_python(row.conditions),
        action=_ACTION.validate_python(row.action),
        revision=row.revision,
    )


def _run_view(row: ContentLifecycleRunRow) -> LifecycleRunView:
    view = LifecycleRunView.model_validate(row, from_attributes=True)
    return view.model_copy(
        update={
            "started_at": utc(row.started_at),
            "finished_at": utc(row.finished_at) if row.finished_at is not None else None,
        }
    )


def _scope_key(level: str, owner: str | None) -> str:
    return "instance" if level == "instance" else f"user:{owner}"


async def lock_rule_scopes(session: AsyncSession, keys: Sequence[str], *, shared: bool) -> None:
    """Lock rule scopes (``instance``, ``user:<email>``) until the caller commits.

    Rule writes hold their scope exclusively; a Trash guard shares the scopes it
    re-plans with, so a rule change and a removal decided under the previous
    rules never both commit. Writers take the scope lock before any rule row.
    SQLite serializes writers already: the Trash transaction holds its write lock.
    """
    if not keys or session.get_bind().dialect.name != "postgresql":
        return
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await session.execute(
        sa.text(
            f"SELECT {function}(lock_key) FROM ("
            "SELECT DISTINCT hashtext('content_lifecycle_rules:' || scope) AS lock_key "
            "FROM unnest(CAST(:scopes AS text[])) AS scope) AS keys ORDER BY lock_key"
        ),
        {"scopes": sorted(set(keys))},
    )


async def deletes_ready(session: AsyncSession) -> bool:
    """Whether Trash can show content unused: the reference index is complete and the
    chat attachments backfill has finished. Until then sweeps act on nothing, monitor
    runs record nothing, and a preview is provisional."""
    return await references_ready(session) and await chat_attachments_recorded(session)


async def current_rules(session: AsyncSession, owners: Iterable[str | None]) -> RuleSet:
    """The enabled rules that apply to these owners' content, read under shared scope
    locks inside the caller's (Trash) transaction."""
    people = sorted({owner for owner in owners if owner})
    await lock_rule_scopes(
        session, ["instance", *(_scope_key("user", owner) for owner in people)], shared=True
    )
    rule = ContentLifecycleRuleRow
    rows = await session.scalars(
        sa.select(rule).where(
            rule.state != "disabled",
            sa.or_(
                rule.level == "instance",
                sa.and_(rule.level == "user", rule.owner_email.in_(people)),
            ),
        )
    )
    return RuleSet.build([_spec(row) for row in rows])


_AGENT_SCOPE = (
    "Only an agent acting for an instance admin works with instance lifecycle rules; "
    "the person this agent acts for is not an admin."
)


def _activation_allowed_at(row: ContentLifecycleRuleRow) -> datetime | None:
    if (
        row.level != "instance"
        or row.state != "monitor"
        or row.monitor_since is None
        or row.action.get("type") != "trash_documents"
    ):
        return None
    return utc(row.monitor_since) + INSTANCE_MONITOR_PERIOD


def _needs_monitor_period(level: str, action: dict[str, Any] | Any) -> bool:
    kind = action.get("type") if isinstance(action, dict) else action.type
    return level == "instance" and kind == "trash_documents"


def _names_owners(condition: Condition) -> bool:
    return any(leaf.field == "owner_email" for leaf in iter_leaves(condition))


def _redacted_view(view: LifecycleRuleView) -> LifecycleRuleView:
    redacted = view.conditions is not None and _names_owners(view.conditions)
    return view.model_copy(
        update={
            "conditions": None if redacted else view.conditions,
            "conditions_redacted": redacted,
            "created_by": None,
            "updated_by": None,
            "last_run": None,
            "trashed_this_month": None,
            "editable": False,
        }
    )


class ContentLifecycleRuleService:
    """Rules, previews, run history and the sweep that applies rules."""

    def __init__(
        self,
        *,
        session_factory: Any,
        lifecycle: ContentLifecycleService,
        lease_store: DatabaseLeaseStore | None = None,
        interval_seconds: float = CHECK_INTERVAL_SECONDS,
        clock: Callable[[], datetime] | None = None,
        page_size: int = PAGE_SIZE,
    ) -> None:
        self._session_factory = session_factory
        self._lifecycle = lifecycle
        self._lease_store = lease_store
        self._interval_seconds = interval_seconds
        self._clock = clock or (lambda: datetime.now(UTC))
        self._page_size = page_size
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Start the periodic sweep under the ``maintenance:content-lifecycle-rules`` lease."""
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(
                run_periodic_maintenance(
                    self.run_due,
                    stop=self._stop,
                    interval_seconds=self._interval_seconds,
                    resource_key=LEASE_KEY,
                    lease_store=self._lease_store,
                ),
                name="content-lifecycle-rules",
            )

    async def stop(self) -> None:
        """Stop the sweep loop, cancelling a sweep in progress."""
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def settings(self) -> LifecycleSettings:
        """The current instance switches."""

        def number(value: object, default: int) -> int:
            return value if isinstance(value, int) and not isinstance(value, bool) else default

        async with self._session_factory() as session:
            enabled = await get_setting_value(session, ENABLED_KEY, True)
            minutes = await get_setting_value(session, SWEEP_MINUTES_KEY, 60)
            cap = await get_setting_value(session, MAX_TRASH_KEY, 500)
        return LifecycleSettings(
            enabled=enabled is True,
            sweep_minutes=number(minutes, 60),
            max_trash_per_sweep=number(cap, 500),
        )

    async def run_due(self) -> SweepSummary:
        """Sweep when lifecycle rules are enabled and the last sweep is old enough."""
        now = self._clock()
        settings = await self.settings()
        if not settings.enabled:
            return SweepSummary(skipped="disabled")
        async with self._session_factory() as session:
            last = await session.scalar(sa.select(sa.func.max(ContentLifecycleRunRow.started_at)))
        if last is not None and utc(last) > now - timedelta(minutes=settings.sweep_minutes):
            return SweepSummary(skipped="not_due")
        return await self.sweep(now=now, settings=settings)

    # ------------------------------------------------------------------ rule store

    async def _rule_row(
        self, session: AsyncSession, viewer: RuleViewer, rule_id: str, *, write: bool
    ) -> ContentLifecycleRuleRow:
        """A rule the viewer may read (or change, ``write``: under its scope lock)."""
        statement = sa.select(ContentLifecycleRuleRow).where(
            ContentLifecycleRuleRow.rule_id == rule_id
        )
        row: ContentLifecycleRuleRow | None = await session.scalar(statement)
        if row is None:
            raise LifecycleRuleError(404, "not_found", f"Lifecycle rule not found: {rule_id}")
        if row.level == "user":
            if row.owner_email != viewer.email:
                raise LifecycleRuleError(404, "not_found", f"Lifecycle rule not found: {rule_id}")
        elif viewer.kind == "agent" and not viewer.is_admin:
            raise LifecycleRuleError(403, "forbidden", _AGENT_SCOPE)
        elif write and not viewer.is_admin:
            raise LifecycleRuleError(
                403, "forbidden", "Only an admin changes instance lifecycle rules."
            )
        elif not viewer.is_admin and (
            row.state == "disabled" or owner_verdict(_spec(row).conditions, viewer.email) is False
        ):
            raise LifecycleRuleError(404, "not_found", f"Lifecycle rule not found: {rule_id}")
        if not write:
            return row
        await lock_rule_scopes(session, [_scope_key(row.level, row.owner_email)], shared=False)
        locked: ContentLifecycleRuleRow | None = await session.scalar(
            statement.with_for_update().execution_options(populate_existing=True)
        )
        if locked is None:
            raise LifecycleRuleError(404, "not_found", f"Lifecycle rule not found: {rule_id}")
        return locked

    @staticmethod
    def require_level(viewer: RuleViewer, level: RuleLevel) -> None:
        """Refuse a viewer who may not write rules of ``level`` (instance: admins)."""
        if level == "instance" and not viewer.is_admin:
            message = (
                _AGENT_SCOPE
                if viewer.kind == "agent"
                else "Only an admin changes instance lifecycle rules."
            )
            raise LifecycleRuleError(403, "forbidden", message)

    @staticmethod
    def _scope_filter(level: RuleLevel, owner: str | None) -> list[Any]:
        rule = ContentLifecycleRuleRow
        if level == "user":
            return [rule.level == "user", rule.owner_email == owner]
        return [rule.level == "instance"]

    async def _monitored_since(self, session: AsyncSession, row: ContentLifecycleRuleRow) -> bool:
        """Whether a sweep has recorded the rule in monitor since it entered monitor."""
        if row.monitor_since is None:
            return False
        found = await session.scalar(
            sa.select(ContentLifecycleRunRow.run_id)
            .where(
                ContentLifecycleRunRow.rule_id == row.rule_id,
                ContentLifecycleRunRow.state == "monitor",
                ContentLifecycleRunRow.outcome.in_(("completed", "capped")),
                ContentLifecycleRunRow.started_at >= row.monitor_since,
            )
            .limit(1)
        )
        return found is not None

    async def _view(
        self, session: AsyncSession, viewer: RuleViewer, row: ContentLifecycleRuleRow
    ) -> LifecycleRuleView:
        spec = _spec(row)
        own = row.level == "user" and row.owner_email == viewer.email
        admin = row.level == "instance" and viewer.is_admin
        last = None
        trashed: int | None = None
        if own or (row.level == "instance" and viewer.is_admin):
            run = ContentLifecycleRunRow
            latest = await session.scalar(
                sa.select(run)
                .where(run.rule_id == row.rule_id)
                .order_by(run.started_at.desc(), run.run_id.desc())
                .limit(1)
            )
            last = _run_view(latest) if latest is not None else None
            month = self._clock().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            trashed = int(
                await session.scalar(
                    sa.select(sa.func.coalesce(sa.func.sum(run.trashed), 0)).where(
                        run.rule_id == row.rule_id, run.started_at >= month
                    )
                )
                or 0
            )
        view = LifecycleRuleView(
            rule_id=row.rule_id,
            level=spec.level,
            owner_email=row.owner_email,
            mode=spec.mode,
            state=spec.state,
            name=row.name,
            position=row.position,
            conditions=spec.conditions,
            action=spec.action,
            revision=row.revision,
            monitor_since=utc(row.monitor_since) if row.monitor_since else None,
            activation_allowed_at=_activation_allowed_at(row),
            editable=own or admin,
            created_by=row.created_by,
            created_at=utc(row.created_at),
            updated_by=row.updated_by,
            updated_at=utc(row.updated_at),
            last_run=last,
            trashed_this_month=trashed,
        )
        return view if own or row.level == "user" or viewer.is_admin else _redacted_view(view)

    async def list_rules(self, viewer: RuleViewer, level: ListLevel) -> list[LifecycleRuleView]:
        """``user``: the viewer's rules; ``instance``: every instance rule (admins);
        ``applicable``: active and monitored instance rules that can match the
        viewer's content, read-only. Each list is in evaluation order."""
        rule = ContentLifecycleRuleRow
        if level != "user" and viewer.kind == "agent" and not viewer.is_admin:
            raise LifecycleRuleError(403, "forbidden", _AGENT_SCOPE)
        async with self._session_factory() as session:
            if level == "user":
                statement = sa.select(rule).where(*self._scope_filter("user", viewer.email))
            elif level == "instance":
                if not viewer.is_admin:
                    raise LifecycleRuleError(
                        403, "forbidden", "Only an admin lists every instance lifecycle rule."
                    )
                statement = sa.select(rule).where(rule.level == "instance")
            else:
                statement = sa.select(rule).where(
                    rule.level == "instance", rule.state != "disabled"
                )
            rows = list(await session.scalars(statement))
            if level == "applicable":
                rows = [
                    row
                    for row in rows
                    if owner_verdict(_spec(row).conditions, viewer.email) is not False
                ]
            rows.sort(key=lambda row: (row.mode == "default", row.position, row.rule_id))
            return [await self._view(session, viewer, row) for row in rows]

    async def get_rule(self, viewer: RuleViewer, rule_id: str) -> LifecycleRuleView:
        """One rule the viewer may see."""
        async with self._session_factory() as session:
            row = await self._rule_row(session, viewer, rule_id, write=False)
            return await self._view(session, viewer, row)

    async def create_rule(self, viewer: RuleViewer, data: LifecycleRuleInput) -> LifecycleRuleView:
        """Add a rule at the end of its scope's order."""
        self.require_level(viewer, data.level)
        if data.state != "monitor" and viewer.kind == "agent":
            raise LifecycleRuleError(
                409,
                "monitor_required",
                "An agent starts every new rule in monitor; activate or disable it later.",
            )
        if data.state == "active" and _needs_monitor_period(data.level, data.action):
            raise LifecycleRuleError(
                409,
                "monitor_required",
                "An instance rule that trashes documents spends 7 days in monitor before it "
                "can be activated.",
            )
        now = self._clock()
        owner = viewer.email if data.level == "user" else None
        scope = self._scope_filter(data.level, owner)
        async with self._session_factory() as session:
            await lock_rule_scopes(session, [_scope_key(data.level, owner)], shared=False)
            count, last = (
                await session.execute(
                    sa.select(sa.func.count(), sa.func.max(ContentLifecycleRuleRow.position)).where(
                        *scope
                    )
                )
            ).one()
            if int(count or 0) >= MAX_RULES_PER_SCOPE:
                raise LifecycleRuleError(
                    409, "too_many_rules", f"A scope has at most {MAX_RULES_PER_SCOPE} rules."
                )
            row = ContentLifecycleRuleRow(
                rule_id=f"lcr_{uuid.uuid4().hex}",
                level=data.level,
                owner_email=owner,
                mode=data.mode,
                state=data.state,
                name=data.name,
                position=int(last) + 1 if last is not None else 0,
                conditions=condition_json(data.conditions),
                action=data.action.model_dump(mode="json"),
                revision=1,
                monitor_since=now if data.state == "monitor" else None,
                created_by=viewer.email,
                created_at=now,
                updated_by=viewer.email,
                updated_at=now,
            )
            session.add(row)
            await session.commit()
            logger.info(
                "lifecycle rule created",
                extra={
                    "extra_data": {
                        "rule_id": row.rule_id,
                        "level": row.level,
                        "state": row.state,
                        "action": row.action["type"],
                        "actor_kind": viewer.kind,
                    }
                },
            )
            return await self._view(session, viewer, row)

    async def update_rule(
        self,
        viewer: RuleViewer,
        rule_id: str,
        data: LifecycleRuleInput,
        *,
        expected_revision: int,
    ) -> LifecycleRuleView:
        """Replace a rule's name, state, mode, conditions and action (compare-and-set).

        Changing conditions, action or mode restarts monitoring; activation follows
        the monitor rules: 7 days for an instance rule that trashes documents (Q17),
        and an agent activates only a rule a sweep has monitored since it changed.
        """
        now = self._clock()
        async with self._session_factory() as session:
            row = await self._rule_row(session, viewer, rule_id, write=True)
            if data.level != row.level:
                raise LifecycleRuleError(400, "level_immutable", "A rule keeps its level.")
            if row.revision != expected_revision:
                raise LifecycleRuleError(
                    409,
                    "revision_conflict",
                    "The rule changed since it was read; review it again.",
                    {"revision": row.revision},
                )
            conditions = condition_json(data.conditions)
            action = data.action.model_dump(mode="json")
            material = conditions != row.conditions or action != row.action or data.mode != row.mode
            if data.state == "active" and not (row.state == "active" and not material):
                monitored = row.state == "monitor" and not material
                if _needs_monitor_period(row.level, action):
                    since = utc(row.monitor_since) if row.monitor_since else None
                    if not monitored or since is None or since + INSTANCE_MONITOR_PERIOD > now:
                        allowed = since + INSTANCE_MONITOR_PERIOD if monitored and since else None
                        raise LifecycleRuleError(
                            409,
                            "monitor_required",
                            "An instance rule that trashes documents spends 7 days in monitor "
                            "with its current conditions before it can be activated.",
                            {"activation_allowed_at": allowed.isoformat() if allowed else None},
                        )
                if viewer.kind == "agent" and not (
                    monitored and await self._monitored_since(session, row)
                ):
                    raise LifecycleRuleError(
                        409,
                        "monitor_required",
                        "An agent activates a rule only after a sweep has monitored it "
                        "with its current conditions.",
                    )
            if data.state == "monitor":
                if row.state != "monitor" or material or row.monitor_since is None:
                    row.monitor_since = now
            elif data.state == "disabled":
                row.monitor_since = None
            row.name = data.name
            row.mode = data.mode
            row.state = data.state
            row.conditions = conditions
            row.action = action
            row.revision += 1
            row.updated_by = viewer.email
            row.updated_at = now
            await session.commit()
            logger.info(
                "lifecycle rule updated",
                extra={
                    "extra_data": {
                        "rule_id": rule_id,
                        "revision": row.revision,
                        "state": row.state,
                        "material": material,
                        "actor_kind": viewer.kind,
                    }
                },
            )
            return await self._view(session, viewer, row)

    async def delete_rule(
        self, viewer: RuleViewer, rule_id: str, *, expected_revision: int
    ) -> None:
        """Delete a rule and its run history (compare-and-set)."""
        async with self._session_factory() as session:
            row = await self._rule_row(session, viewer, rule_id, write=True)
            if row.revision != expected_revision:
                raise LifecycleRuleError(
                    409,
                    "revision_conflict",
                    "The rule changed since it was read; review it again.",
                    {"revision": row.revision},
                )
            runs = sa.select(ContentLifecycleRunRow.run_id).where(
                ContentLifecycleRunRow.rule_id == rule_id
            )
            await session.execute(
                sa.delete(ContentLifecycleRunItemRow).where(
                    ContentLifecycleRunItemRow.run_id.in_(runs)
                )
            )
            await session.execute(
                sa.delete(ContentLifecycleRunRow).where(ContentLifecycleRunRow.rule_id == rule_id)
            )
            await session.delete(row)
            await session.commit()
        logger.info("lifecycle rule deleted", extra={"extra_data": {"rule_id": rule_id}})

    async def reorder(
        self, viewer: RuleViewer, level: RuleLevel, rule_ids: Sequence[str]
    ) -> list[LifecycleRuleView]:
        """Set the evaluation order of the viewer's rules or of the instance rules.

        ``rule_ids`` names every rule of the scope exactly once. Instance rules are
        evaluated enforced first, then default, each in this relative order.
        """
        self.require_level(viewer, level)
        now = self._clock()
        owner = viewer.email if level == "user" else None
        async with self._session_factory() as session:
            await lock_rule_scopes(session, [_scope_key(level, owner)], shared=False)
            rows = list(
                await session.scalars(
                    sa.select(ContentLifecycleRuleRow)
                    .where(*self._scope_filter(level, owner))
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            if sorted(rule_ids) != sorted(row.rule_id for row in rows) or len(set(rule_ids)) != len(
                rule_ids
            ):
                raise LifecycleRuleError(
                    409,
                    "order_conflict",
                    "The order must name every rule of the scope once; the rules changed.",
                    {"rule_ids": sorted(row.rule_id for row in rows)},
                )
            by_id = {row.rule_id: row for row in rows}
            for position, rule_id in enumerate(rule_ids):
                row = by_id[rule_id]
                if row.position != position:
                    row.position = position
                    row.revision += 1
                    row.updated_by = viewer.email
                    row.updated_at = now
            await session.commit()
            ordered = sorted(rows, key=lambda row: (row.mode == "default", row.position))
            return [await self._view(session, viewer, row) for row in ordered]

    # ------------------------------------------------------------------ run history

    async def list_runs(
        self, viewer: RuleViewer, rule_id: str, *, limit: int = 50, cursor: str | None = None
    ) -> LifecycleRunPage:
        """Run history of a rule, newest first: its owner, or an admin for instance rules."""
        run = ContentLifecycleRunRow
        async with self._session_factory() as session:
            row = await self._rule_row(session, viewer, rule_id, write=False)
            if row.level == "instance" and not viewer.is_admin:
                raise LifecycleRuleError(403, "forbidden", "Only an admin reads instance runs.")
            statement = sa.select(run).where(run.rule_id == rule_id)
            if cursor:
                stamp, _, last = cursor.partition("|")
                at = datetime.fromisoformat(stamp)
                statement = statement.where(
                    sa.or_(run.started_at < at, sa.and_(run.started_at == at, run.run_id < last))
                )
            rows = list(
                await session.scalars(
                    statement.order_by(run.started_at.desc(), run.run_id.desc()).limit(limit + 1)
                )
            )
        page = rows[:limit]
        next_cursor = (
            f"{utc(page[-1].started_at).isoformat()}|{page[-1].run_id}"
            if len(rows) > limit
            else None
        )
        return LifecycleRunPage(runs=[_run_view(item) for item in page], next_cursor=next_cursor)

    async def run_items(
        self, viewer: RuleViewer, run_id: str, *, limit: int = 100, cursor: str | None = None
    ) -> LifecycleRunItemPage:
        """Outcome items of one run, for the same readers as its rule's runs."""
        item = ContentLifecycleRunItemRow
        async with self._session_factory() as session:
            run = await session.get(ContentLifecycleRunRow, run_id)
            if run is None:
                raise LifecycleRuleError(404, "not_found", f"Lifecycle run not found: {run_id}")
            rule = await self._rule_row(session, viewer, run.rule_id, write=False)
            if rule.level == "instance" and not viewer.is_admin:
                raise LifecycleRuleError(403, "forbidden", "Only an admin reads instance runs.")
            statement = sa.select(item).where(item.run_id == run_id)
            if cursor:
                statement = statement.where(item.item_id > cursor)
            rows = list(await session.scalars(statement.order_by(item.item_id).limit(limit + 1)))
        page = rows[:limit]
        return LifecycleRunItemPage(
            items=[
                LifecycleRunItemView(
                    item_id=row.item_id,
                    run_id=row.run_id,
                    content_kind=row.content_kind,
                    lineage_id=row.lineage_id,
                    target_id=row.target_id,
                    owner_email=row.owner_email,
                    action=row.action,
                    outcome=row.outcome,
                    reason=row.reason,
                    uses=[UseCount.model_validate(use) for use in row.uses or []],
                    trash_id=row.trash_id,
                    revision=row.revision,
                    original_bytes=row.original_bytes,
                    created_at=utc(row.created_at),
                )
                for row in page
            ],
            next_cursor=page[-1].item_id if len(rows) > limit else None,
        )

    # ------------------------------------------------------------------ evaluation

    async def _rule_set(self, *, override: RuleSpec | None = None) -> RuleSet:
        async with self._session_factory() as session:
            rows = list(
                await session.scalars(
                    sa.select(ContentLifecycleRuleRow).where(
                        ContentLifecycleRuleRow.state != "disabled"
                    )
                )
            )
        specs = [_spec(row) for row in rows if override is None or row.rule_id != override.rule_id]
        if override is not None:
            specs.append(override)
        return RuleSet.build(specs)

    async def _pages(
        self,
        rules: RuleSet,
        scanned: Sequence[RuleSpec],
        *,
        now: datetime,
        owners: Sequence[str] | None,
    ) -> AsyncIterator[list[Candidate]]:
        """Keyset pages of candidates any ``scanned`` rule's superset admits."""
        async with self._session_factory() as session:
            started = await tracking_start(session, now)
        classes: list[tuple[ContentKind, bool]] = [
            ("artifact", False),
            ("deliverable", False),
            ("artifact", True),
        ]
        for kind, upload in classes:
            members = [rule for rule in scanned if relevant(rule, upload=upload)]
            if not members:
                continue

            def where(columns: FactColumns, members: list[RuleSpec] = members) -> Any:
                return sa.or_(*(_scope_clause(rule, columns, now) for rule in members))

            after: str | None = None
            while True:
                async with self._session_factory() as session:
                    candidates = await load_candidates(
                        session,
                        kind,
                        upload=upload,
                        now=now,
                        started=started,
                        where=where,
                        owners=owners,
                        after=after,
                        limit=self._page_size,
                    )
                if not candidates:
                    break
                yield candidates
                after = candidates[-1].facts.lineage_id
                if len(candidates) < self._page_size:
                    break

    async def preview(
        self, viewer: RuleViewer, request: LifecyclePreviewRequest
    ) -> LifecycleRulePreview:
        """What a rule would do now if it were active, under the current other rules.

        ``mine`` previews against the viewer's own content: an own rule (saved or
        draft) or an applicable instance rule. ``instance`` previews an instance
        rule across every owner (admins), with totals per owner, kind and purpose
        and titles only of the admin's own content.
        """
        now = self._clock()
        spec = await self._preview_spec(viewer, request)
        if request.scope == "instance" and not (viewer.is_admin and spec.level == "instance"):
            raise LifecycleRuleError(
                403, "forbidden", "Only an admin previews an instance rule across all content."
            )
        rules = await self._rule_set(override=spec)
        owners = [viewer.email] if request.scope == "mine" else None
        chat_rules = {spec.rule_id} if targets_chat_attachments(spec.conditions) else set()
        tally = _Tally()
        samples: list[PreviewSample] = []
        groups: dict[tuple[str | None, str, str | None], PreviewGroup] = {}
        async with self._session_factory() as session:
            ready = await deletes_ready(session)
        with system_reads():
            async for candidates in self._pages(rules, [spec], now=now, owners=owners):
                page = await asyncio.to_thread(
                    _plan_page,
                    candidates,
                    rules,
                    now,
                    actual=False,
                    hypothetical=[spec.rule_id],
                )
                tally.matched += page.matched[spec.rule_id]
                tally.timeouts += page.timeouts[spec.rule_id]
                async with self._session_factory() as session:
                    uses = await assess_uses(session, page.items, chat_rules)
                decided = [
                    *(
                        (item, "in_use" if _item_key(item) in uses else "would_trash")
                        for item in page.items
                    ),
                    *((item, "held") for item in page.held),
                ]
                for item, decision in decided:
                    tally.planned += 1
                    facts = page.facts[(item.content_kind, item.lineage_id)]
                    key = (item.owner_email, item.content_kind, facts.purpose)
                    group = groups.setdefault(
                        key,
                        PreviewGroup(
                            owner_email=item.owner_email,
                            content_kind=item.content_kind,
                            purpose=facts.purpose,
                            items=0,
                            would_trash=0,
                            original_bytes=0,
                            stored_bytes=0,
                        ),
                    )
                    group.items += 1
                    if decision == "would_trash":
                        tally.would_trash += 1
                        tally.bytes += item.original_bytes
                        tally.stored_bytes += item.stored_bytes or 0
                        group.would_trash += 1
                        group.original_bytes += item.original_bytes
                        group.stored_bytes += item.stored_bytes or 0
                    elif decision == "in_use":
                        tally.in_use += 1
                    else:
                        tally.held += 1
                    if len(samples) < PREVIEW_SAMPLES:
                        own = item.owner_email == viewer.email
                        samples.append(
                            PreviewSample(
                                content_kind=item.content_kind,
                                lineage_id=item.lineage_id,
                                target_id=item.target_id,
                                revision=item.revision,
                                title=(facts.title or facts.filename) if own else None,
                                owner_email=item.owner_email,
                                action=item.action,
                                decision=decision,
                                original_bytes=item.original_bytes,
                                stored_bytes=item.stored_bytes,
                                uses=[
                                    UseCount.model_validate(count)
                                    for count in _use_counts(uses.get(_item_key(item), []))
                                ],
                            )
                        )
        return LifecycleRulePreview(
            scope=request.scope,
            rule_id=request.rule_id,
            computed_at=now,
            ready=ready,
            matched=tally.matched,
            planned=tally.planned,
            would_trash=tally.would_trash,
            original_bytes=tally.bytes,
            stored_bytes=tally.stored_bytes,
            skipped_in_use=tally.in_use,
            skipped_held=tally.held,
            regex_timeouts=tally.timeouts,
            samples=samples,
            groups=(
                sorted(
                    groups.values(),
                    key=lambda group: (-group.original_bytes, group.owner_email or ""),
                )
                if request.scope == "instance"
                else []
            ),
        )

    async def _preview_spec(self, viewer: RuleViewer, request: LifecyclePreviewRequest) -> RuleSpec:
        saved: ContentLifecycleRuleRow | None = None
        if request.rule_id is not None:
            async with self._session_factory() as session:
                saved = await self._rule_row(session, viewer, request.rule_id, write=False)
        draft = request.rule
        if draft is not None:
            if saved is not None and saved.level != draft.level:
                raise LifecycleRuleError(400, "level_immutable", "A rule keeps its level.")
            if saved is not None and saved.level == "instance" and not viewer.is_admin:
                raise LifecycleRuleError(
                    403, "forbidden", "Only an admin previews a changed instance rule."
                )
            self.require_level(viewer, draft.level)
            return RuleSpec(
                rule_id=saved.rule_id if saved is not None else "draft",
                level=draft.level,
                owner_email=viewer.email if draft.level == "user" else None,
                mode=draft.mode,
                state="active",
                position=saved.position if saved is not None else 1_000_000,
                conditions=draft.conditions,
                action=draft.action,
            )
        assert saved is not None
        return _spec(saved, state="active")

    # ------------------------------------------------------------------ sweep

    async def sweep(
        self, *, now: datetime | None = None, settings: LifecycleSettings | None = None
    ) -> SweepSummary:
        """Plan every rule over the current content and act for the active ones.

        Monitor rules record what they would do. Active rules act through the
        lifecycle service, which refuses in-use, held and changed content; the
        sweep stops acting at ``content.lifecycle_max_trash_per_sweep``. Each rule's
        run row exists before anything is removed and its counts and items are
        saved after every page, so a Trash entry always names a recorded run.
        """
        now = now or self._clock()
        settings = settings or await self.settings()
        clock_started = time.monotonic()
        rules = await self._rule_set()
        specs = rules.all()
        if not specs:
            return SweepSummary(skipped="no_rules")
        run_ids = {rule.rule_id: f"lcrun_{uuid.uuid4().hex}" for rule in specs}
        sweep = _Sweep(
            sweep_id=f"lcs_{uuid.uuid4().hex}",
            run_ids=run_ids,
            tallies={rule_id: _Tally(run_id=run_id) for rule_id, run_id in run_ids.items()},
            cap=settings.max_trash_per_sweep,
        )
        async with self._session_factory() as session:
            ready = await deletes_ready(session)
        await self._start_runs(specs, sweep, now)
        if not ready:
            sweep.not_ready = sweep.unready_at_start = True
        else:
            owners = (
                None
                if any(rule.level == "instance" for rule in specs)
                else sorted({rule.owner_email for rule in specs if rule.owner_email})
            )
            monitor = [rule.rule_id for rule in specs if rule.state == "monitor"]
            chat_rules = {
                rule.rule_id for rule in specs if targets_chat_attachments(rule.conditions)
            }
            by_id = {rule.rule_id: rule for rule in specs}
            with system_reads():
                async for candidates in self._pages(rules, specs, now=now, owners=owners):
                    page = await asyncio.to_thread(
                        _plan_page,
                        candidates,
                        rules,
                        now,
                        actual=True,
                        hypothetical=monitor,
                    )
                    for rule_id, count in page.matched.items():
                        sweep.tallies[rule_id].matched += count
                    for rule_id, count in page.timeouts.items():
                        sweep.tallies[rule_id].timeouts += count
                        LIFECYCLE_REGEX_TIMEOUTS.inc(count)
                    for item in page.held:
                        tally = sweep.tallies[item.rule_id]
                        tally.planned += 1
                        tally.held += 1
                        _record(tally, item, "held", reason="held")
                    monitored = [
                        item for item in page.items if by_id[item.rule_id].state == "monitor"
                    ]
                    if monitored:
                        async with self._session_factory() as session:
                            uses = await assess_uses(session, monitored, chat_rules)
                        for item in monitored:
                            _monitored(sweep.tallies[item.rule_id], item, uses.get(_item_key(item)))
                    await self._act(
                        [item for item in page.items if by_id[item.rule_id].state == "active"],
                        page=page,
                        by_id=by_id,
                        sweep=sweep,
                        now=now,
                        chat_rules=chat_rules,
                    )
                    await self._save_runs(specs, sweep, now)
            if sweep.capped:
                LIFECYCLE_SWEEP_CAPPED.inc()
        duration_ms = int((time.monotonic() - clock_started) * 1000)
        await self._save_runs(specs, sweep, now, finished=self._clock(), duration_ms=duration_ms)
        for rule in specs:
            tally = sweep.tallies[rule.rule_id]
            labels = {"level": rule.level, "mode": rule.mode or "user", "action": rule.action_type}
            LIFECYCLE_RULE_MATCHES.labels(state=rule.state, **labels).inc(tally.matched)
            if tally.trashed:
                LIFECYCLE_RULE_TRASHED.labels(**labels).inc(tally.trashed)
        outcome = "not_ready" if sweep.not_ready else ("capped" if sweep.capped else "completed")
        LIFECYCLE_SWEEP_SECONDS.labels(outcome=outcome).observe(time.monotonic() - clock_started)
        logger.info(
            "lifecycle sweep finished",
            extra={
                "extra_data": {
                    "sweep_id": sweep.sweep_id,
                    "outcome": outcome,
                    "rules": len(specs),
                    "removed": sweep.removed,
                    "duration_ms": duration_ms,
                }
            },
        )
        return SweepSummary(
            sweep_id=sweep.sweep_id, runs=len(specs), trashed=sweep.removed, capped=sweep.capped
        )

    async def _act(
        self,
        items: Sequence[PlannedItem],
        *,
        page: _PagePlan,
        by_id: dict[str, RuleSpec],
        sweep: _Sweep,
        now: datetime,
        chat_rules: set[str],
    ) -> None:
        """Remove the active rules' selections through the lifecycle service."""
        uploads: dict[str, list[PlannedItem]] = {}
        for item in items:
            tally = sweep.tallies[item.rule_id]
            tally.planned += 1
            if sweep.not_ready:
                tally.not_ready += 1
                _record(tally, item, "not_ready", reason="references_not_ready")
                continue
            if sweep.removed + sum(len(group) for group in uploads.values()) >= sweep.cap:
                sweep.capped = True
                tally.capped += 1
                continue
            if item.action == "expire_temporary":
                uploads.setdefault(item.rule_id, []).append(item)
                continue
            rule = by_id[item.rule_id]
            removed = sweep.removed_revisions.setdefault(
                f"{item.content_kind}:{item.lineage_id}", []
            )
            try:
                await self._lifecycle.trash(
                    self._actor(rule, sweep.run_ids[rule.rule_id]),
                    item.content_kind,  # type: ignore[arg-type]
                    item.target_id,
                    scope="document" if item.action == "trash_documents" else "revision",
                    reason=f"Lifecycle rule {rule.rule_id}",
                    allow_chat_attachments=rule.rule_id in chat_rules,
                    guard=self._document_guard(item, rule.revision, now, removed),
                    record=_record_trash(tally, item, now),
                )
            except ContentInUseError as exc:
                tally.in_use += 1
                _record(tally, item, "blocked_in_use", reason=exc.code, uses=_use_counts(exc.uses))
            except ContentLifecycleError as exc:
                _refused(tally, item, exc, sweep)
            except Exception:
                logger.warning(
                    "lifecycle rule action failed",
                    extra={
                        "extra_data": {
                            "rule_id": item.rule_id,
                            "target_id": item.target_id,
                            "action": item.action,
                        }
                    },
                    exc_info=True,
                )
                tally.failed += 1
                _record(tally, item, "failed", reason="error")
            else:
                # The removal's run item committed with the Trash entry.
                sweep.removed += 1
                tally.trashed += 1
                tally.bytes += item.original_bytes
                tally.stored_bytes += item.stored_bytes or 0
                if item.action == "trash_revisions":
                    removed.append(page.revisions[item.target_id])
        for rule_id, selected in uploads.items():
            for start in range(0, len(selected), UPLOAD_BATCH):
                await self._expire(
                    by_id[rule_id], selected[start : start + UPLOAD_BATCH], sweep, now
                )

    async def _expire(
        self, rule: RuleSpec, items: list[PlannedItem], sweep: _Sweep, now: datetime
    ) -> None:
        assert isinstance(rule.action, ExpireTemporaryAction)
        tally = sweep.tallies[rule.rule_id]
        by_target = {item.target_id: item for item in items}
        if sweep.not_ready:
            for item in items:
                tally.not_ready += 1
                _record(tally, item, "not_ready", reason="references_not_ready")
            return
        try:
            result = await self._lifecycle.expire_uploads(
                self._actor(rule, sweep.run_ids[rule.rule_id]),
                sorted(by_target),
                created_before=now - parse_duration(rule.action.older_than),
                guard=self._upload_guard(rule.rule_id, rule.revision, now),
                record=_record_expiry(tally, by_target, now),
            )
        except ContentLifecycleError as exc:
            for item in items:
                _refused(tally, item, exc, sweep)
            return
        expired = set(result.expired)
        sweep.removed += len(expired)
        for ref, item in by_target.items():
            if ref in expired:
                # Its run item committed with the expiry.
                tally.trashed += 1
                tally.bytes += item.original_bytes
                tally.stored_bytes += item.stored_bytes or 0
            elif ref in result.in_use:
                tally.in_use += 1
                _record(
                    tally,
                    item,
                    "blocked_in_use",
                    reason="in_use",
                    uses=_use_counts(result.in_use[ref]),
                )
            else:
                tally.changed += 1
                _record(tally, item, "changed", reason="plan_changed")

    @staticmethod
    def _actor(rule: RuleSpec, run_id: str) -> LifecycleActor:
        return LifecycleActor(
            kind="rule",
            email=rule.owner_email if rule.level == "user" else None,
            rule_id=rule.rule_id,
            run_id=run_id,
            rule_level=rule.level,
        )

    def _document_guard(
        self,
        item: PlannedItem,
        revision: int,
        now: datetime,
        removed: list[RevisionFacts],
    ) -> Callable[[AsyncSession], Awaitable[None]]:
        """Re-plan the item's document under the Trash locks with the current rules.

        The acting rule must still be at the ``revision`` the sweep planned with: its
        chat-attachment permission was derived from it. ``removed`` are the revisions
        of this document the sweep already trashed: they count as present, so the
        sweep's own progress does not change the decision the preview showed.
        """

        async def guard(session: AsyncSession) -> None:
            rules = await current_rules(session, [item.owner_email])
            if not _unchanged(rules, item.rule_id, revision):
                raise ContentLifecycleError(
                    409, "plan_changed", f"Lifecycle rule {item.rule_id} changed during the sweep."
                )
            started = await tracking_start(session, now)
            candidates = await load_candidates(
                session,
                item.content_kind,  # type: ignore[arg-type]
                upload=False,
                now=now,
                started=started,
                lineages=[item.lineage_id],
                limit=1,
            )
            selected = await asyncio.to_thread(
                _still_selected, candidates, rules, item, now, list(removed)
            )
            if not selected:
                raise ContentLifecycleError(
                    409, "plan_changed", f"{item.target_id} is no longer selected by the rule."
                )

        return guard

    def _upload_guard(
        self, rule_id: str, revision: int, now: datetime
    ) -> Callable[[AsyncSession, list[ArtifactRecordRow]], Awaitable[set[str]]]:
        """Re-plan uploads under their row locks with the current rules; none is
        selected once the acting rule changed since the sweep planned."""

        async def guard(session: AsyncSession, rows: list[ArtifactRecordRow]) -> set[str]:
            rules = await current_rules(session, [row.owner_email for row in rows])
            if not _unchanged(rules, rule_id, revision):
                return set()
            started = await tracking_start(session, now)
            ids = [row.artifact_id for row in rows]
            candidates = await load_candidates(
                session,
                "artifact",
                upload=True,
                now=now,
                started=started,
                where=lambda columns: columns["head_id"].in_(ids),
                limit=len(ids),
            )
            return await asyncio.to_thread(_uploads_selected, candidates, rules, rule_id, now)

        return guard

    async def _start_runs(self, specs: Sequence[RuleSpec], sweep: _Sweep, now: datetime) -> None:
        """Record every rule's run as running before anything is planned or removed."""
        run = ContentLifecycleRunRow
        async with self._session_factory() as session:
            # A sweep that never finished (a controller stopped mid-sweep).
            await session.execute(
                sa.update(run)
                .where(run.outcome == "running", run.started_at < now - STALE_RUN)
                .values(outcome="interrupted")
            )
            for rule in specs:
                session.add(
                    ContentLifecycleRunRow(
                        run_id=sweep.run_ids[rule.rule_id],
                        sweep_id=sweep.sweep_id,
                        rule_id=rule.rule_id,
                        rule_revision=rule.revision,
                        level=rule.level,
                        owner_email=rule.owner_email,
                        state=rule.state,
                        action=rule.action_type,
                        outcome="running",
                        started_at=now,
                        finished_at=None,
                    )
                )
            await session.commit()

    async def _save_runs(
        self,
        specs: Sequence[RuleSpec],
        sweep: _Sweep,
        started: datetime,
        *,
        finished: datetime | None = None,
        duration_ms: int | None = None,
    ) -> None:
        """Save each run's counts and new items; with ``finished``, close the runs."""
        run = ContentLifecycleRunRow
        async with self._session_factory() as session:
            for rule in specs:
                tally = sweep.tallies[rule.rule_id]
                run_id = sweep.run_ids[rule.rule_id]
                values: dict[str, Any] = {
                    "matched": tally.matched,
                    "planned": tally.planned,
                    "trashed": tally.trashed,
                    "would_trash": tally.would_trash,
                    "bytes": tally.bytes,
                    "stored_bytes": tally.stored_bytes,
                    "skipped_in_use": tally.in_use,
                    "skipped_held": tally.held,
                    "skipped_not_ready": tally.not_ready,
                    "skipped_changed": tally.changed,
                    "failed": tally.failed,
                    "capped": tally.capped,
                    "regex_timeouts": tally.timeouts,
                    "items_truncated": tally.truncated,
                }
                if finished is not None:
                    values["finished_at"] = finished
                    values["duration_ms"] = duration_ms or 0
                    values["outcome"] = (
                        "not_ready"
                        if sweep.unready_at_start or tally.not_ready
                        else "capped"
                        if tally.capped
                        else "completed"
                    )
                await session.execute(sa.update(run).where(run.run_id == run_id).values(**values))
                for item in tally.items:
                    session.add(ContentLifecycleRunItemRow(created_at=started, **item))
                tally.items.clear()
            if finished is not None:
                expired = sa.select(run.run_id).where(run.started_at < started - RUN_RETENTION)
                await session.execute(
                    sa.delete(ContentLifecycleRunItemRow).where(
                        ContentLifecycleRunItemRow.run_id.in_(expired)
                    )
                )
                await session.execute(
                    sa.delete(run).where(run.started_at < started - RUN_RETENTION)
                )
            await session.commit()


@dataclass(slots=True)
class _Sweep:
    """One sweep's runs and progress."""

    sweep_id: str
    run_ids: dict[str, str]
    tallies: dict[str, _Tally]
    cap: int
    removed: int = 0
    capped: bool = False
    not_ready: bool = False
    unready_at_start: bool = False
    # Revisions this sweep trashed, per document ("kind:lineage").
    removed_revisions: dict[str, list[RevisionFacts]] = field(default_factory=dict)


def _active(rule: RuleSpec) -> bool:
    return rule.state == "active"


def _with_removed(candidate: Candidate, removed: Sequence[RevisionFacts]) -> Candidate:
    """The document as it was before this sweep trashed ``removed`` of its revisions."""
    present = {revision.revision_id for revision in candidate.revisions}
    back = [revision for revision in removed if revision.revision_id not in present]
    if not back:
        return candidate
    facts = candidate.facts
    stored = [revision.stored_bytes for revision in back if revision.stored_bytes is not None]
    first = min(revision.created_at for revision in back)
    return replace(
        candidate,
        revisions=(*candidate.revisions, *back),
        facts=replace(
            facts,
            revision_count=(facts.revision_count or 0) + len(back),
            total_bytes=(facts.total_bytes or 0) + sum(item.original_bytes for item in back),
            stored_bytes=(
                (facts.stored_bytes or 0) + sum(stored)
                if facts.stored_bytes is not None or stored
                else None
            ),
            created_at=min(facts.created_at, first) if facts.created_at else first,
        ),
    )


def _still_selected(
    candidates: Sequence[Candidate],
    rules: RuleSet,
    item: PlannedItem,
    now: datetime,
    removed: Sequence[RevisionFacts],
) -> bool:
    """Whether the current rules still select ``item`` for its rule (pure)."""
    if not candidates:
        return False
    plan = plan_candidate(_with_removed(candidates[0], removed), rules, now, effective=_active)
    return any(
        found.rule_id == item.rule_id and _item_key(found) == _item_key(item)
        for found in plan.items
    )


def _uploads_selected(
    candidates: Sequence[Candidate], rules: RuleSet, rule_id: str, now: datetime
) -> set[str]:
    """Uploads the current rules still expire for ``rule_id`` (pure)."""
    selected: set[str] = set()
    for candidate in candidates:
        plan = plan_candidate(candidate, rules, now, effective=_active)
        selected |= {found.target_id for found in plan.items if found.rule_id == rule_id}
    return selected


def _monitored(tally: _Tally, item: PlannedItem, uses: list[ContentUse] | None) -> None:
    tally.planned += 1
    if uses:
        tally.in_use += 1
        _record(tally, item, "blocked_in_use", reason="in_use", uses=_use_counts(uses))
    else:
        tally.would_trash += 1
        tally.bytes += item.original_bytes
        tally.stored_bytes += item.stored_bytes or 0
        _record(tally, item, "would_trash")


def _refused(tally: _Tally, item: PlannedItem, exc: ContentLifecycleError, sweep: _Sweep) -> None:
    if exc.status == 503:
        # The reference index (or another readiness gate) refuses every delete:
        # stop acting in this sweep; the rest is recorded as not ready.
        sweep.not_ready = True
        tally.not_ready += 1
        _record(tally, item, "not_ready", reason=exc.code)
    elif exc.code == "held":
        tally.held += 1
        _record(tally, item, "held", reason=exc.code)
    elif exc.status in (404, 409):
        tally.changed += 1
        _record(tally, item, "changed", reason=exc.code)
    else:
        tally.failed += 1
        _record(tally, item, "failed", reason=exc.code)


def _record(
    tally: _Tally,
    item: PlannedItem,
    outcome: ItemOutcome,
    *,
    reason: str | None = None,
    uses: list[dict[str, Any]] | None = None,
    trash_id: str | None = None,
    pending: bool = True,
) -> dict[str, Any] | None:
    """An outcome item: removals always, the rest up to the run's item limit.

    ``pending`` items are saved with the run's next page; the others are returned
    for the caller to write in the removal's own transaction.
    """
    if outcome != "trashed":
        if tally.kept_other >= RUN_ITEM_LIMIT:
            tally.truncated += 1
            return None
        tally.kept_other += 1
    tally.next_index += 1
    row = {
        "item_id": f"{tally.run_id}:{tally.next_index:06d}",
        "run_id": tally.run_id,
        "content_kind": item.content_kind,
        "lineage_id": item.lineage_id,
        "target_id": item.target_id,
        "owner_email": item.owner_email,
        "action": item.action,
        "outcome": outcome,
        "reason": reason,
        "uses": uses,
        "trash_id": trash_id,
        "revision": item.revision,
        "original_bytes": item.original_bytes,
    }
    if pending:
        tally.items.append(row)
    return row


def _record_trash(
    tally: _Tally, item: PlannedItem, now: datetime
) -> Callable[[AsyncSession, str], Awaitable[None]]:
    """Write a removal's run item in its Trash transaction."""

    async def record(session: AsyncSession, trash_id: str) -> None:
        row = _record(tally, item, "trashed", trash_id=trash_id, pending=False)
        assert row is not None
        session.add(ContentLifecycleRunItemRow(created_at=now, **row))

    return record


def _record_expiry(
    tally: _Tally, by_target: dict[str, PlannedItem], now: datetime
) -> Callable[[AsyncSession, list[str]], Awaitable[None]]:
    """Write the run items of expired uploads in the expiry transaction."""

    async def record(session: AsyncSession, expired: list[str]) -> None:
        for ref in expired:
            row = _record(tally, by_target[ref], "trashed", pending=False)
            assert row is not None
            session.add(ContentLifecycleRunItemRow(created_at=now, **row))

    return record


def _unchanged(rules: RuleSet, rule_id: str, revision: int) -> bool:
    """Whether ``rule_id`` is still enabled at the revision a sweep planned with."""
    return any(rule.rule_id == rule_id and rule.revision == revision for rule in rules.all())
