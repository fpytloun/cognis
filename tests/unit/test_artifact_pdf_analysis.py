from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from cognis.core import attachment_compat
from cognis.models.artifact import ArtifactKind, AttachmentRef
from cognis.tools.builtin import artifact_tools


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_route", [False, True])
async def test_oversized_pdf_without_extractable_text_reports_inline_limit(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    configured_route: bool,
) -> None:
    content = b"Not a PDF document"
    model_id, provider_id = uuid4().hex, uuid4().hex
    monkeypatch.setattr(attachment_compat, "MAX_INLINE_ATTACHMENT_BYTES", len(content) - 1)
    monkeypatch.setattr(
        artifact_tools,
        "_get_attachment_analysis_route",
        AsyncMock(return_value=(model_id, provider_id) if configured_route else (None, None)),
    )
    monkeypatch.setattr(
        artifact_tools,
        "_get_model_info",
        AsyncMock(return_value=SimpleNamespace(supports_pdf_input=True)),
    )
    generate = AsyncMock()
    monkeypatch.setattr(artifact_tools, "_generate_analysis", generate)
    result = await artifact_tools.analyze_attachment_ref(
        attachment=AttachmentRef(
            artifact_id=f"art_{uuid4().hex}",
            kind=ArtifactKind.PDF,
            mime_type="application/pdf",
            filename="source.pdf",
            size_bytes=len(content),
        ),
        content=content,
        prompt=None,
        llm=SimpleNamespace(),
        artifact_store=SimpleNamespace(),
        session_factory=SimpleNamespace(),
        current_model=None if configured_route else model_id,
        current_provider_id=None if configured_route else provider_id,
    )
    assert result.is_error
    assert "limited to" in result.output and "per attachment" in result.output
    assert result.metadata is None or result.metadata.get("fallback") != "pdf_text_extraction"
    assert "Not a" not in caplog.text
    generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [None, "https://feedback.test/read/art"])
async def test_compatible_pdf_is_analyzed_natively_with_inline_content(
    monkeypatch: pytest.MonkeyPatch,
    url: str | None,
) -> None:
    model_id, provider_id = uuid4().hex, uuid4().hex
    artifact_id = f"art_{uuid4().hex}"
    monkeypatch.setattr(
        artifact_tools, "_get_attachment_analysis_route", AsyncMock(return_value=(None, None))
    )
    monkeypatch.setattr(
        artifact_tools,
        "_get_model_info",
        AsyncMock(return_value=SimpleNamespace(supports_pdf_input=True)),
    )
    extract = AsyncMock()
    monkeypatch.setattr(artifact_tools, "_extract_pdf_text", extract)
    generate = AsyncMock(
        return_value={"choices": [{"message": {"content": "Native PDF analysis"}}]}
    )
    monkeypatch.setattr(artifact_tools, "_generate_analysis", generate)
    result = await artifact_tools.analyze_attachment_ref(
        attachment=AttachmentRef(
            artifact_id=artifact_id,
            kind=ArtifactKind.PDF,
            mime_type="application/pdf",
            filename="source.pdf",
            size_bytes=len(b"Authorized PDF bytes"),
            url=url,
        ),
        content=b"Authorized PDF bytes",
        prompt=None,
        llm=SimpleNamespace(),
        artifact_store=SimpleNamespace(),
        session_factory=SimpleNamespace(),
        current_model=model_id,
        current_provider_id=provider_id,
    )
    assert not result.is_error and result.output == "Native PDF analysis"
    assert result.metadata["analysis_payload"] == "inline"
    extract.assert_not_called()
    sent = generate.await_args.kwargs["messages"]
    assert "http" not in str(sent)
    assert sent[0]["content"][-1] == {
        "type": "file",
        "file": {
            # base64 of b"Authorized PDF bytes"
            "file_data": "data:application/pdf;base64,QXV0aG9yaXplZCBQREYgYnl0ZXM=",
            "filename": "source.pdf",
        },
    }
