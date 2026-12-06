"""Two replicas on one PostgreSQL database: one sweep holds the lease, and sweeps that
overlap after a lease loss never remove anything twice."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import schema as sa_schema
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from cognis.core.content_lifecycle import ContentLifecycleService
from cognis.core.content_lifecycle_rule_service import ContentLifecycleRuleService, RuleViewer
from cognis.core.content_lifecycle_rules import LifecycleRuleInput
from cognis.store.coordination import DatabaseLeaseStore
from cognis.store.database import create_session_factory
from cognis.store.models import ContentLifecycleRunRow, ContentTrashRow, Setting
from tests.unit.content_trash_env import OWNER, build_env

RULE = LifecycleRuleInput.model_validate(
    {
        "name": "Old images",
        "state": "active",
        "conditions": {"field": "kind", "op": "eq", "value": "image"},
        "action": {"type": "trash_documents"},
    }
)


@asynccontextmanager
async def _two_replicas(tmp_path: Path) -> AsyncIterator[tuple[Any, list[Any]]]:
    """A seeded schema and two independent engines (replicas) on it."""
    database_url = os.environ.get("COGNIS_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("COGNIS_TEST_POSTGRES_URL is not configured")
    url = make_url(database_url).set(drivername="postgresql+asyncpg")
    schema = f"lifecycle_{uuid.uuid4().hex}"
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(sa_schema.CreateSchema(schema))
    settings = {"server_settings": {"search_path": schema}}
    engines = [create_async_engine(url, connect_args=settings) for _ in range(2)]
    try:
        env = await build_env(tmp_path, engine=engines[0])
        factories = [env.factory, create_session_factory(engines[1])]
        async with env.factory() as session:
            session.add(Setting(key="content.lifecycle_enabled", value=True, category="content"))
            await session.commit()
        yield env, factories
    finally:
        for engine in engines:
            await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(sa_schema.DropSchema(schema, cascade=True))
        await admin.dispose()


def _replica(env: Any, factory: Any, now: datetime, **extra: Any) -> ContentLifecycleRuleService:
    lifecycle = ContentLifecycleService(session_factory=factory, artifact_store=env.store)
    return ContentLifecycleRuleService(
        session_factory=factory, lifecycle=lifecycle, clock=lambda: now, **extra
    )


async def _entries_per_image(env: Any, images: list[str]) -> list[int]:
    async with env.factory() as session:
        result = await session.execute(
            sa.select(ContentTrashRow.lineage_id, sa.func.count()).group_by(
                ContentTrashRow.lineage_id
            )
        )
        counts = {lineage: int(count) for lineage, count in result.tuples()}
    return [counts.get(ref, 0) for ref in images]


async def test_two_replicas_share_one_lease_and_sweep_once(tmp_path):
    async with _two_replicas(tmp_path) as (env, factories):
        images = [await env.file() for _ in range(4)]
        now = datetime.now(UTC) + timedelta(days=10)
        replicas = [
            _replica(
                env,
                factory,
                now,
                lease_store=DatabaseLeaseStore(factory),
                interval_seconds=0.05,
            )
            for factory in factories
        ]
        await replicas[0].create_rule(RuleViewer(email=OWNER), RULE)
        for replica in replicas:
            await replica.start()
        try:
            async with asyncio.timeout(30):
                while await _entries_per_image(env, images) != [1, 1, 1, 1]:
                    await asyncio.sleep(0.05)
            # Both replicas keep ticking; the sweep is not due again for an hour.
            await asyncio.sleep(1.0)
        finally:
            for replica in replicas:
                await replica.stop()
        async with env.factory() as session:
            sweeps = list(await session.scalars(sa.select(ContentLifecycleRunRow.sweep_id)))
        assert len(sweeps) == 1
        assert await _entries_per_image(env, images) == [1, 1, 1, 1]
        assert [await env.status(ref) for ref in images] == ["trashed"] * 4


async def test_overlapping_sweeps_never_remove_anything_twice(tmp_path):
    async with _two_replicas(tmp_path) as (env, factories):
        images = [await env.file() for _ in range(6)]
        now = datetime.now(UTC) + timedelta(days=10)
        replicas = [_replica(env, factory, now, page_size=2) for factory in factories]
        await replicas[0].create_rule(RuleViewer(email=OWNER), RULE)
        await asyncio.gather(*(replica.sweep() for replica in replicas))
        assert await _entries_per_image(env, images) == [1] * 6
        async with env.factory() as session:
            runs = list(await session.scalars(sa.select(ContentLifecycleRunRow)))
        assert len(runs) == 2
        assert sum(run.trashed for run in runs) == 6
        # What one replica found already moved by the other is recorded, not forced.
        assert sum(run.trashed + run.skipped_changed for run in runs) == sum(
            run.planned for run in runs
        )
