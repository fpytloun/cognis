"""Private artifact byte responses shared by document and delivery readers."""

from __future__ import annotations

from urllib.parse import quote

from starlette.responses import Response

from cognis.artifacts.store import sanitize_artifact_filename


def private_artifact_response(
    content: bytes, mime_type: str, filename: str, *, inline: bool = False
) -> Response:
    """Keep authenticated artifact bytes private and inert when opened directly."""
    return Response(
        content,
        media_type=mime_type,
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": (
                f"{'inline' if inline else 'attachment'}; "
                f"filename*=UTF-8''{quote(sanitize_artifact_filename(filename))}"
            ),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )
