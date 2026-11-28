from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cognis.store.models import Base, MCPOAuthTransactionRow
from cognis.store.queries import (
    claim_pending_mcp_oauth_transaction,
    create_mcp_oauth_transaction,
    fail_unfinished_mcp_oauth_transactions,
    get_mcp_oauth_transaction,
)


@pytest.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'oauth-claims.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _add_transaction(
    session_factory,
    transaction_id: str,
    *,
    created_at: datetime,
    status: str = "pending",
    server_id: str = "mcp-1",
) -> None:
    async with session_factory() as session:
        row = await create_mcp_oauth_transaction(
            session,
            transaction_id=transaction_id,
            user_email="alice@example.com",
            mcp_server_id=server_id,
            issuer="https://issuer.example",
            authorization_server="https://issuer.example",
            resource="https://mcp.example/mcp",
            scopes=[],
            redirect_uri="http://127.0.0.1:8976/oauth/callback",
            client_id="client",
            code_challenge="challenge",
            state_hash=transaction_id,
            encrypted_payload=b"payload",
            expires_at=created_at + timedelta(minutes=15),
        )
        row.created_at = created_at
        row.status = status
        await session.commit()


async def _status(session_factory, transaction_id: str) -> MCPOAuthTransactionRow:
    async with session_factory() as session:
        row = await get_mcp_oauth_transaction(session, transaction_id)
        assert row is not None
        return row


@pytest.mark.asyncio
async def test_only_one_callback_claims_a_pending_transaction(session_factory) -> None:
    await _add_transaction(session_factory, "tx", created_at=datetime.now(UTC))

    async with session_factory() as first, session_factory() as second:
        assert await claim_pending_mcp_oauth_transaction(first, "tx", status="exchanging")
        await first.commit()
        assert not await claim_pending_mcp_oauth_transaction(second, "tx", status="failed")
        await second.commit()

    assert (await _status(session_factory, "tx")).status == "exchanging"


@pytest.mark.asyncio
async def test_failing_unfinished_attempts_fences_their_token_write(session_factory) -> None:
    now = datetime.now(UTC)
    await _add_transaction(session_factory, "exchanging", created_at=now, status="exchanging")
    await _add_transaction(session_factory, "pending", created_at=now)
    await _add_transaction(session_factory, "done", created_at=now, status="completed")
    await _add_transaction(session_factory, "other-server", created_at=now, server_id="mcp-2")

    async with session_factory() as session:
        failed = await fail_unfinished_mcp_oauth_transactions(
            session,
            user_email="alice@example.com",
            mcp_server_id="mcp-1",
            error_code="superseded",
            error_description="Replaced by a newer authorization attempt",
        )
        await session.commit()

    assert sorted(failed) == ["exchanging", "pending"]
    row = await _status(session_factory, "exchanging")
    assert (row.status, row.error_code, row.terminal_cleanup_required) == (
        "failed",
        "superseded",
        True,
    )
    assert (await _status(session_factory, "done")).status == "completed"
    assert (await _status(session_factory, "other-server")).status == "pending"

    # The exchange that was in flight can no longer commit its token.
    async with session_factory() as session:
        assert not await claim_pending_mcp_oauth_transaction(
            session, "exchanging", status="completed", from_status="exchanging"
        )


@pytest.mark.asyncio
async def test_completed_exchange_is_left_for_disconnect_to_revoke(session_factory) -> None:
    now = datetime.now(UTC)
    await _add_transaction(session_factory, "tx", created_at=now, status="exchanging")

    async with session_factory() as session:
        assert await claim_pending_mcp_oauth_transaction(
            session, "tx", status="completed", from_status="exchanging"
        )
        await session.commit()

    async with session_factory() as session:
        failed = await fail_unfinished_mcp_oauth_transactions(
            session,
            user_email="alice@example.com",
            mcp_server_id="mcp-1",
            error_code="cancelled",
            error_description="Authorization was disconnected",
        )
        await session.commit()

    assert failed == []
    assert (await _status(session_factory, "tx")).status == "completed"
