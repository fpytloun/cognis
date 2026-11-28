"""Video analysis through the public artifact_read tool boundary."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.core import attachment_compat
from cognis.store.queries import create_artifact_record, create_conversation, create_session
from cognis.tools.builtin import artifact_tools
from cognis.tools.builtin.artifact_tools import handle_artifact_tool
from tests.unit.test_workflow_deterministic_execution import _engine_runtime

_VIDEO = b"video"
_QUESTION = "Are the cats playing or fighting?"


def _llm(*, chat_video: bool = False) -> SimpleNamespace:
    # Generic file input (Claude, GPT) does not mean the model can watch video.
    return SimpleNamespace(
        get_model_info=AsyncMock(
            return_value=SimpleNamespace(
                supports_vision=True, supports_file_input=True, supports_video_input=chat_video
            )
        ),
        resolve_video_analysis=AsyncMock(return_value=("gemini-4-carbon", "gemini")),
        generate=AsyncMock(
            return_value={"choices": [{"message": {"content": "They are playing."}}]}
        ),
    )


@pytest.fixture
async def video_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(
        artifact_tools,
        "_get_attachment_analysis_route",
        AsyncMock(return_value=("gpt-6-luna", "codex")),
    )
    db, factory, _engine, task, _ = await _engine_runtime(tmp_path)
    store = ArtifactStore(
        ArtifactStoreConfig(
            path=str(tmp_path / "artifacts"),
            base_url="https://cognis.test",
            signing_secret="test-secret",
        )
    )

    async def add_video(*, mime_type: str, kind: str, size_bytes: int = len(_VIDEO)) -> str:
        object_id = uuid4().hex
        store.save("attachments", object_id, "cats.mov", _VIDEO, mime_type)
        async with factory() as session:
            row = await create_artifact_record(
                session,
                artifact_id=f"art_{uuid4().hex}",
                purpose="chat_input",
                owner_email=task.created_by,
                owner_agent_id=task.agent_id,
                namespace="attachments",
                object_id=object_id,
                filename="cats.mov",
                mime_type=mime_type,
                kind=kind,
                size_bytes=size_bytes,
                status="attached",
            )
            await session.commit()
            return row.artifact_id

    async with factory() as session:
        await create_conversation(
            session, task.created_by, task.agent_id, "web", conversation_id="conversation-1"
        )
        await create_session(
            session, "conversation-1", task.created_by, task.agent_id, session_id="session-1"
        )
        await session.commit()

    async def read(artifact_id: str, llm: SimpleNamespace, current_model: str = "gpt-6-sol"):
        return await handle_artifact_tool(
            "artifact_read",
            {"artifact_id": artifact_id, "prompt": _QUESTION},
            llm=llm,
            artifact_store=store,
            session_factory=factory,
            user_email=task.created_by,
            current_model=current_model,
            runtime_metadata={"agent_id": task.agent_id},
        )

    try:
        yield SimpleNamespace(add_video=add_video, read=read)
    finally:
        await db.dispose()


def _sent_video_block(llm: SimpleNamespace) -> dict[str, object]:
    call = llm.generate.await_args.kwargs
    content = call["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": _QUESTION}
    [block] = [part for part in content if part["type"] != "text"]
    return block


@pytest.mark.asyncio
async def test_video_uses_video_analysis_route_with_the_video_inline(video_runtime) -> None:
    artifact_id = await video_runtime.add_video(mime_type="video/quicktime", kind="video")
    llm = _llm()

    result = await video_runtime.read(artifact_id, llm)

    assert result.is_error is False
    assert result.output == "They are playing."
    call = llm.generate.await_args.kwargs
    assert (call["model"], call["provider_id"], call["task_type"]) == (
        "gemini-4-carbon",
        "gemini",
        "video_analysis",
    )
    # Inline bytes, never a URL: LiteLLM downloads URLs on the event loop.
    assert _sent_video_block(llm) == {
        "type": "image_url",
        "image_url": {"url": "data:video/mov;base64,dmlkZW8=", "format": "video/mov"},
    }


@pytest.mark.asyncio
async def test_generated_video_stored_as_file_is_analyzed_as_video(video_runtime) -> None:
    artifact_id = await video_runtime.add_video(mime_type="video/mp4", kind="file")
    llm = _llm()

    result = await video_runtime.read(artifact_id, llm)

    assert result.output == "They are playing."
    assert llm.generate.await_args.kwargs["task_type"] == "video_analysis"
    assert _sent_video_block(llm)["image_url"]["url"].startswith("data:video/mp4;base64,")


@pytest.mark.asyncio
async def test_video_capable_chat_model_analyzes_instead_of_deferring(video_runtime) -> None:
    artifact_id = await video_runtime.add_video(mime_type="video/mp4", kind="video")
    llm = _llm(chat_video=True)

    result = await video_runtime.read(artifact_id, llm, current_model="gemini-4-carbon")

    assert result.output == "They are playing."
    assert not result.attachments
    assert llm.generate.await_args.kwargs["model"] == "gemini-4-carbon"
    assert _sent_video_block(llm)["image_url"]["url"].startswith("data:video/mp4;base64,")


@pytest.mark.asyncio
async def test_oversized_video_is_refused_before_loading_or_inference(video_runtime) -> None:
    artifact_id = await video_runtime.add_video(
        mime_type="video/mp4",
        kind="video",
        size_bytes=attachment_compat.MAX_NATIVE_VIDEO_BYTES + 1,
    )
    llm = _llm()

    result = await video_runtime.read(artifact_id, llm)

    assert result.is_error is True
    assert "native video analysis accepts at most 64 MB" in result.output
    llm.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_video_without_any_video_route_reports_why(video_runtime) -> None:
    artifact_id = await video_runtime.add_video(mime_type="video/mp4", kind="video")
    llm = _llm()
    llm.resolve_video_analysis.side_effect = ValueError(
        "Configure native video_analysis or attachment_analysis"
    )

    result = await video_runtime.read(artifact_id, llm)

    assert result.is_error is True
    assert "Configure native video_analysis" in result.output
    llm.generate.assert_not_awaited()
