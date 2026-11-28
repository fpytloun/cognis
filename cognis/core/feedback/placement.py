"""Place a comment written on one document revision onto another revision of its lineage.

Placement is computed on read from the comment's original anchor and the target revision's
authored content. It is deterministic and never stored: the original anchor stays the
comment's only durable binding.
"""

from __future__ import annotations

from typing import Any, Literal

from cognis.core.feedback.primitives import FeedbackError, digest
from cognis.core.feedback.rich_tables import authored_block_paths, rich_block, validate_table_range
from cognis.core.feedback.sources import SourceEvidence, Sources, utf16_length
from cognis.models import feedback as dto

_IDENTITY_BUDGET = 100_000
_FIELDS_PER_BLOCK = 1000


def relocate(text: str, original: dto.TextRange, *, unique: bool) -> dto.TextRange | None:
    """Find the quoted text again; with several matches prefer the one in its old context."""
    exact = original.exact
    starts: list[int] = []
    position = text.find(exact) if exact else -1
    while position >= 0 and len(starts) < 1000:
        starts.append(position)
        position = text.find(exact, position + 1)
    if not starts or (unique and len(starts) != 1):
        return None
    in_context = [
        start
        for start in starts
        if text[:start].endswith(original.prefix)
        and text[start + len(exact) :].startswith(original.suffix)
    ]
    start = in_context[0] if len(in_context) == 1 else starts[0]
    end = start + len(exact)
    return dto.TextRange(
        representation="feedback-text-v1",
        text_digest=digest(text.encode()),
        start=utf16_length(text[:start]),
        end=utf16_length(text[:end]),
        exact=exact,
        prefix=text[max(0, start - len(original.prefix)) : start],
        suffix=text[end : end + len(original.suffix)],
    )


def block_fields(block: dict[str, Any]) -> list[tuple[list[str], str | None, list[str]]]:
    """Authored string fields of one block as (raw path, item key, field path).

    Mirrors the reader's field enumeration so a placed locator resolves in the rendered block.
    """
    items = block.get("items")
    result: list[tuple[list[str], str | None, list[str]]] = []

    def visit(value: Any, path: list[str], depth: int) -> None:
        if depth > 16 or len(result) >= _FIELDS_PER_BLOCK:
            return
        if isinstance(value, str):
            item_key, field_path = None, path
            if len(path) > 1 and path[0] == "items" and isinstance(items, list):
                item = items[int(path[1])]
                key = item.get("key") if isinstance(item, dict) else None
                if (
                    isinstance(key, str)
                    and sum(
                        1 for other in items if isinstance(other, dict) and other.get("key") == key
                    )
                    == 1
                ):
                    item_key, field_path = key, path[2:]
            result.append((path, item_key, field_path))
            return
        children = (
            value.items()
            if isinstance(value, dict)
            else ((str(index), child) for index, child in enumerate(value))
            if isinstance(value, list)
            else ()
        )
        for key, child in children:
            if not key.startswith("__") and key not in {"id", "type", "key"}:
                visit(child, [*path, key], depth + 1)

    visit(block, [], 0)
    return result


def _semantic_ids(payload: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    queue: list[Any] = [payload]
    visited = 0
    while queue:
        visited += 1
        if visited > _IDENTITY_BUDGET:
            return {}
        value = queue.pop()
        if isinstance(value, dict):
            if isinstance(value.get("id"), str) and value["id"]:
                counts[value["id"]] = counts.get(value["id"], 0) + 1
            queue.extend(value.values())
        elif isinstance(value, list):
            queue.extend(value)
    return counts


def _at(payload: dict[str, Any], path: str) -> Any:
    value: Any = payload
    for key in path.split("/")[1:]:
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


class Placer:
    """Place anchors onto one target revision; field texts are indexed once per target."""

    def __init__(self, target: SourceEvidence) -> None:
        self.target = target
        self._fields: list[tuple[dto.RichLocator, str]] | None = None

    def place(self, anchor: dto.FeedbackAnchor) -> dto.FeedbackAnchor | None:
        """Return the anchor in the target revision, or None when the comment is outdated."""
        target = self.target
        if anchor.source == target.source and anchor.content_digest == target.content_digest:
            return anchor
        locator = self._locate(anchor.locator)
        if locator is None:
            return None
        return dto.FeedbackAnchor(
            anchor_id=anchor.anchor_id,
            source=target.source,
            content_digest=target.content_digest,
            locator=locator,
        )

    def _locate(self, locator: dto.FeedbackLocator) -> dto.FeedbackLocator | None:
        target, payload = self.target, self.target.rich_payload
        if isinstance(locator, dto.WholeLocator):
            return locator if "whole" in target.locator_kinds else None
        if isinstance(locator, dto.TextLocator):
            if target.text is None or "text" not in target.locator_kinds:
                return None
            range_ = relocate(target.text, locator.range, unique=False)
            return locator.model_copy(update={"range": range_}) if range_ else None
        if not isinstance(locator, dto.RichLocator):
            return None
        if payload is None:
            if locator.range is None or target.text is None or "text" not in target.locator_kinds:
                return None
            range_ = relocate(target.text, locator.range, unique=True)
            return dto.TextLocator(kind="text", range=range_) if range_ else None
        if locator.range is None:
            # Without a quote only a stable authored identity proves it is the same block.
            if locator.identity != "semantic":
                return None
            try:
                if locator.table_range is not None:
                    validate_table_range(payload, locator)
                else:
                    _, path = rich_block(payload, locator.block_id, locator.identity)
                    if path not in authored_block_paths(payload):
                        return None
            except FeedbackError:
                return None
            return locator
        text = None
        # A revision-local path can point at a different block in another revision; only a
        # stable authored id proves it is the same block. Otherwise the quote must be unique.
        if locator.identity == "semantic":
            try:
                block, _ = rich_block(payload, locator.block_id, locator.identity)
                text = Sources.block_field_text(block, locator.item_key, locator.field_path)
            except FeedbackError:
                text = None
        if text is not None:
            range_ = relocate(text, locator.range, unique=False)
            if range_ is not None:
                return locator.model_copy(update={"range": range_})
        return self._unique_rich(locator.range)

    def _unique_rich(self, original: dto.TextRange) -> dto.RichLocator | None:
        """The quote found exactly once anywhere in the target's authored fields."""
        found: list[tuple[dto.RichLocator, str]] = []
        for field, text in self.fields():
            first = text.find(original.exact) if original.exact else -1
            if first < 0:
                continue
            if text.find(original.exact, first + 1) >= 0:
                return None
            found.append((field, text))
            if len(found) > 1:
                return None
        if len(found) != 1:
            return None
        field, text = found[0]
        range_ = relocate(text, original, unique=True)
        return field.model_copy(update={"range": range_}) if range_ else None

    def fields(self) -> list[tuple[dto.RichLocator, str]]:
        if self._fields is not None:
            return self._fields
        payload = self.target.rich_payload
        self._fields = []
        if payload is None:
            return self._fields
        try:
            paths = sorted(authored_block_paths(payload), key=len)
        except FeedbackError:
            return self._fields
        ids = _semantic_ids(payload)
        # A string nested in several rendered blocks belongs to the innermost one.
        by_string: dict[str, tuple[dto.RichLocator, str]] = {}
        for path in paths:
            block = _at(payload, path)
            semantic = isinstance(block.get("id"), str) and ids.get(block["id"]) == 1
            identity: Literal["semantic", "revision_local"] = (
                "semantic" if semantic else "revision_local"
            )
            block_id = block["id"] if semantic else path
            if len(block_id) > 128:
                continue
            for raw, item_key, field_path in block_fields(block):
                if item_key is not None and len(item_key) > 512:
                    continue
                try:
                    text = Sources.block_field_text(block, item_key, field_path)
                except FeedbackError:
                    continue
                by_string["/".join([path, *raw])] = (
                    dto.RichLocator(
                        kind="rich",
                        block_id=block_id,
                        identity=identity,
                        item_key=item_key,
                        field_path=field_path,
                    ),
                    text,
                )
        self._fields = list(by_string.values())
        return self._fields
