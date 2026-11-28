"""Allowlist sanitizer for small agent-written SVG images such as deliverable icons.

The sanitized document keeps static vector drawing only: no scripts, event handlers,
external or internal references, foreign content, styles or entity declarations.
Callers still serve the result as an image with a restrictive CSP; this sanitizer is
the second, content-level boundary.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # noqa: S405 - used only to build and serialize the copy.
from xml.parsers import expat  # noqa: S410 - DTD and entity declarations abort parsing.

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
_NS = f"{{{SVG_NAMESPACE}}}"

_ELEMENTS = frozenset(
    {
        "svg",
        "g",
        "defs",
        "title",
        "desc",
        "path",
        "rect",
        "circle",
        "ellipse",
        "line",
        "polyline",
        "polygon",
        "text",
        "tspan",
        "linearGradient",
        "radialGradient",
        "stop",
        "clipPath",
        "mask",
    }
)
_TEXT_ELEMENTS = frozenset({"title", "desc", "text", "tspan"})
_ATTRIBUTES = frozenset(
    {
        "id",
        "viewBox",
        "width",
        "height",
        "preserveAspectRatio",
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "cx",
        "cy",
        "r",
        "rx",
        "ry",
        "fx",
        "fy",
        "dx",
        "dy",
        "d",
        "points",
        "pathLength",
        "transform",
        "fill",
        "fill-opacity",
        "fill-rule",
        "stroke",
        "stroke-width",
        "stroke-opacity",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-miterlimit",
        "stroke-dasharray",
        "stroke-dashoffset",
        "opacity",
        "color",
        "clip-path",
        "clip-rule",
        "clipPathUnits",
        "mask",
        "maskUnits",
        "maskContentUnits",
        "offset",
        "stop-color",
        "stop-opacity",
        "gradientUnits",
        "gradientTransform",
        "spreadMethod",
        "font-family",
        "font-size",
        "font-weight",
        "font-style",
        "text-anchor",
        "dominant-baseline",
        "letter-spacing",
        "vector-effect",
        "paint-order",
        "shape-rendering",
        "role",
        "aria-label",
        "aria-hidden",
    }
)
# Only same-document fragment references, as used by gradients, clips and masks.
_URL_RE = re.compile(r"url\(\s*([^)]*)\)", re.IGNORECASE)
_FRAGMENT_RE = re.compile(r"#[A-Za-z_][A-Za-z0-9_.:-]{0,63}")
_UNSAFE_VALUE_RE = re.compile(r"javascript:|data:|expression\s*\(|[<>\\]", re.IGNORECASE)
_MAX_DEPTH = 32


class _Forbidden(Exception):
    """The document declares a DTD or entities, or nests too deeply."""


def _forbid(*_args: object) -> None:
    raise _Forbidden


def _forbid_external(
    _context: str, _base: str | None, _system_id: str | None, _public_id: str | None
) -> int:
    raise _Forbidden


def _safe_value(value: str) -> bool:
    if len(value) > 8192 or _UNSAFE_VALUE_RE.search(value):
        return False
    return all(_FRAGMENT_RE.fullmatch(match.strip()) for match in _URL_RE.findall(value))


def _local_name(tag: object) -> str | None:
    if not isinstance(tag, str) or not tag.startswith(_NS):
        return None
    return tag.removeprefix(_NS)


def _copy(source: ET.Element, parent: ET.Element | None) -> ET.Element:
    name = _local_name(source.tag)
    assert name is not None
    # The copy uses plain tag names; the root alone declares the SVG namespace.
    element = ET.Element(name) if parent is None else ET.SubElement(parent, name)
    for key, value in source.attrib.items():
        if key in _ATTRIBUTES and _safe_value(value):
            element.set(key, value)
    if name in _TEXT_ELEMENTS:
        element.text = source.text
    for child in source:
        if _local_name(child.tag) in _ELEMENTS:
            _copy(child, element)
            if name in _TEXT_ELEMENTS:
                element[-1].tail = child.tail
    return element


def _clark(name: str) -> str:
    uri, _, local = name.rpartition(" ")
    return f"{{{uri}}}{local}" if uri else local


def _parse(content: bytes) -> ET.Element:
    """Parse with expat directly so declarations are refused in every encoding (UTF-16 too)."""
    builder = ET.TreeBuilder()
    depth = 0

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal depth
        depth += 1
        if depth > _MAX_DEPTH:
            raise _Forbidden
        builder.start(_clark(name), {_clark(key): value for key, value in attributes.items()})

    def end(name: str) -> None:
        nonlocal depth
        depth -= 1
        builder.end(_clark(name))

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.ExternalEntityRefHandler = _forbid_external
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.Parse(content, True)
    root: ET.Element = builder.close()
    return root


def sanitize_svg(content: bytes) -> bytes | None:
    """Return a static allowlisted copy of an SVG document, or None if it is not one."""

    try:
        root = _parse(content)
        if _local_name(root.tag) != "svg":
            return None
        sanitized = _copy(root, None)
    except (expat.ExpatError, ValueError, LookupError, _Forbidden):
        # LookupError: an encoding declaration Python does not know.
        return None
    sanitized.set("xmlns", SVG_NAMESPACE)
    serialized: bytes = ET.tostring(sanitized, encoding="utf-8")
    return serialized
