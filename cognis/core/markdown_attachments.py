"""Find persisted image references in assistant Markdown."""

from __future__ import annotations

import re

from markdown_it import MarkdownIt

_IMAGE_REF = re.compile(r"(?:art|att|img)_[0-9a-f]{32}")
_MARKDOWN = MarkdownIt("commonmark")
_MAX_IMPLICIT_REFS = 20
_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_CLOSING_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*$")
_GENERIC_FENCE_LANGUAGES = {"", "md", "markdown", "plain", "plaintext", "text", "txt"}


def _is_enclosing_code_example(content: str) -> bool:
    # The web renderer repairs nested fences in a generic outer fence. In
    # these ambiguous replies, prefer not to attach anything from the example.
    lines = [line for line in content.split("\n") if line.strip()]
    opener = _FENCE.match(lines[0])
    if opener is None:
        return False
    marker, info = opener.groups()
    if marker[0] == "`" and "`" in info:
        return False
    if (info.strip().lower().split() or [""])[0] not in _GENERIC_FENCE_LANGUAGES:
        return False
    closer = _CLOSING_FENCE.match(lines[-1])
    closes_outer = closer is not None and closer[1].startswith(marker)
    for line in lines[1:-1]:
        nested = _FENCE.match(line)
        if (
            nested is not None
            and nested[1].startswith(marker)
            and (closes_outer or (nested[2].strip() and (marker[0] != "`" or "`" not in nested[2])))
        ):
            return True
    return False


def markdown_image_artifact_refs(
    content: str, *, limit: int | None = _MAX_IMPLICIT_REFS
) -> list[str]:
    """Return unique image destinations in their first appearance order, at most `limit`."""
    if "![" not in content or not _IMAGE_REF.search(content) or _is_enclosing_code_example(content):
        return []
    refs: dict[str, None] = {}
    for block in _MARKDOWN.parse(content):
        for token in block.children or ():
            if token.type == "image":
                source = token.attrGet("src")
                if isinstance(source, str) and _IMAGE_REF.fullmatch(source):
                    refs[source] = None
                    if limit is not None and len(refs) >= limit:
                        return list(refs)
    return list(refs)
