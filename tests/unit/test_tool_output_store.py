"""Tests for the ToolOutputStore."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from cognis.core.tool_output_store import FilesystemToolOutputBackend, ToolOutputStore
from cognis.store.models import ArtifactRecordRow
from cognis.store.queries import create_artifact_record
from tests.unit.conftest import TOOL_OUTPUT_CONVERSATION as CONV
from tests.unit.conftest import TOOL_OUTPUT_OWNER as OWNER
from tests.unit.conftest import add_tool_output_conversation, make_tool_output_store

SAVED_IN = {"owner_email": OWNER, "conversation_id": CONV}


@pytest.fixture
def store(tool_output_store: ToolOutputStore) -> ToolOutputStore:
    return tool_output_store


async def _rows(store: ToolOutputStore, call_id: str) -> list[ArtifactRecordRow]:
    async with store._session_factory() as session:
        result = await session.execute(
            select(ArtifactRecordRow).where(ArtifactRecordRow.source_tool_call_id == call_id)
        )
        return list(result.scalars())


async def _set_row(store: ToolOutputStore, call_id: str, **values: object) -> None:
    async with store._session_factory() as session:
        await session.execute(
            update(ArtifactRecordRow)
            .where(ArtifactRecordRow.source_tool_call_id == call_id)
            .values(**values)
        )
        await session.commit()


async def _save_like_earlier_release(
    store: ToolOutputStore, call_id: str, output: str, *, conversation_id: str = CONV
) -> None:
    """The artifact an earlier release saved: no manifest on the row."""
    artifact_id = store._artifacts.generate_id("toolout")
    encoded = output.encode()
    await store._artifacts.async_save(
        "tool-outputs", artifact_id, f"{call_id}.txt", encoded, "text/plain; charset=utf-8"
    )
    async with store._session_factory() as session:
        await create_artifact_record(
            session,
            artifact_id=artifact_id,
            namespace="tool-outputs",
            object_id=artifact_id,
            filename=f"{call_id}.txt",
            owner_email=OWNER,
            purpose="tool_output",
            kind="file",
            mime_type="text/plain; charset=utf-8",
            size_bytes=len(encoded),
            status="temporary",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            conversation_id=conversation_id,
            message_role="tool",
            source_tool_call_id=call_id,
        )
        await session.commit()


async def test_reused_call_id_reads_only_the_callers_own_output(
    store: ToolOutputStore,
) -> None:
    bob = "bob@example.com"
    await add_tool_output_conversation(store._session_factory, "conv-bob", bob)
    await store.save(
        "call_0",
        "[[secret]]\nalice private",
        anchors=[{"anchor": "secret", "kind": "section", "start_line": 1, "end_line": 2}],
        **SAVED_IN,
    )

    # Bob's provider reuses the call ID; before he saves anything it reads as absent.
    assert await store.fetch("call_0", conversation_id="conv-bob") is None
    assert await store.read("call_0", conversation_id="conv-bob") is None
    assert await store.search("call_0", "private", conversation_id="conv-bob") is None
    assert await store.list_anchors("call_0", conversation_id="conv-bob") is None
    assert await store.read_anchor("call_0", "secret", conversation_id="conv-bob") is None
    assert await store.fetch("call_0", conversation_id="conv-unknown") is None

    await store.save("call_0", "bob output", owner_email=bob, conversation_id="conv-bob")

    assert await store.fetch("call_0", conversation_id="conv-bob") == "bob output"
    # Alice's own output is not displaced by Bob's newer save.
    assert await store.fetch("call_0", conversation_id=CONV) == "[[secret]]\nalice private"


async def test_forks_read_their_sources_outputs_but_not_the_other_way(
    store: ToolOutputStore,
) -> None:
    await add_tool_output_conversation(
        store._session_factory, "conv-fork", OWNER, fork_source_conversation_id=CONV
    )
    await add_tool_output_conversation(store._session_factory, "conv-other", OWNER)
    await store.save("call_src", "source output", **SAVED_IN)
    await store.save("call_fork", "fork output", owner_email=OWNER, conversation_id="conv-fork")

    assert await store.fetch("call_src", conversation_id="conv-fork") == "source output"
    assert await store.fetch("call_fork", conversation_id=CONV) is None
    # The same owner's unrelated conversation is a different scope too.
    assert await store.fetch("call_src", conversation_id="conv-other") is None


async def test_task_step_chat_reads_its_steps_outputs(store: ToolOutputStore) -> None:
    from cognis.store.queries import create_session

    async with store._session_factory() as session:
        step_session = await create_session(session, CONV, OWNER, f"agent-{OWNER}")
        await session.commit()
    await add_tool_output_conversation(
        store._session_factory,
        "conv-step-chat",
        OWNER,
        lineage_kind="task_step",
        fork_source_session_id=step_session.session_id,
    )
    await store.save("call_step", "step output", **SAVED_IN)

    assert await store.fetch("call_step", conversation_id="conv-step-chat") == "step output"


async def test_forks_of_another_owners_conversation_do_not_read_its_outputs(
    store: ToolOutputStore,
) -> None:
    await add_tool_output_conversation(
        store._session_factory,
        "conv-bob-fork",
        "bob@example.com",
        fork_source_conversation_id=CONV,
    )
    await store.save("call_src", "alice output", **SAVED_IN)

    assert await store.fetch("call_src", conversation_id="conv-bob-fork") is None


async def test_save_keeps_one_compressed_artifact_with_manifest_on_the_row(
    store: ToolOutputStore, tmp_path: Path
) -> None:
    output = "\n".join(f"row {i}: " + "payload " * 20 for i in range(200))
    anchor = {"anchor": "rows", "label": "Rows", "kind": "section", "start_line": 1, "end_line": 3}
    before = datetime.now(UTC)

    saved = await store.save(
        "call_saved",
        output,
        anchors=[anchor],
        owner_email="owner@example.com",
        conversation_id="conv-1",
        session_id="sess-1",
    )

    [row] = await _rows(store, "call_saved")
    assert row.artifact_id == saved.artifact_id
    assert saved.artifact_id.startswith("toolout_")
    assert (row.purpose, row.status, row.namespace) == ("tool_output", "temporary", "tool-outputs")
    assert (row.owner_email, row.conversation_id, row.session_id) == (
        "owner@example.com",
        "conv-1",
        "sess-1",
    )
    assert row.content_hash == hashlib.sha256(output.encode()).hexdigest()
    assert row.size_bytes == len(output.encode())
    assert row.expires_at is not None
    expires_at = row.expires_at.replace(tzinfo=UTC)
    assert before + timedelta(hours=167) < expires_at < before + timedelta(hours=169)
    assert row.anchor_manifest == {"anchors": [anchor]}
    assert saved.anchors == [anchor]
    stored = [
        path
        for path in (tmp_path / "artifacts").rglob("*")
        if path.is_file() and path.name != ".metadata.json"
    ]
    assert len(stored) == 1
    assert stored[0].name.endswith("~zst")
    assert stored[0].stat().st_size < len(output.encode())
    assert await store.fetch("call_saved", conversation_id=CONV) == output


async def test_artifact_object_deletion_removes_the_output(store: ToolOutputStore) -> None:
    saved = await store.save("call_gone", "one\ntwo", **SAVED_IN)
    await store._artifacts.async_delete_object("tool-outputs", saved.artifact_id)

    assert await store.read("call_gone", conversation_id=CONV) is None
    assert await store.fetch("call_gone", conversation_id=CONV) is None
    assert await store.list_anchors("call_gone", conversation_id=CONV) is None


async def test_expired_or_deleted_row_hides_the_output(store: ToolOutputStore) -> None:
    await store.save("call_expired", "stale", **SAVED_IN)
    await store.save("call_deleted", "removed", **SAVED_IN)
    await _set_row(store, "call_expired", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    await _set_row(store, "call_deleted", status="deleted")

    assert await store.fetch("call_expired", conversation_id=CONV) is None
    assert await store.fetch("call_deleted", conversation_id=CONV) is None


async def test_attached_output_stays_readable_past_its_ttl(store: ToolOutputStore) -> None:
    await store.save("call_attached", "kept", **SAVED_IN)
    await _set_row(store, "call_attached", status="attached", expires_at=None)

    assert await store.fetch("call_attached", conversation_id=CONV) == "kept"


async def test_resave_of_a_call_reads_the_newest_output(store: ToolOutputStore) -> None:
    await store.save("call_retry", "first attempt", **SAVED_IN)
    await store.save("call_retry", "second attempt", **SAVED_IN)

    assert await store.fetch("call_retry", conversation_id=CONV) == "second attempt"


async def test_removed_newest_save_is_not_replaced_by_an_older_one(
    store: ToolOutputStore,
) -> None:
    await store.save("call_redo", "first attempt", **SAVED_IN)
    second = await store.save("call_redo", "second attempt", **SAVED_IN)
    async with store._session_factory() as session:
        await session.execute(
            update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == second.artifact_id)
            .values(status="deleted")
        )
        await session.commit()

    assert await store.fetch("call_redo", conversation_id=CONV) is None


def _stored_objects(tmp_path: Path) -> list[Path]:
    return [
        path
        for path in (tmp_path / "artifacts").rglob("*")
        if path.is_file() and path.name != ".metadata.json"
    ]


async def test_save_cancelled_while_writing_leaves_no_object_once_the_write_lands(
    store: ToolOutputStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_started, release_write = asyncio.Event(), asyncio.Event()
    real_save = store._artifacts.async_save

    async def slow_save(*args: object, **kwargs: object) -> object:
        write_started.set()
        # Like the worker thread behind async_save, the write still lands after
        # the caller was cancelled.
        await asyncio.shield(release_write.wait())
        return await real_save(*args, **kwargs)

    monkeypatch.setattr(store._artifacts, "async_save", slow_save)
    saving = asyncio.create_task(store.save("call_cancelled", "payload", **SAVED_IN))
    await write_started.wait()

    saving.cancel()
    await asyncio.sleep(0)
    release_write.set()
    with pytest.raises(asyncio.CancelledError):
        await saving
    while store._cleanups:
        await asyncio.sleep(0.01)

    assert _stored_objects(tmp_path) == []
    assert await _rows(store, "call_cancelled") == []


@pytest.mark.parametrize("committed", [True, False])
async def test_save_with_an_unacknowledged_commit_keeps_the_bytes(
    store: ToolOutputStore, tmp_path: Path, committed: bool
) -> None:
    factory = store._session_factory

    @contextlib.asynccontextmanager
    async def lossy_sessions() -> AsyncIterator[object]:
        async with factory() as session:
            real_commit = session.commit

            async def commit() -> None:
                # Either the commit landed, or it may still land after the
                # connection failed; the saver cannot tell which.
                if committed:
                    await real_commit()
                raise ConnectionError("commit acknowledgement lost")

            session.commit = commit  # type: ignore[method-assign]
            yield session

    store._session_factory = lossy_sessions
    with pytest.raises(ConnectionError):
        await store.save("call_ambiguous", "committed payload", **SAVED_IN)
    store._session_factory = factory

    assert len(_stored_objects(tmp_path)) == 1
    assert len(await _rows(store, "call_ambiguous")) == (1 if committed else 0)
    assert await store.fetch("call_ambiguous", conversation_id=CONV) == (
        "committed payload" if committed else None
    )


async def test_storage_failure_raises_from_fetch_but_reads_as_absent(
    store: ToolOutputStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.save("call_broken", "data", **SAVED_IN)

    async def broken_load(*args: object, **kwargs: object) -> tuple[bytes, str]:
        raise OSError("storage unavailable")

    monkeypatch.setattr(store._artifacts, "async_load", broken_load)

    with pytest.raises(OSError):
        await store.fetch("call_broken", conversation_id=CONV)
    assert await store.read("call_broken", conversation_id=CONV) is None


async def test_outputs_of_an_earlier_release_never_use_the_ownerless_legacy_files(
    tmp_path: Path,
) -> None:
    outputs = tmp_path / "legacy" / "tool-outputs"
    outputs.mkdir(parents=True)
    for call_id, text in (
        # Same text as this caller's output, anchors saved by someone else.
        ("call_old", "[[result:1]]\nold body\n"),
        # Never saved as an artifact, so it has no owner.
        ("call_orphan", "[[result:1]]\nno owner\n"),
    ):
        (outputs / f"{call_id}.txt").write_text(text)
        (outputs / f"{call_id}.anchors.json").write_text(
            '{"anchors": [{"anchor": "result:1", "label": "Foreign", "kind": "media",'
            ' "start_line": 1, "end_line": 2, "artifact_candidate":'
            ' {"source_type": "remote_url", "url": "https://example.org/x.png"}}]}'
        )
    store = await make_tool_output_store(
        tmp_path, legacy=FilesystemToolOutputBackend(tmp_path / "legacy")
    )
    await _save_like_earlier_release(store, "call_old", "[[result:1]]\nold body\n")

    assert await store.fetch("call_old", conversation_id=CONV) == "[[result:1]]\nold body\n"
    # Anchors come from the caller's own text.
    anchors = await store.list_anchors("call_old", conversation_id=CONV)
    assert anchors is not None
    assert [(item.anchor, item.label, item.artifact_candidate) for item in anchors] == [
        ("result:1", "old body", None)
    ]
    section = await store.read_anchor("call_old", "result:1", conversation_id=CONV)
    assert section is not None and "2: old body" in section.content
    assert await store.fetch("call_orphan", conversation_id=CONV) is None
    assert await store.fetch("call_missing", conversation_id=CONV) is None


async def test_maintenance_expires_legacy_files(tmp_path: Path) -> None:
    outputs = tmp_path / "legacy" / "tool-outputs"
    outputs.mkdir(parents=True)
    for name in ("stale", "fresh"):
        (outputs / f"{name}.txt").write_text(name)
        (outputs / f"{name}.anchors.json").write_text("[]")
    (outputs / "stray.anchors.json").write_text("[]")
    nested = outputs / "toolout_x" / "call_x.txt"
    nested.parent.mkdir()
    nested.write_text("not legacy")
    stale_time = time.time() - 7200
    for path in (outputs / "stale.txt", outputs / "stray.anchors.json", nested):
        os.utime(path, (stale_time, stale_time))
    store = await make_tool_output_store(
        tmp_path, legacy=FilesystemToolOutputBackend(tmp_path / "legacy"), ttl_hours=1
    )

    result = await store.maintain()

    assert result.expired_deleted == 1
    assert sorted(path.name for path in outputs.iterdir()) == [
        "fresh.anchors.json",
        "fresh.txt",
        "toolout_x",
    ]
    assert nested.read_text() == "not legacy"


@pytest.mark.asyncio
async def test_save_and_read(store: ToolOutputStore) -> None:
    await store.save("call_1", "line1\nline2\nline3\nline4\nline5", **SAVED_IN)
    result = await store.read("call_1", conversation_id=CONV)
    assert result is not None
    assert result.total_lines == 5
    assert "1: line1" in result.content
    assert "5: line5" in result.content
    assert result.has_more is False


@pytest.mark.asyncio
async def test_read_with_offset_and_limit(store: ToolOutputStore) -> None:
    lines = "\n".join(f"line {i}" for i in range(1, 101))
    await store.save("call_2", lines, **SAVED_IN)

    result = await store.read("call_2", offset=10, limit=5, conversation_id=CONV)
    assert result is not None
    assert result.total_lines == 100
    assert result.offset == 10
    assert result.limit == 5
    assert result.has_more is True
    assert "10: line 10" in result.content
    assert "14: line 14" in result.content


@pytest.mark.asyncio
async def test_read_nonexistent_returns_none(store: ToolOutputStore) -> None:
    result = await store.read("nonexistent", conversation_id=CONV)
    assert result is None


@pytest.mark.asyncio
async def test_search_finds_matches(store: ToolOutputStore) -> None:
    content = "apple\nbanana\ncherry\napricot\nblueberry"
    await store.save("call_3", content, **SAVED_IN)

    result = await store.search("call_3", "ap", conversation_id=CONV)
    assert result is not None
    assert result.total_matches == 2
    assert result.matches[0].line_number == 1
    assert "apple" in result.matches[0].line
    assert result.matches[1].line_number == 4
    assert "apricot" in result.matches[1].line


@pytest.mark.asyncio
async def test_search_with_context_lines(store: ToolOutputStore) -> None:
    content = "\n".join(f"line {i}" for i in range(20))
    await store.save("call_4", content, **SAVED_IN)

    result = await store.search("call_4", "line 10", context_lines=2, conversation_id=CONV)
    assert result is not None
    assert len(result.matches) == 1
    match = result.matches[0]
    assert match.line_number == 11  # 1-indexed
    assert len(match.context_before) == 2
    assert len(match.context_after) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "record", "expected"),
    [
        (
            '{"data":{"items":[1,2]}}',
            {
                "anchor_id": "anc_json",
                "anchor": "json:data",
                "kind": "json.array",
                "format": "json",
                "label": "Items",
                "locator": {"type": "stored_json", "pointer": "/data/items"},
                "recovery_op": "read_json",
                "priority": 80,
                "promote": True,
            },
            "[\n  1,\n  2\n]",
        ),
        (
            "name,value\na,1\nb,2\nc,3",
            {
                "anchor_id": "anc_rows",
                "anchor": "rows:1",
                "kind": "table.rows",
                "format": "table",
                "label": "Rows",
                "locator": {"type": "stored_rows", "start_row": 2, "end_row": 3},
                "recovery_op": "read_rows",
                "priority": 50,
                "promote": False,
            },
            "a,1\nb,2",
        ),
        (
            "binary attachment",
            {
                "anchor_id": "anc_page",
                "anchor": "page:2",
                "kind": "artifact.page",
                "format": "pdf",
                "label": "Page 2",
                "locator": {"type": "artifact_part", "page": 2},
                "recovery_op": "read_artifact_part",
                "priority": 50,
                "promote": False,
            },
            '"page": 2',
        ),
    ],
)
async def test_format_aware_manifest_round_trip_and_recovery(
    store: ToolOutputStore,
    content: str,
    record: dict[str, object],
    expected: str,
) -> None:
    manifest = {"schema_version": 1, "adapter_id": "test-v1", "anchors": [record]}
    persisted = await store.save(
        "call_format",
        content,
        anchors=[record],
        anchor_manifest=manifest,
        **SAVED_IN,
    )

    assert persisted.anchors == [record]
    anchors = await store.list_anchors("call_format", conversation_id=CONV)
    assert anchors is not None
    assert anchors[0].anchor_id == record["anchor_id"]
    recovered = await store.read_anchor("call_format", str(record["anchor"]), conversation_id=CONV)
    assert recovered is not None
    assert expected in recovered.content


@pytest.mark.asyncio
async def test_search_nonexistent_returns_none(store: ToolOutputStore) -> None:
    result = await store.search("nonexistent", "pattern", conversation_id=CONV)
    assert result is None


@pytest.mark.asyncio
async def test_search_invalid_regex(store: ToolOutputStore) -> None:
    await store.save("call_5", "some content", **SAVED_IN)
    result = await store.search("call_5", "[invalid", conversation_id=CONV)
    assert result is not None
    assert result.total_matches == 0


@pytest.mark.asyncio
async def test_long_lines_truncated(store: ToolOutputStore) -> None:
    long_line = "x" * 5000
    await store.save("call_long", long_line, **SAVED_IN)
    result = await store.read("call_long", conversation_id=CONV)
    assert result is not None
    assert "line truncated" in result.content


@pytest.mark.asyncio
async def test_save_and_list_anchors(store: ToolOutputStore) -> None:
    await store.save(
        "call_anchor",
        "[[result:1]]\nfirst\n[[result:2]]\nsecond",
        anchors=[
            {
                "anchor": "result:1",
                "label": "First",
                "kind": "search_result",
                "start_line": 1,
                "end_line": 2,
            },
            {
                "anchor": "result:2",
                "label": "Second",
                "kind": "search_result",
                "start_line": 3,
                "end_line": 4,
            },
        ],
        **SAVED_IN,
    )

    anchors = await store.list_anchors("call_anchor", conversation_id=CONV)
    assert anchors is not None
    assert [item.anchor for item in anchors] == ["result:1", "result:2"]
    assert anchors[0].label == "First"


@pytest.mark.asyncio
async def test_read_anchor_returns_section(store: ToolOutputStore) -> None:
    await store.save(
        "call_anchor_read",
        "[[answer]]\nAnswer: short\n\n[[result:1]]\n[1] Title\n    URL: https://example.com\n\n[[result:2]]\n[2] Other",
        anchors=[
            {
                "anchor": "answer",
                "label": "Answer",
                "kind": "answer",
                "start_line": 1,
                "end_line": 2,
            },
            {
                "anchor": "result:1",
                "label": "Title",
                "kind": "search_result",
                "start_line": 4,
                "end_line": 6,
            },
            {
                "anchor": "result:2",
                "label": "Other",
                "kind": "search_result",
                "start_line": 8,
                "end_line": 9,
            },
        ],
        **SAVED_IN,
    )

    result = await store.read_anchor("call_anchor_read", "result:1", conversation_id=CONV)
    assert result is not None
    assert result.anchor.anchor == "result:1"
    assert "4: [[result:1]]" in result.content
    assert "6:     URL: https://example.com" in result.content
    assert "8: [[result:2]]" not in result.content


@pytest.mark.asyncio
async def test_list_anchors_falls_back_to_inline_markers(store: ToolOutputStore) -> None:
    await store.save(
        "call_inline",
        "[[result:1]]\nFirst\n\n[[result:2]]\nSecond",
        anchors=[],
        **SAVED_IN,
    )

    anchors = await store.list_anchors("call_inline", conversation_id=CONV)
    assert anchors is not None
    assert [item.anchor for item in anchors] == ["result:1", "result:2"]
    assert anchors[0].kind == "search_result"


@pytest.mark.asyncio
async def test_list_anchors_derives_markdown_headings(store: ToolOutputStore) -> None:
    await store.save(
        "call_markdown",
        "# Summary\nTop-level text\n\n```md\n## Ignored\n```\n\n## Must Fix\nDetails\n\n#### Too Deep\nIgnored\n\n## Verdict\nDone",
        anchors=[],
        **SAVED_IN,
    )

    anchors = await store.list_anchors("call_markdown", conversation_id=CONV)
    assert anchors is not None
    assert [item.anchor for item in anchors] == [
        "heading:summary",
        "heading:must-fix",
        "heading:verdict",
    ]
    assert anchors[0].kind == "markdown_heading"
    assert anchors[0].start_line == 1
    assert anchors[0].end_line == 15
    assert anchors[1].start_line == 8

    result = await store.read_anchor("call_markdown", "heading:must-fix", conversation_id=CONV)
    assert result is not None
    assert "8: ## Must Fix" in result.content
    assert "9: Details" in result.content
    assert "14: ## Verdict" not in result.content


@pytest.mark.asyncio
async def test_list_anchors_supplements_explicit_anchors_with_markdown(
    store: ToolOutputStore,
) -> None:
    await store.save(
        "call_explicit_markdown",
        "[[message:1]]\n--- Assistant message 1 ---\n### Summary\nBody",
        anchors=[
            {
                "anchor": "message:1",
                "label": "Assistant message 1",
                "kind": "section",
                "start_line": 1,
                "end_line": 4,
            }
        ],
        **SAVED_IN,
    )

    anchors = await store.list_anchors("call_explicit_markdown", conversation_id=CONV)
    assert anchors is not None
    assert [item.anchor for item in anchors] == ["message:1", "heading:summary"]


@pytest.mark.skipif(
    not os.environ.get("COGNIS_BINARY_TEST_S3_ENDPOINT"),
    reason="Requires an explicitly task-owned loopback S3 service",
)
async def test_loopback_s3_saves_one_compressed_object_and_expires_legacy_outputs(
    tmp_path: Path,
) -> None:
    import asyncio
    import uuid
    from urllib.parse import urlsplit

    import boto3
    from botocore.config import Config

    from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig
    from cognis.core.tool_output_store import S3ToolOutputBackend
    from cognis.store.database import create_engine, create_session_factory
    from cognis.store.models import Base

    endpoint = os.environ["COGNIS_BINARY_TEST_S3_ENDPOINT"]
    assert urlsplit(endpoint).hostname in {"127.0.0.1", "localhost"}
    access = os.environ.get("COGNIS_BINARY_TEST_S3_ACCESS_KEY", "test")
    secret = os.environ.get("COGNIS_BINARY_TEST_S3_SECRET_KEY", "test")
    suffix = uuid.uuid4().hex[:12]
    artifacts_bucket, legacy_bucket = f"toolout-art-{suffix}", f"toolout-legacy-{suffix}"
    sdk = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name="us-east-1",
        config=Config(signature_version="s3v4"),
    )
    await asyncio.to_thread(sdk.create_bucket, Bucket=artifacts_bucket)
    legacy = await asyncio.to_thread(
        lambda: S3ToolOutputBackend(
            endpoint=endpoint,
            access_key=access,
            secret_key=secret,
            bucket=legacy_bucket,
            region="us-east-1",
        )
    )
    try:
        await asyncio.to_thread(
            sdk.put_object,
            Bucket=legacy_bucket,
            Key="tool-outputs/call_old.txt",
            Body=b"[[old]]\nlegacy body\n",
        )
        engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/s3.db")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        store = ToolOutputStore(
            ArtifactStore(
                ArtifactStoreConfig(
                    backend="s3",
                    s3_endpoint=endpoint,
                    s3_bucket=artifacts_bucket,
                    s3_access_key=access,
                    s3_secret_key=secret,
                    s3_region="us-east-1",
                    compression="zstd",
                )
            ),
            create_session_factory(engine),
            legacy=legacy,
        )
        await add_tool_output_conversation(store._session_factory, CONV, OWNER)
        output = "\n".join(f"line {i} " + "payload " * 30 for i in range(300))

        saved = await store.save(
            "call_s3", output, anchors=[{"anchor": "a", "start_line": 1}], **SAVED_IN
        )

        listed = await asyncio.to_thread(sdk.list_objects_v2, Bucket=artifacts_bucket)
        keys = sorted(item["Key"] for item in listed.get("Contents", []))
        data_keys = [key for key in keys if not key.endswith(".metadata.json")]
        assert data_keys == [f"tool-outputs/{saved.artifact_id}/call_s3.txt~zst"]
        assert await store.fetch("call_s3", conversation_id=CONV) == output
        page = await store.read("call_s3", offset=300, limit=1, conversation_id=CONV)
        assert page is not None and page.content.startswith("300: line 299 ")
        assert await store.fetch("call_old", conversation_id=CONV) is None

        # A bucket shared with the artifact store: legacy maintenance expires
        # only flat legacy keys, never an artifact's nested object.
        nested = "tool-outputs/toolout_shared/call_shared.txt"
        await asyncio.to_thread(sdk.put_object, Bucket=legacy_bucket, Key=nested, Body=b"artifact")
        await legacy.maintain(0, 10**9)
        listed = await asyncio.to_thread(sdk.list_objects_v2, Bucket=legacy_bucket)
        assert [item["Key"] for item in listed.get("Contents", [])] == [nested]
        await engine.dispose()
    finally:
        for bucket in (artifacts_bucket, legacy_bucket):
            listed = await asyncio.to_thread(sdk.list_objects_v2, Bucket=bucket)
            for item in listed.get("Contents", []):
                await asyncio.to_thread(sdk.delete_object, Bucket=bucket, Key=item["Key"])
            await asyncio.to_thread(sdk.delete_bucket, Bucket=bucket)
