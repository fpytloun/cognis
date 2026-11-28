"""Series colour assignment shared by Rich evaluation and the static renderer.

A document gives every series or donut category key one palette slot, or the
colour its author pinned. Browsers map a slot to the active theme's palette
(``ui/src/lib/rich-chart-colors.ts``); the static renderer maps it to a fixed
print palette generated the same way. Keys, hashing and probing mirror
``seriesKey`` and ``assignSeriesSlots`` there, so a key alone in a document gets
the slot the browser would give it in any chart.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from typing import Literal

ChartPaletteToken = Literal["default", "cool", "warm", "categorical"]
SeriesColor = int | str

# Payload key under which an evaluated copy carries the evaluation's colour map.
SERIES_COLORS_KEY = "__series_colors"

CHART_HUE_TOKENS: tuple[str, ...] = (
    "red",
    "orange",
    "amber",
    "yellow",
    "lime",
    "green",
    "teal",
    "cyan",
    "sky",
    "blue",
    "indigo",
    "violet",
    "purple",
    "pink",
    "rose",
    "slate",
    "black",
    "gray",
    "white",
)
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

_HUES = 12
_TIERS = 3
PALETTE_SLOTS = _HUES * _TIERS
# Coprime with PALETTE_SLOTS, so probing visits every slot.
_PROBE_STRIDE = 13

# Fixed renditions for static HTML and PDF, which have no live theme: mid tones
# that stay readable on the white print page and the dark standalone page.
STATIC_HUE_COLORS: dict[str, str] = {
    "red": "#dc2626",
    "orange": "#ea580c",
    "amber": "#d97706",
    "yellow": "#ca8a04",
    "lime": "#65a30d",
    "green": "#16a34a",
    "teal": "#0d9488",
    "cyan": "#0891b2",
    "sky": "#0284c7",
    "blue": "#2563eb",
    "indigo": "#4f46e5",
    "violet": "#7c3aed",
    "purple": "#9333ea",
    "pink": "#db2777",
    "rose": "#e11d48",
    "slate": "#64748b",
    "black": "#1f2937",
    "gray": "#6b7280",
    "white": "#d1d5db",
}
OTHER_SLICE_COLOR = "#94a3b8"
OTHER_SLICE_LABELS = frozenset(
    {"other", "others", "rest", "ostatní", "ostatné", "zbytek", "sonstige", "autres", "otros"}
)

# Reference reader surfaces for the contrast check of exact colours.
REFERENCE_SURFACES: dict[str, str] = {"light": "#f6f8fb", "dark": "#0e141e"}
MIN_SERIES_CONTRAST = 3.0


# OKLCH hue angle of each chromatic token (mirrors HUE_ANGLES in rich-chart-colors.ts).
HUE_ANGLES: dict[str, float] = {
    "red": 27,
    "orange": 50,
    "amber": 72,
    "yellow": 95,
    "lime": 128,
    "green": 150,
    "teal": 182,
    "cyan": 208,
    "sky": 233,
    "blue": 262,
    "indigo": 278,
    "violet": 293,
    "purple": 306,
    "pink": 350,
    "rose": 12,
}


def hue_token_for_angle(hue: float) -> str:
    """Chromatic hue token whose OKLCH hue angle is closest to ``hue`` degrees."""
    return min(
        HUE_ANGLES,
        key=lambda token: min(abs(hue - HUE_ANGLES[token]), 360 - abs(hue - HUE_ANGLES[token])),
    )


MIN_ACCENT_CHROMA = 0.05


def dominant_hue_token(pixels: Iterable[tuple[int, int, int]]) -> str | None:
    """Hue token carrying the most chroma among ``pixels``; None when all are near-neutral.

    Each pixel votes for its nearest token with its OKLCH chroma, so a small vivid
    mark beats a large grey background. Ties go to the token listed first.
    """
    weights: dict[str, float] = {}
    for r, g, b in pixels:
        lightness, chroma, hue = _oklch(_hex(r, g, b))
        if chroma < MIN_ACCENT_CHROMA or not 0.2 < lightness < 0.97:
            continue
        token = hue_token_for_angle(hue)
        weights[token] = weights.get(token, 0.0) + chroma
    if not weights:
        return None
    return max(HUE_ANGLES, key=lambda token: weights.get(token, 0.0))


def is_color_pin(value: object) -> bool:
    """A pin is a theme hue token or an exact ``#rrggbb`` colour."""
    return isinstance(value, str) and (
        value in CHART_HUE_TOKENS or HEX_COLOR_RE.fullmatch(value) is not None
    )


# Whitespace of both JavaScript's \s and Python's str.strip(), which trims chart
# labels here; the browser's seriesKey uses the same explicit set.
_WHITESPACE_RE = re.compile(
    "[\t\n\v\f\r \x1c-\x1f\x85\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+"
)


def series_key(name: str) -> str:
    """Stable key of a series or category name: case, spacing and diacritics do not matter."""
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(
        char for char in decomposed if not unicodedata.category(char).startswith("M")
    )
    return _WHITESPACE_RE.sub(" ", stripped.lower()).strip(" ")


def _hash_key(key: str) -> int:
    # FNV-1a over UTF-16 code units, like String.charCodeAt in the browser.
    encoded = key.encode("utf-16-le")
    value = 0x811C9DC5
    for index in range(0, len(encoded), 2):
        value ^= encoded[index] | (encoded[index + 1] << 8)
        value = (value * 0x01000193) & 0xFFFFFFFF
    return value


def _claim_order(key: str) -> tuple[int, bytes]:
    # Ties by UTF-16 code units (big-endian bytes compare the same), as the browser's `<` does.
    return _hash_key(key), key.encode("utf-16-be")


def assign_slots(keys: Iterable[str], taken: Iterable[int] = ()) -> dict[str, int]:
    """Give each distinct key a palette slot around ``taken``.

    Keys claim their hashed slot in hash order, so the result does not depend on
    the order keys were seen in; a taken slot moves the later claimant by probing.
    Past ``PALETTE_SLOTS`` keys every slot is taken and a key keeps its hashed one.
    """
    occupied = set(taken)
    slots: dict[str, int] = {}
    for key in sorted(set(keys), key=_claim_order):
        slot = _hash_key(key) % PALETTE_SLOTS
        for _ in range(PALETTE_SLOTS):
            if slot not in occupied:
                break
            slot = (slot + _PROBE_STRIDE) % PALETTE_SLOTS
        occupied.add(slot)
        slots[key] = slot
    return slots


def color_pins(value: object) -> dict[str, str]:
    """Valid pins of a ``chart_colors``/``series_colors`` mapping, by series key."""
    if not isinstance(value, Mapping):
        return {}
    return {
        series_key(name): pin
        for name, pin in value.items()
        if isinstance(name, str) and is_color_pin(pin)
    }


def assign_document_colors(
    pins: Mapping[str, str], literal: Iterable[str], produced: Iterable[str] = ()
) -> dict[str, SeriesColor]:
    """Pinned keys keep their pin, literal keys share the palette around each other.

    Each key that only evaluation produced is assigned on its own around the
    literal slots, so its slot does not depend on which page or params produced
    which other keys. Two such keys can share a slot; a chart showing both moves
    the later one (``static_chart_colors``, ``resolveSeriesColors`` in the UI).
    """
    result: dict[str, SeriesColor] = dict(pins)
    slots = assign_slots(key for key in literal if key not in result)
    result.update(slots)
    taken = set(slots.values())
    for key in produced:
        if key not in result:
            result[key] = assign_slots([key], taken)[key]
    return result


def _hex(r: float, g: float, b: float) -> str:
    return "#" + "".join(f"{round(min(255.0, max(0.0, channel))):02x}" for channel in (r, g, b))


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _to_linear(channel: float) -> float:
    value = channel / 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _from_linear(value: float) -> float:
    clamped = min(1.0, max(0.0, value))
    return 255 * (12.92 * clamped if clamped <= 0.0031308 else 1.055 * clamped ** (1 / 2.4) - 0.055)


def _oklch(color: str) -> tuple[float, float, float]:
    lr, lg, lb = (_to_linear(channel) for channel in _rgb(color))
    lms = (
        math.cbrt(0.4122214708 * lr + 0.5363325363 * lg + 0.0514459929 * lb),
        math.cbrt(0.2119034982 * lr + 0.6806995451 * lg + 0.1073969566 * lb),
        math.cbrt(0.0883024619 * lr + 0.2817188376 * lg + 0.6299787005 * lb),
    )
    lightness = 0.2104542553 * lms[0] + 0.793617785 * lms[1] - 0.0040720468 * lms[2]
    a = 1.9779984951 * lms[0] - 2.428592205 * lms[1] + 0.4505937099 * lms[2]
    b = 0.0259040371 * lms[0] + 0.7827717662 * lms[1] - 0.808675766 * lms[2]
    return lightness, math.hypot(a, b), (math.degrees(math.atan2(b, a)) + 360) % 360


def _oklch_hex(lightness: float, chroma: float, hue: float) -> str:
    def linear(c: float) -> tuple[float, float, float]:
        a = c * math.cos(math.radians(hue))
        b = c * math.sin(math.radians(hue))
        l_ = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
        m_ = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
        s_ = (lightness - 0.0894841775 * a - 1.291485548 * b) ** 3
        return (
            4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
            -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
            -0.0041960863 * l_ - 0.7034186147 * m_ + 1.707614701 * s_,
        )

    values = linear(chroma)
    for _ in range(24):
        if all(-0.001 <= value <= 1.001 for value in values):
            break
        chroma *= 0.92
        values = linear(chroma)
    return _hex(*(_from_linear(value) for value in values))


# The browser derives palettes from the live theme; static output takes the hues
# of the reader theme's accent, danger and warning (``DEFAULT_PALETTE_BASIS``), at
# lightness tiers that read on both the print page and the dark standalone page.
_STATIC_ACCENT = "#38bdf8"
_STATIC_DANGER = "#fb7185"
_STATIC_WARNING = "#fbbf24"
_STATIC_LIGHTNESS = (0.58, 0.5, 0.66)


def _hue_ramp(token: ChartPaletteToken) -> list[float]:
    accent = _oklch(_STATIC_ACCENT)[2]
    if token == "cool":
        return [accent - 60 + index * 12 for index in range(_HUES)]
    if token == "warm":
        danger = _oklch(_STATIC_DANGER)[2]
        delta = ((_oklch(_STATIC_WARNING)[2] - danger + 540) % 360) - 180
        return [danger - 20 + (delta + 45) * index / (_HUES - 1) for index in range(_HUES)]
    return [accent + index * (360 / _HUES) for index in range(_HUES)]


_STATIC_PALETTES: dict[str, tuple[str, ...]] = {}


def static_palette(token: ChartPaletteToken) -> tuple[str, ...]:
    """All slot colours of a palette token for static output."""
    if token not in _STATIC_PALETTES:
        accent_chroma = min(0.17, max(0.1, _oklch(_STATIC_ACCENT)[1]))
        hues = _hue_ramp(token)
        _STATIC_PALETTES[token] = tuple(
            _oklch_hex(
                _STATIC_LIGHTNESS[slot // _HUES],
                accent_chroma - (slot // _HUES) * 0.015,
                hues[slot % _HUES],
            )
            for slot in range(PALETTE_SLOTS)
        )
    return _STATIC_PALETTES[token]


def static_chart_colors(
    names: Sequence[str],
    palette_token: ChartPaletteToken,
    document: Mapping[str, SeriesColor],
    block_pins: Mapping[str, str],
    *,
    donut: bool = False,
) -> tuple[str, ...]:
    """One static colour per series (or donut category) name of one chart.

    Block pins override the document map; names the map does not know take
    slots around the ones this chart already uses.
    """
    keys = [series_key(name) for name in names]
    known = {
        key: value
        for key, value in {**document, **block_pins}.items()
        # Colours are written into SVG attributes: only slots and valid pins pass.
        if (isinstance(value, int) and not isinstance(value, bool)) or is_color_pin(value)
    }
    values: dict[str, SeriesColor] = {}
    used: set[int] = set()
    # When two keys of this chart share a slot, the first in hash order keeps it
    # and the other is assigned anew below, whatever order the series come in.
    for key in sorted(set(keys), key=_claim_order):
        value = known.get(key)
        if value is None or value in used:
            continue
        values[key] = value
        if isinstance(value, int):
            used.add(value)
    values.update(assign_slots((key for key in keys if key not in values), used))
    palette = static_palette(palette_token)
    colors = [
        palette[value % PALETTE_SLOTS]
        if isinstance(value, int)
        else STATIC_HUE_COLORS.get(value, value)
        for value in (values[key] for key in keys)
    ]
    if (
        donut
        and len(names) > 1
        and names[-1].strip().lower() in OTHER_SLICE_LABELS
        and keys[-1] not in block_pins
        and not isinstance(document.get(keys[-1]), str)
    ):
        colors[-1] = OTHER_SLICE_COLOR
    return tuple(colors)


def contrast_ratio(color: str, background: str) -> float:
    """WCAG contrast ratio of two ``#rrggbb`` colours."""

    def luminance(value: str) -> float:
        r, g, b = (_to_linear(channel) for channel in _rgb(value))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    high, low = sorted((luminance(color), luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def low_contrast_modes(color: str) -> list[str]:
    """Reader modes ("light", "dark") on whose surface an exact colour is hard to see."""
    return [
        mode
        for mode, surface in REFERENCE_SURFACES.items()
        if contrast_ratio(color, surface) < MIN_SERIES_CONTRAST
    ]
