"""The SQL superset never drops a match: SQL narrowing plus exact evaluation equals
exact evaluation alone, on random condition trees over random content (SQLite and
PostgreSQL). Exact translations must also agree with Python row for row.
"""

from __future__ import annotations

import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import TypeAdapter

from cognis.core.content_lifecycle_facts import load_candidates, superset_clause
from cognis.core.content_lifecycle_rules import Condition, evaluate
from cognis.core.content_references import EXTRACTOR_VERSION
from cognis.store.feedback_models import FeedbackShareRow, FeedbackSubjectRow
from cognis.store.models import (
    ArtifactRecordRow,
    ChatAttachmentRow,
    ContentAccessRow,
    ContentLabelRow,
    DeliverableRow,
    DocumentFavorite,
    DocumentUserGrant,
    Setting,
)
from tests.unit.content_trash_env import (
    AGENT,
    CHAT,
    OTHER,
    OWNER,
    PROJECT,
    trash_env,  # noqa: F401 - fixture
)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
TRACKING_START = NOW - timedelta(days=100)
TREES = 160
_CONDITION = TypeAdapter(Condition)

KINDS = ["image", "file", "audio"]
PURPOSES = ["artifact_write", "chat_input", "user_artifact"]
MIMES = ["image/png", "image/jpeg", "application/pdf", "text/plain", "IMAGE/PNG"]
NAMES = ["Holiday.png", "holiday-2.png", "Über.pdf", "thesis draft.txt", "notes", "ünder.png"]
TITLES = ["Thesis", "thesis notes", "Journal", "Über Report", "Weekly [draft]", None]
LABEL_KEYS = ["keep", "project", "app"]
LABEL_VALUES = ["thesis", "Thesis", "journal", "x"]
DAYS = [1, 5, 10, 31, 90, 120, 200, 400]


def _stamp(rng: random.Random) -> datetime:
    return NOW - timedelta(days=rng.choice(DAYS), hours=rng.randint(0, 23))


async def _seed(env: Any, rng: random.Random) -> None:
    async with env.factory() as session:
        session.add(
            Setting(
                key="internal.content_access_tracking_started_at",
                value=TRACKING_START.isoformat(),
                category="internal",
            )
        )
        for index in range(36):
            lineage = f"art_{uuid.uuid4().hex}"
            upload = index % 6 == 0
            revisions = 1 if upload else rng.randint(1, 3)
            owner = rng.choice([OWNER, OTHER])
            for number in range(1, revisions + 1):
                ref = lineage if number == 1 else f"art_{uuid.uuid4().hex}"
                session.add(
                    ArtifactRecordRow(
                        artifact_id=ref,
                        namespace="artifacts",
                        object_id=ref,
                        filename=rng.choice(NAMES),
                        owner_email=owner,
                        owner_agent_id=rng.choice([AGENT, None]),
                        author_agent_id=rng.choice([AGENT, None]),
                        author_email=rng.choice([OWNER, None]),
                        conversation_id=rng.choice([CHAT, None]),
                        message_role=rng.choice(["user", None]),
                        purpose=rng.choice(PURPOSES),
                        kind=rng.choice(KINDS),
                        mime_type=rng.choice(MIMES),
                        size_bytes=rng.choice([0, 512, 2048, 10_000]),
                        stored_bytes=rng.choice([None, 300, 5000]),
                        status="temporary" if upload else rng.choice(["attached", "saved"]),
                        lineage_id=lineage,
                        revision=number,
                        project_id=rng.choice([PROJECT, None]),
                        created_at=_stamp(rng) + timedelta(minutes=number),
                        updated_at=NOW,
                    )
                )
            await session.flush()
            if rng.random() < 0.3:
                session.add(ChatAttachmentRow(conversation_id=CHAT, artifact_id=lineage))
            await _document_metadata(session, rng, "artifact", lineage, owner)
        for _ in range(24):
            lineage = f"dlv_{uuid.uuid4().hex}"
            owner = rng.choice([OWNER, OTHER])
            previous = None
            for number in range(1, rng.randint(1, 3) + 1):
                ref = lineage if number == 1 else f"dlv_{uuid.uuid4().hex}"
                fmt = rng.choice(["markdown", "rich"])
                session.add(
                    DeliverableRow(
                        deliverable_id=ref,
                        owner_email=owner,
                        owner_agent_id=AGENT,
                        author_agent_id=rng.choice([AGENT, None]),
                        conversation_id=rng.choice([CHAT, None]),
                        lineage_id=lineage,
                        revision=number,
                        supersedes_deliverable_id=previous,
                        project_id=rng.choice([PROJECT, None]),
                        storage_object_id=ref,
                        content_mime="text/markdown",
                        content_size=rng.choice([10, 900, 5000]),
                        rich_size=rng.choice([None, 300]) if fmt == "rich" else None,
                        content_hash="0" * 64,
                        format=fmt,
                        title=rng.choice(TITLES),
                        render_metadata={"presentation": rng.choice([None, "dashboard", "pulse"])},
                        stored_bytes=rng.choice([None, 700]),
                        status="delivered",
                        references_version=EXTRACTOR_VERSION,
                        created_at=_stamp(rng) + timedelta(minutes=number),
                        updated_at=NOW,
                    )
                )
                previous = ref
                await session.flush()
            await _document_metadata(session, rng, "deliverable", lineage, owner)
        await session.commit()


async def _document_metadata(
    session: Any, rng: random.Random, kind: str, lineage: str, owner: str
) -> None:
    for key in rng.sample(LABEL_KEYS, rng.randint(0, 2)):
        session.add(
            ContentLabelRow(kind=kind, lineage_id=lineage, key=key, value=rng.choice(LABEL_VALUES))
        )
    if rng.random() < 0.6:
        session.add(
            ContentAccessRow(
                kind=kind,
                lineage_id=lineage,
                last_accessed_at=_stamp(rng),
                last_actor_kind="person",
            )
        )
    if rng.random() < 0.3:
        session.add(DocumentFavorite(user_email=owner, kind=kind, lineage_id=lineage))
    if rng.random() < 0.3:
        session.add(
            DocumentUserGrant(
                kind=kind,
                lineage_id=lineage,
                principal_email=OTHER if owner == OWNER else OWNER,
                owner_email=owner,
                revoked=rng.random() < 0.3,
            )
        )
    if rng.random() < 0.3:
        subject = f"fsub_{uuid.uuid4().hex}"
        session.add(
            FeedbackSubjectRow(
                subject_id=subject,
                source_key=subject,
                owner_email=owner,
                source={"content_ref": lineage},
                content_digest="0",
                lineage_id=lineage,
            )
        )
        await session.flush()
        session.add(
            FeedbackShareRow(
                share_id=f"fsh_{uuid.uuid4().hex}",
                subject_id=subject,
                owner_email=owner,
                token_hash=uuid.uuid4().hex,
                source={"content_ref": lineage},
                content_digest="0",
                expires_at=NOW + timedelta(days=rng.choice([-1, 5])),
                revoked=rng.random() < 0.3,
            )
        )


def _leaf(rng: random.Random) -> dict[str, Any]:
    choice = rng.randrange(17)
    if choice == 0:
        return {
            "field": rng.choice(["kind", "purpose", "format", "presentation", "status"]),
            "op": rng.choice(["eq", "ne"]),
            "value": rng.choice([*KINDS, *PURPOSES, "rich", "dashboard", "attached"]),
        }
    if choice == 1:
        return {
            "field": rng.choice(["kind", "purpose", "content_kind"]),
            "op": rng.choice(["in", "not_in"]),
            "value": rng.sample([*KINDS, *PURPOSES, "artifact", "deliverable"], 2),
        }
    if choice == 2:
        return {
            "field": "mime_type",
            "op": "glob",
            "value": rng.choice(["image/*", "IMAGE/*", "image/p?g", "*pdf", "text/plain"]),
            "case_insensitive": rng.random() < 0.3,
        }
    if choice == 3:
        return {
            "field": rng.choice(["filename", "title"]),
            "op": "glob",
            "value": rng.choice(["Holi*", "holi*", "*.png", "Über*", "Weekly [draft]", "*"]),
            "case_insensitive": rng.random() < 0.4,
        }
    if choice == 4:
        return {
            "field": rng.choice(["filename", "title"]),
            "op": "regex",
            "value": rng.choice([r"^thesis\b", r"(?i)über", r"\.png$", r"\[draft\]"]),
            "case_insensitive": rng.random() < 0.4,
        }
    if choice == 5:
        op = rng.choice(["eq", "in"])
        return {
            "field": rng.choice(["filename", "title"]),
            "op": op,
            "value": rng.choice([*NAMES, "Thesis"])
            if op == "eq"
            else rng.sample([*NAMES, "Thesis", "thesis notes"], 2),
            "case_insensitive": rng.random() < 0.3,
        }
    if choice == 6:
        field = rng.choice(
            [
                "project_id",
                "conversation_id",
                "owner_agent_id",
                "author_agent_id",
                "author_email",
                "origin",
            ]
        )
        op = rng.choice(["eq", "in", "not_in", "exists"])
        values = [PROJECT, CHAT, AGENT, OWNER, "person", "agent", "upload"]
        value = (
            None
            if op == "exists"
            else (rng.choice(values) if op == "eq" else rng.sample(values, 3))
        )
        return {"field": field, "op": op, **({} if value is None else {"value": value})}
    if choice == 7:
        return {
            "field": "owner_email",
            "op": rng.choice(["eq", "glob", "regex"]),
            "value": rng.choice([OWNER, "owner@*", "^other@"]),
        }
    if choice == 8:
        key = f"label.{rng.choice(LABEL_KEYS)}"
        op = rng.choice(["exists", "missing"])
        return {"field": key, "op": op}
    if choice == 9:
        key = f"label.{rng.choice(LABEL_KEYS)}"
        op = rng.choice(["eq", "in", "glob", "regex"])
        value: Any = {
            "eq": rng.choice(LABEL_VALUES),
            "in": rng.sample(LABEL_VALUES, 2),
            "glob": rng.choice(["th*", "Th*", "j?urnal"]),
            "regex": rng.choice(["^th", "nal$"]),
        }[op]
        return {"field": key, "op": op, "value": value, "case_insensitive": rng.random() < 0.3}
    if choice in (10, 11):
        field = rng.choice(
            ["size_bytes", "total_bytes", "stored_bytes", "revision_count", "revision_number"]
        )
        op = rng.choice(["lt", "le", "gt", "ge", "between"])
        if op == "between":
            low = rng.choice([0, 1, 2, 500, 900])
            return {"field": field, "op": op, "value": [low, low + rng.choice([0, 1, 4000])]}
        return {"field": field, "op": op, "value": rng.choice([0, 1, 2, 3, 512, 2048, 5000])}
    if choice in (12, 13):
        return {
            "field": rng.choice(["created_age", "modified_age", "access_age"]),
            "op": rng.choice(["older_than", "newer_than"]),
            "value": rng.choice(["1d", "30d", "90d", "2400h", "13w", "200d"]),
        }
    return {
        "field": rng.choice(
            ["is_shared", "has_public_link", "is_favorite", "in_project", "chat_attachment"]
        ),
        "op": "eq",
        "value": rng.random() < 0.5,
    }


def _tree(rng: random.Random, depth: int = 0) -> dict[str, Any]:
    if depth >= 3 or rng.random() < 0.35:
        return _leaf(rng)
    group = rng.choice(["all", "any", "not"])
    if group == "not":
        return {"not": _tree(rng, depth + 1)}
    return {group: [_tree(rng, depth + 1) for _ in range(rng.randint(1, 3))]}


@pytest.mark.asyncio
async def test_sql_superset_never_drops_a_match(trash_env) -> None:  # noqa: F811
    rng = random.Random(4242)
    await _seed(trash_env, rng)
    classes = [("artifact", False), ("deliverable", False), ("artifact", True)]
    async with trash_env.factory() as session:
        everything = {
            spec: await load_candidates(
                session, spec[0], upload=spec[1], now=NOW, started=TRACKING_START, limit=10_000
            )
            for spec in classes
        }
    assert sum(len(found) for found in everything.values()) >= 50
    exact_trees = matched = 0
    for _ in range(TREES):
        tree = _CONDITION.validate_python(_tree(rng))
        exactness: list[bool] = []

        def where(columns: Any, tree: Any = tree, exactness: list[bool] = exactness) -> Any:
            clause, exact = superset_clause(tree, columns, NOW)
            exactness.append(exact)
            return clause

        for spec, candidates in everything.items():
            truth = {c.facts.lineage_id for c in candidates if evaluate(tree, c.facts, NOW)}
            async with trash_env.factory() as session:
                narrowed = await load_candidates(
                    session,
                    spec[0],
                    upload=spec[1],
                    now=NOW,
                    started=TRACKING_START,
                    where=where,
                    limit=10_000,
                )
            admitted = {c.facts.lineage_id for c in narrowed}
            assert truth <= admitted, (tree, truth - admitted)
            assert {c.facts.lineage_id for c in narrowed if evaluate(tree, c.facts, NOW)} == truth
            if exactness[-1]:
                assert admitted == truth, (tree, admitted ^ truth)
            matched += len(truth)
        exact_trees += exactness[-1]
    # The random trees exercise both exact and inexact translations and real matches.
    assert 0 < exact_trees < TREES
    assert matched >= TREES
