"""Custom block contract: validation, evaluation, authoring and static fallbacks."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.deliverable_authoring import resolve_deliverable_authoring
from cognis.core.evaluation_runtime import EvaluationRuntime
from cognis.core.rich_composition import composition_hints
from cognis.models.deliverable import RichPayloadValidationError, normalize_required_rich_payload
from cognis.store.queries import create_conversation

SOURCE = "<!doctype html><p id='out'></p><script>cognis.on('data', d => out.textContent = d.total)</script>"
STATE = "art_" + "a" * 32


def custom(**fields: Any) -> dict[str, Any]:
    return {"type": "custom", "title": "Brew ratio", "source": SOURCE, **fields}


def document(*blocks: dict[str, Any], **top: Any) -> dict[str, Any]:
    return {
        "title": "Coffee",
        "data_sources": {"state": {"artifact": STATE}},
        "params": {
            "process": {"type": "enum", "options": ["All", "Washed"], "default": "All"},
        },
        "actions": {
            "log": {
                "label": "Log a brew",
                "inputs": {"grams": {"type": "number", "min": 1, "max": 60, "default": 18}},
                "chat": "Log a brew",
            },
            "photo": {
                "label": "Add a photo",
                "inputs": {"label": {"type": "file", "accept": ["image/*"]}},
                "chat": "Store a photo",
            },
        },
        "blocks": list(blocks),
        **top,
    }


def test_declared_custom_block_normalizes_to_its_canonical_definition() -> None:
    block = custom(
        height=360,
        data={"total": {"bind": "{{ data.state.grams }}"}, "rows": {"query": "SELECT 1 AS n"}},
        params=["process"],
        actions=["log"],
        links=["kofio.cz", "youtube.com"],
        libraries=["chartjs"],
        fallback="Brew ratio calculator. Open the live document to use it.",
    )
    payload, _ = normalize_required_rich_payload(document(block))

    assert payload["blocks"][0] == {
        "type": "custom",
        "title": "Brew ratio",
        "source": SOURCE,
        "height": 360,
        "data": {"total": {"bind": "{{ data.state.grams }}"}, "rows": {"query": "SELECT 1 AS n"}},
        "params": ["process"],
        "actions": ["log"],
        "links": ["kofio.cz", "youtube.com"],
        "libraries": ["chartjs"],
        "fallback": "Brew ratio calculator. Open the live document to use it.",
    }


def test_inline_source_has_its_own_cap_above_the_shared_string_cap() -> None:
    # 40 KiB is above the 16 KiB cap on ordinary Rich strings and below the 64 KiB source cap.
    large = "<script>" + "x" * 40_000 + "</script>"
    payload, _ = normalize_required_rich_payload({"blocks": [custom(source=large)]})
    assert payload["blocks"][0]["source"] == large


@pytest.mark.parametrize(
    ("block", "path"),
    [
        (custom(source_artifact="art_" + "b" * 32), "$.blocks[0]"),
        ({"type": "custom", "title": "Empty"}, "$.blocks[0]"),
        (custom(source="<p>" + "x" * 70_000), "$.blocks[0]"),
        (custom(source="   "), "$.blocks[0]"),
        (custom(height=40), "$.blocks[0].height"),
        (custom(height=300, aspect_ratio="16:9"), "$.blocks[0]"),
        (custom(aspect_ratio="9:40"), "$.blocks[0]"),
        (custom(aspect_ratio="wide"), "$.blocks[0]"),
        (custom(data={"bind": {"bind": "{{ 1 }}"}}), "$.blocks[0]"),
        (
            custom(data={"total": {"bind": "{{ 1 }}", "query": "SELECT 1"}}),
            "$.blocks[0].data.total",
        ),
        (custom(libraries=["jquery"]), "$.blocks[0].libraries[0]"),
        (custom(params=["process", "process"]), "$.blocks[0]"),
        (custom(html="<p>raw</p>"), "$.blocks[0].html"),
        (custom(title=""), "$.blocks[0].title"),
        (custom(height=True), "$.blocks[0].height"),
        # Link hosts are bare lowercase DNS names: no scheme, wildcard, port, IP or bare label.
        (custom(links=["https://kofio.cz"]), "$.blocks[0]"),
        (custom(links=["*.kofio.cz"]), "$.blocks[0]"),
        (custom(links=["Kofio.cz"]), "$.blocks[0]"),
        (custom(links=["kofio.cz:443"]), "$.blocks[0]"),
        (custom(links=["192.0.2.1"]), "$.blocks[0]"),
        (custom(links=["localhost"]), "$.blocks[0]"),
        (custom(links=["kofio.cz", "kofio.cz"]), "$.blocks[0]"),
        (custom(links=[f"h{i}.example.org" for i in range(17)]), "$.blocks[0].links"),
    ],
)
def test_malformed_custom_blocks_are_rejected_with_a_path(block: dict[str, Any], path: str) -> None:
    with pytest.raises(RichPayloadValidationError) as caught:
        normalize_required_rich_payload(document(block))
    assert caught.value.reason == "invalid_custom_block"
    assert caught.value.path == path


@pytest.mark.parametrize(
    ("block", "reason"),
    [
        (custom(params=["roaster"]), "invalid_rich_data_definition"),
        (custom(actions=["missing"]), "invalid_rich_action_definition"),
        (custom(actions=["photo"]), "invalid_rich_action_definition"),
    ],
)
def test_bridge_allowlist_names_only_declared_params_and_frame_safe_actions(
    block: dict[str, Any], reason: str
) -> None:
    with pytest.raises(RichPayloadValidationError) as caught:
        normalize_required_rich_payload(document(block))
    assert caught.value.reason == reason


def test_custom_data_and_params_require_data_sources() -> None:
    with pytest.raises(RichPayloadValidationError) as caught:
        normalize_required_rich_payload(
            {"title": "x", "blocks": [custom(data={"total": {"bind": "{{ 1 }}"}})]}
        )
    assert caught.value.path == "$.blocks[0].data"
    with pytest.raises(RichPayloadValidationError) as caught:
        normalize_required_rich_payload(
            {
                "title": "x",
                "params": {"process": {"type": "enum", "options": ["All"], "default": "All"}},
                "blocks": [custom(params=["process"])],
            }
        )
    assert caught.value.path == "$.blocks[0].params"


def test_fill_owns_a_whole_page_and_frames_are_bounded() -> None:
    pages = {
        "title": "Lab",
        "pages": [
            {
                "id": "overview",
                "title": "Overview",
                "blocks": [{"type": "markdown", "content": "Hi"}],
            },
            {"id": "lab", "title": "Lab", "blocks": [custom(fill=True)]},
        ],
    }
    normalize_required_rich_payload(copy.deepcopy(pages))
    crowded = copy.deepcopy(pages)
    crowded["pages"][1]["blocks"].append({"type": "markdown", "content": "More"})
    with pytest.raises(RichPayloadValidationError) as caught:
        normalize_required_rich_payload(crowded)
    assert caught.value.path == "$.pages[1].blocks[0].fill"
    with pytest.raises(RichPayloadValidationError):
        normalize_required_rich_payload({"title": "x", "blocks": [custom(fill=True)]})
    with pytest.raises(RichPayloadValidationError) as caught:
        normalize_required_rich_payload({"title": "x", "blocks": [custom() for _ in range(9)]})
    assert caught.value.reason == "custom_block_count_exceeded"


def test_tool_schema_describes_the_custom_block() -> None:
    from cognis.core.tool_arguments import validate_tool_arguments
    from cognis.tools.builtin.workflow import WRITE_DELIVERABLE_TOOL

    def check(block: dict[str, Any]) -> object:
        return validate_tool_arguments(
            "write_deliverable",
            {"action": "rich", "payload": document(block)},
            schema=WRITE_DELIVERABLE_TOOL.parameters,
        )

    assert check(custom(height=320, data={"total": {"bind": "{{ 1 }}"}}, libraries=["d3"])) is None
    assert check(custom(libraries=["jquery"])) is not None
    assert check(custom(script="alert(1)")) is not None


def test_composition_hints_ask_for_a_fallback_and_a_size() -> None:
    bare, _ = normalize_required_rich_payload({"title": "x", "blocks": [custom()]})
    codes = {(item["code"], item["path"]) for item in composition_hints(bare)}
    assert ("custom_without_fallback", "$.blocks[0].fallback") in codes
    assert ("custom_without_size", "$.blocks[0].height") in codes

    complete, _ = normalize_required_rich_payload(
        {"title": "x", "blocks": [custom(height=300, fallback="A calculator.")]}
    )
    codes = {item["code"] for item in composition_hints(complete)}
    assert not codes & {"custom_without_fallback", "custom_without_size"}


def test_static_exports_show_the_fallback_and_never_the_source() -> None:
    from types import SimpleNamespace

    from cognis.channels.rich_markdown import render_rich_markdown
    from cognis.rendering.deliverables import render_standalone_html

    marker = "<script>window.AGENT_CODE_RAN = 1</script>"
    payload, _ = normalize_required_rich_payload(
        {
            "title": "Lab",
            "blocks": [
                custom(source=marker, fallback="Use **18 g** per 300 ml."),
                custom(title="Unlabelled", source=marker),
            ],
        }
    )
    row = SimpleNamespace(
        deliverable_id="dlv_custom",
        version=1,
        format="rich",
        title="Lab",
        content="Lab",
        content_hash="c",
        rich_hash="r",
        rich_payload=payload,
    )
    for target in ("html", "pdf"):
        rendered = render_standalone_html(row, render_target=target)
        assert "AGENT_CODE_RAN" not in rendered
        assert "<strong>18 g</strong> per 300 ml." in rendered
        assert "Interactive view. Open the live document to use it." in rendered
    markdown = render_rich_markdown(
        payload, title="Lab", full_view_link=None, deliverable_id="", fallback_text=""
    )
    assert "AGENT_CODE_RAN" not in markdown
    assert "Use **18 g** per 300 ml." in markdown
    assert "Interactive view. Open the live document to use it." in markdown


@pytest.fixture
async def runtime():
    runtime = EvaluationRuntime(workers=1, timeout=10)
    try:
        yield runtime
    finally:
        await runtime.close()


async def test_custom_data_evaluates_named_bindings_and_queries(runtime, tmp_path: Path) -> None:
    history = tmp_path / "history.json"
    history.write_text(
        json.dumps([{"process": "Washed", "grams": 250}, {"process": "Natural", "grams": 500}])
    )
    payload = {
        "params": {
            "process": {"type": "enum", "options": ["Washed", "Natural"], "default": "Washed"}
        },
        "blocks": [
            custom(
                data={
                    "total": {"bind": "{{ data.history | map(attribute='grams') | sum }}"},
                    "selected": {
                        "query": "SELECT process, grams FROM history WHERE process = $process"
                    },
                }
            ),
        ],
    }
    job = {
        "payload": payload,
        "sources": {"history": {"path": str(history), "format": "json"}},
        "directory": str(tmp_path),
        "params": {"process": "Natural"},
        "now": "2026-11-14T00:00:00+00:00",
    }
    result = await runtime.evaluate(job)
    assert result["blocks"]["$.blocks[0]"] == {
        "status": "fresh",
        "fields": {"data": {"total": 750, "selected": [{"process": "Natural", "grams": 500}]}},
        "error": None,
    }

    job["params"] = {"process": "Honey"}
    result = await runtime.evaluate(job)
    assert result["blocks"]["$.blocks[0]"]["error"] == "no_data_for_selection"


async def test_custom_data_over_its_cap_fails_only_that_block(runtime, tmp_path: Path) -> None:
    history = tmp_path / "history.json"
    history.write_text(json.dumps([{"note": "x" * 1000} for _ in range(1100)]))
    result = await runtime.evaluate(
        {
            "payload": {
                "blocks": [
                    custom(data={"notes": {"bind": "{{ data.history }}"}}),
                    {"type": "metric", "value": {"bind": "{{ data.history | count }}"}},
                ]
            },
            "sources": {"history": {"path": str(history), "format": "json"}},
            "directory": str(tmp_path),
            "params": {},
            "now": "2026-11-14T00:00:00+00:00",
        }
    )
    assert result["blocks"]["$.blocks[0]"]["status"] == "failed"
    assert result["blocks"]["$.blocks[1]"]["fields"]["value"] == 1100


@pytest.fixture
async def author(task_continuation_db):
    factory = task_continuation_db
    actor = ContentActor("owner@example.com", "agent-owner", "conv-custom", None)
    async with factory() as session:
        await create_conversation(
            session,
            actor.user_email,
            actor.agent_id,
            "agent_direct",
            conversation_id=actor.conversation_id,
        )
        await session.commit()

    async def publish(content: bytes, filename: str, mime_type: str) -> str:
        row, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=content,
            filename=filename,
            mime_type=mime_type,
            kind="file",
            purpose="artifact_write",
        )
        return row.artifact_id

    async def write(payload: dict[str, Any], *, conversation_id: str = actor.conversation_id):
        return await resolve_deliverable_authoring(
            {"action": "rich", "payload": payload},
            session_factory=factory,
            artifact_store=factory.artifact_store,
            owner_email=actor.user_email,
            conversation_id=conversation_id,
            agent_id=actor.agent_id,
        )

    return publish, write


async def test_source_artifact_must_be_html_the_author_can_publish(author) -> None:
    publish, write = author
    html = await publish(b"<p>bundle</p>", "planner.html", "text/html")
    resolved = await write(
        {
            "title": "Lab",
            "blocks": [{"type": "custom", "title": "Planner", "source_artifact": html}],
        }
    )
    assert resolved.rich["blocks"][0]["source_artifact"] == html

    script = await publish(b"alert(1)", "planner.js", "text/javascript")
    with pytest.raises(RichPayloadValidationError) as caught:
        await write(
            {
                "title": "Lab",
                "blocks": [{"type": "custom", "title": "Planner", "source_artifact": script}],
            }
        )
    assert caught.value.reason == "custom_source_unavailable"
    assert caught.value.path == "$.blocks[0].source_artifact"

    with pytest.raises(RichPayloadValidationError) as caught:
        await write(
            {
                "title": "Lab",
                "blocks": [{"type": "custom", "title": "Planner", "source_artifact": html}],
            },
            conversation_id="conv-unrelated",
        )
    assert caught.value.reason == "custom_source_unavailable"


_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
_WOFF2 = b"wOF2" + b"\x00" * 44


async def test_assets_must_be_images_or_fonts_the_author_can_publish(author) -> None:
    from cognis.core.content_references import CUSTOM_ASSET, extract_references
    from cognis.models.rich_custom import CUSTOM_ASSET_MAX_BYTES

    publish, write = author
    # The type comes from the bytes: a font stored as octet-stream is still a font.
    logo = await publish(_PNG, "logo.png", "image/png")
    font = await publish(_WOFF2, "brand.woff2", "application/octet-stream")
    svg = await publish(b'<?xml version="1.0"?>\n<svg xmlns="x"/>', "mark.svg", "image/svg+xml")

    def block(assets: dict[str, str]) -> dict[str, Any]:
        source = "<p>x</p>"
        return {
            "title": "Lab",
            "blocks": [{"type": "custom", "title": "P", "source": source, "assets": assets}],
        }

    resolved = await write(block({"logo": logo, "brand": font, "mark": svg}))
    assert resolved.rich["blocks"][0]["assets"] == {"logo": logo, "brand": font, "mark": svg}
    kinds = {(ref.ref_kind, ref.target_id) for ref in extract_references(resolved.rich, None)}
    assert {(CUSTOM_ASSET, logo), (CUSTOM_ASSET, font), (CUSTOM_ASSET, svg)} <= kinds

    script = await publish(b"alert(1)", "logo.png", "image/png")
    with pytest.raises(RichPayloadValidationError) as caught:
        await write(block({"logo": script}))
    assert (caught.value.reason, caught.value.path) == (
        "custom_asset_unavailable",
        "$.blocks[0].assets.logo",
    )
    with pytest.raises(RichPayloadValidationError) as caught:
        await write(block({"logo": logo}), conversation_id="conv-unrelated")
    assert caught.value.reason == "custom_asset_unavailable"

    big = _PNG + b"\x00" * (CUSTOM_ASSET_MAX_BYTES - len(_PNG))
    parts = [await publish(big, f"p{index}.png", "image/png") for index in range(5)]
    with pytest.raises(RichPayloadValidationError) as caught:
        await write(block({f"p{index}": ref for index, ref in enumerate(parts)}))
    assert caught.value.reason == "custom_assets_too_large"
    # The viewer delivers every name, so aliases of one artifact count each time.
    with pytest.raises(RichPayloadValidationError) as caught:
        await write(block({f"alias{index}": parts[0] for index in range(5)}))
    assert caught.value.reason == "custom_assets_too_large"
    too_big = await publish(big + b"\x00", "huge.png", "image/png")
    with pytest.raises(RichPayloadValidationError) as caught:
        await write(block({"huge": too_big}))
    assert caught.value.reason == "custom_asset_unavailable"


def _csp(header: str) -> dict[str, list[str]]:
    directives = {}
    for part in header.split(";"):
        name, *values = part.split()
        directives[name] = values
    return directives


async def test_frame_shell_is_public_static_opaque_and_without_network() -> None:
    import httpx
    from fastapi import FastAPI

    from cognis.api.middleware import PUBLIC_ROUTES
    from cognis.api.routes import deliverables

    app = FastAPI()
    app.include_router(deliverables.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/api/v1/deliverables/custom-frame")
        cached = await client.get(
            "/api/v1/deliverables/custom-frame",
            headers={"If-None-Match": response.headers["etag"]},
        )
    assert ("GET", "/api/v1/deliverables/custom-frame") in PUBLIC_ROUTES
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert cached.status_code == 304
    policy = _csp(response.headers["content-security-policy"])
    # An opaque origin: the frame cannot read the viewer's DOM, cookies or storage.
    assert policy["sandbox"] == ["allow-scripts"]
    # No network: no fetch/XHR/WebSocket, no remote script, image, font or media, no frames.
    assert policy["default-src"] == ["'none'"]
    assert policy["connect-src"] == ["'none'"]
    # Inline and eval only: agent code is untrusted either way; no script source is a URL.
    assert policy["script-src"] == ["'unsafe-inline'", "'unsafe-eval'"]
    assert policy["img-src"] == ["data:", "blob:"]
    assert policy["font-src"] == ["data:"]
    assert policy["media-src"] == ["data:", "blob:"]
    for directive in ("frame-src", "child-src", "worker-src", "form-action", "object-src"):
        assert policy[directive] == ["'none'"]
    assert policy["frame-ancestors"] == ["'self'"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-dns-prefetch-control"] == "off"
    assert "set-cookie" not in response.headers
    body = response.text
    assert "cognis-custom/1" in body
    assert "<script src" not in body
    assert "http" not in body.split("<script>", 1)[1]


@pytest.fixture
async def custom_document(task_continuation_db, monkeypatch):
    import httpx
    from fastapi import FastAPI

    from cognis.api.routes import deliverables
    from cognis.core.deliverable_writes import write_deliverable_document

    factory = task_continuation_db
    actor = ContentActor("owner@example.com", "agent-owner", "conv-custom-routes", None)
    async with factory() as session:
        await create_conversation(
            session,
            actor.user_email,
            actor.agent_id,
            "agent_direct",
            conversation_id=actor.conversation_id,
        )
        await session.commit()

    async def publish(content: bytes, filename: str, mime_type: str = "text/html") -> str:
        row, _ = await write_artifact_document(
            session_factory=factory,
            artifact_store=factory.artifact_store,
            actor=actor,
            content=content,
            filename=filename,
            mime_type=mime_type,
            kind="file",
            purpose="artifact_write",
        )
        return row.artifact_id

    declared = await publish("<p>Brew planner ☕</p>".encode(), "planner.html")
    undeclared = await publish(b"<p>Private draft</p>", "draft.html")
    logo = await publish(_PNG, "logo.png", "image/png")
    private_image = await publish(_PNG + b"private", "private.png", "image/png")
    authoring = await resolve_deliverable_authoring(
        {
            "action": "rich",
            "payload": {
                "title": "Lab",
                "blocks": [
                    {
                        "type": "custom",
                        "title": "Planner",
                        "source_artifact": declared,
                        "assets": {"logo": logo},
                    },
                ],
            },
        },
        session_factory=factory,
        artifact_store=factory.artifact_store,
        owner_email=actor.user_email,
        conversation_id=actor.conversation_id,
        agent_id=actor.agent_id,
    )
    row = await write_deliverable_document(
        session_factory=factory,
        artifact_store=factory.artifact_store,
        actor=actor,
        turn_id="custom",
        step_run_id=None,
        authoring=authoring,
    )
    app = FastAPI()
    app.include_router(deliverables.router)
    app.state.session_factory = factory
    app.state.artifact_store = factory.artifact_store
    app.state.current_user = type("User", (), {"email": actor.user_email, "role": "user"})()
    monkeypatch.setattr(
        deliverables, "require_current_user", lambda request: request.app.state.current_user
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        client.assets = (logo, private_image)
        yield client, row, declared, undeclared


async def test_custom_sources_serve_only_declared_html_as_json(custom_document) -> None:
    import time

    from cognis.core.deliverable_links import _sign_share_token

    client, row, declared, undeclared = custom_document
    base = f"/api/v1/deliverables/{row.deliverable_id}/custom-sources"
    response = await client.get(f"{base}/{declared}")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"artifact_id": declared, "source": "<p>Brew planner ☕</p>"}

    # Another artifact of the same author is not published by declaring a different one.
    assert (await client.get(f"{base}/{undeclared}")).status_code == 404

    token = _sign_share_token("test-secret", row.deliverable_id, int(time.time()) + 60)
    shared = await client.get(f"/api/v1/deliverables/share/{token}/custom-sources/{declared}")
    assert shared.json()["source"] == "<p>Brew planner ☕</p>"
    hidden = await client.get(f"/api/v1/deliverables/share/{token}/custom-sources/{undeclared}")
    assert hidden.status_code == 404

    client._transport.app.state.current_user.email = "unrelated@example.com"
    assert (await client.get(f"{base}/{declared}")).status_code == 404


async def test_custom_assets_serve_only_declared_bytes_as_base64_json(custom_document) -> None:
    import base64
    import time

    from cognis.core.deliverable_links import _sign_share_token

    client, row, _declared, _undeclared = custom_document
    logo, private_image = client.assets
    base = f"/api/v1/deliverables/{row.deliverable_id}/custom-assets"
    response = await client.get(f"{base}/{logo}")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/json"
    expected = {
        "artifact_id": logo,
        "mime_type": "image/png",
        "data": base64.b64encode(_PNG).decode(),
    }
    assert response.json() == expected
    assert (await client.get(f"{base}/{private_image}")).status_code == 404

    token = _sign_share_token("test-secret", row.deliverable_id, int(time.time()) + 60)
    shared = f"/api/v1/deliverables/share/{token}/custom-assets"
    assert (await client.get(f"{shared}/{logo}")).json() == expected
    assert (await client.get(f"{shared}/{private_image}")).status_code == 404

    client._transport.app.state.current_user.email = "unrelated@example.com"
    assert (await client.get(f"{base}/{logo}")).status_code == 404
