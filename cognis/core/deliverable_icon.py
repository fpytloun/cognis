"""Resolved deliverable identity icon for listings and metadata responses."""

from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel

from cognis.rendering.chart_colors import STATIC_HUE_COLORS, is_color_pin
from cognis.rendering.rich_visuals import RICH_ICON_SYMBOLS

# The smallest media variant still covers a 48px card icon at 3x density.
ICON_MEDIA_WIDTH = 160


class DeliverableIcon(BaseModel):
    """An icon-set name or a same-origin authorized image URL, with its alt text."""

    kind: Literal["name", "image"]
    name: str | None = None
    url: str | None = None
    alt: str | None = None
    # Resolved document accent as #rrggbb (a hue token's static rendition), for the list stripe.
    accent: str | None = None


def deliverable_icon(deliverable_id: str, viewer_identity: Any) -> DeliverableIcon | None:
    """Resolve the normalized ``metadata.viewer_identity`` of one revision.

    Image icons point at the revision's media route, which applies the reader's
    deliverable access and serves sanitized SVG; listings never load payloads.
    """
    icon = viewer_identity.get("icon") if isinstance(viewer_identity, dict) else None
    if not isinstance(icon, dict):
        return None
    alt = icon.get("alt") if isinstance(icon.get("alt"), str) else None
    accent = viewer_identity.get("accent")
    accent = (
        STATIC_HUE_COLORS.get(accent, accent)
        if isinstance(accent, str) and is_color_pin(accent)
        else None
    )
    name = icon.get("name")
    if isinstance(name, str) and name in RICH_ICON_SYMBOLS:
        return DeliverableIcon(kind="name", name=name, alt=alt, accent=accent)
    key = icon.get("key")
    if isinstance(key, str) and re.fullmatch(r"media_[0-9a-f]{24}", key):
        return DeliverableIcon(
            kind="image",
            url=(
                f"/api/v1/deliverables/{quote(deliverable_id, safe='')}/media/{key}"
                f"?w={ICON_MEDIA_WIDTH}"
            ),
            alt=alt,
            accent=accent,
        )
    return None
