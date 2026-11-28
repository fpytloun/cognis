"""Agents see a recording only as its transcript, through the recording id."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from cognis.core.artifact_sharing import set_artifact_share
from cognis.core.speech import SpeechService
from cognis.models.artifact import ArtifactKind, AttachmentRef
from cognis.store.models import Agent, ArtifactGrantRow, ArtifactRecordRow
from cognis.tools.builtin.artifact_tools import handle_artifact_tool
from tests.unit.recording_fixtures import OWNER, headers, make_client, seed_users
from tests.unit.test_recordings_transcription import (
    REAL_TICK,
    FakeSpeech,
    _tones,
    _upload,
)

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")

AGENT = "agent-notes"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from cognis.core.recordings.transcription import RecordingTranscriptionService

    async def idle(self: Any) -> None:
        return None

    monkeypatch.setattr(RecordingTranscriptionService, "tick", idle)
    with make_client(monkeypatch, tmp_path) as client:
        seed_users(client, OWNER)
        app: Any = client.app
        service = app.state.recording_transcriptions
        speech = FakeSpeech()
        service.llm = speech
        service.on_transcribed.__self__.llm = speech
        recording_id = _upload(client, _tones())
        client.portal.call(REAL_TICK, service)

        async def grant() -> None:
            async with app.state.session_factory() as db:
                db.add(Agent(agent_id=AGENT, name="Notes", owner_email=OWNER))
                await db.flush()
                await set_artifact_share(
                    db,
                    owner_email=OWNER,
                    owner_agent_id=None,
                    content_ref=recording_id,
                    grantee_agent_id=AGENT,
                    revoke=False,
                )
                await db.commit()

        client.portal.call(grant)
        yield client, app, recording_id


def _read(client, app, artifact_id: str, **arguments: Any):
    return client.portal.call(
        lambda: handle_artifact_tool(
            "artifact_read",
            {"artifact_id": artifact_id, **arguments},
            llm=None,
            artifact_store=app.state.artifact_store,
            session_factory=app.state.session_factory,
            user_email=OWNER,
            runtime_metadata={"agent_id": AGENT},
        )
    )


def _children(client, app, recording_id: str) -> list[ArtifactRecordRow]:
    async def load() -> list[ArtifactRecordRow]:
        async with app.state.session_factory() as db:
            return list(
                (
                    await db.scalars(
                        sa.select(ArtifactRecordRow).where(
                            ArtifactRecordRow.source_anchor == recording_id,
                            ArtifactRecordRow.status != "deleted",
                        )
                    )
                ).all()
            )

    return client.portal.call(load)


def test_artifact_read_returns_numbered_transcript_lines(env) -> None:
    client, app, recording_id = env
    result = _read(client, app, recording_id)
    assert not result.is_error, result.output
    assert "Recording: Weekly sync" in result.output
    assert "1: [00:00] Me: part 1" in result.output
    paged = _read(client, app, recording_id, offset=2, limit=1)
    assert "1: [00:00]" not in paged.output


def test_child_artifacts_are_not_found_for_agents_and_people(env) -> None:
    client, app, recording_id = env
    children = _children(client, app, recording_id)
    assert {c.purpose for c in children} >= {"recording_segment", "recording_transcript"}

    async def grant_children() -> None:
        # Even an explicit grant on a child does not expose it (D21).
        async with app.state.session_factory() as db:
            for child in children:
                db.add(
                    ArtifactGrantRow(
                        owner_email=OWNER,
                        content_ref=child.artifact_id,
                        agent_id=AGENT,
                        source="explicit",
                        permission="read",
                    )
                )
            await db.commit()

    client.portal.call(grant_children)
    for child in children:
        result = _read(client, app, child.artifact_id)
        assert result.is_error and "not found" in result.output.lower()
        # The owner is refused too, on every generic surface.
        for path in ("bytes", "signed-url", "text-preview"):
            response = client.get(
                f"/api/v1/artifacts/{child.artifact_id}/{path}", headers=headers(client)
            )
            assert response.status_code == 404, (path, child.purpose)
    # A signed URL is a bearer link; recordings have no public link (D17, D21).
    parent = client.get(f"/api/v1/artifacts/{recording_id}/signed-url", headers=headers(client))
    assert parent.status_code == 404
    segment = next(c for c in children if c.purpose == "recording_segment")
    stt = client.post(
        "/api/v1/stt/transcribe", data={"artifact_id": segment.artifact_id}, headers=headers(client)
    )
    assert stt.status_code == 404

    from cognis.store.queries import (
        attach_artifact_to_knowledgebase,
        create_conversation,
        create_knowledgebase,
        mark_artifacts_attached,
    )

    async def attach_children() -> tuple[list[Any], int]:
        async with app.state.session_factory() as db:
            kb = await create_knowledgebase(db, owner_email=OWNER, name="Notes")
            added = [
                await attach_artifact_to_knowledgebase(
                    db,
                    owner_email=OWNER,
                    knowledgebase_id=kb.knowledgebase_id,
                    artifact_id=child.artifact_id,
                    metadata={},
                )
                for child in children
            ]
            conversation = await create_conversation(db, OWNER, AGENT, "web")
            attached = await mark_artifacts_attached(
                db,
                [c.artifact_id for c in children],
                owner_email=OWNER,
                conversation_id=conversation.conversation_id,
            )
            await db.commit()
            return added, attached

    added, attached = client.portal.call(attach_children)
    assert added == [None] * len(children)
    assert attached == 0


def test_speech_transcribe_rejects_recordings(env) -> None:
    client, app, recording_id = env
    segment = next(
        c for c in _children(client, app, recording_id) if c.purpose == "recording_segment"
    )
    service = SpeechService(
        session_factory=app.state.session_factory, artifacts=app.state.artifact_store, llm=None
    )
    from cognis.core.artifact_revisions import ContentActor

    actor = ContentActor(
        user_email=OWNER, agent_id=None, conversation_id=None, session_id=None, human=True
    )
    with pytest.raises(ValueError, match="artifact_read"):
        client.portal.call(lambda: service.transcribe(actor, segment.artifact_id))


def test_attaching_a_recording_to_a_chat_lets_its_agent_read_it(env) -> None:
    client, app, recording_id = env
    from cognis.store.queries import create_conversation, mark_artifacts_attached

    other = "agent-other"
    before = _read_as(client, app, recording_id, other)
    # The person can see the recording, so the denial says why (honest denial).
    assert before.is_error and "access denied" in before.output.lower()
    assert "Recording:" not in before.output

    async def attach() -> str:
        async with app.state.session_factory() as db:
            db.add(Agent(agent_id=other, name="Other", owner_email=OWNER))
            await db.flush()
            conversation = await create_conversation(db, OWNER, other, "web")
            count = await mark_artifacts_attached(
                db,
                [recording_id],
                owner_email=OWNER,
                conversation_id=conversation.conversation_id,
            )
            assert count == 1
            await db.commit()
            return str(conversation.conversation_id)

    conversation_id = client.portal.call(attach)
    # The chat message shows the attachment, but never with a bearer link (D21).
    from cognis.core.attachment_utils import hydrate_attachment_refs

    hydrated = client.portal.call(
        lambda: hydrate_attachment_refs(
            app.state.session_factory,
            app.state.artifact_store,
            [{"artifact_id": recording_id, "url": "https://stale.example/link"}],
            owner_email=OWNER,
            conversation_id=conversation_id,
        )
    )
    assert [h["artifact_id"] for h in hydrated] == [recording_id]
    assert "url" not in hydrated[0]
    after = _read_as(client, app, recording_id, other)
    assert not after.is_error, after.output
    assert "Recording: Weekly sync" in after.output
    # The recording stays in the owner's Library; attaching does not move it.
    assert (
        client.get(f"/api/v1/recordings/{recording_id}", headers=headers(client)).status_code == 200
    )


def _read_as(client, app, artifact_id: str, agent_id: str):
    return client.portal.call(
        lambda: handle_artifact_tool(
            "artifact_read",
            {"artifact_id": artifact_id},
            llm=None,
            artifact_store=app.state.artifact_store,
            session_factory=app.state.session_factory,
            user_email=OWNER,
            runtime_metadata={"agent_id": agent_id},
        )
    )


def test_attached_recording_renders_header_and_transcript(env) -> None:
    client, app, recording_id = env
    from cognis.core.turn_scheduler import TurnScheduler

    scheduler = object.__new__(TurnScheduler)
    scheduler._session_factory = app.state.session_factory  # type: ignore[attr-defined]
    scheduler._artifact_store = app.state.artifact_store  # type: ignore[attr-defined]
    attachment = AttachmentRef(
        artifact_id=recording_id,
        filename="recording.json",
        kind=ArtifactKind.RECORDING,
        mime_type="application/vnd.cognis.recording+json",
        size_bytes=1,
    )
    text = client.portal.call(scheduler._recording_attachment_text, attachment)
    assert text is not None
    assert "Recording: Weekly sync" in text and "[00:00] Me: part 1" in text
    assert "audio_url" not in text and "http" not in text
    child = _children(client, app, recording_id)[0]
    as_child = attachment.model_copy(update={"artifact_id": child.artifact_id})
    assert client.portal.call(scheduler._recording_attachment_text, as_child) is None
