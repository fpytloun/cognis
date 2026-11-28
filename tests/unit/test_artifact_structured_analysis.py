"""Structured artifact analysis at the tool and deterministic workflow boundaries."""

from __future__ import annotations

import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from PIL import Image, ImageDraw

from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
from cognis.models.task import TaskStatus
from cognis.models.tool import ToolResult
from cognis.models.workflow import StepDefinition, Workflow
from cognis.store.queries import create_artifact_record, create_conversation, create_session
from cognis.tools.builtin.artifact_tools import ARTIFACT_READ_TOOL, handle_artifact_tool
from cognis.tools.registry import RegisteredTool, ToolRegistry
from tests.unit.test_workflow_deterministic_execution import _engine_runtime, _mock_tool_runtime

SCHEMA = {
    "type": "object",
    "properties": {
        "roaster": {"type": "string", "maxLength": 80},
        "weight": {"type": "integer", "minimum": 1, "maximum": 1000},
        "origin": {"type": ["string", "null"]},
        "roast_date": {"type": "string", "nullable": True},
        "process": {"type": "string", "enum": ["washed", "natural"]},
    },
    "required": ["roaster", "weight", "origin", "roast_date", "process"],
}
DATA = {
    "roaster": "Synthetic Coffee",
    "weight": 250,
    "origin": "Kenya",
    "roast_date": None,
    "process": "washed",
}


@pytest.fixture
async def analysis_runtime(tmp_path):
    db, factory, engine, task, _ = await _engine_runtime(tmp_path)
    store = ArtifactStore(
        ArtifactStoreConfig(
            path=str(tmp_path / "artifacts"),
            base_url="https://cognis.test",
            signing_secret="test-secret",
        )
    )
    image = Image.new("RGB", (600, 240), "white")
    ImageDraw.Draw(image).text(
        (20, 20),
        "Synthetic Coffee\nKenya / washed\n250 g\nRoast date: unreadable",
        fill="black",
    )
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    content = buffer.getvalue()
    store.save("attachments", "structured-label", "label.png", content, "image/png")
    async with factory() as session:
        await create_conversation(
            session,
            task.created_by,
            task.agent_id,
            "web",
            conversation_id="conversation-1",
        )
        await create_session(
            session,
            "conversation-1",
            task.created_by,
            task.agent_id,
            session_id="session-1",
        )
        row = await create_artifact_record(
            session,
            artifact_id=f"art_{uuid4().hex}",
            purpose="chat_input",
            owner_email=task.created_by,
            owner_agent_id=task.agent_id,
            namespace="attachments",
            object_id="structured-label",
            filename="label.png",
            mime_type="image/png",
            kind="image",
            size_bytes=len(content),
            status="attached",
        )
        await session.commit()
        artifact_id = row.artifact_id
    llm = SimpleNamespace(
        get_model_info=AsyncMock(
            return_value=SimpleNamespace(
                supports_vision=True,
                supports_structured_output=True,
            )
        ),
        generate=AsyncMock(),
    )

    async def read(arguments, *, current_model="vision"):
        return await handle_artifact_tool(
            "artifact_read",
            {"artifact_id": artifact_id, **arguments},
            llm=llm,
            artifact_store=store,
            session_factory=factory,
            user_email=task.created_by,
            current_model=current_model,
            runtime_metadata={"agent_id": task.agent_id},
        )

    try:
        yield SimpleNamespace(
            read=read,
            llm=llm,
            engine=engine,
            task=task,
            artifact_id=artifact_id,
        )
    finally:
        await db.dispose()


def completion(text):
    return {"choices": [{"message": {"content": text}}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("structured_support", [True, False])
async def test_valid_analysis(analysis_runtime, structured_support):
    runtime = analysis_runtime
    runtime.llm.get_model_info.return_value.supports_structured_output = structured_support
    runtime.llm.generate.return_value = completion(json.dumps(DATA))
    result = await runtime.read({"output_schema": SCHEMA, "prompt": "Extract the coffee label."})
    assert not result.is_error
    assert json.loads(result.output) == {
        "data": DATA,
        "summary": "Validated structured analysis of label.png.",
    }
    assert not result.attachments


@pytest.mark.asyncio
@pytest.mark.parametrize("second_valid", [True, False])
async def test_invalid_analysis_retry(analysis_runtime, second_valid):
    runtime = analysis_runtime
    runtime.llm.generate.side_effect = [
        completion(json.dumps({**DATA, "weight": "250"})),
        completion(json.dumps(DATA) if second_valid else "not JSON"),
    ]
    result = await runtime.read({"output_schema": SCHEMA})
    assert result.is_error is not second_valid
    if second_valid:
        assert json.loads(result.output)["data"] == DATA
    else:
        assert "failed validation after two attempts" in result.output
        assert "Synthetic Coffee" not in result.output


@pytest.mark.asyncio
async def test_lazy_reference_preserves_json(analysis_runtime, monkeypatch):
    runtime = analysis_runtime
    runtime.llm.generate.return_value = completion(json.dumps(DATA))
    monkeypatch.setattr(
        "cognis.tools.builtin.artifact_tools.materialize_tool_artifact_ref",
        AsyncMock(
            return_value=ToolResult(
                output="Materialized image",
                metadata={"artifact_id": runtime.artifact_id},
            )
        ),
    )
    result = await runtime.read(
        {
            "artifact_id": "tool_artifact:call-label:media:1",
            "output_schema": SCHEMA,
        }
    )
    assert not result.is_error
    assert json.loads(result.output)["data"] == DATA
    assert result.metadata["materialized_artifact_id"] == runtime.artifact_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "$ref": "https://untrusted.invalid/schema"},
        {"type": "object", "properties": {str(i): {"type": "string"} for i in range(65)}},
        {"type": "object", "description": "a" * 16_384},
        {"type": "object", "properties": {"weight": {"type": "integer", "minimum": "one"}}},
        {"type": "object", "properties": {"value": {"type": "string", "pattern": ".*"}}},
        None,
    ],
)
async def test_rejected_schema(analysis_runtime, schema):
    result = await analysis_runtime.read({"output_schema": schema})
    assert result.is_error
    assert "schema" in result.output.lower()


@pytest.mark.asyncio
async def test_rejected_deep_schema(analysis_runtime):
    schema = {"type": "string"}
    for _ in range(8):
        schema = {"type": "object", "properties": {"nested": schema}}
    result = await analysis_runtime.read({"output_schema": schema})
    assert result.is_error
    assert "exceeds depth 8" in result.output


@pytest.mark.asyncio
async def test_no_schema_retains_native_handoff(analysis_runtime):
    result = await analysis_runtime.read({"prompt": "Read the label"})
    assert not result.is_error
    assert "Prepared artifact 'label.png' for native model inspection" in result.output
    assert result.metadata["native_attachment"]


@pytest.mark.asyncio
async def test_no_schema_retains_analysis_text(analysis_runtime, monkeypatch):
    monkeypatch.setattr(
        "cognis.tools.builtin.artifact_tools._get_attachment_analysis_route",
        AsyncMock(return_value=("vision", None)),
    )
    analysis_runtime.llm.generate.return_value = completion("A coffee label.")
    result = await analysis_runtime.read({}, current_model=None)
    assert not result.is_error
    assert result.output == "A coffee label."


@pytest.mark.asyncio
async def test_deterministic_analysis_maps_to_next_step(analysis_runtime, monkeypatch):
    runtime = analysis_runtime
    runtime.llm.generate.return_value = completion(json.dumps(DATA))
    registry = ToolRegistry()
    registry.register(RegisteredTool(definition=ARTIFACT_READ_TOOL))
    _mock_tool_runtime(runtime.engine, monkeypatch, registry)

    async def dispatch(ctx, call):
        return await runtime.read(call.arguments)

    monkeypatch.setattr(runtime.engine._agent_loop, "execute_controller_tool", dispatch)
    workflow = Workflow(
        workflow_id="structured-analysis",
        name="Structured label",
        defaults={"evaluate": False},
        steps=[
            StepDefinition(
                name="extract",
                type="tool_call",
                tool_call={
                    "tool": "artifact_read",
                    "args": {"artifact_id": runtime.artifact_id, "output_schema": SCHEMA},
                    "outputs": {"roaster": "{{ result.value.data.roaster }}"},
                },
            ),
            StepDefinition(
                name="finish",
                type="complete",
                complete={"summary": "Roaster: {{ steps.extract.outputs.roaster }}"},
            ),
        ],
    )
    result = await runtime.engine.execute_workflow(runtime.task, workflow)
    assert result.status == TaskStatus.COMPLETED
    assert result.workflow_state.step_outputs["extract"]["outputs"] == {
        "roaster": "Synthetic Coffee",
    }
    assert result.result_summary == "Roaster: Synthetic Coffee"
