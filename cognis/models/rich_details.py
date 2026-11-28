"""Access-filtered document insight contracts."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class RichArtifactDetail(BaseModel):
    """A declared dependency, with private metadata only for artifact readers."""

    model_config = ConfigDict(extra="forbid")

    name: str
    format: str
    pinned: bool | None = None
    artifact_id: str | None = None
    filename: str | None = None
    revision: int | None = None
    changed_at: str | None = None


class RichDetailsResponse(BaseModel):
    """Derived insight; source is opt-in and restricted to document editors."""

    model_config = ConfigDict(extra="forbid")

    data: list[RichArtifactDetail]
    media: list[RichArtifactDetail]
    size_bytes: int
    can_view_source: bool
    source: str | None = None
    errors: dict[str, str] = Field(default_factory=dict)
