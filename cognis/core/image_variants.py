"""Display-sized variants of stored images.

Stored images keep their original bytes. Views that show an image much smaller
than its source request a downscaled copy instead, so clients neither download
nor decode the full image.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from io import BytesIO
from math import ceil
from urllib.parse import quote, urlencode

from PIL import Image, ImageOps, UnidentifiedImageError

_RESIZABLE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
_WEBP_QUALITY = 82
# Largest decoded image a resize may hold (about 64 MiB as RGBA). Bigger
# sources are served unchanged rather than risking controller memory.
_MAX_DECODED_PIXELS = 16_000_000
# Resizes are CPU and memory heavy; a burst of requests queues here.
_RESIZE_SLOTS = asyncio.Semaphore(2)
# A PDF page preview loads the PDF and starts a render child only in a slot; the
# deadline includes waiting for it.
_PDF_PAGE_SLOTS = asyncio.Semaphore(2)
_PDF_PAGE_TIMEOUT_SECONDS = 20.0
_PDF_PAGE_MAX_BYTES = 6 * 1024 * 1024
# HEIF photos (iPhone) are converted to JPEG in the render worker. 64 MP covers
# the 48 MP "HEIF Max" photos.
_HEIF_SLOTS = asyncio.Semaphore(2)
_HEIF_TIMEOUT_SECONDS = 30.0
_HEIF_MAX_PIXELS = 64_000_000
_HEIF_BRANDS = frozenset({b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1"})

# Avatars appear at up to 128 CSS pixels; this covers them on 2x displays.
AVATAR_DISPLAY_SIZE = 256


def avatar_image_url(
    image_id: str, *, conversation_id: str | None = None, contact_id: str | None = None
) -> str:
    """Display-size URL of an avatar image; the bare image URL is the original."""

    query = {"size": str(AVATAR_DISPLAY_SIZE)}
    if conversation_id:
        query["conversation_id"] = conversation_id
    if contact_id:
        query["contact_id"] = contact_id
    return f"/api/v1/images/{quote(image_id, safe='')}?{urlencode(query)}"


def _downscale(content: bytes, box: tuple[int, int]) -> bytes | None:
    try:
        with Image.open(BytesIO(content)) as image:
            # iPhone photos with an HDR gain map open as MPO: a JPEG whose extra
            # images are not frames to show.
            jpeg = image.format in {"JPEG", "MPO"}
            # Animated images would lose every frame but the first.
            if not jpeg and getattr(image, "is_animated", False):
                return None
            # Only JPEG decodes at a reduced scale; check the others before
            # anything that can decode them (PNG getexif() loads the pixels).
            if not jpeg and image.size[0] * image.size[1] > _MAX_DECODED_PIXELS:
                return None
            # Compare in display orientation; EXIF rotation swaps the sides.
            width, height = image.size
            if image.getexif().get(0x0112) in {5, 6, 7, 8}:
                width, height = height, width
            if width <= box[0] and height <= box[1]:
                return None
            # JPEG can decode directly at a reduced scale, which is much cheaper.
            scale = min(box[0] / width, box[1] / height)
            image.draft("RGB", (ceil(image.size[0] * scale), ceil(image.size[1] * scale)))
            if image.size[0] * image.size[1] > _MAX_DECODED_PIXELS:
                return None
            # Encoding drops EXIF, so apply its orientation as browsers do.
            oriented = ImageOps.exif_transpose(image)
            if oriented.mode not in {"RGB", "RGBA"}:
                alpha = "A" in oriented.getbands() or "transparency" in oriented.info
                oriented = oriented.convert("RGBA" if alpha else "RGB")
            oriented.thumbnail(box, Image.Resampling.LANCZOS)
            output = BytesIO()
            oriented.save(output, "WEBP", quality=_WEBP_QUALITY, method=4)
    except (Image.DecompressionBombError, OSError, UnidentifiedImageError, ValueError):
        return None
    return output.getvalue()


async def pdf_first_page(
    load: Callable[[], Awaitable[bytes | None]], max_width: int
) -> bytes | None:
    """PNG of a PDF's first page at most ``max_width`` pixels wide (and twice as tall).

    ``load`` reads the PDF only once a slot is free, so waiting requests never hold
    a file in controller memory; when it returns None, so does this. The page is
    rendered in the memory-bounded render worker, never in the controller. Raises
    ``TimeoutError`` (waiting for a slot or rendering took too long) or
    ``RenderWorkerError`` when the PDF cannot be rendered.
    """
    from cognis.rendering.render_worker import run_render_worker

    async with asyncio.timeout(_PDF_PAGE_TIMEOUT_SECONDS):
        await _PDF_PAGE_SLOTS.acquire()
    try:
        # No deadline around the read: a storage read runs in a thread that cancelling
        # cannot stop, and the slot must stay taken while it holds the file.
        content = await load()
        if content is None:
            return None
        _, images = await run_render_worker(
            "raster",
            content,
            timeout=_PDF_PAGE_TIMEOUT_SECONDS,
            # The slot held above already bounds the workers.
            slot=asyncio.Semaphore(1),
            options={
                "max_pages": 1,
                "max_width": max_width,
                "max_height": 2 * max_width,
                "max_image_bytes": _PDF_PAGE_MAX_BYTES,
            },
        )
    finally:
        _PDF_PAGE_SLOTS.release()
    return images[0]


def is_heif(head: bytes) -> bool:
    """Whether bytes start like a HEIF/HEIC file (an ISO ``ftyp`` box with a HEIF brand)."""
    return head[4:8] == b"ftyp" and head[8:12] in _HEIF_BRANDS


async def heif_to_jpeg(content: bytes) -> bytes:
    """JPEG of a HEIF photo's primary image, decoded in the memory-bounded render worker.

    Raises ``TimeoutError`` or ``RenderWorkerError`` when it cannot be converted.
    """
    from cognis.rendering.render_worker import run_render_worker

    _, parts = await run_render_worker(
        "heif_jpeg",
        content,
        timeout=_HEIF_TIMEOUT_SECONDS,
        slot=_HEIF_SLOTS,
        options={"max_pixels": _HEIF_MAX_PIXELS},
    )
    return parts[0]


async def downscaled_image(
    content: bytes, mime_type: str, max_width: int, max_height: int | None = None
) -> bytes | None:
    """Return a WebP copy that fits the box, or None to serve the original.

    Without ``max_height`` only the width is bounded. The original is kept when
    it already fits, when it is animated or not a still raster type, when it is
    too large to decode safely, or when it cannot be decoded.
    """

    if mime_type.split(";", 1)[0].strip().lower() not in _RESIZABLE_MIME_TYPES:
        return None
    box = (max_width, max_height if max_height is not None else 2**31)
    await _RESIZE_SLOTS.acquire()
    # A cancelled request cannot stop its worker thread, so the slot stays
    # taken until the thread itself finishes.
    worker = asyncio.ensure_future(asyncio.to_thread(_downscale, content, box))
    worker.add_done_callback(lambda _: _RESIZE_SLOTS.release())
    return await asyncio.shield(worker)
