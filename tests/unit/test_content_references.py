"""The payload reference index: extraction, coverage, write-time capture and backfill."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from cognis.core.content_references import (
    EXTRACTOR_VERSION,
    NON_REFERENCE_FIELDS,
    REFERENCE_FIELDS,
    PayloadReference,
    extract_references,
    index_pending_references,
    references_ready,
)
from cognis.models.deliverable import RichPayloadValidationError
from cognis.store.deliverable_storage import store_deliverable_payload
from cognis.store.models import ArtifactRecordRow, ContentReferenceRow, DeliverableRow
from cognis.tools.builtin import workflow as write_tool
from tests.unit.content_trash_env import OWNER, trash_env  # noqa: F401 - fixture

A = "art_" + "a" * 32
B = "art_" + "b" * 32
C = "art_" + "c" * 32
D = "dlv_" + "d" * 32
E = "dlv_" + "e" * 32


def _kinds(references: list[PayloadReference]) -> set[tuple[str, str | None]]:
    return {(ref.ref_kind, ref.target_id or ref.target_purpose) for ref in references}


def test_media_and_icon_come_from_the_normalized_manifest() -> None:
    payload = {
        "blocks": [{"type": "figure", "media": {"key": "media_1"}}],
        "metadata": {"viewer_identity": {"icon": {"key": "media_2"}}},
        "media_manifest": {
            "media_1": {"artifact_ref": A, "mime_type": "image/png"},
            "media_2": {"artifact_ref": B, "mime_type": "image/png"},
        },
    }
    assert _kinds(extract_references(payload, "")) == {("media", A), ("icon", B)}


def test_custom_source_data_sources_and_purposes() -> None:
    payload = {
        "pages": [
            {
                "id": "main",
                "blocks": [
                    {"type": "custom", "source_artifact": A},
                    {
                        "type": "data_table",
                        "columns": [{"key": "photo", "format": "image", "image_purpose": "pets"}],
                    },
                    {"type": "person_profile", "document_purpose": "scans"},
                ],
            }
        ],
        "data_sources": {
            "follow": {"artifact": B},
            "pinned": {"artifact": C, "pinned": A},
        },
    }
    references = extract_references(payload, "")
    assert _kinds(references) == {
        ("custom_source", A),
        ("data_follow", B),
        ("data_pinned", A),
        ("data_base", C),
        ("purpose", "pets"),
        ("purpose", "scans"),
    }
    assert next(ref for ref in references if ref.ref_kind == "data_follow").follows_head


def test_urls_embed_or_link_and_inline_actions_name_ids() -> None:
    content = (
        f"![chart](/api/v1/artifacts/{A}/bytes?mode=view)\n"
        f"See [the report](/api/v1/deliverables/{D}/view) and [the draft](/api/v1/deliverables/{E})\n"
        f'<img src="https://cognis.example.org/api/v1/artifacts/view/attachments/{B}/x.png?exp=1&sig=s">\n'
        "![logo][brand]\n\n"
        f"[brand]: /api/v1/artifacts/latest/{C}/view?exp=1&sig=s\n"
    )
    payload = {
        "blocks": [
            {"type": "action", "href": f"/library/artifact/{C}"},
            {"type": "markdown", "content": f"![inline](/api/v1/artifacts/{C}/bytes)"},
        ],
        "assets": [{"type": "image", "url": f"/api/v1/artifacts/{B}/bytes"}],
        "actions": {
            "refresh": {
                "label": "Refresh",
                "workflow": {
                    "steps": [
                        {
                            "name": "load",
                            "type": "tool_call",
                            "tool_call": {"tool": "artifact_read", "args": {"ref": A}},
                        }
                    ]
                },
            }
        },
    }
    references = extract_references(payload, content)
    found = {
        (ref.ref_kind, ref.target_id or ref.object_key, ref.follows_head) for ref in references
    }
    assert found == {
        ("url_embed", A, False),
        ("url_link", D, False),
        ("url_link", E, False),
        ("url_embed", ("attachments", B), False),
        ("url_embed", C, True),
        ("url_link", C, False),
        ("url_embed", C, False),
        ("url_embed", B, False),
        ("workflow_arg", A, False),
    }


def test_document_and_public_links_name_their_documents() -> None:
    import base64

    def signed(raw: str) -> str:
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    content = (
        f"Open [the notes](/d/{A}) or [revision 2](/d/{D}?rev=2).\n"
        f"![photo](https://cognis.example.org/s/{signed(f'{B}.1.view.' + 'f' * 64)})\n"
        f"Public [report](https://cognis.example.org/s/{signed(f'{E}.1.' + 'f' * 64)}) and a "
        f"[comment link](https://cognis.example.org/s/{'a1' * 11}).\n"
    )
    found = {
        (ref.ref_kind, ref.target_id, ref.follows_head)
        for ref in extract_references(None, content, markdown=True)
    }
    assert found == {
        ("url_link", A, True),
        ("url_link", D, True),
        ("url_embed", B, True),
        ("url_link", E, False),
    }


def test_markdown_images_naming_a_file_embed_it() -> None:
    content = f"![QR Platba]({A})\n\n![logo][brand]\n\n[brand]: {B}\n\nPlain mention of {C}."
    assert _kinds(extract_references(None, content, markdown=True)) == {
        ("url_embed", A),
        ("url_embed", B),
    }


def test_only_rich_markdown_blocks_show_images_named_by_file() -> None:
    payload = {
        "blocks": [
            {"type": "markdown", "content": f"![chart]({C}) and [file]({D})"},
            {"type": "code", "language": "markdown", "content": f"![QR]({A})"},
            {"type": "callout", "content": f"See ![logo]({B})"},
        ]
    }
    # The derived Markdown fallback of a Rich revision is not what readers see.
    assert _kinds(extract_references(payload, f"![QR]({A})")) == {("url_embed", C)}
    # HTML and plain content show image syntax as text.
    assert extract_references(None, f"<p>![QR]({A})</p>") == []


def test_a_markdown_image_written_as_code_is_no_reference() -> None:
    chart = f"art_{'9' * 32}"
    content = (
        f"Write `![QR]({A})` to show it:\n\n```markdown\n![QR]({B})\n````\n\n"
        f"Or indent it:\n\n    ![QR]({B})\n\n"
        f"![logo][brand]\n\n[brand]:\n    {C}\n\n![chart]({chart})\n"
    )
    assert _kinds(extract_references(None, content, markdown=True)) == {
        ("url_embed", C),
        ("url_embed", chart),
    }


def test_an_external_url_or_plain_text_id_is_not_a_reference() -> None:
    payload = {"blocks": [{"type": "markdown", "content": f"Mention {A} in text only"}]}
    assert extract_references(payload, "https://example.org/api/v2/thing") == []


# A field is reference-like when one of its underscore-separated words is.
_REFERENCE_WORDS = re.compile(
    r"(?:^|_)(?:artifacts?|refs?|media|sources?|urls?|src|href|icons?|pinned|purpose|images?"
    r"|photos?|documents?|files?|links?|assets?|deliverables?|attachments?|workflows?"
    r"|args)(?:_|$)|^tool_call$"
)


def _property_names(node: object, names: set[str]) -> set[str]:
    if isinstance(node, dict):
        for key in ("properties", "patternProperties"):
            for name, child in (node.get(key) or {}).items():
                names.add(name)
                _property_names(child, names)
        for key, child in node.items():
            if key not in ("properties", "patternProperties"):
                _property_names(child, names)
    elif isinstance(node, list):
        for child in node:
            _property_names(child, names)
    return names


def test_every_reference_like_field_of_the_rich_contract_is_classified() -> None:
    # The write_deliverable Rich schema inlines the media, custom block, data source,
    # live block and viewer icon models.
    names = _property_names(write_tool._GENERIC_RICH_PAYLOAD_SCHEMA, set())
    assert {"media", "source_artifact", "data_sources", "pinned", "image_purpose"} <= names
    unclassified = sorted(
        name
        for name in names
        if _REFERENCE_WORDS.search(name)
        and name not in REFERENCE_FIELDS
        and name not in NON_REFERENCE_FIELDS
    )
    assert unclassified == []


async def _stored_revision(env, *, rich: dict | None, content: str, status: str) -> str:
    """A revision written by an earlier release: payload stored, never indexed."""
    ref = f"dlv_{uuid.uuid4().hex}"
    stored = await store_deliverable_payload(
        env.store,
        deliverable_id=ref,
        content=content,
        format="rich" if rich is not None else "markdown",
        rich_payload=rich,
        outputs=None,
    )
    async with env.factory() as session:
        session.add(
            DeliverableRow(
                deliverable_id=ref,
                owner_email=OWNER,
                conversation_id="chat-trash",
                lineage_id=ref,
                storage_namespace=stored.namespace,
                storage_object_id=stored.object_id,
                content_key=stored.content.key,
                content_mime=stored.content.mime,
                content_size=stored.content.size or 0,
                content_hash=stored.content.hash,
                format="rich" if rich is not None else "markdown",
                rich_key=stored.rich.key,
                rich_size=stored.rich.size,
                rich_hash=stored.rich.hash,
                status=status,
            )
        )
        await session.commit()
    return ref


async def _references(env) -> set[tuple[str, str, str, str | None, str | None]]:
    async with env.factory() as session:
        rows = await session.execute(
            sa.select(
                ContentReferenceRow.source_id,
                ContentReferenceRow.ref_kind,
                ContentReferenceRow.target_kind,
                ContentReferenceRow.target_id,
                ContentReferenceRow.target_lineage_id,
            )
        )
        return set(rows.tuples())


async def test_backfill_indexes_every_referrer_once_and_opens_the_gate(trash_env):  # noqa: F811
    env = trash_env
    image = await env.file()
    html = await env.file(content=b"<p>x</p>", mime="text/html", kind="file")
    table = await env.file(content=b"a,b\n1,2\n", mime="text/csv", kind="file")
    root = await env.file(content=b"a\n1\n", mime="text/csv", kind="file")
    head = await env.file(lineage_id=root, revision=2, supersedes=root)
    media = await _stored_revision(
        env,
        rich={
            "blocks": [{"type": "figure", "media": {"key": "media_x"}}],
            "media_manifest": {"media_x": {"artifact_ref": image}},
        },
        content="# Media",
        status="delivered",
    )
    sources = await _stored_revision(
        env,
        rich={
            "blocks": [{"type": "custom", "source_artifact": html}],
            "data_sources": {"rows": {"artifact": table}, "old": {"artifact": root}},
        },
        content="# Sources",
        status="rejected",
    )
    linked = await _stored_revision(
        env, rich=None, content=f"[open](/api/v1/artifacts/{head}/bytes)", status="delivered"
    )
    # A replaced draft keeps its payload until it is released, and it counts.
    replaced = await _stored_revision(
        env, rich=None, content=f"![x](/api/v1/artifacts/{image}/bytes)", status="superseded"
    )
    missing = await _stored_revision(env, rich=None, content="# Gone", status="delivered")
    await env.store.async_delete_object("deliverables", missing)

    async with env.factory() as session:
        assert not await references_ready(session)
    report = await index_pending_references(env.factory, env.store, batch_size=2)
    assert (report.scanned, report.indexed, report.unreadable, report.failed) == (
        5,
        5,
        [missing],
        [],
    )
    assert await _references(env) == {
        (media, "media", "artifact", image, None),
        (sources, "custom_source", "artifact", html, None),
        (sources, "data_follow", "artifact", table, table),
        (sources, "data_follow", "artifact", root, root),
        (linked, "url_link", "artifact", head, None),
        (replaced, "url_embed", "artifact", image, None),
    }
    async with env.factory() as session:
        assert await references_ready(session)
        versions = set(
            await session.scalars(
                sa.select(DeliverableRow.references_version).where(
                    DeliverableRow.deliverable_id.in_([media, sources, linked, replaced, missing])
                )
            )
        )
    assert versions == {EXTRACTOR_VERSION}
    # A second run reads nothing.
    again = await index_pending_references(env.factory, env.store)
    assert (again.scanned, again.indexed) == (0, 0)


async def test_backfill_retries_a_payload_storage_error(trash_env, monkeypatch):  # noqa: F811
    env = trash_env
    ref = await _stored_revision(env, rich=None, content="# Later", status="delivered")

    async def unavailable(*_args, **_kwargs):
        raise OSError("storage unavailable")

    original = env.store.async_load
    monkeypatch.setattr(env.store, "async_load", unavailable)
    report = await index_pending_references(env.factory, env.store)
    assert report.failed == [ref]
    async with env.factory() as session:
        assert not await references_ready(session)
    monkeypatch.setattr(env.store, "async_load", original)
    assert (await index_pending_references(env.factory, env.store)).indexed == 1


async def test_a_write_records_its_references_in_the_same_transaction(trash_env):  # noqa: F811
    env = trash_env
    image = await env.file()
    ref = await env.document(
        rich={"type": "report", "blocks": [{"type": "figure", "media": {"ref": image}}]},
        content=f"See [file](/api/v1/artifacts/{image}/bytes)",
    )
    assert await _references(env) == {
        (ref, "media", "artifact", image, None),
        (ref, "url_link", "artifact", image, None),
    }
    async with env.factory() as session:
        row = await session.get(DeliverableRow, ref)
        assert row.references_version == EXTRACTOR_VERSION
        assert await references_ready(session)


async def test_a_markdown_image_of_a_temporary_file_keeps_it(trash_env):  # noqa: F811
    env = trash_env
    image = await env.file(status="temporary")
    async with env.factory() as session:
        await session.execute(
            sa.update(ArtifactRecordRow)
            .where(ArtifactRecordRow.artifact_id == image)
            .values(expires_at=datetime.now(UTC) + timedelta(hours=1))
        )
        await session.commit()
    ref = await env.document(content=f"Záloha je po splatnosti.\n\n![QR Platba]({image})")
    assert await _references(env) == {(ref, "url_embed", "artifact", image, None)}
    # A tool output the document shows no longer expires with the tool's session.
    assert await env.status(image) == "attached"


async def test_a_write_naming_a_trashed_file_fails(trash_env):  # noqa: F811
    env = trash_env
    html = await env.file(content=b"<p>x</p>", mime="text/html", kind="file")
    async with env.factory() as session:
        await session.execute(
            sa.text("UPDATE artifacts SET status = 'trashed' WHERE artifact_id = :ref"),
            {"ref": html},
        )
        await session.commit()
    payload = {
        "type": "report",
        "blocks": [{"type": "custom", "title": "View", "source_artifact": html}],
    }
    with pytest.raises(RichPayloadValidationError, match="referenced_content_unavailable"):
        await env.document(rich=payload)
    # An embedded URL is a blocking reference too; a plain link may still name it.
    with pytest.raises(RichPayloadValidationError, match="referenced_content_unavailable"):
        await env.document(content=f"![view](/api/v1/artifacts/{html}/bytes?mode=view)")
    assert await _references(env) == set()
    linked = await env.document(content=f"[old view](/api/v1/artifacts/{html}/bytes)")
    assert await _references(env) == {(linked, "url_link", "artifact", html, None)}
