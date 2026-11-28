"""Display-sized variants of stored images.

Stored images keep their original bytes. Views that show an image much smaller
than its source request a downscaled copy instead, so clients neither download
nor decode the full image.
"""

from __future__ import annotations

import asyncio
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
            # Animated images would lose every frame but the first.
            if getattr(image, "is_animated", False):
                return None
            # Only JPEG decodes at a reduced scale; check the others before
            # anything that can decode them (PNG getexif() loads the pixels).
            if image.format != "JPEG" and image.size[0] * image.size[1] > _MAX_DECODED_PIXELS:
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
