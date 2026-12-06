"""A saved tool output is one ordinary artifact, read through the running app."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from cognis.api.app import create_app
from cognis.core.artifact_maintenance import ArtifactMaintenanceService
from cognis.store.models import Agent, ArtifactRecordRow, User
from cognis.store.queries import create_conversation, mark_artifacts_attached
from cognis.tools.builtin.artifact_tools import handle_artifact_tool
from cognis.tools.builtin.tool_output import handle_tool_output_tool

OWNER = "user@example.com"


def _client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("COGNIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COGNIS_HOST", "127.0.0.1")
    monkeypatch.setenv("COGNIS_ARTIFACT_COMPRESSION", "zstd")
    return TestClient(create_app())


def test_tool_output_artifact_reads_downloads_attaches_and_expires(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = "\n".join(f"line {i} " + "x" * 80 for i in range(1, 400))
    with _client(monkeypatch, tmp_path) as client:
        state = client.app.state  # type: ignore[attr-defined]
        store = state.tool_output_store

        async def save() -> tuple[str, str, str]:
            async with state.session_factory() as session:
                await session.merge(User(email=OWNER, name="Owner", role="user"))
                await session.flush()
                session.add(Agent(agent_id="agent-1", owner_email=OWNER, name="Agent"))
                await session.flush()
                conversation = await create_conversation(session, OWNER, "agent-1", "web")
                await session.commit()
            kept = await store.save(
                "call-kept", text, owner_email=OWNER, conversation_id=conversation.conversation_id
            )
            dropped = await store.save(
                "call-dropped",
                "short lived",
                owner_email=OWNER,
                conversation_id=conversation.conversation_id,
            )
            return conversation.conversation_id, kept.artifact_id, dropped.artifact_id

        conversation_id, kept_id, dropped_id = client.portal.call(save)

        read = client.portal.call(
            lambda: handle_artifact_tool(
                "artifact_read",
                {"artifact_id": kept_id, "offset": 2, "limit": 1},
                llm=None,
                artifact_store=state.artifact_store,
                session_factory=state.session_factory,
                user_email=OWNER,
                runtime_metadata={"conversation_id": conversation_id, "agent_id": "agent-1"},
            )
        )
        assert not read.is_error, read.output
        assert "line 2 " in read.output and "line 3 " not in read.output

        url = state.artifact_store.get_signed_url("tool-outputs", kept_id, "call-kept.txt")
        signed = urlsplit(url)
        response = client.get(f"{signed.path}?{signed.query}")
        assert response.status_code == 200, response.text
        assert response.content.decode() == text

        async def attach_then_expire() -> None:
            async with state.session_factory() as session:
                attached = await mark_artifacts_attached(
                    session,
                    [kept_id],
                    owner_email=OWNER,
                    conversation_id=conversation_id,
                    message_role="assistant",
                )
                assert attached == 1
                past = datetime.now(UTC) - timedelta(minutes=1)
                await session.execute(
                    sa.update(ArtifactRecordRow)
                    .where(ArtifactRecordRow.artifact_id == dropped_id)
                    .values(expires_at=past)
                )
                await session.commit()
            await ArtifactMaintenanceService(
                session_factory=state.session_factory, artifact_store=state.artifact_store
            ).run_once()

        client.portal.call(attach_then_expire)

        async def rows() -> dict[str, str]:
            async with state.session_factory() as session:
                result = await session.execute(
                    sa.select(ArtifactRecordRow.artifact_id, ArtifactRecordRow.status).where(
                        ArtifactRecordRow.purpose == "tool_output"
                    )
                )
                return dict(result.tuples().all())

        assert client.portal.call(rows) == {kept_id: "attached"}
        assert (
            client.portal.call(lambda: store.fetch("call-dropped", conversation_id=conversation_id))
            is None
        )
        page = client.portal.call(
            lambda: handle_tool_output_tool(
                "read_tool_output",
                {"call_id": "call-kept", "offset": 399},
                store,
                conversation_id=conversation_id,
            )
        )
        assert "399: line 399 " in page.output
        assert not list((tmp_path / "artifacts" / "tool-outputs").glob(f"{dropped_id}*"))
