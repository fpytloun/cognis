"""Canonical agent-scoped content read authorization.

Ownership and explicit grants are agent scoped. Delegation is work scoped, never
an implicit grant to all content owned by the worker. Conversation/session IDs
describe provenance, not ownership. Callers must supply server-owned identity.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session as DBSession
from sqlalchemy.orm import aliased

from cognis.core.content_projects import (
    ContentAccess,
    content_project_ids,
    human_may_access_project_content,
    person_content_project_ids,
    work_project,
)
from cognis.store.content_liveness import (
    artifact_live_clause,
    artifact_mirror_readable_clause,
    artifact_row_is_live,
    deliverable_readable_clause,
    deliverable_row_is_readable,
)
from cognis.store.managed_lineage import managed_lineage
from cognis.store.models import (
    CONTENT_TRASHED_STATUS,
    RECORDING_CHILD_PURPOSES,
    Agent,
    ArtifactGrantRow,
    ArtifactRecordRow,
    Conversation,
    DeliverableRow,
    KnowledgebaseArtifactRow,
    ProjectAgentRow,
    ProjectRow,
    Session,
    StepRun,
    Task,
)

_FRONTIER_PARAMS = {prefix: f"work_frontier_{prefix[0]}" for prefix in ("s:", "c:", "t:")}


def _work_edges(
    *, owner_email: str, children: Sequence[str] | None = None, frontier: bool = False
) -> Any:
    """Canonical validated provenance edges shared by reads and grant registration.

    ``children`` keeps only edges into those nodes, filtered on the raw indexed
    columns so a reverse walk looks up parents instead of scanning every edge.
    ``frontier`` takes those nodes as execution parameters instead (see
    ``_frontier_params``), so one statement serves every step of a walk.
    """
    s, t, r = Session, Task, StepRun

    def node(prefix: str, column: Any) -> Any:
        return sa.literal(prefix) + column

    def into(prefix: str, column: Any) -> Any:
        if frontier:
            return column.in_(sa.bindparam(_FRONTIER_PARAMS[prefix], expanding=True))
        if children is None:
            return sa.true()
        return column.in_([child[2:] for child in children if child.startswith(prefix)])

    managed = managed_lineage(owner_email=owner_email, name="content_managed_lineage")
    return sa.union(
        sa.select(
            node("c:", s.conversation_id).label("parent"), node("s:", s.session_id).label("child")
        ).where(s.user_email == owner_email, into("s:", s.session_id)),
        *(
            sa.select(node("s:", column), node("s:", s.session_id)).where(
                s.user_email == owner_email, column.is_not(None), into("s:", s.session_id)
            )
            for column in (s.parent_session_id, s.previous_session_id, s.source_session_id)
        ),
        sa.select(
            node("c:", managed.c.controller_conversation_id),
            node("c:", managed.c.target_conversation_id),
        ).where(into("c:", managed.c.target_conversation_id)),
        sa.select(node("s:", t.source_session_id), node("t:", t.task_id)).where(
            t.created_by == owner_email, t.source_session_id.is_not(None), into("t:", t.task_id)
        ),
        sa.select(node("t:", t.task_id), node("s:", r.session_id))
        .join(r, r.task_id == t.task_id)
        .where(t.created_by == owner_email, r.session_id.is_not(None), into("s:", r.session_id)),
        sa.select(
            node("s:", managed.c.controller_session_id),
            node("c:", managed.c.target_conversation_id),
        ).where(
            managed.c.controller_session_id.is_not(None),
            into("c:", managed.c.target_conversation_id),
        ),
    ).cte("content_work_edges")


def _frontier_params(nodes: Sequence[str]) -> dict[str, list[str]]:
    """Execution parameters of ``_work_edges(frontier=True)`` for these child nodes."""
    return {
        name: [node[2:] for node in nodes if node.startswith(prefix)]
        for prefix, name in _FRONTIER_PARAMS.items()
    }


def _work_nodes(*, owner_email: str, agent_id: str, session_id: str | None) -> Any:
    """SQL closure of durable work provenance; UNION also terminates corrupt cycles."""
    edges = _work_edges(owner_email=owner_email)
    reachable = sa.select(
        _work_seeds(owner_email=owner_email, agent_id=agent_id, session_id=session_id).c.node
    ).cte("content_work_scope", recursive=True)
    return reachable.union(
        sa.select(edges.c.child).join(reachable, reachable.c.node == edges.c.parent)
    )


def _work_seeds(*, owner_email: str, agent_id: str, session_id: str | None) -> Any:
    """Work nodes the acting agent session owns directly; provenance starts here."""
    s, c, t = Session, Conversation, Task

    def node(prefix: str, column: Any) -> Any:
        return sa.literal(prefix) + column

    if agent_id.startswith("system:"):
        scope = (
            sa.select(s.artifact_scope_id)
            .where(s.user_email == owner_email, s.agent_id == agent_id, s.session_id == session_id)
            .scalar_subquery()
        )
        system_seeds = sa.select(node("s:", s.session_id).label("node")).where(
            s.user_email == owner_email,
            s.agent_id == agent_id,
            sa.or_(
                s.session_id == session_id,
                sa.and_(scope.is_not(None), s.artifact_scope_id == scope),
            ),
        )
    else:
        primary_seeds = sa.union(
            sa.select(node("c:", c.conversation_id).label("node")).where(
                c.user_email == owner_email, c.agent_id == agent_id
            ),
            sa.select(node("t:", t.task_id).label("node")).where(
                t.created_by == owner_email,
                sa.or_(t.agent_id == agent_id, t.created_by_agent_id == agent_id),
            ),
        )
    # A subquery makes the compound seed a simple SELECT for recursive UNION.
    return system_seeds.subquery() if agent_id.startswith("system:") else primary_seeds.subquery()


# Bounds for the exact-reference ancestor walk: candidates and nodes per edge
# lookup, and total ancestors. The final statement binds each ancestor in up to
# five IN lists, so the limit keeps it well below the driver's 32,767
# parameters. Larger batches use the forward closure instead.
_ANCESTOR_LOOKUP_CHUNK = 1_000
_ANCESTOR_WALK_LIMIT = 2_000


def _candidate_work_starts(*, model: Any, owner_email: str, candidate_ids: Sequence[str]) -> Any:
    """Each candidate's own work nodes, matching the node selection of ``_work_content_ids``."""
    content = aliased(model)
    ref_id = content.artifact_id if model is ArtifactRecordRow else content.deliverable_id
    owned = sa.and_(content.owner_email == owner_email, ref_id.in_(candidate_ids))
    starts = [
        sa.select(
            ref_id.label("content_ref"), (sa.literal("s:") + content.session_id).label("node")
        ).where(owned, content.session_id.is_not(None)),
        sa.select(ref_id, sa.literal("c:") + content.conversation_id).where(
            owned, content.session_id.is_(None), content.conversation_id.is_not(None)
        ),
    ]
    if model is not ArtifactRecordRow:
        step = aliased(StepRun)
        starts.append(
            sa.select(ref_id, sa.literal("t:") + step.task_id)
            .join(step, step.step_run_id == content.step_run_id)
            .where(owned)
        )
    return sa.union(*starts)


def work_ancestor_nodes(
    db: DBSession, *, owner_email: str, nodes: Sequence[str]
) -> list[str] | None:
    """``nodes`` and every work node from which one of them is reachable, or None if too many.

    Discovery only: these statements do not authorize anything. Each step looks
    up the parents of the frontier through indexed columns instead of building
    the owner's whole edge set. Callers re-walk the graph in one statement
    restricted to these nodes (``_work_edges(children=...)``), so an edge
    removed meanwhile still takes effect; on None they use the full closure.
    """
    # Built once: constructing the edge union costs milliseconds of event-loop CPU.
    parents_of = sa.select(_work_edges(owner_email=owner_email, frontier=True).c.parent)
    reached = set(nodes)
    frontier = sorted(reached)
    while frontier:
        parents: set[str] = set()
        for offset in range(0, len(frontier), _ANCESTOR_LOOKUP_CHUNK):
            chunk = frontier[offset : offset + _ANCESTOR_LOOKUP_CHUNK]
            parents.update(db.scalars(parents_of, _frontier_params(chunk)).all())
        frontier = sorted(parents - reached)
        reached.update(frontier)
        if len(reached) > _ANCESTOR_WALK_LIMIT:
            return None
    return sorted(reached)


async def _candidate_ancestor_nodes(
    session: AsyncSession, *, model: Any, owner_email: str, candidate_ids: Sequence[str]
) -> list[str] | None:
    """Every work node from which a candidate's own nodes are reachable, or None if too many."""
    starts = _candidate_work_starts(
        model=model, owner_email=owner_email, candidate_ids=candidate_ids
    ).subquery()
    nodes = list((await session.scalars(sa.select(starts.c.node))).all())
    return await session.run_sync(
        lambda db: work_ancestor_nodes(db, owner_email=owner_email, nodes=nodes)
    )


def _candidate_work_content_ids(
    *,
    model: Any,
    owner_email: str,
    agent_id: str,
    session_id: str | None,
    candidate_ids: Sequence[str],
    ancestor_nodes: Sequence[str],
) -> Any:
    """Exact-reference provenance: walk up from the candidates instead of down from the seeds.

    Content is readable when one of its work nodes is reachable from a seed, which
    is the same as one of the node's ancestors (or the node) being a seed. The
    forward closure covers the agent's whole work history; the reverse walk only
    looks up the candidates' ancestors through indexed columns. Edges are limited
    to the nodes found by ``_candidate_ancestor_nodes``; the walk, edges and seeds
    are evaluated in this one statement, so a concurrent removal still denies.
    UNION terminates corrupt cycles.
    """
    starts = _candidate_work_starts(
        model=model, owner_email=owner_email, candidate_ids=candidate_ids
    ).subquery()
    ancestors = sa.select(starts.c.content_ref, starts.c.node).cte(
        "content_candidate_ancestors", recursive=True
    )
    edges = _work_edges(owner_email=owner_email, children=ancestor_nodes)
    ancestors = ancestors.union(
        sa.select(ancestors.c.content_ref, edges.c.parent).join(
            edges, edges.c.child == ancestors.c.node
        )
    )
    seeds = _work_seeds(owner_email=owner_email, agent_id=agent_id, session_id=session_id)
    return (
        sa.select(ancestors.c.content_ref)
        .where(ancestors.c.node.in_(sa.select(seeds.c.node)))
        .distinct()
        .cte("content_work_outputs")
    )


def _work_content_ids(
    *,
    model: Any,
    nodes: Any,
    owner_email: str,
) -> Any:
    """Join provenance once, with cardinality bounded by distinct content IDs."""
    content = aliased(model)
    ref_id = content.artifact_id if model is ArtifactRecordRow else content.deliverable_id
    # Expose the closure's set cardinality before joining several provenance
    # columns; PostgreSQL otherwise multiplies its recursive row overestimates.
    nodes = sa.select(nodes.c.node).distinct().cte("content_membership_scope")
    sessions = nodes.alias("content_session_scope")
    conversations = nodes.alias("content_conversation_scope")
    stmt = (
        sa.select(ref_id.label("content_ref"))
        .outerjoin(sessions, sessions.c.node == sa.literal("s:") + content.session_id)
        .outerjoin(
            conversations,
            sa.and_(
                content.session_id.is_(None),
                conversations.c.node == sa.literal("c:") + content.conversation_id,
            ),
        )
        .where(content.owner_email == owner_email)
    )
    matches = [sessions.c.node.is_not(None), conversations.c.node.is_not(None)]
    if model is not ArtifactRecordRow:
        step = aliased(StepRun)
        tasks = nodes.alias("content_task_scope")
        stmt = stmt.outerjoin(step, step.step_run_id == content.step_run_id).outerjoin(
            tasks, tasks.c.node == sa.literal("t:") + step.task_id
        )
        matches.append(tasks.c.node.is_not(None))
    # Recursive scope estimates can grow far beyond the actual graph. Deduplicate
    # content IDs after joining so membership is bounded by the content catalog,
    # not planned as a full recursive-scope scan for every candidate row.
    return stmt.where(sa.or_(*matches)).distinct().cte("content_work_outputs")


async def content_read_predicate(
    session: AsyncSession,
    *,
    owner_email: str | None,
    agent_id: str | None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    model: Any = ArtifactRecordRow,
    access: ContentAccess = "read",
    listing: bool = False,
) -> Any:
    """Build the canonical agent access predicate for reads, writes and discovery.

    For the acting person's agent session, content is readable and writable when
    the agent owns it (from any work context), when it is a document of a project
    the agent is assigned to (from any work context), or through an explicit
    share at its level. Reads additionally follow validated work provenance,
    knowledgebase and input grants. ``listing`` narrows project documents to the
    acting work's project for default discovery listings; exact references never
    pass it.
    """
    return await _content_read_predicate(
        session,
        owner_email=owner_email,
        agent_id=agent_id,
        conversation_id=conversation_id,
        session_id=session_id,
        model=model,
        access=access,
        include_work_provenance=access != "write",
        listing=listing,
    )


async def readable_artifact_ids(
    session: AsyncSession,
    artifact_ids: Sequence[str],
    *,
    owner_email: str | None,
    agent_id: str | None = None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    include_tombstones: bool = False,
) -> set[str]:
    """Authorize exact artifact references, including their expiration fence.

    Only readable revisions qualify. ``include_tombstones`` also authorizes
    revisions that are no longer readable, for a caller that renders a
    placeholder from their metadata and never serves their content.
    """
    return await _readable_content_ids(
        session,
        artifact_ids,
        model=ArtifactRecordRow,
        owner_email=owner_email,
        agent_id=agent_id,
        conversation_id=conversation_id,
        session_id=session_id,
        include_tombstones=include_tombstones,
    )


async def readable_deliverable_ids(
    session: AsyncSession,
    deliverable_ids: Sequence[str],
    *,
    owner_email: str | None,
    agent_id: str | None = None,
    conversation_id: str | None = None,
    session_id: str | None = None,
) -> set[str]:
    """Authorize exact document references through the canonical content rules."""
    return await _readable_content_ids(
        session,
        deliverable_ids,
        model=DeliverableRow,
        owner_email=owner_email,
        agent_id=agent_id,
        conversation_id=conversation_id,
        session_id=session_id,
    )


async def _readable_content_ids(
    session: AsyncSession,
    content_ids: Sequence[str],
    *,
    model: type[ArtifactRecordRow] | type[DeliverableRow],
    owner_email: str | None,
    agent_id: str | None,
    conversation_id: str | None,
    session_id: str | None,
    include_tombstones: bool = False,
) -> set[str]:
    """Authorize exact references without computing lineage for direct grants.

    The first pass is a strict subset of the canonical predicate. Only unresolved
    IDs need its recursive provenance branch; both passes retain the same actor,
    project, knowledgebase, and grant rules. No authorization result is cached.
    """
    remaining = set(content_ids)
    ref_id = (
        ArtifactRecordRow.artifact_id
        if model is ArtifactRecordRow
        else DeliverableRow.deliverable_id
    )
    readable = (
        sa.true()
        if include_tombstones
        else sa.and_(artifact_live_clause(), artifact_mirror_readable_clause())
    )
    available = (
        sa.and_(
            readable,
            sa.or_(
                ArtifactRecordRow.expires_at.is_(None),
                ArtifactRecordRow.expires_at > sa.func.now(),
            ),
            # Derived recording content is resolved only through its recording (D21).
            sa.or_(
                ArtifactRecordRow.purpose.is_(None),
                ArtifactRecordRow.purpose.not_in(RECORDING_CHILD_PURPOSES),
            ),
        )
        if model is ArtifactRecordRow
        else deliverable_readable_clause()
    )
    allowed: set[str] = set()
    for include_work_provenance in (False, True):
        if not remaining:
            break
        predicate = await _content_read_predicate(
            session,
            owner_email=owner_email,
            agent_id=agent_id,
            conversation_id=conversation_id,
            session_id=session_id,
            model=model,
            access="read",
            include_work_provenance=include_work_provenance,
            candidate_ids=sorted(remaining),
        )
        found = set(
            (
                await session.scalars(
                    sa.select(ref_id).where(
                        ref_id.in_(sorted(remaining)),
                        predicate,
                        available,
                    )
                )
            ).all()
        )
        allowed.update(found)
        remaining.difference_update(found)
    return allowed


async def _content_read_predicate(
    session: AsyncSession,
    *,
    owner_email: str | None,
    agent_id: str | None,
    conversation_id: str | None,
    session_id: str | None,
    model: Any,
    access: ContentAccess,
    include_work_provenance: bool,
    candidate_ids: Sequence[str] | None = None,
    listing: bool = False,
) -> Any:
    owned, outputs = await _owned_content_predicates(
        session,
        owner_email=owner_email,
        agent_id=agent_id,
        conversation_id=conversation_id,
        session_id=session_id,
        model=model,
        include_work_provenance=include_work_provenance,
        candidate_ids=candidate_ids,
    )
    project_ids = await content_project_ids(
        session,
        user_email=owner_email,
        agent_id=agent_id,
        conversation_id=conversation_id,
        session_id=session_id,
        access=access,
        listing=listing,
    )
    ref_id = model.artifact_id if model is ArtifactRecordRow else model.deliverable_id
    explicit = sa.exists().where(
        ArtifactGrantRow.owner_email == owner_email,
        ArtifactGrantRow.content_ref == ref_id,
        ArtifactGrantRow.agent_id == agent_id,
        ArtifactGrantRow.source == "explicit",
    )
    if access == "write":
        # Read provenance, KB and worker-input grants never become write grants.
        # ``owned`` also validates the current acting identity.
        person_projects = await person_content_project_ids(
            session, user_email=owner_email, access="write"
        )
        writable = sa.or_(
            _owner_agent_rule(
                owned, model=model, agent_id=agent_id, person_projects=person_projects
            ),
            sa.and_(
                owned,
                explicit.where(ArtifactGrantRow.permission == "write"),
                _within_person_projects(model, person_projects),
            ),
        )
        return sa.or_(writable, model.project_id.in_(project_ids))
    if agent_id:
        retained_projects: Any = sa.false()
        # Project permission is independent of which documents exist. Keep
        # retained-output checks on the final candidate row rather than
        # scanning the whole content catalog while building its predicate.
        person_projects = await person_content_project_ids(
            session, user_email=owner_email, access="read"
        )
        if owner_email:
            context = await work_project(
                session,
                user_email=owner_email,
                agent_id=agent_id,
                conversation_id=conversation_id,
                session_id=session_id,
            )
            if context.project_id:
                outputs = sa.and_(outputs, model.project_id == context.project_id)
            # Assignment is needed to browse a project, not to retain specific
            # descendant results. Explicit/KB/input grants do not qualify.
            retained_projects = _prefer_direct_access(
                _owner_agent_rule(
                    owned, model=model, agent_id=agent_id, person_projects=person_projects
                ),
                sa.and_(outputs, model.project_id.in_(person_projects)),
            )
        owned = sa.or_(
            sa.and_(owned, model.project_id.is_(None)),
            retained_projects,
            sa.and_(owned, explicit, _within_person_projects(model, person_projects)),
        )
    if not project_ids:
        return owned
    return sa.or_(owned, model.project_id.in_(project_ids))


def _owner_agent_rule(
    owned: Any, *, model: Any, agent_id: str | None, person_projects: Sequence[str]
) -> Any:
    """The one owner rule: an agent reads and revises the content it owns.

    It holds from any work context of the same person, with or without a
    project. Project scope can add access for other agents but never removes
    this. ``owned`` binds the row to the acting person and validates the acting
    identity (active agent, its own conversation, a use grant for a shared
    agent). A project document also needs the person's current role on its own
    active project (``person_projects``). Ownership is lineage-wide. Specialist
    sessions (``system:`` agents) own nothing and keep their session scope.
    """
    if not agent_id or agent_id.startswith("system:"):
        return sa.false()
    return sa.and_(
        owned,
        model.owner_agent_id == agent_id,
        _within_person_projects(model, person_projects),
    )


def _within_person_projects(model: Any, person_projects: Sequence[str]) -> Any:
    """Cap agent access to a project document by the person's role on that project."""
    return sa.or_(model.project_id.is_(None), model.project_id.in_(person_projects))


def _prefer_direct_access(direct: Any, fallback: Any) -> Any:
    """Skip provenance when current direct access already admits the row."""
    # Retain direct in the fallback so SQL UNKNOWN has the same OR semantics.
    return sa.case((direct, sa.true()), else_=sa.or_(fallback, direct))


async def _owned_content_predicates(
    session: AsyncSession,
    *,
    owner_email: str | None,
    agent_id: str | None,
    conversation_id: str | None,
    session_id: str | None,
    model: Any,
    include_work_provenance: bool,
    candidate_ids: Sequence[str] | None,
) -> tuple[Any, Any]:
    if not owner_email:
        return sa.false(), sa.false()
    conversation = None
    if conversation_id:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is None or conversation.user_email != owner_email:
            return sa.false(), sa.false()
        agent_id = agent_id or conversation.agent_id
        if not agent_id.startswith("system:") and conversation.agent_id != agent_id:
            return sa.false(), sa.false()
    if not agent_id:
        return sa.false(), sa.false()
    if agent_id.startswith("system:"):
        current = await session.get(Session, session_id) if session_id else None
        if current is None or current.user_email != owner_email or current.agent_id != agent_id:
            return sa.false(), sa.false()
        if conversation_id and current.conversation_id != conversation_id:
            return sa.false(), sa.false()
    else:
        agent = await session.get(Agent, agent_id)
        if agent is None or agent.status != "active":
            return sa.false(), sa.false()
        if agent.owner_email != owner_email:
            from cognis.core.project_access import (
                resolve_agent_use_grant,
                resolve_effective_project_id,
            )

            project_id = await resolve_effective_project_id(
                session, conversation=conversation, agent_id=agent_id, user_email=owner_email
            )
            if (
                await resolve_agent_use_grant(
                    session, agent_id=agent_id, user_email=owner_email, project_id=project_id
                )
                is None
            ):
                return sa.false(), sa.false()
            # The grant permits using the agent, not reading its owner's content.
            # All content rules below remain scoped to the acting user's email.
    ref_id = model.artifact_id if model is ArtifactRecordRow else model.deliverable_id
    rules = []
    output_rules = []
    provenance = None
    if include_work_provenance:
        ancestor_nodes = (
            await _candidate_ancestor_nodes(
                session, model=model, owner_email=owner_email, candidate_ids=candidate_ids
            )
            if candidate_ids is not None and len(candidate_ids) <= _ANCESTOR_LOOKUP_CHUNK
            else None
        )
        if candidate_ids is not None and ancestor_nodes is not None:
            content_ids = _candidate_work_content_ids(
                model=model,
                owner_email=owner_email,
                agent_id=agent_id,
                session_id=session_id,
                candidate_ids=candidate_ids,
                ancestor_nodes=ancestor_nodes,
            )
            provenance = ref_id.in_(sa.select(content_ids.c.content_ref))
        else:
            nodes = _work_nodes(owner_email=owner_email, agent_id=agent_id, session_id=session_id)
            content_ids = _work_content_ids(model=model, nodes=nodes, owner_email=owner_email)
            provenance = ref_id.in_(sa.select(content_ids.c.content_ref))
    if agent_id.startswith("system:"):
        assert current is not None
        scope_recipient = f"scope:{current.artifact_scope_id or current.session_id}"
        grant = sa.exists().where(
            ArtifactGrantRow.owner_email == owner_email,
            ArtifactGrantRow.content_ref == ref_id,
            ArtifactGrantRow.agent_id == scope_recipient,
        )
        rules.append(grant)
        output_rules.append(grant.where(ArtifactGrantRow.source == "output"))
    if not agent_id.startswith("system:"):
        grant = sa.exists().where(
            ArtifactGrantRow.owner_email == owner_email,
            ArtifactGrantRow.content_ref == ref_id,
            ArtifactGrantRow.agent_id == agent_id,
        )
        rules.extend([model.owner_agent_id == agent_id, grant])
        output_rules.append(grant.where(ArtifactGrantRow.source == "output"))
    from cognis.knowledgebase.access import (
        KnowledgebaseAccessContext,
        list_available_knowledgebases,
    )

    kb_agent_id: str | None = agent_id
    if agent_id.startswith("system:"):
        assert current is not None
        from cognis.core.artifact_entitlements import effective_kb_agent

        kb_agent_id = await session.run_sync(effective_kb_agent, current)
    if kb_agent_id:
        knowledgebases = await list_available_knowledgebases(
            session,
            context=KnowledgebaseAccessContext(actor_email=owner_email, agent_id=kb_agent_id),
        )
        if knowledgebases:
            rules.append(
                sa.exists().where(
                    KnowledgebaseArtifactRow.artifact_id == ref_id,
                    KnowledgebaseArtifactRow.knowledgebase_id.in_(
                        [kb.knowledgebase_id for kb in knowledgebases]
                    ),
                    KnowledgebaseArtifactRow.status.not_in(("deleted", "detached", "removed")),
                )
            )
    readable = sa.or_(*rules)
    outputs = sa.or_(*output_rules)
    if provenance is not None:
        readable = _prefer_direct_access(readable, provenance)
        outputs = _prefer_direct_access(outputs, provenance)
    return (
        sa.and_(model.owner_email == owner_email, readable),
        sa.and_(model.owner_email == owner_email, outputs),
    )


async def artifact_authorized_for_conversation(
    session: AsyncSession,
    *,
    artifact: Any | None,
    owner_email: str | None,
    conversation_id: str | None,
    agent_id: str | None = None,
    session_id: str | None = None,
) -> bool:
    """Authorize persisted artifact bytes without loading them."""
    if artifact is None or not artifact_row_is_live(artifact):
        return False
    expires = artifact.expires_at
    if expires is not None and expires.replace(tzinfo=expires.tzinfo or UTC) <= datetime.now(UTC):
        return False
    allowed = await readable_artifact_ids(
        session,
        [artifact.artifact_id],
        owner_email=owner_email,
        conversation_id=conversation_id,
        agent_id=agent_id,
        session_id=session_id,
    )
    return artifact.artifact_id in allowed


def artifact_row_unavailable(row: Any) -> bool:
    """Return whether no agent may read or revise this artifact row at all.

    Non-live and expired artifacts and recording children are outside every
    agent access rule, whoever owns them.
    """
    expires = row.expires_at
    return bool(
        not artifact_row_is_live(row)
        or row.purpose in RECORDING_CHILD_PURPOSES
        or (
            expires is not None
            and expires.replace(tzinfo=expires.tzinfo or UTC) <= datetime.now(UTC)
        )
    )


async def content_access_denial(
    session: AsyncSession,
    ref_id: str,
    *,
    user_email: str | None,
    agent_id: str | None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    access: ContentAccess = "read",
    scope_task_id: str | None = None,
) -> str | None:
    """Explain why the acting agent may not read or revise content its person can see.

    The person sees their own content and the documents of projects where they
    hold a view role. Returns None when ``ref_id`` does not exist, is deleted
    or expired, is in fact accessible, or is another person's content outside
    such a project. Callers then keep reporting not found, so content the
    person cannot see is never confirmed to exist.
    """
    if not user_email or not agent_id:
        return None
    model: Any = DeliverableRow if ref_id.startswith("dlv_") else ArtifactRecordRow
    row = await session.get(model, ref_id)
    if row is None:
        return None
    project_id = row.project_id
    if row.owner_email != user_email and not (
        project_id
        and await human_may_access_project_content(
            session, project_id=project_id, user_email=user_email, access="read"
        )
    ):
        return None
    if row.status == CONTENT_TRASHED_STATUS and access == "read":
        # Revisions onto a trashed document stay supersedes_not_found.
        from cognis.core.content_lifecycle import trashed_content_notice

        notice = await trashed_content_notice(session, ref_id, user_email)
        return f"Access denied: {notice} Its owner can restore it." if notice else None
    if model is ArtifactRecordRow and artifact_row_unavailable(row):
        return None
    if model is DeliverableRow and not deliverable_row_is_readable(row):
        return None
    verb = "read" if access == "read" else "revise"
    if access == "read" and model is ArtifactRecordRow:
        granted = await artifact_authorized_for_conversation(
            session,
            artifact=row,
            owner_email=user_email,
            conversation_id=conversation_id,
            agent_id=agent_id,
            session_id=session_id,
        )
    elif access == "read":
        from cognis.core.content_refs import authorize_deliverable_access

        readable = await authorize_deliverable_access(
            session,
            row,
            user_email,
            accessor_conversation_id=conversation_id,
            accessor_agent_id=agent_id,
            accessor_session_id=session_id,
        )
        if (
            readable is not None
            and scope_task_id is not None
            and (readable.task is None or readable.task.task_id != scope_task_id)
        ):
            return (
                f"Access denied: {ref_id} is not an output of task {scope_task_id}; "
                "this chat continues that task and reads only its outputs."
            )
        granted = readable is not None
    else:
        predicate = await content_read_predicate(
            session,
            owner_email=user_email,
            agent_id=agent_id,
            conversation_id=conversation_id,
            session_id=session_id,
            model=model,
            access="write",
        )
        key = model.artifact_id if model is ArtifactRecordRow else model.deliverable_id
        granted = bool(await session.scalar(sa.select(key).where(key == ref_id, predicate)))
    if granted:
        return None
    project = await session.get(ProjectRow, project_id) if project_id else None
    project_cause = None
    if project is not None and project.status != "active":
        project_cause = f"its project {project_id} is {project.status}"
    elif project_id and not await human_may_access_project_content(
        session, project_id=project_id, user_email=user_email, access=access
    ):
        role = "view" if access == "read" else "write"
        project_cause = f"the acting person has no {role} role in its project {project_id}"
    if row.owner_agent_id == agent_id:
        cause = project_cause or "this session cannot act with the owner agent's access"
        return f"Access denied: agent '{agent_id}' owns {ref_id} but may not {verb} it: {cause}."
    assigned = bool(
        project_id
        and await session.scalar(
            sa.select(ProjectAgentRow.agent_id).where(
                ProjectAgentRow.project_id == project_id, ProjectAgentRow.agent_id == agent_id
            )
        )
    )
    if assigned:
        cause = project_cause or f"the agent is not usable in project {project_id}"
        return (
            f"Access denied: agent '{agent_id}' is assigned to project {project_id} of "
            f"{ref_id} but may not {verb} it: {cause}."
        )
    if row.owner_email != user_email:
        owner = "another person"
    elif row.owner_agent_id:
        owner = f"agent '{row.owner_agent_id}'"
    else:
        owner = "the person, not an agent"
    place = f"in project {project_id}" if project_id else "as a private document"
    shares = set(
        await session.scalars(
            sa.select(ArtifactGrantRow.permission).where(
                ArtifactGrantRow.owner_email == user_email,
                ArtifactGrantRow.content_ref == ref_id,
                ArtifactGrantRow.agent_id == agent_id,
                ArtifactGrantRow.source == "explicit",
            )
        )
    )
    if shares and project_cause:
        return (
            f"Access denied: agent '{agent_id}' has a share of {ref_id} but may not {verb} it: "
            f"{project_cause}."
        )
    if access == "write" and shares == {"read"}:
        return (
            f"Access denied: {ref_id} is owned by {owner} {place} and agent '{agent_id}' "
            "has a read-only share of it. Ask its owner for a write share."
        )
    if shares:
        return (
            f"Access denied: agent '{agent_id}' has a share of {ref_id} but this session "
            "cannot act with it."
        )
    allowed = "an agent it is shared with" if access == "read" else "an agent with a write share"
    if project_id:
        allowed += f", or an agent assigned to project {project_id}"
    return (
        f"Access denied: {ref_id} is owned by {owner} {place} and agent '{agent_id}' has no "
        f"{verb} access to it. Only its owner agent, {allowed} can {verb} it."
    )


async def unavailable_content_message(
    session_factory: Any,
    ref_id: str,
    *,
    user_email: str | None,
    agent_id: str | None,
    conversation_id: str | None = None,
    session_id: str | None = None,
    scope_task_id: str | None = None,
    resolved_ref_id: str | None = None,
) -> str:
    """Return the read error for an unavailable reference: the denial reason or not found.

    ``resolved_ref_id`` is the revision a latest lookup resolved ``ref_id`` to.
    """
    async with session_factory() as session:
        denial = await content_access_denial(
            session,
            resolved_ref_id or ref_id,
            user_email=user_email,
            agent_id=agent_id,
            conversation_id=conversation_id,
            session_id=session_id,
            scope_task_id=scope_task_id,
        )
    return denial or f"Artifact not found: {ref_id}"
