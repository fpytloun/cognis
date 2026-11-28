"""Persistence for stored step profiles."""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cognis import json_codec as json
from cognis.core.step_profiles import (
    LEGACY_STEP_PROFILE_CUSTOM_SETTING_KEY,
    LEGACY_STEP_PROFILE_OVERRIDES_SETTING_KEY,
    SEED_STEP_PROFILES,
    STEP_PROFILE_REVISION_KEY,
    StepProfileDefinition,
    legacy_settings_profiles,
    serialize_profile_config,
)
from cognis.logging import get_logger
from cognis.store.local_models import lock_local_model_dispatch_guard
from cognis.store.models import StepProfileRow
from cognis.store.queries import delete_setting, get_setting, insert_row_if_absent, upsert_setting

logger = get_logger(__name__)
_TABLE = cast(sa.Table, StepProfileRow.__table__)


async def list_step_profile_rows(session: AsyncSession) -> list[StepProfileRow]:
    """Return every stored step profile."""

    return list(await session.scalars(select(StepProfileRow).order_by(StepProfileRow.profile_id)))


async def read_step_profile_revision(session: AsyncSession) -> str:
    """Return the shared change token written by every profile mutation."""

    row = await get_setting(session, STEP_PROFILE_REVISION_KEY)
    return "0" if row is None else str(row.value)


async def bump_step_profile_revision(session: AsyncSession, *, updated_by: str | None) -> None:
    """Write a fresh change token in the caller's mutation transaction.

    A unique token (not a counter) cannot lose an update between concurrent
    writers, so a replica holding any older token always reloads.
    """

    await upsert_setting(
        session,
        key=STEP_PROFILE_REVISION_KEY,
        value=uuid.uuid4().hex,
        category="internal",
        updated_by=updated_by,
    )


def step_profile_row_values(definition: StepProfileDefinition) -> dict[str, Any]:
    """Return insertable column values for a definition."""

    now = datetime.now(UTC)
    return {
        "profile_id": definition.profile_id,
        "name": definition.name,
        "description": definition.description,
        "mode": str(definition.mode),
        "config": serialize_profile_config(definition.config),
        "is_system": definition.is_system,
        "customized": definition.customized,
        "revision": 1,
        "created_at": now,
        "updated_at": now,
    }


def _matches(row: sa.Row[Any], definition: StepProfileDefinition) -> bool:
    return (
        row.name == definition.name
        and (row.description or "") == definition.description
        and row.mode == str(definition.mode)
        and row.config == serialize_profile_config(definition.config)
        and bool(row.customized) == definition.customized
    )


async def _replace_pristine_system_row(
    session: AsyncSession, definition: StepProfileDefinition
) -> bool:
    """Overwrite a system row only while it is still pristine, atomically.

    The update is a compare-and-set on the row revision read here, so an admin
    edit committed by another controller in between is never overwritten.
    """

    row = (
        await session.execute(
            select(
                _TABLE.c.name,
                _TABLE.c.description,
                _TABLE.c.mode,
                _TABLE.c.config,
                _TABLE.c.customized,
                _TABLE.c.is_system,
                _TABLE.c.revision,
            ).where(_TABLE.c.profile_id == definition.profile_id)
        )
    ).one_or_none()
    if row is None or not row.is_system or row.customized or _matches(row, definition):
        return False
    result = await session.execute(
        sa.update(_TABLE)
        .where(
            _TABLE.c.profile_id == definition.profile_id,
            _TABLE.c.is_system.is_(True),
            _TABLE.c.customized.is_(False),
            _TABLE.c.revision == row.revision,
        )
        .values(
            name=definition.name,
            description=definition.description,
            mode=str(definition.mode),
            config=serialize_profile_config(definition.config),
            customized=definition.customized,
            revision=row.revision + 1,
            updated_at=datetime.now(UTC),
        )
    )
    return int(getattr(result, "rowcount", 0) or 0) > 0


async def _import_legacy_profile(session: AsyncSession, definition: StepProfileDefinition) -> None:
    """Import one legacy entry without discarding a different table edit.

    During a rolling upgrade a profile can be edited both through a new
    controller (table) and through an old one (legacy document). The table
    version stays authoritative; a differing legacy edit is kept as a separate
    custom profile so an admin can reconcile it.
    """

    values = step_profile_row_values(definition)
    if await insert_row_if_absent(session, _TABLE, values, index_elements=["profile_id"]):
        return
    if definition.is_system and await _replace_pristine_system_row(session, definition):
        return
    row = (
        await session.execute(
            select(
                _TABLE.c.name,
                _TABLE.c.description,
                _TABLE.c.mode,
                _TABLE.c.config,
                _TABLE.c.customized,
            ).where(_TABLE.c.profile_id == definition.profile_id)
        )
    ).one()
    if _matches(row, definition):
        return
    edit = [definition.profile_id, definition.name, str(definition.mode), values["config"]]
    digest = hashlib.sha256(json.dumps(edit, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    # Fits the 80-character management ID limit, including an occupancy suffix.
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", definition.profile_id).strip("-")[:48]
    base = replace(
        definition,
        profile_id=f"legacy-{slug}-{digest}",
        name=f"{definition.name} (pre-upgrade edit)",
        description=(
            f"Edit of {definition.profile_id} made through a controller of the previous "
            "release after the stored profile had also changed. Merge it, then delete it."
        ),
        is_system=False,
        customized=False,
    )
    attempt = 0
    while True:
        conflict = (
            base if attempt == 0 else replace(base, profile_id=f"{base.profile_id}-{attempt}")
        )
        if await insert_row_if_absent(
            session, _TABLE, step_profile_row_values(conflict), index_elements=["profile_id"]
        ):
            break
        occupied = (
            await session.execute(
                select(
                    _TABLE.c.name,
                    _TABLE.c.description,
                    _TABLE.c.mode,
                    _TABLE.c.config,
                    _TABLE.c.customized,
                ).where(_TABLE.c.profile_id == conflict.profile_id)
            )
        ).one()
        if _matches(occupied, conflict):
            return
        # An admin edited an earlier copy of this same edit; keep this one too.
        attempt += 1
    logger.warning(
        "step profiles: kept a conflicting legacy profile edit as a separate profile",
        extra={"extra_data": {"profile_id": definition.profile_id, "copy_id": conflict.profile_id}},
    )


async def seed_step_profiles(session: AsyncSession) -> None:
    """Seed system profiles and import the legacy settings documents, idempotently.

    Missing system rows are inserted; pristine (not customized) system rows are
    re-synced to their code seed so releases can change seeds; customized and
    custom rows are never overwritten. The pre-table settings documents are
    imported once and removed in the same transaction. Safe to run concurrently
    on several controllers: inserts are conflict-free and updates are
    compare-and-set, so every write converges on the same rows.
    """

    changed = False
    # Pre-table controllers write the legacy documents under this guard during a
    # rolling upgrade; holding it makes the read-import-delete below atomic with them.
    await lock_local_model_dispatch_guard(session)
    overrides = await get_setting(session, LEGACY_STEP_PROFILE_OVERRIDES_SETTING_KEY)
    custom = await get_setting(session, LEGACY_STEP_PROFILE_CUSTOM_SETTING_KEY)
    if overrides is not None or custom is not None:
        imported = legacy_settings_profiles(
            overrides.value if overrides is not None and isinstance(overrides.value, dict) else {},
            custom.value if custom is not None and isinstance(custom.value, dict) else {},
        )
        for definition in imported:
            await _import_legacy_profile(session, definition)
        await delete_setting(session, LEGACY_STEP_PROFILE_OVERRIDES_SETTING_KEY)
        await delete_setting(session, LEGACY_STEP_PROFILE_CUSTOM_SETTING_KEY)
        logger.info(
            "step profiles: imported legacy settings profiles",
            extra={"extra_data": {"profile_ids": sorted(d.profile_id for d in imported)}},
        )
        changed = True
    for seed in SEED_STEP_PROFILES.values():
        inserted = await insert_row_if_absent(
            session, _TABLE, step_profile_row_values(seed), index_elements=["profile_id"]
        )
        if inserted or await _replace_pristine_system_row(session, seed):
            changed = True
    if changed:
        await bump_step_profile_revision(session, updated_by=None)
