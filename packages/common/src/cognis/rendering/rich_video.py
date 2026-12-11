"""Video sources of the Rich `video` block: YouTube and Vimeo IDs and URLs.

Mirrored by ui/src/lib/rich-video.ts; both read tests/fixtures/rich_video_sources.json.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

VIDEO_SOURCE_MAX_LENGTH = 2048
VIDEO_START_MAX_SECONDS = 86_400
VIDEO_ASPECT_RATIOS = ("16:9", "4:3", "1:1", "9:16", "21:9")
# The only origins a video block frames; the standalone view's frame-src lists them.
VIDEO_PLAYER_ORIGINS = ("https://www.youtube-nocookie.com", "https://player.vimeo.com")

_YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }
)
_YOUTUBE_PATH = re.compile(r"/(?:embed|shorts|live|v)/([A-Za-z0-9_-]{11})/?")
_VIMEO_HOSTS = frozenset({"vimeo.com", "www.vimeo.com"})
_VIMEO_PATH = re.compile(r"/([1-9][0-9]{0,11})(?:/([0-9a-f]{6,20}))?/?")
_PLAYER_VIMEO_PATH = re.compile(r"/video/([1-9][0-9]{0,11})/?")
_VIMEO_HASH = re.compile(r"[0-9a-f]{6,20}")
_URL = re.compile(
    # ASCII: Unicode case folding would let "httpſ" match, which the viewer rejects.
    r"(https?)://([^/?#]*)([^?#]*)(?:\?([^#]*))?(?:#(.*))?",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)
_START = re.compile(r"(?:([0-9]{1,5})h)?(?:([0-9]{1,5})m)?(?:([0-9]{1,5})s?)?")


@dataclass(frozen=True)
class VideoSource:
    """A playable video: provider, its ID, an unlisted Vimeo hash and a start in seconds."""

    provider: Literal["youtube", "vimeo"]
    id: str
    hash: str | None = None
    start: int | None = None

    def embed_url(self, start: int | None = None) -> str:
        """Privacy-enhanced player URL (youtube-nocookie, Vimeo with dnt)."""
        at = start if start is not None else self.start
        if self.provider == "youtube":
            return f"https://www.youtube-nocookie.com/embed/{self.id}?rel=0" + (
                f"&start={at}" if at else ""
            )
        hash_query = f"&h={self.hash}" if self.hash else ""
        return f"https://player.vimeo.com/video/{self.id}?dnt=1{hash_query}" + (
            f"#t={at}s" if at else ""
        )

    def watch_url(self, start: int | None = None) -> str:
        """The video's page on its provider."""
        at = start if start is not None else self.start
        if self.provider == "youtube":
            return f"https://www.youtube.com/watch?v={self.id}" + (f"&t={at}s" if at else "")
        path = f"{self.id}/{self.hash}" if self.hash else self.id
        return f"https://vimeo.com/{path}" + (f"#t={at}s" if at else "")

    @property
    def provider_label(self) -> str:
        """Provider name as readers know it."""
        return "YouTube" if self.provider == "youtube" else "Vimeo"


def video_link_label(source: VideoSource, language: str | None) -> str:
    """Text of the link to the video, which exports show instead of the player."""
    if language == "cs":
        return f"Přehrát na {source.provider_label}"
    return f"Watch on {source.provider_label}"


def video_empty_note(language: str | None) -> str:
    """What a video block without a video says."""
    return "Žádné video." if language == "cs" else "No video."


def _start(value: str | None) -> int | None:
    if not value:
        return None
    match = _START.fullmatch(value)
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return total if 0 < total <= VIDEO_START_MAX_SECONDS else None


def parse_video_source(value: object) -> VideoSource | None:
    """Return the video an authored ID or URL names, or None when it names none."""
    if not isinstance(value, str):
        return None
    text = value.strip(" \t\n\r\f\v")
    if not text or len(text) > VIDEO_SOURCE_MAX_LENGTH:
        return None
    if _YOUTUBE_ID.fullmatch(text):
        return VideoSource("youtube", text)
    # Split by hand, as the viewer does, so both accept exactly the same text: no userinfo,
    # port, escapes or path normalization.
    parts = _URL.fullmatch(text)
    if parts is None or re.search(r"[^\x21-\x7e]|[\\%@:]", text[len(parts[1]) + 3 :]):
        return None
    host, path, fragment = parts[2].lower(), parts[3], parts[5] or ""
    query: dict[str, str] = {}
    for pair in (parts[4] or "").split("&"):
        name, _, item = pair.partition("=")
        if item and name not in query:
            query[name] = item

    if host in _YOUTUBE_HOSTS or host == "youtu.be":
        start = _start(query.get("t") or query.get("start"))
        if host == "youtu.be":
            video_id: str | None = path.removeprefix("/").removesuffix("/")
        elif path in {"/watch", "/watch/"}:
            video_id = query.get("v")
        else:
            match = _YOUTUBE_PATH.fullmatch(path)
            video_id = match[1] if match else None
        if video_id is None or not _YOUTUBE_ID.fullmatch(video_id):
            return None
        return VideoSource("youtube", video_id, start=start)
    start = _start(fragment.removeprefix("t=")) if fragment.startswith("t=") else None
    if host in _VIMEO_HOSTS and (match := _VIMEO_PATH.fullmatch(path)):
        return VideoSource("vimeo", match[1], match[2], start)
    if host == "player.vimeo.com" and (match := _PLAYER_VIMEO_PATH.fullmatch(path)):
        hash_value = query.get("h")
        hash_value = query.get("h")
        if hash_value is not None and not _VIMEO_HASH.fullmatch(hash_value):
            return None
        return VideoSource("vimeo", match[1], hash_value, start)
    return None
