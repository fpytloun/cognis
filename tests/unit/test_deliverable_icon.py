from __future__ import annotations

import base64
import re
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from cognis.api.serializers import deliverable_to_response
from cognis.core.deliverable_authoring import resolve_deliverable_authoring
from cognis.core.deliverable_links import signed_deliverable_view_link
from cognis.core.evaluation_runtime import EvaluationRuntime
from cognis.core.library import LibraryFilters, browse
from cognis.core.rich_composition import composition_hints
from cognis.core.rich_data import RichDataService
from cognis.core.svg_sanitizer import sanitize_svg
from cognis.models.deliverable import RichPayloadValidationError, normalize_rich_payload
from cognis.rendering import deliverables as rendering
from cognis.store.queries import create_artifact_record, create_deliverable
from cognis.ui_assets import StandaloneAssetManifest
from tests.unit.test_deliverable_media import _client, _token
from tests.unit.test_task_continuation_tools import _seed_managed_rich_deliverable

pytest_plugins = ("tests.unit.test_task_continuation_tools",)

OWNER = "owner@example.com"
STATE_ARTIFACT = "art_" + "5" * 32
SCRIPTED_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
    b'viewBox="0 0 24 24" onload="alert(1)">'
    b"<script>alert(2)</script>"
    b'<foreignObject><div xmlns="http://www.w3.org/1999/xhtml">x</div></foreignObject>'
    b'<a href="javascript:alert(3)"><circle cx="12" cy="12" r="4"/></a>'
    b'<use xlink:href="https://evil.test/x.svg#a"/>'
    b"<style>@import url(https://evil.test/a.css);</style>"
    b'<path d="M4 8h12v6a4 4 0 0 1-4 4H8a4 4 0 0 1-4-4z" fill="url(#g)" '
    b'stroke="url(https://evil.test/p)" onclick="alert(4)"/>'
    b'<linearGradient id="g"><stop offset="0" stop-color="#6b4f3a"/></linearGradient>'
    b"</svg>"
)


def _png(width: int = 64, height: int = 64) -> bytes:
    output = BytesIO()
    Image.new("RGB", (width, height), color="saddlebrown").save(output, format="PNG")
    return output.getvalue()


async def _artifact(
    factory,
    artifact_id: str,
    content: bytes,
    mime_type: str,
    *,
    owner: str = OWNER,
    conversation_id: str | None = "conv-controller",
) -> None:
    filename = f"{artifact_id}.{mime_type.rsplit('/', 1)[-1].split('+')[0]}"
    await factory.artifact_store.async_save(
        "attachments", artifact_id, filename, content, mime_type, owner
    )
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id=artifact_id,
            namespace="attachments",
            object_id=artifact_id,
            filename=filename,
            owner_email=owner,
            conversation_id=conversation_id,
            purpose="chat_input",
            kind="image",
            mime_type=mime_type,
            size_bytes=len(content),
            status="temporary",
        )
        await session.commit()


def _payload(icon: dict | None, **extra) -> dict:
    identity = {"label": "Coffee Lab"} if icon is None else {"label": "Coffee Lab", "icon": icon}
    return {
        "title": "Coffee Lab",
        "metadata": {"viewer_identity": identity},
        "blocks": [{"type": "markdown", "content": "Brew log."}],
        **extra,
    }


async def _write(factory, icon: dict | None, *, deliverable_id: str, **kwargs):
    async with factory() as session:
        row = await create_deliverable(
            session,
            deliverable_id=deliverable_id,
            conversation_id="conv-controller",
            content="Coffee Lab",
            format="rich",
            title="Coffee Lab",
            rich=kwargs.pop("rich", None) or _payload(icon),
            artifact_store=factory.artifact_store,
            published_owner_email=OWNER,
            **kwargs,
        )
        await session.commit()
        return row


def test_icon_declaration_accepts_one_source_with_alt() -> None:
    payload, _ = normalize_rich_payload(_payload({"name": "activity"}))
    assert payload["metadata"]["viewer_identity"]["icon"] == {"name": "activity"}
    payload, _ = normalize_rich_payload(_payload({"ref": " art_icon ", "alt": "Cup"}))
    assert payload["metadata"]["viewer_identity"]["icon"] == {"ref": "art_icon", "alt": "Cup"}

    for icon, reason in (
        ({"name": "coffee"}, "invalid_viewer_identity_icon_name"),
        ({"name": "activity", "ref": "art_icon", "alt": "Cup"}, "invalid_viewer_identity_icon"),
        ({"ref": "art_icon"}, "missing_viewer_identity_accessible_name"),
        ({"url": "https://example.test/a.png", "alt": "Cup"}, "unknown_viewer_identity_icon_field"),
    ):
        with pytest.raises(RichPayloadValidationError, match=reason):
            normalize_rich_payload(_payload(icon))


def test_svg_sanitizer_keeps_drawing_and_drops_active_content() -> None:
    sanitized = sanitize_svg(SCRIPTED_SVG)
    assert sanitized is not None
    text = sanitized.decode()
    for needle in (
        "script",
        "alert",
        "onload",
        "onclick",
        "foreignObject",
        "javascript",
        "evil.test",
        "@import",
        "style",
        "use",
    ):
        assert needle not in text
    assert 'fill="url(#g)"' in text
    assert "<path" in text and "stop-color" in text
    assert sanitize_svg(b"<html><script>alert(1)</script></html>") is None
    assert (
        sanitize_svg(
            b'<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>'
        )
        is None
    )


@pytest.mark.asyncio
async def test_image_icon_is_authorized_listed_and_served(
    task_continuation_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    await _artifact(factory, "art_icon_png", _png(), "image/png")
    row = await _write(
        factory, {"ref": "art_icon_png", "alt": "Coffee cup"}, deliverable_id="dlv_icon_png"
    )

    icon = row.rich_payload["metadata"]["viewer_identity"]["icon"]
    assert set(icon) == {"key", "alt"}
    assert row.rich_payload["media_manifest"][icon["key"]]["artifact_ref"] == "art_icon_png"
    expected_url = f"/api/v1/deliverables/dlv_icon_png/media/{icon['key']}?w=160"
    response = deliverable_to_response(row)
    assert response.icon is not None
    assert response.icon.model_dump() == {
        "kind": "image",
        "name": None,
        "url": expected_url,
        "alt": "Coffee cup",
        "accent": "#ea580c",
    }

    async with factory() as session:
        page = await browse(session, OWNER, LibraryFilters())
    listed = next(item for item in page.items if item.id == "dlv_icon_png")
    assert listed.icon is not None and listed.icon.url == expected_url

    with _client(factory, monkeypatch, email=OWNER) as client:
        served = client.get(expected_url)
    assert served.status_code == 200
    assert Image.open(BytesIO(served.content)).size == (64, 64)


@pytest.mark.asyncio
async def test_icon_accent_is_derived_at_write_time_unless_authored(
    task_continuation_db,
) -> None:
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    await _artifact(factory, "art_icon_acc", _png(), "image/png")
    icon = {"ref": "art_icon_acc", "alt": "Coffee cup"}

    derived = await _write(factory, icon, deliverable_id="dlv_acc_derived")
    assert derived.render_metadata["viewer_identity"]["accent"] == "orange"
    # Derived data never enters the authored identity.
    assert "accent" not in derived.rich_payload["metadata"]["viewer_identity"]

    for authored, expected in (("teal", "teal"), ("#C8A27A", "#c8a27a"), ("none", None)):
        payload = _payload(icon)
        payload["metadata"]["viewer_identity"]["accent"] = authored
        row = await _write(
            factory, icon, deliverable_id=f"dlv_acc_{authored.strip('#').lower()}", rich=payload
        )
        assert row.render_metadata["viewer_identity"].get("accent") == expected


@pytest.mark.asyncio
async def test_generated_image_icon_lists_as_a_small_variant(
    task_continuation_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    # Stored the way the image tool stores generated images: `images` namespace, no extension.
    original = _png(1024, 1024)
    image_id = "img_" + "4" * 32
    await factory.artifact_store.async_save(
        "images", image_id, "image", original, "image/png", OWNER
    )
    async with factory() as session:
        await create_artifact_record(
            session,
            artifact_id=image_id,
            namespace="images",
            object_id=image_id,
            filename="image",
            owner_email=OWNER,
            conversation_id="conv-controller",
            purpose="tool_output",
            kind="image",
            mime_type="image/png",
            size_bytes=len(original),
            status="attached",
        )
        await session.commit()
    row = await _write(factory, {"ref": image_id, "alt": "Car"}, deliverable_id="dlv_icon_img")

    icon = deliverable_to_response(row).icon
    assert icon is not None and icon.kind == "image" and icon.url is not None
    with _client(factory, monkeypatch, email=OWNER) as client:
        served = client.get(icon.url)
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/webp"
    assert Image.open(BytesIO(served.content)).size == (160, 160)


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True], ids=["static", "live-data"])
@pytest.mark.parametrize("mime_type", ["image/svg+xml", "image/png"])
async def test_server_rendered_view_shows_the_icon_in_the_readers_scope(
    task_continuation_db, monkeypatch: pytest.MonkeyPatch, live: bool, mime_type: str
) -> None:
    """Without the UI bundle, /view renders on the server; scoped media must stay scoped."""
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    svg = mime_type == "image/svg+xml"
    await _artifact(factory, "art_icon_scope", SCRIPTED_SVG if svg else _png(), mime_type)
    rich = _payload({"ref": "art_icon_scope", "alt": "Cup"})
    runtime = EvaluationRuntime()
    if live:
        service = RichDataService(factory, factory.artifact_store, runtime)
        factory.configure(info={"rich_data_service": service})
        await _artifact(factory, STATE_ARTIFACT, b'{"stock": 4}', "application/json")
        rich["data_sources"] = {"state": {"artifact": STATE_ARTIFACT}}
        rich["blocks"] = [
            {"type": "metric", "label": "Stock", "value": {"bind": "{{ data.state.stock }}"}}
        ]
    row = await _write(factory, None, deliverable_id="dlv_icon_scope", rich=rich)
    key = row.rich_payload["metadata"]["viewer_identity"]["icon"]["key"]
    media = f"/api/v1/deliverables/dlv_icon_scope/media/{key}"
    scoped = f"{media}?accessor_conversation_id=conv-controller"
    kind = ' type="image/svg+xml"' if svg else ""

    try:
        # One event loop for the app and the evaluation workers it starts.
        app = _client(factory, monkeypatch, email=OWNER).app
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            scoped_page = await client.get(
                "/api/v1/deliverables/dlv_icon_scope/view",
                params={"accessor_conversation_id": "conv-controller"},
            )
            plain_page = await client.get("/api/v1/deliverables/dlv_icon_scope/view")
            icon = await client.get(scoped)
    finally:
        await runtime.close()

    assert scoped_page.status_code == 200 and plain_page.status_code == 200
    page = scoped_page.text
    assert f'<link rel="icon"{kind} href="{scoped}"' in page
    assert f'<meta property="og:image" content="{scoped}">' in page
    # The header shows the icon: a media URL, or bytes embedded with the live data.
    header = re.search(r'<img class="viewer-identity-image" src="([^"]+)"', page)
    assert header is not None
    if live:
        assert header.group(1).startswith(f"data:{mime_type};base64,")
        if svg:
            embedded = base64.b64decode(header.group(1).split(",", 1)[1])
            assert b"script" not in embedded and b"onload" not in embedded
    else:
        assert header.group(1) == scoped
    # Another reader's render, cached or not, never carries this reader's scope.
    assert "accessor_conversation_id" not in plain_page.text
    assert f'<link rel="icon"{kind} href="{media}"' in plain_page.text
    assert icon.status_code == 200 and b"script" not in icon.content


@pytest.mark.asyncio
async def test_svg_icon_is_served_sanitized_to_readers_and_share_guests(
    task_continuation_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    await _artifact(factory, "art_icon_svg", SCRIPTED_SVG, "image/svg+xml")
    row = await _write(
        factory, {"ref": "art_icon_svg", "alt": "Coffee cup"}, deliverable_id="dlv_icon_svg"
    )
    key = row.rich_payload["metadata"]["viewer_identity"]["icon"]["key"]
    share = signed_deliverable_view_link(
        factory.artifact_store, "dlv_icon_svg", base_url="http://testserver", ttl_seconds=60
    )
    token = _token(share.url)

    with _client(factory, monkeypatch, email=OWNER) as client:
        private = client.get(f"/api/v1/deliverables/dlv_icon_svg/media/{key}?w=160")
        public = client.get(f"/api/v1/deliverables/share/{token}/media/{key}")
    with _client(factory, monkeypatch, email="other@example.com") as client:
        denied = client.get(f"/api/v1/deliverables/dlv_icon_svg/media/{key}")

    for served in (private, public):
        assert served.status_code == 200
        assert served.headers["content-type"] == "image/svg+xml"
        assert "sandbox" in served.headers["content-security-policy"]
        assert served.headers["x-content-type-options"] == "nosniff"
        assert b"script" not in served.content and b"onload" not in served.content
        assert b"<path" in served.content
    assert denied.status_code == 404

    monkeypatch.setattr(
        rendering,
        "resolve_standalone_manifest",
        lambda: StandaloneAssetManifest(directory=Path("/"), script="a.js", styles=()),
    )
    shell = rendering.render_standalone_shell(
        row,
        media_base=f"/api/v1/deliverables/share/{token}/media",
        standalone_url="/view",
        pdf_url="/pdf",
    )
    assert (
        f'<link rel="icon" type="image/svg+xml" href="/api/v1/deliverables/share/{token}/media/'
        f'{key}?w=160"'
    ) in shell
    assert f'<meta property="og:image" content="/api/v1/deliverables/share/{token}/media/' in shell


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("artifact", "reason"),
    [
        (("art_icon_txt", b"plain text", "text/plain", OWNER), "unsupported_rich_media_type"),
        (("art_icon_gif", _png(), "image/gif", OWNER), "unsupported_rich_media_type"),
        (
            (
                "art_icon_big",
                b"<svg xmlns='http://www.w3.org/2000/svg'>" + b" " * 70_000 + b"</svg>",
                "image/svg+xml",
                OWNER,
            ),
            "invalid_rich_media_size",
        ),
        (
            ("art_icon_bad", b"<svg><unclosed></svg>", "image/svg+xml", OWNER),
            "invalid_rich_media_dimensions",
        ),
        (("art_icon_other", _png(), "image/png", "other@example.com"), "rich_media_not_accessible"),
    ],
)
async def test_icon_rejects_unsafe_or_unauthorized_artifacts(
    task_continuation_db, artifact, reason
) -> None:
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    artifact_id, content, mime_type, owner = artifact
    await _artifact(
        factory,
        artifact_id,
        content,
        mime_type,
        owner=owner,
        conversation_id="conv-controller" if owner == OWNER else None,
    )
    with pytest.raises(RichPayloadValidationError, match=reason) as error:
        await _write(factory, {"ref": artifact_id, "alt": "Cup"}, deliverable_id="dlv_icon_bad")
    assert error.value.path == "$.metadata.viewer_identity.icon.ref"


@pytest.mark.asyncio
async def test_revision_keeps_icon_unless_it_declares_or_clears_one(task_continuation_db) -> None:
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    await _artifact(factory, "art_icon_rev", _png(), "image/png")
    first = await _write(
        factory,
        {"ref": "art_icon_rev", "alt": "Coffee cup"},
        deliverable_id="dlv_11111111111111111111111111111111",
    )
    first_icon = first.rich_payload["metadata"]["viewer_identity"]["icon"]

    head = first.deliverable_id

    async def revise(payload: dict, deliverable_id: str):
        nonlocal head
        authoring = await resolve_deliverable_authoring(
            {"action": "rich", "payload": payload, "supersedes": head},
            session_factory=factory,
            artifact_store=factory.artifact_store,
            owner_email=OWNER,
            conversation_id="conv-controller",
            agent_id="agent-owner",
        )
        row = await _write(
            factory,
            None,
            deliverable_id=deliverable_id,
            rich=authoring.rich,
            supersedes_deliverable_id=head,
            media_owner_email=OWNER,
            media_accessor_agent_id="agent-owner",
        )
        head = row.deliverable_id
        return row

    body = {"title": "Coffee Lab", "blocks": [{"type": "markdown", "content": "Rev 2."}]}
    kept = await revise(body, "dlv_22222222222222222222222222222222")
    assert kept.rich_payload["metadata"]["viewer_identity"]["icon"] == first_icon
    assert first_icon["key"] in kept.rich_payload["media_manifest"]
    kept_icon = deliverable_to_response(kept).icon
    assert kept_icon is not None
    assert kept_icon.url == f"/api/v1/deliverables/{head}/media/{first_icon['key']}?w=160"

    renamed = await revise(
        {**body, "metadata": {"viewer_identity": {"icon": {"name": "check", "alt": "Done"}}}},
        "dlv_33333333333333333333333333333333",
    )
    assert deliverable_to_response(renamed).icon.model_dump(exclude_none=True) == {
        "kind": "name",
        "name": "check",
        "alt": "Done",
    }
    cleared = await revise(
        {**body, "metadata": {"viewer_identity": None}}, "dlv_44444444444444444444444444444444"
    )
    assert deliverable_to_response(cleared).icon is None


def test_dashboards_and_apps_without_icon_get_a_composition_hint() -> None:
    blocks = [{"type": "markdown", "content": "x"}]
    icon = {"viewer_identity": {"icon": {"name": "activity", "alt": "Ops"}}}

    def codes(payload: dict) -> set[str]:
        return {hint["code"] for hint in composition_hints(payload)}

    assert "missing_icon" in codes({"type": "dashboard", "blocks": blocks})
    assert "missing_icon" in codes({"pages": [{"id": "a", "title": "A", "blocks": blocks}]})
    assert "missing_icon" not in codes({"type": "dashboard", "metadata": icon, "blocks": blocks})
    assert "missing_icon" not in codes({"type": "report", "blocks": blocks})


def test_svg_sanitizer_refuses_declarations_in_any_encoding_and_deep_nesting() -> None:
    ns = 'xmlns="http://www.w3.org/2000/svg"'
    utf16_bomb = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        f'<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg {ns}><text>&a;</text></svg>'
    ).encode("utf-16")
    assert sanitize_svg(utf16_bomb) is None
    utf16_plain = f'<?xml version="1.0" encoding="UTF-16"?><svg {ns}><rect width="2"/></svg>'
    assert sanitize_svg(utf16_plain.encode("utf-16")) == (
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="2" /></svg>'
    )
    deep = f"<svg {ns}>" + "<g>" * 5000 + "</g>" * 5000 + "</svg>"
    assert sanitize_svg(deep.encode()) is None
    unknown = f'<?xml version="1.0" encoding="x-no-such-codec"?><svg {ns}/>'
    assert sanitize_svg(unknown.encode()) is None


@pytest.mark.asyncio
async def test_pdf_renders_image_icon_as_square() -> None:
    import pypdfium2

    from cognis.rendering.rich_visuals import ResolvedMedia

    key = "media_" + "c" * 24
    image = BytesIO()
    Image.new("RGB", (32, 32), (255, 0, 0)).save(image, format="PNG")
    png = image.getvalue()
    payload, _ = normalize_rich_payload(_payload({"key": key, "alt": "Red icon"}))
    payload["media_manifest"] = {key: {"mime_type": "image/png", "size_bytes": len(png)}}
    row = SimpleNamespace(
        deliverable_id="dlv_x", title="Lab", format="rich", rich_payload=payload, content="Lab"
    )
    source = "data:image/png;base64," + base64.b64encode(png).decode()
    document = rendering.render_standalone_html(
        row,
        media_resolver=lambda *_args: ResolvedMedia(src=source, mime_type="image/png"),
        render_target="pdf",
    )
    pdf = (await rendering.render_pdf_bytes(document)).content
    page = pypdfium2.PdfDocument(pdf)[0].render(scale=2).to_pil().convert("RGB")
    red = [
        (x, y)
        for y in range(page.height)
        for x in range(page.width)
        if (color := page.getpixel((x, y)))[0] > 200 and color[1] < 40 and color[2] < 40
    ]
    assert red
    width = max(x for x, _ in red) - min(x for x, _ in red) + 1
    height = max(y for _, y in red) - min(y for _, y in red) + 1
    # A 24 CSS-pixel tile is 36 raster pixels at 2x PDF scale, before clipping.
    assert 24 <= width <= 36
    assert 24 <= height <= 36
    assert abs(width - height) <= 2


@pytest.mark.asyncio
async def test_pdf_draws_an_embedded_svg_icon() -> None:
    from pypdf import PdfReader
    from pypdf.generic import StreamObject

    from cognis.rendering.rich_visuals import ResolvedMedia

    key = "media_" + "c" * 24
    red = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" fill="#ff0000"/></svg>'
    source = "data:image/svg+xml;base64," + base64.b64encode(red).decode()
    payload, _ = normalize_rich_payload(_payload({"key": key, "alt": "Cup"}))
    payload["media_manifest"] = {key: {"mime_type": "image/svg+xml", "size_bytes": len(red)}}
    row = SimpleNamespace(
        deliverable_id="dlv_x", title="Lab", format="rich", rich_payload=payload, content="Lab"
    )

    async def red_fill_drawn(resolved: ResolvedMedia | None) -> bool:
        document = rendering.render_standalone_html(
            row, media_resolver=lambda _ref, _target: resolved, render_target="pdf"
        )
        pdf = (await rendering.render_pdf_bytes(document)).content
        reader = PdfReader(BytesIO(pdf))
        # The icon is painted from its own form XObject; look at every stream.
        streams = (reader.get_object(number) for number in range(1, reader.trailer["/Size"]))
        return any(
            isinstance(stream, StreamObject) and b"1 0 0 rg" in stream.get_data()
            for stream in streams
        )

    assert await red_fill_drawn(ResolvedMedia(src=source, mime_type="image/svg+xml"))
    assert not await red_fill_drawn(None)


def test_static_page_and_scoped_shell_carry_the_image_icon(monkeypatch) -> None:
    from cognis.rendering.rich_visuals import ResolvedMedia

    key = "media_" + "c" * 24
    payload, _ = normalize_rich_payload(_payload({"key": key, "alt": "Cup"}))
    payload["media_manifest"] = {key: {"mime_type": "image/svg+xml", "size_bytes": 10}}
    row = SimpleNamespace(
        deliverable_id="dlv_x", title="Lab", format="rich", rich_payload=payload, content="Lab"
    )
    seen: list[str] = []

    def resolver(reference, target):
        seen.append(reference.ref_id)
        return ResolvedMedia(
            src=f"/api/v1/deliverables/share/t/media/{reference.ref_id}", mime_type="image/svg+xml"
        )

    page = rendering.render_standalone_html(row, media_resolver=resolver)
    src = f"/api/v1/deliverables/share/t/media/{key}"
    assert seen and set(seen) == {key}
    assert f'<link rel="icon" type="image/svg+xml" href="{src}"' in page
    assert f'<meta property="og:image" content="{src}">' in page
    assert f'<img class="viewer-identity-image" src="{src}" width="24" height="24" alt="">' in page
    # The type glyph is in place for a failed load and shown when nothing resolves.
    assert '<svg class="viewer-identity-type"' in page
    assert 'data-cognis-runtime="identity-image-fallback"' in page
    unresolved = rendering.render_standalone_html(row, media_resolver=lambda _r, _t: None)
    assert '<svg class="viewer-identity-type"' in unresolved
    assert 'class="viewer-identity-image"' not in unresolved
    assert 'rel="icon"' not in unresolved

    monkeypatch.setattr(
        rendering,
        "resolve_standalone_manifest",
        lambda: StandaloneAssetManifest(directory=Path("/"), script="a.js", styles=()),
    )
    shell = rendering.render_standalone_shell(
        row,
        media_base="/api/v1/deliverables/dlv_x/media",
        standalone_url="",
        pdf_url="",
        media_query="accessor_conversation_id=conv_1",
    )
    assert (
        f'href="/api/v1/deliverables/dlv_x/media/{key}?w=160&amp;accessor_conversation_id=conv_1"'
        in shell
    )
    assert 'data-media-query="accessor_conversation_id=conv_1"' in shell


def test_write_schema_matches_the_runtime_icon_forms() -> None:
    from cognis.core.tool_arguments import validate_tool_arguments
    from cognis.tools.builtin.workflow import _RICH_WRITE_DELIVERABLE_SCHEMA

    def accepted(icon: dict, label: str | None = None) -> bool:
        identity = {"icon": icon} if label is None else {"label": label, "icon": icon}
        args = {
            "action": "rich",
            "payload": {**_payload(None), "metadata": {"viewer_identity": identity}},
        }
        return (
            validate_tool_arguments(
                "write_deliverable", args, schema=_RICH_WRITE_DELIVERABLE_SCHEMA
            )
            is None
        )

    assert accepted({"ref": "art_icon", "alt": "Cup"})
    assert accepted({"key": "media_" + "a" * 24, "alt": "Cup"}, label="Lab")
    assert accepted({"name": "check"}, label="Lab")
    assert accepted({"name": "check", "alt": "Done"})
    assert not accepted({"name": "check"})
    assert not accepted({"ref": "art_icon"}, label="Lab")
    assert not accepted({"ref": "art_icon", "name": "check", "alt": "Cup"}, label="Lab")
    assert not accepted({"ref": "art_icon", "name": "check"}, label="Lab")


@pytest.mark.asyncio
async def test_revision_reusing_an_icon_key_derives_the_missing_accent_hue(
    task_continuation_db, monkeypatch
) -> None:
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    await _artifact(factory, "art_icon_old", _png(), "image/png")
    # A document written before the accent existed: its manifest carries no derived hue.
    monkeypatch.setattr("cognis.core.deliverable_media.icon_dominant_hue", lambda _content: None)
    first = await _write(
        factory,
        {"ref": "art_icon_old", "alt": "Coffee cup"},
        deliverable_id="dlv_77777777777777777777777777777777",
    )
    monkeypatch.undo()
    key = first.rich_payload["metadata"]["viewer_identity"]["icon"]["key"]
    assert "dominant_hue" not in first.rich_payload["media_manifest"][key]
    assert "accent" not in first.render_metadata["viewer_identity"]

    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Coffee Lab",
                "blocks": [{"type": "markdown", "content": "Rev 2."}],
            },
            "supersedes": first.deliverable_id,
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=OWNER,
        conversation_id="conv-controller",
        agent_id="agent-owner",
    )
    second = await _write(
        factory,
        None,
        deliverable_id="dlv_88888888888888888888888888888888",
        rich=authoring.rich,
        supersedes_deliverable_id=first.deliverable_id,
        media_owner_email=OWNER,
        media_accessor_agent_id="agent-owner",
    )
    assert second.rich_payload["metadata"]["viewer_identity"]["icon"]["key"] == key
    assert second.rich_payload["media_manifest"][key]["dominant_hue"] == "orange"
    assert second.render_metadata["viewer_identity"]["accent"] == "orange"
    assert "accent" not in second.rich_payload["metadata"]["viewer_identity"]


@pytest.mark.asyncio
async def test_revision_cannot_move_a_media_key_into_another_role(task_continuation_db) -> None:
    factory = task_continuation_db
    await _seed_managed_rich_deliverable(factory)
    await _artifact(factory, "art_icon_role", SCRIPTED_SVG, "image/svg+xml")
    first = await _write(
        factory,
        {"ref": "art_icon_role", "alt": "Cup"},
        deliverable_id="dlv_55555555555555555555555555555555",
    )
    svg_key = first.rich_payload["metadata"]["viewer_identity"]["icon"]["key"]
    with pytest.raises(RichPayloadValidationError, match="unsupported_rich_media_type") as error:
        await _write(
            factory,
            None,
            deliverable_id="dlv_66666666666666666666666666666666",
            rich={
                "title": "Coffee Lab",
                "blocks": [{"type": "figure", "media": {"key": svg_key, "alt": "Cup"}}],
            },
            supersedes_deliverable_id=first.deliverable_id,
            media_owner_email=OWNER,
            media_accessor_agent_id="agent-owner",
        )
    assert error.value.path == "$.blocks[0].media.key"


def test_standalone_page_uses_a_named_icon_as_a_generated_favicon(monkeypatch) -> None:
    monkeypatch.setattr(
        rendering,
        "resolve_standalone_manifest",
        lambda: StandaloneAssetManifest(directory=Path("/"), script="a.js", styles=()),
    )
    payload, _ = normalize_rich_payload(_payload({"name": "check", "alt": "Done"}))
    row = SimpleNamespace(
        deliverable_id="dlv_x", title="Lab", format="rich", rich_payload=payload, content="Lab"
    )
    page = rendering.render_standalone_shell(row, media_base="/m", standalone_url="", pdf_url="")
    assert '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,' in page
    assert "%E2%9C%93" in page  # the fixed check-mark glyph
    assert "og:image" not in page


def test_listing_icon_ignores_unregistered_values() -> None:
    from cognis.core.deliverable_icon import deliverable_icon

    assert deliverable_icon("dlv_x", {"icon": {"name": "coffee"}}) is None
    assert deliverable_icon("dlv_x", {"icon": {"key": "../etc/passwd"}}) is None
    assert deliverable_icon("dlv_x", SimpleNamespace()) is None
