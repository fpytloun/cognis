"""Killable child processes for PDF rendering, preview rasterization and HEIF decoding.

WeasyPrint and PDFium run native code that a thread cannot interrupt. Each job
runs in its own child process with an address-space ceiling, so a deadline
really ends the work, frees its slot and cannot take controller memory with it.

Protocol: stdin carries one JSON header line and the raw input bytes; stdout
returns one JSON header line (``sizes`` of the output parts, or an ``error``
category) followed by the concatenated output parts.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import resource
import sys
from io import BytesIO
from typing import Any

# Measured on a 6-page dashboard with 60 blocks per page (951 KiB of HTML): a
# 903 MiB address-space peak and 727 MiB resident.
PDF_WORKER_MAX_ADDRESS_BYTES = 1536 * 1024 * 1024
RASTER_WORKER_MAX_ADDRESS_BYTES = 1024 * 1024 * 1024
_HEADER_MAX_BYTES = 4096
_ENVIRONMENT = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_DIRS",
    "FONTCONFIG_FILE",
    "FONTCONFIG_PATH",
    "PYTHONPATH",
    "PYTHONDONTWRITEBYTECODE",
)


class RenderWorkerError(RuntimeError):
    """A child failed with a safe category; never carries document content."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


async def run_render_worker(
    operation: str,
    data: bytes,
    *,
    timeout: float,
    slot: asyncio.Semaphore,
    options: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[bytes]]:
    """Run one job in a fresh child; the deadline covers waiting for ``slot``.

    Raises ``TimeoutError`` when the deadline passes (the child is killed first)
    and ``RenderWorkerError`` for a failed job.
    """
    header = json.dumps({"operation": operation, **(options or {})}).encode() + b"\n"
    async with asyncio.timeout(timeout), slot:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "cognis.rendering.render_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={
                **{key: os.environ[key] for key in _ENVIRONMENT if key in os.environ},
                # Per-thread malloc arenas would otherwise spend the address-space ceiling.
                "MALLOC_ARENA_MAX": "2",
            },
        )
        try:
            output, _ = await process.communicate(header + data)
        except BaseException:
            # Timeout and cancellation both end the child before the slot is free.
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(process.wait())
            raise
    line, _, body = output.partition(b"\n")
    try:
        result = json.loads(line)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise RenderWorkerError(f"worker_exit_{process.returncode}")
    if "error" in result:
        raise RenderWorkerError(str(result["error"]))
    parts, offset = [], 0
    for size in result.pop("sizes"):
        parts.append(body[offset : offset + size])
        offset += size
    return result, parts


def _render_pdf(data: bytes, _header: dict[str, Any]) -> tuple[dict[str, Any], list[bytes]]:
    from cognis.rendering.deliverables import _render_pdf_sync

    return {}, [_render_pdf_sync(data.decode("utf-8"))]


def _raster_pages(pdf: bytes, header: dict[str, Any]) -> tuple[dict[str, Any], list[bytes]]:
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    images: list[bytes] = []
    used_bytes = 0
    with pdfium.PdfDocument(pdf) as document:
        total = len(document)
        for index in range(min(total, header["max_pages"])):
            page = document[index]
            try:
                width, height = page.get_size()
                scale = min((header["max_width"] - 1) / width, (header["max_height"] - 1) / height)
                bitmap = page.render(scale=scale)
                try:
                    output = BytesIO()
                    bitmap.to_pil().save(output, format="PNG")
                    content = output.getvalue()
                finally:
                    bitmap.close()
                if used_bytes + len(content) > header["max_image_bytes"]:
                    break
                used_bytes += len(content)
                images.append(content)
            finally:
                page.close()
    if not images:
        raise _JobError("image_budget_exceeded")
    return {"total": total}, images


def _heif_jpeg(data: bytes, header: dict[str, Any]) -> tuple[dict[str, Any], list[bytes]]:
    import pillow_heif

    if not pillow_heif.is_supported(data):
        raise _JobError("unsupported_image")
    # The primary image with its rotation and mirroring applied, as cameras show it.
    heif = pillow_heif.open_heif(data, convert_hdr_to_8bit=True)
    width, height = heif.size
    if width * height > header["max_pixels"]:
        raise _JobError("image_too_large")
    image = heif.to_pillow()
    output = BytesIO()
    # EXIF (location included) is not carried over; the colour profile is.
    image.convert("RGB").save(
        output, format="JPEG", quality=90, icc_profile=image.info.get("icc_profile")
    )
    return {}, [output.getvalue()]


class _JobError(Exception):
    pass


_OPERATIONS = {
    "pdf": (_render_pdf, PDF_WORKER_MAX_ADDRESS_BYTES),
    "raster": (_raster_pages, RASTER_WORKER_MAX_ADDRESS_BYTES),
    "heif_jpeg": (_heif_jpeg, RASTER_WORKER_MAX_ADDRESS_BYTES),
}


def main() -> None:
    """Run one job from stdin; errors report only their category."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    header = json.loads(sys.stdin.buffer.readline(_HEADER_MAX_BYTES))
    job, ceiling = _OPERATIONS[header["operation"]]
    resource.setrlimit(resource.RLIMIT_AS, (ceiling, ceiling))
    data = sys.stdin.buffer.read()
    try:
        result, parts = job(data, header)
        result["sizes"] = [len(part) for part in parts]
    except MemoryError:
        parts, result = [], {"error": "memory_limit"}
    except _JobError as exc:
        parts, result = [], {"error": str(exc)}
    except Exception as exc:
        # Engine messages can quote document content; only the type leaves the child.
        parts, result = [], {"error": type(exc).__name__}
    sys.stdout.buffer.write(json.dumps(result).encode() + b"\n")
    for part in parts:
        sys.stdout.buffer.write(part)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
