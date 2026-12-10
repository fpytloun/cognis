"""Qualify the pinned OfficeCLI release against Cognis's Office tool handlers.

These tests run the real OfficeCLI binary that the executor installer downloads
for ``OFFICECLI_CERTIFIED_VERSION`` and drive it only through the Office tool
handlers, so every command line, flag and output parser that Cognis issues is
exercised. Locally they skip when the binary cannot be installed. The OfficeCLI
qualification workflow sets ``COGNIS_OFFICECLI_QUALIFICATION=1``: then an
unavailable runtime fails, and the release assets of every platform in the
manifest and in Dockerfile.executor are downloaded and checked against their
pinned SHA-256.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from cognis.executor.runtime_capability_probe import collect_runtime_capabilities
from cognis.models.tool import ExecutorHandle, ToolResult
from cognis.tools.executor.officecli.handlers import (
    handle_office_create,
    handle_office_get,
    handle_office_patch,
    handle_office_query,
    handle_office_read,
    handle_office_render,
    handle_office_validate,
)
from cognis.tools.executor.officecli.install import (
    OfficeCliRuntimeConfig,
    OfficeCliStatus,
    ensure_officecli,
)
from cognis.tools.executor.officecli.manifest import (
    OFFICECLI_ASSETS,
    OFFICECLI_CERTIFIED_VERSION,
    certified_capabilities_for_version,
)
from cognis.tools.registry import ToolExecutionContext

pytestmark = pytest.mark.integration

QUALIFICATION = os.environ.get("COGNIS_OFFICECLI_QUALIFICATION") == "1"

# One document per format: the operations office_create applies, the object
# paths and selectors the Office Documents skill teaches, and patch operations
# covering set, add (with an insert position) and remove.
FORMATS: dict[str, dict[str, Any]] = {
    "docx": {
        "create_ops": [
            {"verb": "add", "parent": "/body", "type": "paragraph", "props": {"text": "Alpha"}},
            {"verb": "add", "parent": "/body", "type": "paragraph", "props": {"text": "Bravo"}},
        ],
        "get_path": "/body/p[1]",
        "selector": "paragraph",
        "patch_ops": [
            {"verb": "set", "path": "/body/p[1]", "props": {"text": "Alpha edited"}},
            {"verb": "remove", "path": "/body/p[2]"},
            {
                "verb": "add",
                "parent": "/body",
                "type": "paragraph",
                "index": 0,
                "props": {"text": "Inserted first"},
            },
        ],
        "renders": {"html", "screenshot", "forms"},
    },
    "xlsx": {
        "create_ops": [
            {"verb": "set", "path": "/Sheet1/A1", "props": {"value": "Alpha"}},
            {"verb": "set", "path": "/Sheet1/B2", "props": {"value": "Bravo"}},
        ],
        "get_path": "/Sheet1/A1",
        "selector": "cell",
        "patch_ops": [
            {"verb": "set", "path": "/Sheet1/A1", "props": {"value": "Alpha edited"}},
            {"verb": "remove", "path": "/Sheet1/B2"},
            {"verb": "add", "parent": "/", "type": "sheet", "props": {"name": "Extra"}},
            {"verb": "set", "path": "/Extra/C3", "props": {"value": "Inserted first"}},
        ],
        "renders": {"html", "screenshot"},
    },
    "pptx": {
        "create_ops": [
            {"verb": "add", "parent": "/", "type": "slide", "props": {"title": "Alpha"}},
            {"verb": "add", "parent": "/", "type": "slide", "props": {"title": "Bravo"}},
        ],
        "get_path": "/slide[1]",
        "selector": "shape",
        "patch_ops": [
            {"verb": "set", "path": "/slide[1]/shape[1]", "props": {"text": "Alpha edited"}},
            {"verb": "remove", "path": "/slide[2]"},
            {
                "verb": "add",
                "parent": "/slide[1]",
                "type": "textbox",
                "props": {"text": "Inserted first"},
            },
        ],
        "renders": {"html", "screenshot", "svg"},
    },
}


def _runtime_unavailable(message: str) -> None:
    if QUALIFICATION:
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture(scope="module")
def officecli(tmp_path_factory: pytest.TempPathFactory) -> OfficeCliStatus:
    cache_dir = tmp_path_factory.mktemp("officecli-cache")
    status = asyncio.run(ensure_officecli(OfficeCliRuntimeConfig(cache_dir=cache_dir)))
    if not status.available or not status.command:
        _runtime_unavailable(f"Certified OfficeCLI runtime unavailable: {status.error}")
    return status


@pytest.fixture
def context(officecli: OfficeCliStatus, tmp_path: Path) -> ToolExecutionContext:
    return ToolExecutionContext(
        executor_handle=ExecutorHandle(executor_id="test", executor_type="local"),
        runtime_metadata={"working_directory": str(tmp_path), "officecli": officecli.metadata()},
    )


@pytest.fixture(params=sorted(FORMATS))
def fmt(request: pytest.FixtureRequest) -> Iterator[str]:
    yield request.param


def _output(result: ToolResult) -> dict[str, Any]:
    assert result.is_error is False, result.output
    return json.loads(result.output)


def _strings(value: Any) -> list[str]:
    """Every string value in parsed OfficeCLI JSON, wherever its shape puts it."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def _attachment_bytes(result: ToolResult) -> bytes:
    assert result.is_error is False, result.output
    assert len(result.attachments) == 1
    return base64.b64decode(result.attachments[0]["content_b64"])


async def _create(fmt: str, context: ToolExecutionContext, tmp_path: Path) -> Path:
    path = tmp_path / f"source.{fmt}"
    output = _output(
        await handle_office_create(
            {
                "format": fmt,
                "operations": FORMATS[fmt]["create_ops"],
                "output_path": str(path),
                "publish_artifact": False,
            },
            context,
        )
    )
    assert output["output_path"] == str(path)
    assert zipfile.is_zipfile(path)
    return path


async def test_installer_downloads_and_certifies_the_pinned_release(
    officecli: OfficeCliStatus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert officecli.version == OFFICECLI_CERTIFIED_VERSION
    assert officecli.capabilities == certified_capabilities_for_version(OFFICECLI_CERTIFIED_VERSION)
    if QUALIFICATION:
        assert officecli.installed_from == "download"

    report = collect_runtime_capabilities(runtime_metadata={"officecli": officecli.metadata()})
    assert report.officecli.state == "ready"
    assert report.officecli.version == OFFICECLI_CERTIFIED_VERSION

    # The executor image installs the binary on PATH instead of the cache.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    assert officecli.command is not None
    shutil.copy2(officecli.command, bin_dir / "officecli")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    on_path = await ensure_officecli(
        OfficeCliRuntimeConfig(auto_install=False, cache_dir=tmp_path / "empty-cache")
    )
    assert on_path.available is True, on_path.error
    assert on_path.installed_from == "path"
    assert on_path.version == OFFICECLI_CERTIFIED_VERSION


async def test_create_read_get_query_validate(
    fmt: str, context: ToolExecutionContext, tmp_path: Path
) -> None:
    source = await _create(fmt, context, tmp_path)
    args = {"source_path": str(source)}

    text = _output(await handle_office_read({**args, "view": "text"}, context))
    assert "Alpha" in text["stdout"] and "Bravo" in text["stdout"]
    assert text["base_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()

    for view in ("outline", "annotated"):
        assert _output(await handle_office_read({**args, "view": view}, context))["stdout"]
    html = _output(await handle_office_read({**args, "view": "html"}, context))["stdout"]
    assert "<html" in html.lower() and "Alpha" in html

    as_json = _output(await handle_office_read({**args, "view": "json"}, context))
    assert {"Alpha", "Bravo"} <= set(_strings(as_json["data"]))
    for view in ("stats", "issues"):
        assert isinstance(
            _output(await handle_office_read({**args, "view": view}, context))["data"], dict
        )
    issues = _output(
        await handle_office_read({**args, "view": "issues", "issue_type": "format"}, context)
    )
    assert isinstance(issues["data"], dict)
    first_line = _output(
        await handle_office_read({**args, "view": "text", "max_lines": 1}, context)
    )
    assert "Alpha" in first_line["stdout"] and "Bravo" not in first_line["stdout"]
    if fmt != "xlsx":
        # Paragraph and slide ranges; xlsx rows hold the second value in column B.
        second = _output(
            await handle_office_read({**args, "view": "text", "start": 2, "end": 2}, context)
        )
        assert "Bravo" in second["stdout"] and "Alpha" not in second["stdout"]
    all_issues = _output(await handle_office_read({**args, "view": "issues"}, context))
    one_issue = _output(await handle_office_read({**args, "view": "issues", "limit": 1}, context))
    assert len(one_issue["data"]["data"]["issues"]) == min(
        1, len(all_issues["data"]["data"]["issues"])
    )

    got = _output(
        await handle_office_get(
            {**args, "object_path": FORMATS[fmt]["get_path"], "depth": 2}, context
        )
    )
    assert "Alpha" in _strings(got["data"]) and "Bravo" not in _strings(got["data"])
    got_text = _output(
        await handle_office_get(
            {**args, "object_path": FORMATS[fmt]["get_path"], "json": False}, context
        )
    )
    assert "data" not in got_text and "Alpha" in got_text["stdout"]

    queried = _output(
        await handle_office_query({**args, "selector": FORMATS[fmt]["selector"]}, context)
    )
    assert {"Alpha", "Bravo"} <= set(_strings(queried["data"]))
    queried_text = _output(
        await handle_office_query(
            {**args, "selector": FORMATS[fmt]["selector"], "json": False}, context
        )
    )
    assert "data" not in queried_text
    assert "Alpha" in queried_text["stdout"] and "Bravo" in queried_text["stdout"]

    validated = _output(await handle_office_validate(args, context))
    assert validated["valid"] is True
    assert isinstance(validated["data"], dict)


async def test_patch_set_add_remove_and_read_back(
    fmt: str, context: ToolExecutionContext, tmp_path: Path
) -> None:
    source = await _create(fmt, context, tmp_path)
    source_bytes = source.read_bytes()
    patched = tmp_path / f"patched.{fmt}"

    result = _output(
        await handle_office_patch(
            {
                "source_path": str(source),
                "expected_base_sha256": hashlib.sha256(source_bytes).hexdigest(),
                "operations": FORMATS[fmt]["patch_ops"],
                "output_path": str(patched),
                "publish_artifact": False,
            },
            context,
        )
    )

    assert result["output_sha256"] == hashlib.sha256(patched.read_bytes()).hexdigest()
    assert source.read_bytes() == source_bytes
    queried = _output(
        await handle_office_query(
            {"source_path": str(patched), "selector": FORMATS[fmt]["selector"]}, context
        )
    )
    values = set(_strings(queried["data"]))
    assert {"Alpha edited", "Inserted first"} <= values
    assert not {"Alpha", "Bravo"} & values
    assert _output(await handle_office_validate({"source_path": str(patched)}, context))["valid"]


async def test_docx_add_supports_positional_and_copy_options(
    context: ToolExecutionContext, tmp_path: Path
) -> None:
    source = await _create("docx", context, tmp_path)
    _output(
        await handle_office_patch(
            {
                "source_path": str(source),
                "in_place": True,
                "publish_artifact": False,
                "operations": [
                    {
                        "verb": "add",
                        "parent": "/body",
                        "type": "paragraph",
                        "after": "/body/p[1]",
                        "props": {"text": "After alpha"},
                    },
                    {
                        "verb": "add",
                        "parent": "/body",
                        "type": "paragraph",
                        "before": "/body/p[1]",
                        "props": {"text": "Before alpha"},
                    },
                    {"verb": "add", "parent": "/body", "from_path": "/body/p[2]"},
                ],
            },
            context,
        )
    )

    queried = _output(
        await handle_office_query({"source_path": str(source), "selector": "paragraph"}, context)
    )
    texts = [item["text"] for item in queried["data"]["data"]["results"]]
    assert texts == ["Before alpha", "Alpha", "After alpha", "Bravo", "Alpha"]


async def test_patch_from_artifact_input(context: ToolExecutionContext, tmp_path: Path) -> None:
    source = await _create("docx", context, tmp_path)

    result = await handle_office_patch(
        {
            "source_artifact_id": "art_officecli_qualification",
            "source_artifact_content_b64": base64.b64encode(source.read_bytes()).decode(),
            "source_artifact_filename": "input.docx",
            "operations": [{"verb": "set", "path": "/body/p[2]", "props": {"text": "Changed"}}],
        },
        context,
    )

    patched = tmp_path / "from-artifact.docx"
    patched.write_bytes(_attachment_bytes(result))
    assert result.attachments[0]["filename"] == "input-patched.docx"
    text = _output(await handle_office_read({"source_path": str(patched), "view": "text"}, context))
    assert "Changed" in text["stdout"] and "Bravo" not in text["stdout"]


async def test_render_every_supported_mode(
    fmt: str, context: ToolExecutionContext, tmp_path: Path
) -> None:
    source = await _create(fmt, context, tmp_path)
    renders = FORMATS[fmt]["renders"]

    if "html" in renders:
        html = _attachment_bytes(
            await handle_office_render({"source_path": str(source), "render": "html"}, context)
        ).decode()
        assert "<html" in html.lower() and "Alpha" in html
    if "screenshot" in renders:
        png = _attachment_bytes(
            await handle_office_render(
                {"source_path": str(source), "render": "screenshot", "width": 800, "height": 600},
                context,
            )
        )
        with Image.open(io.BytesIO(png)) as image:
            assert image.format == "PNG"
            image.load()  # full decode: fails on truncated or corrupt data
            assert image.width > 0 and image.height > 0
            extrema = image.convert("L").getextrema()
        assert extrema[0] != extrema[1], "screenshot is blank"
    if "svg" in renders:
        svg = _attachment_bytes(
            await handle_office_render(
                {"source_path": str(source), "render": "svg", "page": 1}, context
            )
        ).decode()
        assert svg.lstrip().startswith("<svg") and "Alpha" in svg
    if "forms" in renders:
        _output(
            await handle_office_patch(
                {
                    "source_path": str(source),
                    "in_place": True,
                    "publish_artifact": False,
                    "operations": [
                        {
                            "verb": "add",
                            "parent": "/body",
                            "type": "sdt",
                            "props": {"alias": "Customer", "tag": "customer", "text": "Acme"},
                        }
                    ],
                },
                context,
            )
        )
        forms = json.loads(
            _attachment_bytes(
                await handle_office_render({"source_path": str(source), "render": "forms"}, context)
            )
        )
        assert [(field["alias"], field["value"]) for field in forms["data"]["fields"]] == [
            ("Customer", "Acme")
        ]

    # The pinned release ships no PDF exporter: the tool must report OfficeCLI's
    # reason instead of returning an empty artifact.
    pdf = await handle_office_render({"source_path": str(source), "render": "pdf"}, context)
    assert pdf.is_error is True
    assert not pdf.attachments
    assert json.loads(pdf.output)["stderr"].strip()


async def test_validate_and_patch_reject_a_corrupt_document(
    context: ToolExecutionContext, tmp_path: Path
) -> None:
    corrupt = tmp_path / "corrupt.docx"
    corrupt.write_bytes(b"not an office document")

    validated = await handle_office_validate({"source_path": str(corrupt)}, context)
    output = json.loads(validated.output)
    assert output["valid"] is False
    assert output["data"]["success"] is False

    patched = await handle_office_patch(
        {
            "source_path": str(corrupt),
            "operations": [{"verb": "set", "path": "/body/p[1]", "props": {"text": "x"}}],
            "publish_artifact": False,
        },
        context,
    )
    assert patched.is_error is True
    assert json.loads(patched.output)["failed_operation_index"] == 0


async def _release_sha256(client: httpx.AsyncClient, url: str) -> str:
    digest = hashlib.sha256()
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            digest.update(chunk)
    return digest.hexdigest()


async def test_release_assets_match_the_manifest_for_every_platform() -> None:
    if not QUALIFICATION:
        pytest.skip("downloads every platform asset; runs in the OfficeCLI qualification gate")

    async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
        for platform_key, asset in sorted(OFFICECLI_ASSETS.items()):
            sha256 = await _release_sha256(client, asset.url)
            assert sha256 == asset.sha256, f"{platform_key}: {asset.url}"


async def test_executor_image_build_args_match_the_release_for_every_architecture() -> None:
    """The amd64 and arm64 images install the pinned release with matching checksums."""
    if not QUALIFICATION:
        pytest.skip("downloads every platform asset; runs in the OfficeCLI qualification gate")
    dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile.executor"
    build_args = dict(
        re.findall(r'^ARG (OFFICECLI_\w+)="([^"]*)"$', dockerfile.read_text(), flags=re.MULTILINE)
    )
    # The pins are the `ARG NAME="value"` lines .renovaterc.json updates; any other
    # shape fails here rather than letting an unchecked pin through.
    expected = {"OFFICECLI_VERSION", "OFFICECLI_SHA256_LINUX_X64", "OFFICECLI_SHA256_LINUX_ARM64"}
    assert expected <= build_args.keys(), f"OfficeCLI build args not found: {expected}"
    version = build_args["OFFICECLI_VERSION"]
    assert version == OFFICECLI_CERTIFIED_VERSION

    async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
        for arg, asset_name in (
            ("OFFICECLI_SHA256_LINUX_X64", "officecli-linux-x64"),
            ("OFFICECLI_SHA256_LINUX_ARM64", "officecli-linux-arm64"),
        ):
            url = f"https://github.com/iOfficeAI/OfficeCLI/releases/download/{version}/{asset_name}"
            assert await _release_sha256(client, url) == build_args[arg], f"{arg}: {url}"
