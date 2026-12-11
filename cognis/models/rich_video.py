"""Contract of the `video` block: an embedded YouTube or Vimeo player."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from cognis.models.rich_data import Binding, Definition
from cognis.rendering.rich_video import (
    VIDEO_SOURCE_MAX_LENGTH,
    VIDEO_START_MAX_SECONDS,
    parse_video_source,
)


class VideoBlock(Definition):
    """One embedded video. `video` and `caption` may follow document params through `bind`."""

    type: Literal["video"]
    video: str | Binding | None = Field(
        description=(
            "YouTube video ID or a YouTube or Vimeo URL (watch, youtu.be, shorts, live, embed, "
            "vimeo.com/ID). Or {bind} to a template that yields one; an empty or null value "
            "shows a quiet empty state."
        ),
    )
    title: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")
    caption: str | Binding | None = Field(
        default=None, description="Markdown shown under the player; may be a {bind}."
    )
    start: int | None = Field(
        default=None,
        ge=0,
        le=VIDEO_START_MAX_SECONDS,
        description="Start in seconds; overrides a t= in the URL.",
    )
    aspect_ratio: Literal["16:9", "4:3", "1:1", "9:16", "21:9"] = Field(
        default="16:9", exclude_if=lambda value: value == "16:9"
    )
    media: dict[str, object] | None = Field(
        default=None,
        description=(
            "Optional thumbnail image (as on figure) shown by exports, channels and offline "
            "copies next to the link to the video."
        ),
    )
    span: int | None = None
    surface: str | None = None

    @field_validator("video", "caption", mode="before")
    @classmethod
    def check_definition(cls, value: object) -> object:
        if isinstance(value, dict) and "query" in value:
            raise ValueError("this field supports bind, not query")
        return value

    @field_validator("video")
    @classmethod
    def check_video(cls, value: str | Binding | None) -> str | Binding | None:
        if not isinstance(value, str):
            return value
        if not value.strip():
            return None
        if len(value) > VIDEO_SOURCE_MAX_LENGTH or parse_video_source(value) is None:
            raise ValueError("video must be a YouTube video ID or a YouTube or Vimeo video URL")
        return value.strip()

    @field_validator("caption")
    @classmethod
    def check_caption(cls, value: str | Binding | None) -> str | Binding | None:
        if isinstance(value, str):
            if len(value) > 4000:
                raise ValueError("caption must be at most 4000 characters")
            return value if value.strip() else None
        return value
