from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from cognis.core.tool_output_store import ToolOutputIntegrityError, ToolOutputStore
from cognis.store.models import ArtifactRecordRow


async def test_save_that_fails_read_back_leaves_no_bytes_or_row(
    tool_output_store: ToolOutputStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def altered_load(*args: object, **kwargs: object) -> tuple[bytes, str]:
        return b"tampered", "text/plain"

    monkeypatch.setattr(tool_output_store._artifacts, "async_load", altered_load)
    with pytest.raises(ToolOutputIntegrityError):
        await tool_output_store.save("call_hash", "new", anchors=[{"anchor": "x"}])

    async with tool_output_store._session_factory() as session:
        rows = (await session.execute(select(ArtifactRecordRow))).scalars().all()
    assert rows == []
    leftovers = [
        path
        for path in (tmp_path / "artifacts").rglob("*")
        if path.is_file() and path.name != ".metadata.json"
    ]
    assert leftovers == []
