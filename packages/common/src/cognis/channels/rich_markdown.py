"""Canonical GitHub-Flavored Markdown rendering for Rich Deliverables."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from typing import Any, Protocol
from urllib.parse import quote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cognis.core.deliverable_links import DeliverableViewLink
from cognis.rendering.rich_pages import (
    LIVE_BLOCK_STATIC_NOTES,
    live_block_static_note,
    rich_export_blocks,
)
from cognis.rendering.rich_video import parse_video_source, video_empty_note, video_link_label
from cognis.rendering.rich_visuals import (
    chart_trend_text,
    icon_symbol,
    media_reference,
    normalize_chart,
    product_criterion_text,
    product_price_text,
)
from cognis.rendering.value_format import (
    format_column_value,
    format_metric_value,
    metric_delta,
    metric_unit_spec,
    resolve_number_format,
    table_footer,
)

RICH_MARKDOWN_MAX_CHARS = 120_000
RICH_MEDIA_MARKER_PREFIX = "<!--cognis-rich-media:"
RICH_MEDIA_MARKER_SUFFIX = "-->"

_CONTAINER_TYPES = {
    "section",
    "stack",
    "columns",
    "grid",
    "card_grid",
    "dashboard",
    "status_grid",
}
_ITEM_CONTAINER_TYPES = {"tabs", "accordion", "modal", "gallery"}
_TABLE_TYPES = {"table", "comparison_matrix", "decision_matrix"}
_INCIDENT_TYPES = {"incident_timeline", "incident_checklist", "checklist"}
_CONTENT_KEYS = ("content", "text", "body")
_TITLE_KEYS = ("title", "label", "name")


@dataclass(frozen=True, slots=True)
class ProjectionContext:
    sources: list[dict[str, Any]]
    full_view_link: DeliverableViewLink | None = None
    assets: list[dict[str, Any]] | None = None
    rendered_source_urls: set[str] = field(default_factory=set)
    primary_urls: set[str] = field(default_factory=set)
    number_format: dict[str, Any] = field(default_factory=dict)
    timezone: str | None = None
    language: str | None = None


class PresentationProjector(Protocol):
    """Presentation-specific rich projection seam."""

    def project(
        self,
        payload: dict[str, Any],
        *,
        title: str,
        context: ProjectionContext,
    ) -> list[str]: ...


_PROJECTORS: dict[str, PresentationProjector] = {}


def rich_media_manifest(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the canonical sidecar manifest for referenced rich media."""

    assets = _objects(payload.get("assets"))
    raw_manifest = payload.get("media_manifest")
    controller_manifest = raw_manifest if isinstance(raw_manifest, dict) else {}
    result: list[dict[str, Any]] = []
    seen: set[str] = set()

    def visit(blocks: list[dict[str, Any]]) -> None:
        for block in blocks:
            if block.get("type") in {"figure", "card"}:
                reference = media_reference(block, assets)
                manifest_item = (
                    controller_manifest.get(reference.ref_id) if reference is not None else None
                )
                asset = next(
                    (
                        item
                        for item in assets
                        if reference is not None
                        and reference.ref_id
                        in {
                            _text(item.get("id")),
                            _text(item.get("asset_id")),
                            _text(item.get("media_id")),
                            _text(item.get("artifact_id")),
                            _text(item.get("ref")),
                        }
                    ),
                    {},
                )
                artifact_id = (
                    manifest_item.get("artifact_ref")
                    if isinstance(manifest_item, dict)
                    else reference.artifact_id
                    if reference is not None
                    else None
                )
                if (
                    reference
                    and isinstance(artifact_id, str)
                    and artifact_id
                    and reference.ref_id not in seen
                ):
                    seen.add(reference.ref_id)
                    result.append(
                        {
                            "artifact_id": artifact_id,
                            **(
                                {"media_key": reference.ref_id}
                                if isinstance(manifest_item, dict)
                                else {}
                            ),
                            "filename": (
                                _text(manifest_item.get("filename"))
                                if isinstance(manifest_item, dict)
                                else _text(asset.get("filename"))
                            )
                            or None,
                            "mime_type": (
                                _text(manifest_item.get("mime_type"))
                                if isinstance(manifest_item, dict)
                                else reference.mime_type
                            ),
                            "alt": reference.alt,
                            "media_ref": reference.ref_id,
                            "safe_image_only": True,
                        }
                    )
            visit(_child_blocks(block))
            if block.get("type") == "product_comparison":
                visit(
                    [
                        {"type": "figure", "media": media, "title": product.get("title")}
                        for product in _objects(block.get("products"))
                        for media in _objects(product.get("media"))
                    ]
                )
            if block.get("type") in _ITEM_CONTAINER_TYPES:
                visit(_objects(block.get("items") or block.get("data") or block.get("entries")))

    visit(rich_export_blocks(payload))
    return result


def register_presentation_projector(
    presentation: str,
    projector: PresentationProjector,
) -> None:
    """Register a projector for ``metadata.presentation``."""

    normalized = presentation.strip().lower()
    if not normalized:
        raise ValueError("presentation must not be empty")
    _PROJECTORS[normalized] = projector


def render_rich_markdown(
    payload: dict[str, Any],
    *,
    title: str,
    full_view_link: DeliverableViewLink | None,
    deliverable_id: str,
    fallback_text: str,
) -> str:
    """Render a canonical rich payload as channel-independent GFM Markdown."""

    sources = _objects(payload.get("sources"))
    context = ProjectionContext(
        sources=sources,
        full_view_link=full_view_link,
        assets=_objects(payload.get("assets")),
        primary_urls=_primary_block_urls(rich_export_blocks(payload)),
        number_format=(
            payload["number_format"] if isinstance(payload.get("number_format"), dict) else {}
        ),
        timezone=payload["timezone"] if isinstance(payload.get("timezone"), str) else None,
        language=payload["language"] if isinstance(payload.get("language"), str) else None,
    )
    metadata = payload.get("metadata")
    presentation = (
        str(metadata.get("presentation") or "").strip().lower()
        if isinstance(metadata, dict)
        else ""
    )
    projector = _PROJECTORS.get(presentation, GenericRichProjector())
    sections = projector.project(payload, title=title, context=context)
    if not sections:
        safe_fallback = _markdown_or_plain(fallback_text, context)
        sections = [_heading(title or "Deliverable", 1, context), safe_fallback]
    link_section = _full_view_section(
        full_view_link,
        deliverable_id=deliverable_id,
        context=context,
    )
    bounded = _apply_total_safety_limit(sections, context=context)
    if link_section:
        bounded.append(link_section)
    return "\n\n".join(section.strip() for section in bounded if section.strip())


def render_text_markdown(
    content: str,
    *,
    title: str,
    format_name: str,
    full_view_link: DeliverableViewLink | None,
    deliverable_id: str,
) -> str:
    """Render a non-rich deliverable as canonical Markdown."""

    context = ProjectionContext(
        sources=[],
        full_view_link=full_view_link,
    )
    safe_content = content.strip()
    if format_name == "html":
        safe_content = unescape(re.sub(r"<[^>]+>", " ", safe_content))
        safe_content = re.sub(r"[ \t\r\f\v]+", " ", safe_content).strip()
    else:
        safe_content = _markdown_or_plain(safe_content, context)
    sections = []
    if not _starts_with_equivalent_h1(safe_content, title, markdown=True):
        sections.append(_heading(title or "Deliverable", 1, context))
    sections.append(safe_content)
    bounded = _apply_total_safety_limit(
        [section for section in sections if section],
        context=context,
    )
    link_section = _full_view_section(
        full_view_link,
        deliverable_id=deliverable_id,
        context=context,
    )
    if link_section:
        bounded.append(link_section)
    return "\n\n".join(section.strip() for section in bounded if section.strip())


def render_rich_media_fallbacks(markdown: str) -> str:
    """Replace internal rich-media anchors with accessible text."""

    return re.sub(
        rf"{re.escape(RICH_MEDIA_MARKER_PREFIX)}[^:>]+:(.+?){re.escape(RICH_MEDIA_MARKER_SUFFIX)}",
        lambda match: f"Image: {match.group(1)}",
        markdown,
    )


class GenericRichProjector:
    """Loss-minimizing renderer for every canonical rich block type."""

    def project(
        self,
        payload: dict[str, Any],
        *,
        title: str,
        context: ProjectionContext,
    ) -> list[str]:
        blocks = rich_export_blocks(payload)
        sections: list[str] = []
        viewer_identity = _viewer_identity_text(payload.get("metadata"))
        if viewer_identity:
            sections.append(viewer_identity)
        if title and not _first_block_has_equivalent_title(blocks, title):
            sections.append(_heading(title, 1, context))
        sections.extend(_render_block(block, context=context, depth=2) for block in blocks)
        sections = [section for section in sections if section.strip()]
        remaining_sources = [
            source
            for source in context.sources
            if (_source_url(source) or "") not in context.rendered_source_urls
        ]
        if remaining_sources and not _contains_source_list(blocks):
            sections.append(_render_sources(remaining_sources, title="Sources", context=context))
        return sections


def _render_block(
    block: dict[str, Any],
    *,
    context: ProjectionContext,
    depth: int,
) -> str:
    block_type = str(block.get("type") or "section")
    title = _title(block)
    content = _content(block)
    children = _child_blocks(block)
    heading = _heading(title, min(depth, 6), context) if title else ""
    parts: list[str] = []

    if block_type == "hero":
        eyebrow = _text(block.get("eyebrow"))
        subtitle = _text(block.get("subtitle")) or _text(block.get("dek"))
        badges = _hero_badges(block.get("badges") or block.get("tags"))
        if eyebrow:
            parts.append(f"_{eyebrow}_")
        if title:
            parts.append(_heading(title, 1, context))
        if subtitle:
            parts.append(subtitle)
        if badges:
            parts.append(" · ".join(badges))
        if content:
            parts.append(_markdown_or_plain(content, context))
    elif block_type == "section_header":
        eyebrow = _text(block.get("eyebrow"))
        subtitle = _text(block.get("subtitle"))
        status = _scalar(block.get("status"))
        tone = _text(block.get("tone"))
        if eyebrow:
            parts.append(f"_{eyebrow}_")
        if heading:
            parts.append(heading)
        parts.append(subtitle)
        if status:
            parts.append(f"Status: {status}" + (f" ({tone})" if tone else ""))
    elif block_type == "markdown":
        if heading:
            parts.append(heading)
        parts.append(_markdown_or_plain(content, context))
    elif block_type in _CONTAINER_TYPES:
        eyebrow = _text(block.get("eyebrow"))
        subtitle = _text(block.get("subtitle") or block.get("description"))
        if eyebrow:
            parts.append(f"_{eyebrow}_")
        if heading:
            parts.append(heading)
        if subtitle:
            parts.append(subtitle)
        if content:
            parts.append(_markdown_or_plain(content, context))
        if block_type in {"dashboard", "status_grid"}:
            parts.extend(_render_named_items(block, context=context))
    elif block_type in _ITEM_CONTAINER_TYPES:
        if heading:
            parts.append(heading)
        if content:
            parts.append(_markdown_or_plain(content, context))
        items = _objects(block.get("items") or block.get("data") or block.get("entries"))
        for index, item in enumerate(items, start=1):
            item = dict(item)
            item.setdefault("type", "figure" if block_type == "gallery" else "section")
            item.setdefault("title", f"Item {index}")
            parts.append(_render_block(item, context=context, depth=depth + 1))
    elif block_type in {"card", "callout", "status"}:
        icon = icon_symbol(block.get("icon") or block.get("emoji"))
        dek = _text(block.get("dek"))
        href = _text(block.get("href") or block.get("url"))
        if heading:
            parts.append(heading)
        if icon:
            parts.append(icon)
        if dek:
            parts.append(dek)
        status = _scalar(block.get("status"))
        description = content or _text(block.get("description") or block.get("subtitle"))
        if status:
            parts.append(f"Status: {status}")
        if description:
            parts.append(_markdown_or_plain(description, context))
        content_urls = _markdown_urls(content)
        context.rendered_source_urls.update(content_urls)
        if href and href not in content_urls:
            parts.append(_link("Read more", href, context))
            context.rendered_source_urls.add(href)
        refs = _render_source_refs(
            block.get("citations") or block.get("source_ids") or block.get("sources"),
            context=context,
            exclude_urls=content_urls | ({href} if href else set()),
        )
        if refs:
            parts.append(refs)
        if block_type == "card":
            reference = media_reference(block, context.assets or [])
            if reference:
                parts.append(_media_marker(reference.ref_id, reference.alt or reference.ref_id))
    elif block_type == "metric":
        label = _text(block.get("label")) or title
        raw_value = block.get("value")
        unit = _scalar(block.get("unit"))
        metric_format = resolve_number_format(context.number_format, block.get("number_format"))
        formatted = format_metric_value(block, metric_format)
        value = formatted if formatted is not None else _scalar(raw_value) or content
        if metric_unit_spec(block) is not None:
            unit = ""
        typed = metric_delta(block, metric_format)
        detail = _scalar(block.get("delta_detail"))
        raw_delta = block.get("delta")
        if typed is not None:
            delta = f"{typed.arrow} {typed.text}"
        elif detail and raw_delta == 0 and not isinstance(raw_delta, bool):
            # A zero delta explained by a detail shows, as in the viewer and the export.
            delta = _scalar(raw_delta)
        else:
            delta = _scalar(raw_delta or block.get("trend"))
        if delta and detail:
            delta += f" ({detail})"
        description = _text(block.get("description"))
        metric = f"{label}: " if label else ""
        metric += value
        if unit:
            metric += f" {unit}"
        if delta:
            metric += f" — {delta}"
        parts.append(f"**{metric}**")
        if description:
            parts.append(description)
        progress = _progress_text(block.get("progress"))
        if progress:
            parts.append(progress)
    elif block_type in {"kv", "key_value"}:
        if heading:
            parts.append(heading)
        parts.extend(_render_named_items(block, context=context))
    elif block_type in {"timeline", "steps"}:
        if heading:
            parts.append(heading)
        parts.extend(_render_timeline(block, context=context))
    elif block_type == "day_agenda":
        if heading:
            parts.append(heading)
        parts.extend(_render_agenda(block, context=context))
    elif block_type in _INCIDENT_TYPES:
        if heading:
            parts.append(heading)
        if content or block.get("description"):
            parts.append(_markdown_or_plain(content or _text(block.get("description")), context))
        parts.extend(_render_incident(block, context=context))
    elif block_type == "quote":
        quote = _text(
            block.get("quote") or block.get("content") or block.get("text") or block.get("body")
        )
        byline = _text(block.get("byline") or block.get("author"))
        if heading:
            parts.append(heading)
        if quote:
            parts.append(f"> {quote}")
        if byline:
            parts.append(f"— {byline}")
    elif block_type == "divider":
        parts.append("---")
    elif block_type == "figure":
        if heading:
            parts.append(heading)
        alt = _text(block.get("alt"))
        caption = _text(block.get("caption") or block.get("description"))
        image_url = _text(block.get("src") or block.get("url"))
        reference = media_reference(block, context.assets or [])
        if caption or alt:
            parts.append(caption or alt)
        if reference:
            parts.append(_media_marker(reference.ref_id, reference.alt or reference.ref_id))
        elif image_url:
            parts.append(_link("Image", image_url, context))
        parts.extend(_source_metadata(block, context=context))
    elif block_type == "product_comparison":
        if heading:
            parts.append(heading)
        dek = _text(block.get("dek"))
        if dek:
            parts.append(dek)
        parts.extend(_render_products(block, context=context, depth=depth + 1))
    elif block_type in _TABLE_TYPES:
        if heading:
            parts.append(heading)
        caption = _text(block.get("caption") or block.get("description"))
        if caption:
            parts.append(caption)
        parts.append(_render_table(block, context=context))
    elif block_type == "chart":
        if heading:
            parts.append(heading)
        description = _text(block.get("description"))
        if description:
            parts.append(description)
        model = normalize_chart(block, context.number_format, time_zone=context.timezone)
        if model is not None:
            trend = chart_trend_text(model)
            if trend:
                parts.append(f"Trend: {trend}")
        else:
            parts.append("Chart data is unavailable.")
        parts.extend(_source_metadata(block, context=context))
    elif block_type in {"mermaid", "code"}:
        if heading:
            parts.append(heading)
        language = (
            "mermaid"
            if block_type == "mermaid"
            else _text(block.get("language") or block.get("lang"))
        )
        source = (
            _text(block.get("source") or block.get("code")) if block_type == "mermaid" else content
        )
        source = source or content
        if source:
            parts.append(f"```{language}\n{source}\n```")
    elif block_type in {"link", "link_preview"}:
        url = _text(block.get("href") or block.get("url"))
        label = title or url or "Link"
        if url:
            parts.append(_link(label, url, context))
        elif heading:
            parts.append(heading)
        description = _text(block.get("description")) or content
        if description:
            parts.append(_markdown_or_plain(description, context))
    elif block_type == "source_list":
        source_refs = next(
            (block[key] for key in ("sources", "source_ids", "citations") if key in block),
            None,
        )
        block_sources = (
            context.sources
            if source_refs is None
            else _resolve_sources(source_refs, context.sources)
        )
        parts.append(
            _render_sources(
                block_sources,
                title=title or "Sources",
                context=context,
            )
        )
    elif block_type == "research_answer":
        if heading:
            parts.append(heading)
        description = _text(block.get("description"))
        if description:
            parts.append(description)
        paragraphs = _objects(block.get("paragraphs") or block.get("items"))
        if paragraphs:
            for paragraph in paragraphs:
                text = _text(paragraph.get("text") or paragraph.get("content"))
                refs = _render_source_refs(
                    paragraph.get("citations")
                    or paragraph.get("sources")
                    or paragraph.get("source_ids"),
                    context=context,
                )
                parts.append(" ".join(part for part in (text, refs) if part))
        elif content or block.get("answer"):
            parts.append(_markdown_or_plain(_text(block.get("answer")) or content, context))
        key_points = _string_list(block.get("key_points") or block.get("highlights"))
        if key_points:
            parts.append(_list(key_points, context=context))
    elif block_type in {"evidence_report", "claim_cards"}:
        if heading:
            parts.append(heading)
        description = _text(block.get("description"))
        if description:
            parts.append(description)
        parts.extend(_render_claims(block, context=context, depth=depth + 1))
    elif block_type == "custom":
        # Only the declared fallback leaves the live viewer; custom source never does.
        if heading:
            parts.append(heading)
        fallback = _text(block.get("fallback"))
        parts.append(
            _markdown_or_plain(fallback, context)
            if fallback
            else "Interactive view. Open the live document to use it."
        )
        reference = media_reference(block, context.assets or [])
        if reference:
            parts.append(_media_marker(reference.ref_id, reference.alt or reference.ref_id))
    elif block_type == "video":
        # Channels and Markdown exports get the thumbnail, if any, and a link, never a player.
        if heading:
            parts.append(heading)
        video = parse_video_source(block.get("video"))
        if video is None:
            parts.append(video_empty_note(context.language))
        else:
            thumbnail = media_reference(block, context.assets or [])
            if thumbnail:
                parts.append(_media_marker(thumbnail.ref_id, thumbnail.alt or thumbnail.ref_id))
            video_start = block.get("start")
            parts.append(
                _link(
                    video_link_label(video, context.language),
                    video.watch_url(
                        video_start if type(video_start) is int and video_start >= 0 else None
                    ),
                    context,
                )
            )
        video_caption = block.get("caption")
        if isinstance(video_caption, str) and video_caption.strip():
            parts.append(_markdown_or_plain(video_caption, context))
    elif block_type == "person_profile":
        pass  # The viewer's side panel for a selected person, not document content.
    elif block_type in LIVE_BLOCK_STATIC_NOTES:
        if heading:
            parts.append(heading)
        fallback = _text(block.get("fallback"))
        parts.append(
            _markdown_or_plain(fallback, context)
            if fallback
            else live_block_static_note(block_type, context.language)
        )
    else:
        if heading:
            parts.append(heading)
        if content:
            parts.append(_markdown_or_plain(content, context))
        else:
            parts.extend(_render_scalar_fields(block, context=context))

    if block_type not in _ITEM_CONTAINER_TYPES:
        parts.extend(_render_block(child, context=context, depth=depth + 1) for child in children)
    return "\n\n".join(part.strip() for part in parts if part and part.strip())


def _render_named_items(
    block: dict[str, Any],
    *,
    context: ProjectionContext,
) -> list[str]:
    items = block.get("items") or block.get("data") or block.get("steps")
    if isinstance(items, dict):
        return [
            _list(
                [f"{_humanize(key)}: {_scalar(value)}" for key, value in items.items()],
                context=context,
            )
        ]
    rendered: list[str] = []
    if isinstance(items, list):
        values = []
        for item in items:
            if isinstance(item, dict):
                label = _text(item.get("label") or item.get("key") or item.get("name"))
                value = _scalar(item.get("value") or item.get("text") or item.get("content"))
                if label or value:
                    entry = ": ".join(part for part in (label, value) if part)
                    tone = _text(item.get("tone"))
                    values.append(f"{entry} ({tone})" if tone else entry)
            elif _scalar(item):
                values.append(_scalar(item))
        if values:
            rendered.append(_list(values, context=context))
    if not rendered:
        rendered.extend(_render_scalar_fields(block, context=context))
    return rendered


def _render_scalar_fields(
    block: dict[str, Any],
    *,
    context: ProjectionContext,
) -> list[str]:
    ignored = {
        "type",
        *_TITLE_KEYS,
        *_CONTENT_KEYS,
        "subtitle",
        "description",
        "eyebrow",
        "badges",
        "tags",
        "blocks",
        "children",
        "items",
        "data",
        "rows",
        "sources",
    }
    values = [
        f"{_humanize(key)}: {_scalar(value)}"
        for key, value in block.items()
        if key not in ignored and not isinstance(value, (dict, list)) and _scalar(value)
    ]
    return [_list(values, context=context)] if values else []


def _render_timeline(
    block: dict[str, Any],
    *,
    context: ProjectionContext,
) -> list[str]:
    items = block.get("items") or block.get("data") or block.get("steps")
    values: list[str] = []
    if isinstance(items, list):
        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            marker = _scalar(item.get("time") or item.get("timestamp") or item.get("step"))
            title = _title(item) or f"Item {index}"
            if block.get("type") == "steps":
                title = re.sub(rf"^{index}[.)]\s+", "", title, count=1)
            description = _text(item.get("content") or item.get("description"))
            status = _scalar(item.get("status") or item.get("tone"))
            prefix = f"{marker} — " if marker else ""
            suffix = f" ({status})" if status else ""
            values.append(f"{prefix}{title}{suffix}{f': {description}' if description else ''}")
    return [_ordered_list(values)] if values else []


def _render_agenda(
    block: dict[str, Any],
    *,
    context: ProjectionContext,
) -> list[str]:
    values: list[str] = []
    timezone = _text(block.get("timezone"))
    if timezone:
        values.append(f"Timezone: {timezone}")
    raw_items = block.get("items") or block.get("events")
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            title = _title(item)
            if not title:
                continue
            if item.get("all_day") is True or item.get("allDay") is True:
                values.append(f"All day — {title}")
                continue
            start = _agenda_time(
                item.get("start") or item.get("start_iso") or item.get("start_time"),
                timezone=timezone,
            )
            end = _agenda_time(
                item.get("end") or item.get("end_iso") or item.get("end_time"),
                timezone=timezone,
            )
            if end == start:
                end = ""
            time_range = start + (f"–{end}" if end else "")
            kind = "Free" if item.get("kind") == "free" else ""
            location = _text(item.get("location"))
            details = " · ".join(value for value in (kind, location) if value)
            next_label = "Next: " if item.get("next") is True else ""
            values.append(
                f"{next_label}{time_range} — {title}{f' ({details})' if details else ''}".strip(
                    " —"
                )
            )
    tasks = _objects(block.get("tasks"))
    if tasks:
        values.append("Tasks:")
        values.extend(f"- {_title(task)}" for task in tasks if _title(task))
    if not values:
        values.append("Nothing is scheduled today.")
    values.extend(_source_metadata(block, context=context))
    return values


def _render_incident(
    block: dict[str, Any],
    *,
    context: ProjectionContext,
) -> list[str]:
    is_checklist = block.get("type") in {"checklist", "incident_checklist"}
    timeline_block = (
        {key: value for key, value in block.items() if key != "items"} if is_checklist else block
    )
    parts = _render_timeline(timeline_block, context=context)
    checklist = (
        block.get("checklist")
        or block.get("remediation")
        or block.get("actions")
        or (block.get("items") if is_checklist else None)
    )
    if isinstance(checklist, list):
        values: list[str] = []
        for item in checklist:
            if not isinstance(item, dict):
                continue
            title = _title(item) or _text(item.get("action")) or _text(item.get("text"))
            done = (
                item.get("done") is True
                or item.get("checked") is True
                or item.get("status") == "done"
            )
            values.append(f"[{'x' if done else ' '}] {title}")
        if values:
            parts.append("\n".join(f"- {value}" for value in values))
    parts.extend(_render_scalar_fields(block, context=context))
    return parts


def _render_products(block: dict[str, Any], *, context: ProjectionContext, depth: int) -> list[str]:
    """Product cards (image first) followed by the comparison table, as Markdown."""

    criteria = _objects(block.get("criteria"))
    products = _objects(block.get("products"))
    parts: list[str] = []
    for product in products:
        name = _text(product.get("title"))
        badge = _text(product.get("badge")) or ("Recommended" if product.get("recommended") else "")
        card: list[str] = [_heading(f"{name} — {badge}" if badge else name, min(depth, 6), context)]
        media = _objects(product.get("media"))
        if media:
            reference = media_reference({"media": media[0]}, context.assets or [])
            if reference:
                card.append(_media_marker(reference.ref_id, reference.alt or name))
        facts = [_text(product.get("brand"))]
        price = product_price_text(product.get("price"))
        if price:
            note = _text((product.get("price") or {}).get("note"))
            facts.append(f"**{price}**" + (f" ({note})" if note else ""))
        href = _text(product.get("href"))
        if href:
            shop = (
                _text(product.get("shop"))
                or (urlsplit(href).hostname or "").removeprefix("www.")
                or "Shop"
            )
            facts.append(_link(f"{shop} ↗", href, context))
            context.rendered_source_urls.add(href)
        card.append(" · ".join(fact for fact in facts if fact))
        summary = _text(product.get("summary"))
        if summary:
            card.append(_markdown_or_plain(summary, context))
        lines = []
        for criterion in criteria:
            value = product_criterion_text(product, criterion)
            if criterion.get("kind") == "price" or not value:
                continue
            raw = (product.get("values") or {}).get(_text(criterion.get("key")))
            note = _text(raw.get("note")) if isinstance(raw, dict) else ""
            lines.append(
                f"- {_escape_markdown_inline(_text(criterion.get('label')))}: "
                f"{_escape_markdown_inline(value)}"
                + (f" — {_escape_markdown_inline(note)}" if note else "")
            )
        lines.extend(
            f"- ✓ {_escape_markdown_inline(_text(item))}" for item in product.get("pros") or []
        )
        lines.extend(
            f"- ✗ {_escape_markdown_inline(_text(item))}" for item in product.get("cons") or []
        )
        if lines:
            card.append("\n".join(lines))
        parts.append("\n\n".join(item for item in card if item))
    if criteria and len(products) > 1:
        header = ["", *(_text(product.get("title")) for product in products)]
        rows = [
            [
                _text(criterion.get("label")),
                *(product_criterion_text(product, criterion) or "—" for product in products),
            ]
            for criterion in criteria
        ]
        table = [
            "| " + " | ".join(_escape_table_cell(cell) for cell in header) + " |",
            "| " + " | ".join("---" for _ in header) + " |",
            *("| " + " | ".join(_escape_table_cell(cell) for cell in row) + " |" for row in rows),
        ]
        parts.append("\n".join(table))
    return parts


def _render_table(block: dict[str, Any], *, context: ProjectionContext) -> str:
    rows = block.get("rows") or block.get("data")
    if not isinstance(rows, list) or not rows:
        scalar = _render_scalar_fields(block, context=context)
        return "\n".join(scalar)
    headers = block.get("columns")
    keys: list[str] = []
    labels: list[str] = []
    keyed_columns: list[dict[str, Any]] = []
    if isinstance(headers, list):
        for header in headers:
            if isinstance(header, dict):
                key = _text(header.get("key") or header.get("id") or header.get("label"))
                label = _text(
                    header.get("label")
                    or header.get("title")
                    or header.get("key")
                    or header.get("id")
                )
            else:
                key = _scalar(header)
                label = _humanize(key)
            if key:
                keys.append(key)
                labels.append(label or _humanize(key))
                keyed_columns.append(header if isinstance(header, dict) else {})
    elif isinstance(rows[0], dict):
        keys = [str(key) for key in rows[0]]
        labels = [_humanize(key) for key in keys]

    number_format = resolve_number_format(context.number_format, block.get("number_format"))

    def cell(value: object, index: int) -> str:
        column = keyed_columns[index] if index < len(keyed_columns) else {}
        formatted = format_column_value(value, column, number_format)
        return formatted if formatted is not None else _table_cell_text(value)

    raw_rows: list[list[object]] = []
    for row in rows:
        if isinstance(row, dict):
            positional_values = row.get("values")
            raw_rows.append(
                [
                    row.get(key)
                    if key in row
                    else (
                        positional_values[index]
                        if isinstance(positional_values, list) and index < len(positional_values)
                        else None
                    )
                    for index, key in enumerate(keys)
                ]
            )
        elif isinstance(row, list):
            raw_rows.append(list(row))
        else:
            raw_rows.append([row])
    normalized_rows = [[cell(value, index) for index, value in enumerate(row)] for row in raw_rows]
    footer = table_footer(keyed_columns, raw_rows, number_format)
    if footer is not None:
        normalized_rows.append(footer)
    if not labels:
        width = max((len(row) for row in normalized_rows), default=1)
        labels = [f"Value {index}" for index in range(1, width + 1)]

    escaped_labels = [_escape_table_cell(value) for value in labels]
    lines = [
        "| " + " | ".join(escaped_labels) + " |",
        "| " + " | ".join("---" for _ in escaped_labels) + " |",
    ]
    lines.extend(
        "| "
        + " | ".join(
            _escape_table_cell(row[index] if index < len(row) else "")
            for index in range(len(labels))
        )
        + " |"
        for row in normalized_rows
    )
    return "\n".join(lines)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _decimals(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 10 else None


def _progress_text(value: object) -> str:
    if not isinstance(value, dict):
        return ""
    current = _scalar(value.get("value"))
    maximum = _scalar(value.get("max"))
    if not current or not maximum:
        return ""
    label = _text(value.get("label")) or "Progress"
    return f"{label}: {current} of {maximum}"


def _table_cell_text(value: object) -> str:
    if not isinstance(value, dict) or "type" not in value:
        return _scalar(value)
    cell_type = _text(value.get("type"))
    canonical = _scalar(value.get("value"))
    label = _text(value.get("label"))
    tone = _text(value.get("tone"))
    if cell_type == "progress":
        return _progress_text(value)
    if cell_type == "code":
        return f"`{canonical.replace('`', '\\`')}`"
    rendered = label or canonical
    if cell_type == "badge" and tone:
        return f"{rendered} ({tone})"
    return rendered


def _render_claims(
    block: dict[str, Any],
    *,
    context: ProjectionContext,
    depth: int,
) -> list[str]:
    claims = _objects(
        block.get("claims") or block.get("items") or block.get("cards") or block.get("data")
    )
    parts: list[str] = []
    for index, claim in enumerate(claims, start=1):
        title = _text(claim.get("title") or claim.get("claim")) or f"Claim {index}"
        label = _text(claim.get("label") or claim.get("category"))
        summary = _text(claim.get("content") or claim.get("summary"))
        confidence = _confidence(claim.get("confidence", claim.get("score")))
        claim_parts = [_heading(title, min(depth, 6), context)]
        if label:
            claim_parts.append(f"_{label}_")
        if summary:
            claim_parts.append(_markdown_or_plain(summary, context))
        evidence_text = _text(claim.get("evidence"))
        if evidence_text:
            claim_parts.append(f"Evidence: {_markdown_or_plain(evidence_text, context)}")
        verdict = _text(claim.get("verdict"))
        if verdict:
            claim_parts.append(f"Verdict: {verdict}")
        if confidence:
            claim_parts.append(f"Confidence: {confidence}")
        for evidence in _objects(claim.get("evidence") or claim.get("snippets")):
            quote_text = _text(
                evidence.get("text") or evidence.get("quote") or evidence.get("content")
            )
            source = _scalar(evidence.get("source") or evidence.get("url"))
            if quote_text:
                claim_parts.append(f"> {quote_text}" + (f" — {source}" if source else ""))
        refs = _render_source_refs(
            claim.get("sources") or claim.get("citations") or claim.get("source_ids"),
            context=context,
        )
        if refs:
            claim_parts.append(refs)
        parts.append("\n\n".join(claim_parts))
    for label, key in (("Caveats", "caveats"), ("Contradictions", "contradictions")):
        values = _string_list(block.get(key))
        if values:
            parts.append(
                f"{_heading(label, min(depth, 6), context)}\n\n{_list(values, context=context)}"
            )
    return parts


def _render_sources(
    sources: list[dict[str, Any]],
    *,
    title: str,
    context: ProjectionContext,
) -> str:
    sources = [
        source
        for source in _deduplicate_sources(sources)
        if (_source_url(source) or "") not in context.rendered_source_urls | context.primary_urls
    ]
    if not sources:
        return ""
    parts = [_heading(title, 2, context)]
    values: list[str] = []
    for index, source in enumerate(sources, start=1):
        label = _title(source) or _text(source.get("site")) or f"Source {index}"
        url = _source_url(source)
        timestamp = _text(
            source.get("timestamp") or source.get("updated_at") or source.get("refreshed_at")
        )
        if url:
            context.rendered_source_urls.add(url)
        rendered = _link(label, url, context) if url else label
        if timestamp:
            rendered += f" — {timestamp}"
        values.append(rendered)
    if values:
        parts.append(_ordered_list(values))
    else:
        parts.append("No sources were provided.")
    return "\n\n".join(parts)


def _source_metadata(
    block: dict[str, Any],
    *,
    context: ProjectionContext,
) -> list[str]:
    source = block.get("source")
    if isinstance(source, dict):
        label = _title(source) or _text(source.get("id"))
        url = _text(source.get("url") or source.get("href"))
        timestamp = _text(source.get("refreshed_at") or source.get("timestamp"))
    else:
        label = _text(source or block.get("source_label"))
        url = _text(block.get("source_url"))
        timestamp = _text(
            block.get("observed_at") or block.get("timestamp") or block.get("freshness")
        )
    if not (label or url or timestamp):
        return []
    rendered = _link(label or url or "Source", url, context) if url else label
    if timestamp:
        rendered += f" — {timestamp}"
    return [f"Source: {rendered}"]


def _render_source_refs(
    value: Any,
    *,
    context: ProjectionContext,
    exclude_urls: set[str] | None = None,
) -> str:
    sources = _resolve_sources(value, context.sources)
    excluded = exclude_urls or set()
    sources = [source for source in sources if (_source_url(source) or "") not in excluded]
    if not sources:
        return ""
    rendered = []
    for source in sources:
        label = _title(source) or _text(source.get("id")) or "Source"
        url = _source_url(source)
        if url:
            context.rendered_source_urls.add(url)
        rendered.append(_link(label, url, context) if url else label)
    return "Sources: " + ", ".join(rendered)


def _source_url(source: dict[str, Any]) -> str:
    return _text(source.get("url") or source.get("href"))


def _markdown_urls(value: str) -> set[str]:
    return {
        safe
        for _label, url in _MARKDOWN_LINK_TOKEN.findall(value)
        if (safe := _safe_url(url)) is not None
    }


def _primary_block_urls(blocks: list[dict[str, Any]]) -> set[str]:
    urls: set[str] = set()
    for block in blocks:
        href = _safe_url(_text(block.get("href") or block.get("url")))
        if href:
            urls.add(href)
        urls.update(_markdown_urls(_content(block)))
        urls.update(_primary_block_urls(_child_blocks(block)))
        if block.get("type") in _ITEM_CONTAINER_TYPES:
            urls.update(
                _primary_block_urls(
                    _objects(block.get("items") or block.get("data") or block.get("entries"))
                )
            )
    return urls


def _media_marker(media_ref: str, alt: str) -> str:
    safe_ref = quote(media_ref, safe="")
    safe_alt = re.sub(r"\s+", " ", _safe_plain_text(alt)).strip().replace("--", "—")
    return f"{RICH_MEDIA_MARKER_PREFIX}{safe_ref}:{safe_alt}{RICH_MEDIA_MARKER_SUFFIX}"


def _resolve_sources(value: Any, available: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if value is None:
        return []
    raw_values = value if isinstance(value, list) else [value]
    resolved: list[dict[str, Any]] = []
    for raw in raw_values:
        if isinstance(raw, dict):
            reference = _text(raw.get("source_id") or raw.get("sourceId") or raw.get("ref"))
            if reference:
                match = next(
                    (
                        source
                        for source in available
                        if reference
                        in {
                            _text(source.get("id")),
                            _text(source.get("key")),
                            _text(source.get("citation_id")),
                            _text(source.get("url")),
                            _text(source.get("href")),
                            _title(source),
                        }
                    ),
                    None,
                )
                if match is not None:
                    resolved_source = dict(match)
                    label = _text(raw.get("label"))
                    if label:
                        resolved_source["title"] = label
                    resolved.append(resolved_source)
                    continue
            resolved.append(raw)
            continue
        token = _scalar(raw)
        match = next(
            (
                source
                for source in available
                if token
                in {
                    _text(source.get("id")),
                    _text(source.get("key")),
                    _text(source.get("citation_id")),
                    _text(source.get("url")),
                    _text(source.get("href")),
                    _title(source),
                }
            ),
            None,
        )
        resolved.append(match or {"title": token})
    return _deduplicate_sources(resolved)


def _apply_total_safety_limit(
    sections: list[str],
    *,
    context: ProjectionContext,
) -> list[str]:
    total = sum(len(section) for section in sections)
    if total <= RICH_MARKDOWN_MAX_CHARS:
        return sections
    notice = "_Some sections were omitted because this document exceeds the safety limit._"
    budget = RICH_MARKDOWN_MAX_CHARS - len(notice) - 2
    kept: list[str] = []
    used = 0
    for section in sections:
        separator = 2 if kept else 0
        if used + separator + len(section) <= budget:
            kept.append(section)
            used += separator + len(section)
            continue
        remaining = budget - used - separator
        if remaining > 200:
            safe_prefix = split_markdown(section, max_length=remaining)
            if safe_prefix:
                kept.append(safe_prefix[0])
        break
    kept.append(notice)
    return kept


def split_markdown(section: str, *, max_length: int) -> list[str]:
    """Split GFM without leaving links, fences, or tables malformed."""

    lines = section.splitlines()
    blocks: list[tuple[str, list[str]]] = []
    index = 0
    while index < len(lines):
        if lines[index].startswith("```"):
            fence = [lines[index]]
            index += 1
            while index < len(lines):
                fence.append(lines[index])
                closed = lines[index].startswith("```")
                index += 1
                if closed:
                    break
            blocks.append(("code", fence))
            continue
        if lines[index].lstrip().startswith("|"):
            table: list[str] = []
            while index < len(lines) and lines[index].lstrip().startswith("|"):
                table.append(lines[index])
                index += 1
            blocks.append(("table", table))
            continue
        text: list[str] = []
        while (
            index < len(lines)
            and not lines[index].startswith("```")
            and not lines[index].lstrip().startswith("|")
        ):
            text.append(lines[index])
            index += 1
        blocks.append(("text", text))

    result: list[str] = []
    for kind, block_lines in blocks:
        if kind == "code":
            result.extend(_split_code_fence(block_lines, max_length=max_length))
        elif kind == "table":
            result.extend(_split_markdown_table(block_lines, max_length=max_length))
        else:
            result.extend(_split_markdown_text("\n".join(block_lines), max_length=max_length))
    return [part for part in result if part]


def _split_code_fence(lines: list[str], *, max_length: int) -> list[str]:
    opener = lines[0] if lines else "```"
    body = lines[1:]
    if body and body[-1].startswith("```"):
        body = body[:-1]
    overhead = len(opener) + len("\n\n```")
    if overhead >= max_length:
        return _split_plain_text("\n".join(body), max_length=max_length)
    body_parts = _split_plain_text("\n".join(body), max_length=max_length - overhead)
    return [f"{opener}\n{part}\n```" for part in body_parts]


def _split_markdown_table(lines: list[str], *, max_length: int) -> list[str]:
    if len(lines) < 2:
        return _split_markdown_text("\n".join(lines), max_length=max_length)
    header = "\n".join(lines[:2])
    rows = lines[2:]
    if len(header) > max_length or any(len(header) + len(row) + 1 > max_length for row in rows):
        plain = "\n".join(_table_row_to_plain(line) for line in lines if line.strip())
        return _split_plain_text(plain, max_length=max_length)
    chunks: list[str] = []
    current = header
    for row in rows:
        candidate = f"{current}\n{row}"
        if len(candidate) <= max_length:
            current = candidate
        else:
            chunks.append(current)
            current = f"{header}\n{row}"
    chunks.append(current)
    return chunks


def _table_row_to_plain(line: str) -> str:
    return " | ".join(cell.strip() for cell in line.strip().strip("|").split("|"))


_MARKDOWN_LINK_TOKEN = re.compile(r"!?\[((?:\\.|[^\]])*)\]\(([^)\s]+)\)")


def _split_markdown_text(text: str, *, max_length: int) -> list[str]:
    tokens: list[str] = []
    position = 0
    for match in _MARKDOWN_LINK_TOKEN.finditer(text):
        tokens.extend(re.findall(r"\s+|[^\s]+", text[position : match.start()]))
        tokens.append(match.group(0))
        position = match.end()
    tokens.extend(re.findall(r"\s+|[^\s]+", text[position:]))

    chunks: list[str] = []
    current = ""
    for token in tokens:
        if len(token) > max_length and (link_match := _MARKDOWN_LINK_TOKEN.fullmatch(token)):
            label, url = link_match.groups()
            safe_url = _safe_url(url)
            token_parts = (
                [safe_url]
                if safe_url and len(safe_url) <= max_length
                else _split_plain_text(
                    f"{label or 'Link'} (link omitted: too long)",
                    max_length=max_length,
                )
            )
        elif len(token) > max_length:
            token_parts = [token[i : i + max_length] for i in range(0, len(token), max_length)]
        else:
            token_parts = [token]
        for part in token_parts:
            candidate = current + part
            if len(candidate) <= max_length:
                current = candidate
                continue
            if current.strip():
                chunks.append(current.strip())
            current = part.lstrip()
    if current.strip():
        chunks.append(current.strip())
    return chunks


def _split_plain_text(text: str, *, max_length: int) -> list[str]:
    chunks: list[str] = []
    remaining = text.strip()
    while remaining:
        if len(remaining) <= max_length:
            chunks.append(remaining)
            break
        boundary = max(
            remaining.rfind("\n", 0, max_length + 1),
            remaining.rfind(" ", 0, max_length + 1),
        )
        if boundary <= 0:
            boundary = max_length
        chunks.append(remaining[:boundary].rstrip())
        remaining = remaining[boundary:].lstrip()
    return chunks


def _full_view_section(
    link: DeliverableViewLink | None,
    *,
    deliverable_id: str,
    context: ProjectionContext,
) -> str:
    if link is None or not (safe_url := _safe_url(link.url)):
        return f"_Open the full version in Cognis ({deliverable_id})._"
    expiry = " (signed link expires)" if link.public and link.expires_at else ""
    return f"[Open full version]({safe_url}){expiry}"


def _heading(title: str, level: int, context: ProjectionContext) -> str:
    if not title:
        return ""
    return f"{'#' * max(1, min(level, 6))} {_escape_markdown_inline(title)}"


def _markdown_or_plain(value: str, context: ProjectionContext) -> str:
    del context
    sanitized = _sanitize_markdown(value)
    return sanitized.strip()


def _sanitize_markdown(value: str) -> str:
    """Keep supported Markdown while removing unsafe links and raw HTML."""

    def replace_link(match: re.Match[str]) -> str:
        prefix = "!" if match.group(0).startswith("!") else ""
        label, url = match.groups()
        safe_url = _safe_url(url)
        if not safe_url:
            return _escape_markdown_inline(label or "Link")
        return f"{prefix}[{_escape_markdown_inline(label)}]({safe_url})"

    sanitized = _MARKDOWN_LINK_TOKEN.sub(replace_link, value)
    return re.sub(r"<(?=[A-Za-z/!])", "&lt;", sanitized)


def _safe_url(value: str) -> str | None:
    text = _safe_plain_text(value).strip()
    if not text or any(character.isspace() for character in text):
        return None
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    try:
        parsed.netloc.encode("ascii")
    except UnicodeEncodeError:
        return None
    path = quote(parsed.path, safe="/:@-._~!$&'*+,;=%")
    query = quote(parsed.query, safe="=&:@-._~!$'*+,;/?%")
    fragment = quote(parsed.fragment, safe="-._~!$&'*+,;=:@/?%")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, query, fragment))


def _safe_plain_text(value: str) -> str:
    return "".join(
        character for character in value if character in {"\n", "\t"} or ord(character) >= 32
    )


def _escape_markdown_inline(value: str) -> str:
    safe = _safe_plain_text(value).replace("\\", "\\\\")
    return re.sub(r"([`*_[\]()<>#+.!|>-])", r"\\\1", safe)


def _first_block_has_equivalent_title(
    blocks: list[dict[str, Any]],
    title: str,
) -> bool:
    if not blocks:
        return False
    first = blocks[0]
    if _equivalent_title(_title(first), title):
        return True
    if first.get("type") == "markdown":
        return _starts_with_equivalent_h1(_content(first), title, markdown=True)
    return False


def _starts_with_equivalent_h1(content: str, title: str, *, markdown: bool) -> bool:
    first_line = next((line.strip() for line in content.splitlines() if line.strip()), "")
    if markdown:
        match = re.fullmatch(r"#\s+(.+?)\s*#*", first_line)
        return bool(match and _equivalent_title(match.group(1), title))
    return _equivalent_title(first_line, title)


def _equivalent_title(left: str, right: str) -> bool:
    def normalize(value: str) -> str:
        return re.sub(r"\s+", " ", value).strip().casefold()

    return bool(left and right and normalize(left) == normalize(right))


def _link(label: str, url: str, context: ProjectionContext) -> str:
    del context
    safe_label = _escape_markdown_inline(label)
    safe_url = _safe_url(url)
    if not safe_url:
        return safe_label
    return f"[{safe_label}]({safe_url})"


def _list(values: list[str], *, context: ProjectionContext) -> str:
    del context
    return "\n".join(f"- {value}" for value in values)


def _ordered_list(values: list[str]) -> str:
    return "\n".join(f"{index}. {value}" for index, value in enumerate(values, start=1))


def _agenda_time(value: Any, *, timezone: str) -> str:
    text = _scalar(value)
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if timezone:
            target = ZoneInfo(timezone)
            parsed = (
                parsed.replace(tzinfo=target)
                if parsed.tzinfo is None
                else parsed.astimezone(target)
            )
        return parsed.strftime("%H:%M")
    except (ValueError, ZoneInfoNotFoundError):
        return text


def _confidence(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        percent = value * 100 if 0 <= value <= 1 else value
        return f"{percent:g}%"
    return _scalar(value)


def _escape_table_cell(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _contains_source_list(blocks: list[dict[str, Any]]) -> bool:
    for block in blocks:
        if block.get("type") == "source_list" or _contains_source_list(_child_blocks(block)):
            return True
    return False


def _child_blocks(block: dict[str, Any]) -> list[dict[str, Any]]:
    return _objects(block.get("blocks") or block.get("children"))


def _deduplicate_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in sources:
        identity = _text(source.get("id") or source.get("url") or source.get("href")) or _title(
            source
        )
        if identity in seen:
            continue
        seen.add(identity)
        result.append(source)
    return result


def _objects(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _string_list(value: Any) -> list[str]:
    return [text for item in value if (text := _scalar(item))] if isinstance(value, list) else []


def _hero_badges(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    badges = []
    for item in value:
        if isinstance(item, str) and item.strip():
            badges.append(_escape_markdown_inline(item.strip()))
        elif isinstance(item, dict):
            label = _text(item.get("label"))
            tone = _text(item.get("tone"))
            if label:
                safe_label = _escape_markdown_inline(label)
                badges.append(f"{safe_label} ({tone})" if tone else safe_label)
    return badges


def _viewer_identity_text(metadata: Any) -> str:
    if not isinstance(metadata, dict):
        return ""
    identity = metadata.get("viewer_identity")
    if not isinstance(identity, dict):
        return ""
    label = _text(identity.get("label"))
    icon = identity.get("icon")
    icon_alt = _text(icon.get("alt")) if isinstance(icon, dict) else ""
    name = label or icon_alt
    return f"Viewer: {_escape_markdown_inline(name)}" if name else ""


def _title(value: dict[str, Any]) -> str:
    return next((_text(value.get(key)) for key in _TITLE_KEYS if _text(value.get(key))), "")


def _content(value: dict[str, Any]) -> str:
    return next((_text(value.get(key)) for key in _CONTENT_KEYS if _text(value.get(key))), "")


def _text(value: Any) -> str:
    return (
        str(value).strip()
        if isinstance(value, (str, int, float)) and not isinstance(value, bool)
        else ""
    )


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return _text(value)


def _humanize(value: str) -> str:
    return value.replace("_", " ").strip().capitalize()
