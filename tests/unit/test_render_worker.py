"""PDF and preview rendering run in killable, bounded child processes."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from cognis.core import deliverable_preview
from cognis.rendering import deliverables
from cognis.rendering.deliverables import DeliverableRenderError, render_pdf_bytes
from cognis.rendering.render_worker import run_render_worker


def _render_children() -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            command = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        parent = int(stat.rsplit(")", 1)[1].split()[1])
        if parent == os.getpid() and b"cognis.rendering.render_worker" in command:
            found.append(int(entry.name))
    return found


def _table(rows: int) -> str:
    cells = "".join(f"<tr><td>Row {index}</td><td>{index * 7}</td></tr>" for index in range(rows))
    return f"<!doctype html><html><body><table>{cells}</table></body></html>"


async def test_deadline_kills_the_render_child_and_frees_its_slot() -> None:
    slot = asyncio.Semaphore(1)
    with pytest.raises(TimeoutError):
        await run_render_worker("pdf", _table(20_000).encode(), timeout=0.5, slot=slot)

    assert _render_children() == []
    assert not slot.locked()
    _, (pdf,) = await run_render_worker("pdf", _table(3).encode(), timeout=60, slot=slot)
    assert pdf.startswith(b"%PDF")


async def test_deadline_covers_the_wait_for_a_busy_slot() -> None:
    slot = asyncio.Semaphore(1)
    async with slot:
        with pytest.raises(TimeoutError):
            await run_render_worker("pdf", _table(3).encode(), timeout=0.2, slot=slot)
    assert _render_children() == []


async def test_pdf_deadline_includes_the_wait_for_diagram_rendering(monkeypatch) -> None:
    monkeypatch.setattr(deliverables, "PDF_RENDER_TIMEOUT_SECONDS", 0.3)
    html = '<section class="block-mermaid"><pre>flowchart LR\n A --&gt; B</pre></section>'
    semaphore = deliverables._PDF_DIAGRAM_SEMAPHORE
    async with semaphore, semaphore:
        with pytest.raises(DeliverableRenderError, match="render_timeout"):
            await asyncio.wait_for(render_pdf_bytes(html), 5)


async def test_expired_pdf_deadline_keeps_the_diagram_slot_until_drawing_stops(
    monkeypatch,
) -> None:
    running: list[str] = []
    started: list[str] = []

    def slow_diagram(source: str) -> bytes:
        started.append(source)
        running.append(source)
        time.sleep(0.6)
        running.remove(source)
        return b"\x89PNG\r\n\x1a\n" + b"0" * 64

    monkeypatch.setattr(deliverables, "_render_mermaid_png", slow_diagram)
    monkeypatch.setattr(deliverables, "PDF_RENDER_TIMEOUT_SECONDS", 0.2)
    html = "".join(
        f'<section class="block-mermaid"><pre>flowchart LR\n A --&gt; B{index}</pre></section>'
        for index in range(3)
    )

    with pytest.raises(DeliverableRenderError, match="render_timeout"):
        await render_pdf_bytes(html)

    # The export fails only after the drawing thread is done, and draws no more diagrams.
    assert running == []
    assert len(started) == 1


async def test_preview_rasterizes_the_first_pages_in_a_child() -> None:
    pdf = (await render_pdf_bytes(_table(400))).content

    images, total = await deliverable_preview._raster_pages(pdf)

    assert total > 1
    assert 1 <= len(images) <= deliverable_preview.PREVIEW_MAX_PAGES
    assert all(image.startswith(b"\x89PNG\r\n\x1a\n") for image in images)


async def test_failed_raster_reports_only_a_category() -> None:
    secret = b"%PDF-1.7 confidential figures 4711"
    with pytest.raises(DeliverableRenderError) as exc_info:
        await deliverable_preview._raster_pages(secret)

    assert str(exc_info.value).startswith("raster_failed: ")
    assert "4711" not in str(exc_info.value)
