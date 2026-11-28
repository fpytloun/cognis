"""Device-bound recording uploader keys (decisions D13 and D13a).

A native app exchanges a live native session for a personal API key that may only
drive the recording upload queue. The allowlist below is enforced by the
authentication middleware; recording ownership by key is enforced by the service.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import sqlalchemy as sa
from argon2 import PasswordHasher
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.security import generate_api_key_material
from cognis.store.models import ApiKey, RecordingRow, User
from cognis.store.queries import consume_native_session, create_api_key, delete_api_key

UPLOADER_SCOPE = "recordings_upload"

_ID = r"art_[0-9a-f]{32}"
_BASE = rf"/api/v1/recordings/{_ID}"
_ALLOWED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"/api/v1/recordings")),
    ("GET", re.compile(_BASE)),
    ("POST", re.compile(rf"{_BASE}/segments")),
    ("GET", re.compile(rf"{_BASE}/segments/{_ID}")),
    ("PUT", re.compile(rf"{_BASE}/segments/{_ID}/parts/[0-9]+")),
    ("POST", re.compile(rf"{_BASE}/segments/{_ID}/complete")),
    ("POST", re.compile(rf"{_BASE}/finalize")),
)


def is_uploader_key(scopes: dict[str, object]) -> bool:
    """Whether API key scopes describe a recording uploader key."""
    return scopes.get(UPLOADER_SCOPE) is True


def uploader_route_allowed(method: str, path: str) -> bool:
    """The exact method and path pairs the upload queue needs; everything else is denied."""
    method = method.upper()
    return any(method == allowed and pattern.fullmatch(path) for allowed, pattern in _ALLOWED)


@dataclass(frozen=True)
class IssuedUploaderKey:
    """A freshly minted key; ``api_key`` is the only copy of the secret."""

    key_id: str
    api_key: str
    name: str


async def issue_uploader_key(
    sessions: async_sessionmaker[AsyncSession],
    *,
    hasher: PasswordHasher,
    user_email: str,
    refresh_token: str,
    device_id: str,
    device_name: str,
) -> IssuedUploaderKey | None:
    """Spend the native session and replace the device's uploader key in one transaction.

    Returns None when the refresh credential is not a live native session of the user;
    nothing is minted or revoked then. Recordings of a replaced key are rebound to the
    new key so the device's upload queue continues after a lost exchange response.
    """
    key_id, api_key = generate_api_key_material()
    key_hash = hasher.hash(api_key)
    name = f"Recording uploader: {device_name}"
    async with sessions() as db:
        # Exchanges with different refresh tokens claim different session rows; the user
        # row serializes them, so one device never keeps two live keys (PostgreSQL).
        await db.execute(sa.select(User.email).where(User.email == user_email).with_for_update())
        if not await consume_native_session(db, refresh_token=refresh_token, user_email=user_email):
            await db.rollback()
            return None
        previous = [
            row.key_id
            for row in (
                await db.scalars(sa.select(ApiKey).where(ApiKey.user_email == user_email))
            ).all()
            if is_uploader_key(dict(row.scopes or {}))
            and (row.scopes or {}).get("device_id") == device_id
        ]
        await create_api_key(
            db,
            user_email=user_email,
            key_hash=key_hash,
            name=name,
            scopes={UPLOADER_SCOPE: True, "device_id": device_id},
            key_id=key_id,
        )
        if previous:
            await db.execute(
                sa.update(RecordingRow)
                .where(
                    RecordingRow.owner_email == user_email,
                    RecordingRow.uploader_key_id.in_(previous),
                )
                .values(uploader_key_id=key_id)
            )
            for old in previous:
                await delete_api_key(db, old, user_email)
        await db.commit()
    return IssuedUploaderKey(key_id=key_id, api_key=api_key, name=name)
