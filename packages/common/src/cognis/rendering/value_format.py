"""Unit-aware value formatting shared by Rich deliverable renderers.

Unit identifiers and custom-unit notation follow Grafana's conventions so
authors can reuse IDs they already know. The implementation is Cognis' own;
the browser renderer (``ui/src/lib/rich-value-format.ts``) implements the same
rules on top of ``Intl.NumberFormat`` and both sides are pinned by the shared
golden cases in ``tests/fixtures/rich_value_format_golden.json``.

Python reads locale symbols and patterns from Babel (CLDR), the browser from
ICU. Both use CLDR, so outputs match for the golden locales; rare CLDR version
differences between a browser and Babel remain possible.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Context, Decimal
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from babel import Locale, UnknownLocaleError
from babel.dates import format_datetime, format_timedelta
from babel.numbers import get_currency_precision, get_currency_symbol, list_currencies

DEFAULT_LOCALE = "en-US"
NBSP = "\u00a0"

UnitSpec = tuple[Any, ...]

# Grafana unit IDs grouped by Grafana's category names. The second element is
# Cognis' own formatting recipe for that unit:
#   ("none",)                      plain locale number
#   ("fixed", text)                number + text
#   ("si", unit, offset)           1000-based scaling with SI prefixes
#   ("bin", unit, offset)          1024-based scaling with IEC prefixes
#   ("count", text)                number (compact on axes) + text
#   ("currency", ISO code)         locale currency formatting
#   ("symbol", text, position)     currency-like symbol before/after the number
#   ("time", seconds_per_unit)     duration scaled to the best time unit
#   ("duration", seconds_per_unit) multi-part duration such as ``1h 30m``
#   ("date", pattern, today_pattern) epoch milliseconds as a date/time pattern
UNIT_CATEGORIES: tuple[tuple[str, tuple[tuple[str, UnitSpec], ...]], ...] = (
    (
        "Misc",
        (
            ("none", ("none",)),
            ("string", ("string",)),
            ("short", ("short",)),
            ("sishort", ("si", "", 0)),
            ("percent", ("percent",)),
            ("percentunit", ("percentunit",)),
            ("humidity", ("fixed", "%H")),
            ("dB", ("fixed", "dB")),
            ("candela", ("si", "cd", 0)),
            ("hex0x", ("hex0x",)),
            ("hex", ("hex",)),
            ("sci", ("sci",)),
            ("locale", ("none",)),
            ("ordinal", ("ordinal",)),
            ("pixel", ("fixed", "px")),
        ),
    ),
    (
        "Acceleration",
        (
            ("accMS2", ("fixed", "m/sec²")),
            ("accFS2", ("fixed", "f/sec²")),
            ("accG", ("fixed", "g")),
        ),
    ),
    (
        "Angle",
        (
            ("degree", ("fixed", "°")),
            ("radian", ("fixed", "rad")),
            ("grad", ("fixed", "grad")),
            ("arcmin", ("fixed", "arcmin")),
            ("arcsec", ("fixed", "arcsec")),
        ),
    ),
    (
        "Area",
        (
            ("areaM2", ("fixed", "m²")),
            ("areaF2", ("fixed", "ft²")),
            ("areaMI2", ("fixed", "mi²")),
            ("acres", ("fixed", "ac")),
            ("hectares", ("fixed", "ha")),
        ),
    ),
    (
        "Computation",
        (
            ("flops", ("si", "FLOPS", 0)),
            ("mflops", ("si", "FLOPS", 2)),
            ("gflops", ("si", "FLOPS", 3)),
            ("tflops", ("si", "FLOPS", 4)),
            ("pflops", ("si", "FLOPS", 5)),
            ("eflops", ("si", "FLOPS", 6)),
            ("zflops", ("si", "FLOPS", 7)),
            ("yflops", ("si", "FLOPS", 8)),
        ),
    ),
    (
        "Concentration",
        (
            ("ppm", ("fixed", "ppm")),
            ("conppb", ("fixed", "ppb")),
            ("conngm3", ("fixed", "ng/m³")),
            ("conngNm3", ("fixed", "ng/Nm³")),
            ("conμgm3", ("fixed", "μg/m³")),
            ("conμgNm3", ("fixed", "μg/Nm³")),
            ("conmgm3", ("fixed", "mg/m³")),
            ("conmgNm3", ("fixed", "mg/Nm³")),
            ("congm3", ("fixed", "g/m³")),
            ("congNm3", ("fixed", "g/Nm³")),
            ("conmgdL", ("fixed", "mg/dL")),
            ("conmmolL", ("fixed", "mmol/L")),
        ),
    ),
    (
        "Currency",
        (
            ("currencyUSD", ("currency", "USD")),
            ("currencyGBP", ("currency", "GBP")),
            ("currencyEUR", ("currency", "EUR")),
            ("currencyJPY", ("currency", "JPY")),
            ("currencyRUB", ("currency", "RUB")),
            ("currencyUAH", ("currency", "UAH")),
            ("currencyBRL", ("currency", "BRL")),
            ("currencyDKK", ("currency", "DKK")),
            ("currencyISK", ("currency", "ISK")),
            ("currencyNOK", ("currency", "NOK")),
            ("currencySEK", ("currency", "SEK")),
            ("currencyCZK", ("currency", "CZK")),
            ("currencyCHF", ("currency", "CHF")),
            ("currencyPLN", ("currency", "PLN")),
            ("currencyBTC", ("symbol", "฿", "prefix")),
            ("currencymBTC", ("symbol", "mBTC", "suffix")),
            ("currencyμBTC", ("symbol", "μBTC", "suffix")),
            ("currencyZAR", ("currency", "ZAR")),
            ("currencyINR", ("currency", "INR")),
            ("currencyKRW", ("currency", "KRW")),
            ("currencyIDR", ("currency", "IDR")),
            ("currencyPHP", ("currency", "PHP")),
            ("currencyVND", ("currency", "VND")),
            ("currencyTRY", ("currency", "TRY")),
            ("currencyMYR", ("currency", "MYR")),
            ("currencyXPF", ("currency", "XPF")),
            ("currencyBGN", ("currency", "BGN")),
            ("currencyPYG", ("currency", "PYG")),
            ("currencyUYU", ("currency", "UYU")),
            ("currencyILS", ("currency", "ILS")),
        ),
    ),
    (
        "Data",
        (
            ("bytes", ("bin", "B", 0)),
            ("decbytes", ("si", "B", 0)),
            ("bits", ("bin", "b", 0)),
            ("decbits", ("si", "b", 0)),
            ("kbytes", ("bin", "B", 1)),
            ("deckbytes", ("si", "B", 1)),
            ("mbytes", ("bin", "B", 2)),
            ("decmbytes", ("si", "B", 2)),
            ("gbytes", ("bin", "B", 3)),
            ("decgbytes", ("si", "B", 3)),
            ("tbytes", ("bin", "B", 4)),
            ("dectbytes", ("si", "B", 4)),
            ("pbytes", ("bin", "B", 5)),
            ("decpbytes", ("si", "B", 5)),
        ),
    ),
    (
        "Data rate",
        (
            ("pps", ("si", "p/s", 0)),
            ("binBps", ("bin", "B/s", 0)),
            ("Bps", ("si", "B/s", 0)),
            ("binbps", ("bin", "b/s", 0)),
            ("bps", ("si", "b/s", 0)),
            ("KiBs", ("bin", "B/s", 1)),
            ("Kibits", ("bin", "b/s", 1)),
            ("KBs", ("si", "B/s", 1)),
            ("Kbits", ("si", "b/s", 1)),
            ("MiBs", ("bin", "B/s", 2)),
            ("Mibits", ("bin", "b/s", 2)),
            ("MBs", ("si", "B/s", 2)),
            ("Mbits", ("si", "b/s", 2)),
            ("GiBs", ("bin", "B/s", 3)),
            ("Gibits", ("bin", "b/s", 3)),
            ("GBs", ("si", "B/s", 3)),
            ("Gbits", ("si", "b/s", 3)),
            ("TiBs", ("bin", "B/s", 4)),
            ("Tibits", ("bin", "b/s", 4)),
            ("TBs", ("si", "B/s", 4)),
            ("Tbits", ("si", "b/s", 4)),
            ("PiBs", ("bin", "B/s", 5)),
            ("Pibits", ("bin", "b/s", 5)),
            ("PBs", ("si", "B/s", 5)),
            ("Pbits", ("si", "b/s", 5)),
        ),
    ),
    (
        "Date & time",
        (
            ("dateTimeAsIso", ("date", "YYYY-MM-DD HH:mm:ss", None)),
            ("dateTimeAsIsoNoDateIfToday", ("date", "YYYY-MM-DD HH:mm:ss", "HH:mm:ss")),
            ("dateTimeAsUS", ("date", "MM/DD/YYYY h:mm:ss a", None)),
            ("dateTimeAsUSNoDateIfToday", ("date", "MM/DD/YYYY h:mm:ss a", "h:mm:ss a")),
            ("dateTimeAsLocal", ("datelocal", False)),
            ("dateTimeAsLocalNoDateIfToday", ("datelocal", True)),
            ("dateTimeAsSystem", ("date", "YYYY-MM-DD HH:mm:ss", None)),
            ("dateTimeFromNow", ("fromnow",)),
        ),
    ),
    (
        "Energy",
        (
            ("watt", ("si", "W", 0)),
            ("kwatt", ("si", "W", 1)),
            ("megwatt", ("si", "W", 2)),
            ("gwatt", ("si", "W", 3)),
            ("mwatt", ("si", "W", -1)),
            ("Wm2", ("si", "W/m²", 0)),
            ("voltamp", ("si", "VA", 0)),
            ("kvoltamp", ("si", "VA", 1)),
            ("voltampreact", ("si", "VAr", 0)),
            ("kvoltampreact", ("si", "VAr", 1)),
            ("watth", ("si", "Wh", 0)),
            ("watthperkg", ("si", "Wh/kg", 0)),
            ("kwatth", ("si", "Wh", 1)),
            ("kwattm", ("si", "W-Min", 1)),
            ("mwatth", ("si", "Wh", 2)),
            ("amph", ("si", "Ah", 0)),
            ("kamph", ("si", "Ah", 1)),
            ("mamph", ("si", "Ah", -1)),
            ("joule", ("si", "J", 0)),
            ("ev", ("si", "eV", 0)),
            ("amp", ("si", "A", 0)),
            ("kamp", ("si", "A", 1)),
            ("mamp", ("si", "A", -1)),
            ("volt", ("si", "V", 0)),
            ("kvolt", ("si", "V", 1)),
            ("mvolt", ("si", "V", -1)),
            ("dBm", ("fixed", "dBm")),
            ("mohm", ("si", "Ω", -1)),
            ("ohm", ("si", "Ω", 0)),
            ("kohm", ("si", "Ω", 1)),
            ("Mohm", ("si", "Ω", 2)),
            ("farad", ("si", "F", 0)),
            ("µfarad", ("si", "F", -2)),
            ("nfarad", ("si", "F", -3)),
            ("pfarad", ("si", "F", -4)),
            ("ffarad", ("si", "F", -5)),
            ("henry", ("si", "H", 0)),
            ("mhenry", ("si", "H", -1)),
            ("µhenry", ("si", "H", -2)),
            ("lumens", ("si", "Lm", 0)),
        ),
    ),
    (
        "Flow",
        (
            ("flowgpm", ("fixed", "gpm")),
            ("flowcms", ("fixed", "cms")),
            ("flowcfs", ("fixed", "cfs")),
            ("flowcfm", ("fixed", "cfm")),
            ("litreh", ("fixed", "L/h")),
            ("flowlpm", ("fixed", "L/min")),
            ("flowmlpm", ("fixed", "mL/min")),
            ("lux", ("fixed", "lux")),
        ),
    ),
    (
        "Force",
        (
            ("forceNm", ("si", "Nm", 0)),
            ("forcekNm", ("si", "Nm", 1)),
            ("forceN", ("si", "N", 0)),
            ("forcekN", ("si", "N", 1)),
        ),
    ),
    (
        "Hash rate",
        (
            ("Hs", ("si", "H/s", 0)),
            ("KHs", ("si", "H/s", 1)),
            ("MHs", ("si", "H/s", 2)),
            ("GHs", ("si", "H/s", 3)),
            ("THs", ("si", "H/s", 4)),
            ("PHs", ("si", "H/s", 5)),
            ("EHs", ("si", "H/s", 6)),
        ),
    ),
    (
        "Mass",
        (
            ("massmg", ("si", "g", -1)),
            ("massg", ("si", "g", 0)),
            ("masslb", ("fixed", "lb")),
            ("masskg", ("si", "g", 1)),
            ("masst", ("fixed", "t")),
        ),
    ),
    (
        "Length",
        (
            ("lengthmm", ("si", "m", -1)),
            ("lengthcm", ("fixed", "cm")),
            ("lengthin", ("fixed", "in")),
            ("lengthft", ("fixed", "ft")),
            ("lengthm", ("si", "m", 0)),
            ("lengthkm", ("si", "m", 1)),
            ("lengthmi", ("fixed", "mi")),
        ),
    ),
    (
        "Pressure",
        (
            ("pressurembar", ("si", "bar", -1)),
            ("pressurebar", ("si", "bar", 0)),
            ("pressurekbar", ("si", "bar", 1)),
            ("pressurepa", ("si", "Pa", 0)),
            ("pressurehpa", ("fixed", "hPa")),
            ("pressurekpa", ("fixed", "kPa")),
            ("pressurehg", ("fixed", '"Hg')),
            ("pressurepsi", ("ladder", 1000, ("psi", "ksi", "Mpsi"))),
        ),
    ),
    (
        "Radiation",
        (
            ("radbq", ("si", "Bq", 0)),
            ("radci", ("si", "Ci", 0)),
            ("radgy", ("si", "Gy", 0)),
            ("radrad", ("si", "rad", 0)),
            ("radsv", ("si", "Sv", 0)),
            ("radmsv", ("si", "Sv", -1)),
            ("radusv", ("si", "Sv", -2)),
            ("radrem", ("si", "rem", 0)),
            ("radexpckg", ("si", "C/kg", 0)),
            ("radr", ("si", "R", 0)),
            ("radsvh", ("si", "Sv/h", 0)),
            ("radmsvh", ("si", "Sv/h", -1)),
            ("radusvh", ("si", "Sv/h", -2)),
        ),
    ),
    (
        "Rotational Speed",
        (
            ("rotrpm", ("fixed", "rpm")),
            ("rothz", ("si", "Hz", 0)),
            ("rotkhz", ("si", "Hz", 1)),
            ("rotmhz", ("si", "Hz", 2)),
            ("rotghz", ("si", "Hz", 3)),
            ("rotrads", ("fixed", "rad/s")),
            ("rotdegs", ("fixed", "°/s")),
        ),
    ),
    (
        "Temperature",
        (
            ("celsius", ("fixed", "°C")),
            ("fahrenheit", ("fixed", "°F")),
            ("kelvin", ("fixed", "K")),
        ),
    ),
    (
        "Time",
        (
            ("hertz", ("si", "Hz", 0)),
            ("ns", ("time", 1e-09)),
            ("µs", ("time", 1e-06)),
            ("ms", ("time", 0.001)),
            ("s", ("time", 1)),
            ("m", ("time", 60)),
            ("h", ("time", 3600)),
            ("d", ("time", 86400)),
            ("dtdurationms", ("duration", 0.001)),
            ("dtdurations", ("duration", 1)),
            ("dthms", ("hms",)),
            ("dtdhms", ("dhms",)),
            ("timeticks", ("time", 0.01)),
        ),
    ),
    (
        "Throughput",
        (
            ("cps", ("count", "c/s")),
            ("ops", ("count", "ops/s")),
            ("reqps", ("count", "req/s")),
            ("rps", ("count", "rd/s")),
            ("wps", ("count", "wr/s")),
            ("iops", ("count", "io/s")),
            ("eps", ("count", "evt/s")),
            ("mps", ("count", "msg/s")),
            ("recps", ("count", "rec/s")),
            ("rowsps", ("count", "rows/s")),
            ("cpm", ("count", "c/m")),
            ("opm", ("count", "ops/m")),
            ("reqpm", ("count", "req/m")),
            ("rpm", ("count", "rd/m")),
            ("wpm", ("count", "wr/m")),
            ("epm", ("count", "evts/m")),
            ("mpm", ("count", "msgs/m")),
            ("recpm", ("count", "rec/m")),
            ("rowspm", ("count", "rows/m")),
        ),
    ),
    (
        "Velocity",
        (
            ("velocityms", ("fixed", "m/s")),
            ("velocitykmh", ("fixed", "km/h")),
            ("velocitymph", ("fixed", "mph")),
            ("velocityknot", ("fixed", "kn")),
        ),
    ),
    (
        "Volume",
        (
            ("mlitre", ("si", "L", -1)),
            ("litre", ("si", "L", 0)),
            ("m3", ("fixed", "m³")),
            ("Nm3", ("fixed", "Nm³")),
            ("dm3", ("fixed", "dm³")),
            ("gallons", ("fixed", "gal")),
        ),
    ),
    (
        "Boolean",
        (
            ("bool", ("bool", "True", "False")),
            ("bool_yes_no", ("bool", "Yes", "No")),
            ("bool_on_off", ("bool", "On", "Off")),
        ),
    ),
)

UNIT_CATALOG: dict[str, UnitSpec] = {
    unit_id: spec for _category, units in UNIT_CATEGORIES for unit_id, spec in units
}
CUSTOM_UNIT_PREFIXES: tuple[str, ...] = (
    "prefix",
    "suffix",
    "si",
    "count",
    "currency",
    "time",
    "bool",
)

_SI_PREFIXES = ("f", "p", "n", "µ", "m", "", "k", "M", "G", "T", "P", "E", "Z", "Y")
_SI_BASE = _SI_PREFIXES.index("")
_BIN_PREFIXES = ("", "Ki", "Mi", "Gi", "Ti", "Pi", "Ei", "Zi", "Yi")
_TIME_STEPS: tuple[tuple[float, str], ...] = (
    (1e-9, "ns"),
    (1e-6, "µs"),
    (1e-3, "ms"),
    (1.0, "s"),
    (60.0, "min"),
    (3600.0, "h"),
    (86400.0, "d"),
    (604800.0, "w"),
    (31536000.0, "y"),
)
_DURATION_PARTS: tuple[tuple[float, str], ...] = (
    (31536000.0, "y"),
    (86400.0, "d"),
    (3600.0, "h"),
    (60.0, "m"),
    (1.0, "s"),
    (0.001, "ms"),
)
_CURRENCY_CODE_RE = re.compile(r"^[A-Z]{3}$")
_CATALOG_CURRENCY_RE = re.compile(r"^currency([A-Z]{3})$")
_TIME_TOKEN_RE = re.compile(r"\[[^\]]*\]|YYYY|YY|MMMM|MMM|MM|M|DD|D|HH|H|hh|h|mm|m|ss|s|SSS|A|a|Z")
_MAX_DECIMALS = 10


@dataclass(frozen=True, slots=True)
class NumberFormat:
    """Locale and optional grouping-separator override for numeric output."""

    locale: str = DEFAULT_LOCALE
    grouping: str | None = None


# Accessible names of status tones by document language; English for any other language.
# Mirrored by ``TONE_LABELS`` in ``ui/src/lib/rich-value-format.ts``.
TONE_LABELS: dict[str, dict[str, str]] = {
    "en": {"positive": "OK", "warning": "Warning", "critical": "Critical", "info": "Information"},
    "cs": {
        "positive": "V pořádku",
        "warning": "Upozornění",
        "critical": "Kritické",
        "info": "Informace",
    },
}
TONE_ALIASES = {"success": "positive", "danger": "critical"}


def tone_label(tone: str, locale: str) -> tuple[str, str] | None:
    """Return ``(language, name)`` of a status tone for ``locale``, or ``None`` for no tone.

    The language is the one the name is written in, for its ``lang`` attribute.
    """

    tone = TONE_ALIASES.get(tone, tone)
    language = locale.split("-")[0].lower()
    if language not in TONE_LABELS:
        language = "en"
    label = TONE_LABELS[language].get(tone)
    return (language, label) if label else None


def resolve_number_format(*layers: Any) -> NumberFormat:
    """Merge ``number_format`` objects; later layers override earlier ones."""

    locale = DEFAULT_LOCALE
    grouping: str | None = None
    for layer in layers:
        if not isinstance(layer, Mapping):
            continue
        if isinstance(layer.get("locale"), str) and layer["locale"].strip():
            locale = layer["locale"].strip()
        if isinstance(layer.get("grouping"), str):
            grouping = layer["grouping"]
    return NumberFormat(locale=locale, grouping=grouping)


def unit_error(unit: Any) -> str | None:
    """Return a validation message for ``unit``, or ``None`` when it is valid."""

    if not isinstance(unit, str) or not unit.strip():
        return "unit must be a non-empty string"
    try:
        parse_unit(unit)
    except ValueError as exc:
        return str(exc)
    return None


def number_format_error(value: Any) -> str | None:
    """Return a validation message for a ``number_format`` object, or ``None``."""

    if not isinstance(value, Mapping):
        return "number_format must be an object"
    unknown = set(value) - {"locale", "grouping"}
    if unknown:
        return f"number_format has unknown fields: {', '.join(sorted(unknown))}"
    locale = value.get("locale")
    decimal_symbol = None
    if locale is not None:
        if not isinstance(locale, str) or not locale.strip():
            return "number_format.locale must be a BCP 47 locale tag such as 'cs-CZ'"
        try:
            decimal_symbol = _locale_data(locale.strip()).decimal
        except ValueError as exc:
            return str(exc)
    grouping = value.get("grouping")
    if grouping is not None:
        if (
            not isinstance(grouping, str)
            or len(grouping) > 3
            or any(ch.isdigit() for ch in grouping)
        ):
            return (
                "number_format.grouping must be a separator of at most 3 non-digit "
                "characters such as '.', ',', ' ' or '' for no grouping"
            )
        if decimal_symbol is not None and grouping and grouping == decimal_symbol:
            return (
                f"number_format.grouping {grouping!r} equals the decimal separator of "
                f"locale {locale!r}"
            )
    return None


def parse_unit(unit: str) -> UnitSpec:
    """Resolve a Grafana-style unit ID or custom-unit notation to a recipe."""

    text = unit.strip()
    spec = UNIT_CATALOG.get(text)
    if spec is not None:
        return spec
    catalog_currency = _CATALOG_CURRENCY_RE.match(text)
    if catalog_currency and catalog_currency.group(1) in _known_currencies():
        return ("currency", catalog_currency.group(1))
    key, separator, rest = text.partition(":")
    if not separator:
        raise ValueError(
            f"unknown unit {unit!r}; use a Grafana unit ID such as 'currencyCZK', "
            "'percent', 'bytes' or 'ms', or custom notation such as 'suffix:Kč'"
        )
    if key not in CUSTOM_UNIT_PREFIXES:
        raise ValueError(
            f"unknown custom unit prefix {key!r}; supported: "
            + ", ".join(f"{prefix}:" for prefix in CUSTOM_UNIT_PREFIXES)
        )
    sub = rest.strip()
    if not sub:
        raise ValueError(f"custom unit {unit!r} needs text after '{key}:'")
    if key == "prefix":
        return ("prefix", sub)
    if key == "suffix":
        return ("fixed", sub)
    if key == "count":
        return ("count", sub)
    if key == "time":
        return ("date", sub, None)
    if key == "bool":
        true_text, slash, false_text = sub.partition("/")
        return ("bool", true_text, false_text if slash else "")
    if key == "si":
        offset = 0
        if len(sub) > 1 and sub[0] in _SI_PREFIXES and sub[0]:
            offset = _SI_PREFIXES.index(sub[0]) - _SI_BASE
            sub = sub[1:]
        return ("si", sub, offset)
    # currency:<code|symbol> and currency:financial:<symbol>[:suffix]
    parts = sub.split(":")
    if parts[0] == "financial":
        if len(parts) < 2 or not parts[1]:
            raise ValueError(f"custom unit {unit!r} needs a symbol after 'currency:financial:'")
        position = "suffix" if len(parts) > 2 and parts[2] == "suffix" else "prefix"
        return ("symbol", parts[1], position, "financial")
    if _CURRENCY_CODE_RE.match(sub) and sub in _known_currencies():
        return ("currency", sub)
    return ("symbol", sub, "prefix")


def legacy_axis_unit(unit: str | None) -> UnitSpec | None:
    """Interpret chart ``y_axis.unit``: a unit when it parses, else a suffix label."""

    if unit is None or not unit.strip():
        return None
    try:
        return parse_unit(unit)
    except ValueError:
        return ("fixed", unit.strip())


def format_value(
    value: Any,
    unit: str | UnitSpec | None = None,
    *,
    decimals: int | None = None,
    number_format: NumberFormat | None = None,
    compact: bool = False,
    time_zone: str = "UTC",
    now: datetime | None = None,
) -> str:
    """Format ``value`` with ``unit``.

    ``compact`` selects the axis form: unscaled kinds (plain numbers, currency,
    fixed suffixes, counts) use the locale's compact notation, such as
    ``9,3 mil. Kč``. The full form never abbreviates those kinds. Units that
    scale by definition (SI, binary, time) scale in both forms. Non-numeric
    values are returned as text unchanged.
    """

    spec = parse_unit(unit) if isinstance(unit, str) else unit or ("none",)
    fmt = number_format or NumberFormat()
    if not isinstance(value, (bool, int, float)):
        return "" if value is None else str(value)
    number = float(value)
    if not math.isfinite(number):
        return str(value)
    if decimals is not None:
        decimals = max(0, min(_MAX_DECIMALS, int(decimals)))
    data = _locale_data(fmt.locale)
    return _format_spec(number, spec, decimals, data, fmt, compact, time_zone, now)


def aggregate_numbers(values: list[Any], aggregate: str) -> float | None:
    """Aggregate the numeric values (sum, avg, min, max, count); text is skipped.

    ``count`` counts numeric cells. Returns ``None`` when no numeric cell exists.
    Mirrored by ``aggregateNumbers`` in ``ui/src/lib/rich-value-format.ts``.
    """

    numbers = [
        float(value)
        for value in values
        if isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    ]
    if aggregate == "count":
        return float(len(numbers))
    if not numbers:
        return None
    total = _compensated_sum(numbers)
    if aggregate == "sum":
        return total
    if aggregate == "avg":
        # An overflowing sum can still have a finite mean: scale before adding.
        if math.isfinite(total):
            return total / len(numbers)
        return _compensated_sum([number / len(numbers) for number in numbers])
    if aggregate == "min":
        return min(numbers)
    if aggregate == "max":
        return max(numbers)
    raise ValueError(f"unsupported aggregate {aggregate!r}")


def _compensated_sum(numbers: list[float]) -> float:
    """Neumaier summation: keeps the low-order bits plain addition drops
    (``1e16 + 1 - 1e16`` is 1). The same steps as ``compensatedSum`` in
    rich-value-format.ts, so both renderers print the same total."""

    total = 0.0
    compensation = 0.0
    for number in numbers:
        step = total + number
        if abs(total) >= abs(number):
            compensation += (total - step) + number
        else:
            compensation += (number - step) + total
        total = step
    # On overflow the compensation is the opposite infinity; the plain total is the answer.
    return total + compensation if math.isfinite(total) else total


FOOTER_LABELS = {"sum": "Sum", "avg": "Average", "min": "Min", "max": "Max", "count": "Count"}


def _column_unit(column: Mapping[str, Any]) -> UnitSpec | None:
    unit = column.get("unit")
    return legacy_axis_unit(unit) if isinstance(unit, str) else None


def _column_decimals(column: Mapping[str, Any]) -> int | None:
    value = column.get("decimals")
    return value if type(value) is int and 0 <= value <= _MAX_DECIMALS else None


def format_column_value(
    value: Any, column: Mapping[str, Any], number_format: NumberFormat
) -> str | None:
    """Format a numeric table cell for a column with ``unit``/``decimals``.

    Returns ``None`` when the column declares neither or the cell is not a number.
    """

    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not is_number or ("unit" not in column and "decimals" not in column):
        return None
    return format_value(
        value, _column_unit(column), decimals=_column_decimals(column), number_format=number_format
    )


def metric_unit_spec(block: Mapping[str, Any]) -> UnitSpec | None:
    """The metric's ``unit`` when it is a unit ID or custom notation, else ``None``.

    ``metric.unit`` predates unit IDs, so any other unit text stays a separate
    label next to the value. Mirrors ``MetricBlock.svelte``.
    """

    unit = block.get("unit")
    return parse_unit(unit) if isinstance(unit, str) and unit_error(unit) is None else None


def format_metric_value(block: Mapping[str, Any], number_format: NumberFormat) -> str | None:
    """Format a numeric metric value with a known ``unit`` ID or ``decimals``;
    ``None`` leaves the raw value as is."""

    value = block.get("value")
    spec = metric_unit_spec(block)
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not is_number or (spec is None and "decimals" not in block):
        return None
    return format_value(value, spec, decimals=_column_decimals(block), number_format=number_format)


DELTA_UNITS = ("percent", "value")
DELTA_POLARITIES = ("higher_is_better", "lower_is_better", "neutral")
DELTA_ARROWS = {"up": "▲", "down": "▼", "flat": "●"}


@dataclass(frozen=True, slots=True)
class MetricDelta:
    """A typed metric delta: Grafana Stat's change indicator."""

    direction: str
    """``up``, ``down`` or ``flat``."""
    arrow: str
    text: str
    """Signed amount, for example ``+12,5 %`` or ``−2.450 km``."""
    tone: str
    """``positive``, ``critical`` or ``neutral``: the colour the direction earns."""


def metric_delta(block: Mapping[str, Any], number_format: NumberFormat) -> MetricDelta | None:
    """The typed delta of a metric with a numeric ``delta`` and ``delta_unit``.

    ``delta_unit: "percent"`` reads the delta in percent (``12.5`` is 12,5 %);
    ``"value"`` formats it in the metric's ``unit``. ``delta_polarity`` (default
    ``higher_is_better``) decides which direction is good. Returns ``None`` for a
    text delta or one without ``delta_unit``, which render as plain text.
    Mirrors ``metricDelta`` in ``ui/src/lib/rich-value-format.ts``.
    """

    delta = block.get("delta")
    mode = block.get("delta_unit")
    if not isinstance(delta, (int, float)) or isinstance(delta, bool) or mode not in DELTA_UNITS:
        return None
    number = float(delta)
    if not math.isfinite(number):
        return None
    decimals = _column_decimals({"decimals": block.get("delta_decimals")})
    if mode == "percent":
        amount = format_value(
            abs(number), "percent", decimals=decimals, number_format=number_format
        )
    else:
        spec = metric_unit_spec(block)
        if decimals is None:
            decimals = _column_decimals(block)
        amount = format_value(abs(number), spec, decimals=decimals, number_format=number_format)
        unit = block.get("unit")
        if spec is None and isinstance(unit, str) and unit.strip():
            amount = f"{amount} {unit.strip()}"
    direction = "up" if number > 0 else "down" if number < 0 else "flat"
    polarity = block.get("delta_polarity", "higher_is_better")
    good = {"higher_is_better": "up", "lower_is_better": "down"}.get(polarity)
    tone = (
        "neutral"
        if good is None or direction == "flat"
        else "positive"
        if direction == good
        else "critical"
    )
    sign = {"up": "+", "down": "−", "flat": ""}[direction]
    return MetricDelta(direction, DELTA_ARROWS[direction], f"{sign}{amount}", tone)


def table_footer(
    columns: Sequence[Mapping[str, Any]],
    rows: Sequence[Sequence[Any]],
    number_format: NumberFormat,
) -> list[str] | None:
    """Footer row texts (``Sum: 1.234 Kč``) for columns that declare ``footer``.

    ``rows`` holds raw cell values aligned with ``columns``. The first empty
    cell is labelled ``Total``. Returns ``None`` when no column has a footer.
    """

    if not any(column.get("footer") in FOOTER_LABELS for column in columns):
        return None
    footer: list[str] = []
    for index, column in enumerate(columns):
        aggregate = column.get("footer")
        if aggregate not in FOOTER_LABELS:
            footer.append("")
            continue
        total = aggregate_numbers([row[index] for row in rows if index < len(row)], aggregate)
        if total is None:
            footer.append("")
            continue
        text = (
            format_value(total, None, decimals=0, number_format=number_format)
            if aggregate == "count"
            else format_value(
                total,
                _column_unit(column),
                decimals=_column_decimals(column),
                number_format=number_format,
            )
        )
        footer.append(f"{FOOTER_LABELS[aggregate]}: {text}")
    if footer and not footer[0]:
        footer[0] = "Total"
    return footer


def format_percent_share(share: float, number_format: NumberFormat | None = None) -> str:
    """Format a 0–1 share as a locale percentage with up to one decimal."""

    fmt = number_format or NumberFormat()
    data = _locale_data(fmt.locale)
    digits = _digits(abs(share) * 100, 0, 0 if abs(share) * 100 >= 10 else 1, data, fmt)
    return _signed(share < 0, data.percent_prefix + digits + data.percent_suffix, data)


@dataclass(frozen=True, slots=True)
class _LocaleData:
    tag: str
    locale: Locale
    decimal: str
    group: str
    minus: str
    percent_prefix: str
    percent_suffix: str
    primary_group: int
    secondary_group: int
    currency_pattern: str
    compact: Mapping[str, Mapping[str, str]]
    compact_currency: Mapping[str, Mapping[str, str]]


def babel_locale(tag: str) -> Locale:
    """The Babel locale of a ``number_format.locale`` tag, parsed as numbers parse it."""
    return _locale_data(tag).locale


@lru_cache(maxsize=64)
def _locale_data(tag: str) -> _LocaleData:
    try:
        locale = Locale.parse(tag, sep="-") if "-" in tag else Locale.parse(tag)
    except (UnknownLocaleError, ValueError, TypeError) as exc:
        raise ValueError(f"unknown locale {tag!r}; use a BCP 47 tag such as 'cs-CZ'") from exc
    symbols = locale.number_symbols["latn"]
    decimal_pattern = locale.decimal_formats[None]
    percent_pattern = locale.percent_formats[None].pattern.split(";")[0]
    percent_prefix, percent_suffix = _pattern_affixes(percent_pattern)
    grouping = decimal_pattern.grouping
    compact_formats = locale.compact_decimal_formats.get("short", {})
    compact_currency_formats = locale.compact_currency_formats.get("short", {})
    return _LocaleData(
        tag=tag,
        locale=locale,
        decimal=symbols["decimal"],
        group=symbols["group"],
        minus=symbols["minusSign"],
        percent_prefix=percent_prefix.replace("%", symbols["percentSign"]),
        percent_suffix=percent_suffix.replace("%", symbols["percentSign"]),
        primary_group=int(grouping[0]),
        secondary_group=int(grouping[1]),
        currency_pattern=locale.currency_formats["standard"].pattern.split(";")[0],
        compact=_pattern_table(compact_formats),
        compact_currency=_pattern_table(compact_currency_formats),
    )


@lru_cache(maxsize=1)
def _known_currencies() -> frozenset[str]:
    return frozenset(list_currencies())


def _pattern_table(formats: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    table: dict[str, dict[str, str]] = {}
    for plural, by_magnitude in formats.items():
        for magnitude, pattern in by_magnitude.items():
            table.setdefault(magnitude, {})[plural] = getattr(pattern, "pattern", str(pattern))
    return table


def _pattern_affixes(pattern: str) -> tuple[str, str]:
    match = re.search(r"[#0][#0,.]*", pattern)
    if match is None:
        return "", ""
    return _unquote(pattern[: match.start()]), _unquote(pattern[match.end() :])


def _unquote(text: str) -> str:
    return re.sub(r"'([^']*)'", lambda m: m.group(1) or "'", text)


def _format_spec(
    number: float,
    spec: UnitSpec,
    decimals: int | None,
    data: _LocaleData,
    fmt: NumberFormat,
    compact: bool,
    time_zone: str,
    now: datetime | None,
) -> str:
    kind = spec[0]
    if kind in {"none", "short"}:
        return _plain(number, decimals, data, fmt, compact)
    if kind == "fixed":
        return f"{_plain(number, decimals, data, fmt, compact)}{NBSP}{spec[1]}"
    if kind == "count":
        return f"{_plain(number, decimals, data, fmt, compact)}{NBSP}{spec[1]}"
    if kind == "prefix":
        return f"{spec[1]}{_plain(number, decimals, data, fmt, compact)}"
    if kind == "currency":
        return _currency(number, spec[1], decimals, data, fmt, compact)
    if kind == "symbol":
        financial = len(spec) > 3
        body = _plain(abs(number), decimals, data, fmt, compact and not financial)
        text = f"{spec[1]}{body}" if spec[2] == "prefix" else f"{body}{NBSP}{spec[1]}"
        return _signed(number < 0, text, data)
    if kind == "percent":
        return _percent(number, decimals, data, fmt)
    if kind == "percentunit":
        return _percent(number * 100, decimals, data, fmt)
    if kind == "si":
        return _scaled(
            number,
            1000.0,
            [p + spec[1] for p in _SI_PREFIXES],
            _SI_BASE + spec[2],
            decimals,
            data,
            fmt,
        )
    if kind == "bin":
        return _scaled(
            number, 1024.0, [p + spec[1] for p in _BIN_PREFIXES], spec[2], decimals, data, fmt
        )
    if kind == "ladder":
        return _scaled(number, float(spec[1]), list(spec[2]), 0, decimals, data, fmt)
    if kind == "time":
        return _time(number * float(spec[1]), float(spec[1]), decimals, data, fmt)
    if kind == "duration":
        return _duration(number * float(spec[1]), decimals)
    if kind == "hms":
        return _clock(number, with_days=False)
    if kind == "dhms":
        return _clock(number, with_days=True)
    if kind == "date":
        moment = _moment(number, time_zone)
        pattern = spec[1]
        if spec[2] is not None:
            today = (now or datetime.now(UTC)).astimezone(moment.tzinfo).date()
            if moment.date() == today:
                pattern = spec[2]
        return _date_pattern(moment, pattern)
    if kind == "datelocal":
        moment = _moment(number, time_zone)
        if spec[1]:
            today = (now or datetime.now(UTC)).astimezone(moment.tzinfo).date()
            if moment.date() == today:
                return format_datetime(moment, "medium", locale=data.locale).split(", ")[-1]
        return format_datetime(moment, "short", locale=data.locale)
    if kind == "fromnow":
        moment = _moment(number, time_zone)
        delta = moment - (now or datetime.now(UTC))
        return format_timedelta(delta, add_direction=True, locale=data.locale)
    if kind == "hex":
        return _hex(number)
    if kind == "hex0x":
        text = _hex(abs(number))
        return f"{'-' if number < 0 else ''}0x{text}"
    if kind == "sci":
        return _scientific(number, decimals, data, fmt)
    if kind == "ordinal":
        return _ordinal(number)
    if kind == "bool":
        return str(spec[1] if number else spec[2])
    if kind == "string":
        return _js_number_text(number)
    raise ValueError(f"unsupported unit recipe {kind!r}")


def _auto_max_fraction(magnitude: float) -> int:
    if magnitude >= 1000 or magnitude == 0:
        return 0
    if magnitude >= 100:
        return 1
    if magnitude >= 1:
        return 2
    return 3


def _fraction_bounds(magnitude: float, decimals: int | None) -> tuple[int, int]:
    if decimals is not None:
        return decimals, decimals
    return 0, _auto_max_fraction(magnitude)


# A float has at most 309 integer digits; with the 10 fraction digits allowed by
# `decimals`, this precision quantizes any finite value exactly.
_ROUNDING = Context(prec=330, rounding=ROUND_HALF_UP)


def _round(value: float, fraction_digits: int) -> Decimal:
    return Decimal(repr(value)).quantize(Decimal(1).scaleb(-fraction_digits), context=_ROUNDING)


def _digits(
    magnitude: float,
    min_fraction: int,
    max_fraction: int,
    data: _LocaleData,
    fmt: NumberFormat,
    *,
    minimum_grouping: int = 1,
) -> str:
    rounded = _round(magnitude, max_fraction)
    integer, _, fraction = format(rounded, "f").partition(".")
    fraction = fraction.rstrip("0")
    fraction = fraction + "0" * (min_fraction - len(fraction))
    group = data.group if fmt.grouping is None else fmt.grouping
    if group and len(integer) >= data.primary_group + minimum_grouping:
        head, tail = integer[: -data.primary_group], integer[-data.primary_group :]
        groups = [tail]
        while len(head) > data.secondary_group:
            groups.insert(0, head[-data.secondary_group :])
            head = head[: -data.secondary_group]
        if head:
            groups.insert(0, head)
        integer = group.join(groups)
    return f"{integer}{data.decimal}{fraction}" if fraction else integer


def _signed(negative: bool, text: str, data: _LocaleData) -> str:
    if negative and any(ch.isdigit() and ch != "0" for ch in text):
        return f"{data.minus}{text}"
    return text


def _plain(
    number: float,
    decimals: int | None,
    data: _LocaleData,
    fmt: NumberFormat,
    compact: bool,
) -> str:
    if compact:
        return _compact(number, data, fmt, currency=None)
    low, high = _fraction_bounds(abs(number), decimals)
    return _signed(number < 0, _digits(abs(number), low, high, data, fmt), data)


def _compact_fraction(scaled: float) -> int:
    # Two significant digits without dropping integer digits (ICU's default).
    if scaled >= 10 or scaled == 0:
        return 0
    if scaled >= 1:
        return 1
    return min(_MAX_DECIMALS, 1 - math.floor(math.log10(scaled)))


def _compact(
    number: float,
    data: _LocaleData,
    fmt: NumberFormat,
    *,
    currency: str | None,
) -> str:
    table = data.compact_currency if currency else data.compact
    magnitude = abs(number)
    pattern = None
    divisor = 1.0
    scaled = magnitude
    fraction = _compact_fraction(magnitude)
    keys = sorted((int(key) for key in table), reverse=True)
    for _attempt in range(2):
        chosen = next((key for key in keys if key <= magnitude), None)
        if chosen is None:
            break
        patterns = table[str(chosen)]
        candidate = patterns.get("other") or next(iter(patterns.values()))
        core = re.search(r"0+", candidate)
        if core is None or _unquote(candidate).strip(" ¤" + NBSP) == "0" * len(core.group(0)):
            pattern = None
            break
        zeros = len(core.group(0))
        divisor = chosen / 10 ** (zeros - 1)
        scaled = abs(number) / divisor
        fraction = _compact_fraction(scaled)
        rounded = float(_round(scaled, fraction))
        if rounded >= 10**zeros and str(chosen * 10) in table:
            # Rounding carried into the next magnitude (999 950 -> 1 mil.).
            magnitude = chosen * 10.0
            continue
        plural = data.locale.plural_form(rounded)
        pattern = patterns.get(plural) or candidate
        break
    if pattern is None:
        digits = _digits(abs(number), 0, fraction, data, fmt, minimum_grouping=2)
        if currency:
            return _currency_affix(number, digits, currency, data)
        return _signed(number < 0, digits, data)
    digits = _digits(scaled, 0, fraction, data, fmt)
    core = re.search(r"0+", pattern)
    assert core is not None
    prefix = _unquote(pattern[: core.start()])
    suffix = _unquote(pattern[core.end() :])
    if currency:
        symbol = get_currency_symbol(currency, data.locale)
        prefix, suffix = _currency_spacing(prefix, suffix, symbol)
    return _signed(number < 0, f"{prefix}{digits}{suffix}", data)


def _currency_spacing(prefix: str, suffix: str, symbol: str) -> tuple[str, str]:
    # CLDR currency spacing: separate a letter-like symbol from adjacent digits.
    if prefix.endswith("¤") and symbol and not unicodedata.category(symbol[-1]).startswith("S"):
        prefix = prefix + NBSP
    if suffix.startswith("¤") and symbol and not unicodedata.category(symbol[0]).startswith("S"):
        suffix = NBSP + suffix
    return prefix.replace("¤", symbol), suffix.replace("¤", symbol)


def _currency_affix(number: float, digits: str, code: str, data: _LocaleData) -> str:
    prefix, suffix = _pattern_affixes(data.currency_pattern)
    symbol = get_currency_symbol(code, data.locale)
    prefix, suffix = _currency_spacing(prefix, suffix, symbol)
    return _signed(number < 0, f"{prefix}{digits}{suffix}", data)


def _currency(
    number: float,
    code: str,
    decimals: int | None,
    data: _LocaleData,
    fmt: NumberFormat,
    compact: bool,
) -> str:
    if compact:
        return _compact(number, data, fmt, currency=code)
    if decimals is None:
        precision = get_currency_precision(code)
        decimals = 0 if float(_round(number, precision)).is_integer() else precision
    digits = _digits(abs(number), decimals, decimals, data, fmt)
    return _currency_affix(number, digits, code, data)


def _percent(number: float, decimals: int | None, data: _LocaleData, fmt: NumberFormat) -> str:
    low, high = _fraction_bounds(abs(number), decimals)
    digits = _digits(abs(number), low, high, data, fmt)
    return _signed(number < 0, f"{data.percent_prefix}{digits}{data.percent_suffix}", data)


def _scaled(
    number: float,
    factor: float,
    labels: list[str],
    offset: int,
    decimals: int | None,
    data: _LocaleData,
    fmt: NumberFormat,
) -> str:
    magnitude = abs(number)
    step = 0 if magnitude == 0 else math.floor(math.log(magnitude, factor) + 1e-12)
    step = max(-offset, min(len(labels) - 1 - offset, step))
    scaled = magnitude / factor**step
    low, high = _fraction_bounds(scaled, decimals)
    label = labels[offset + step]
    digits = _digits(scaled, low, high, data, fmt)
    text = f"{digits}{NBSP}{label}" if label else digits
    return _signed(number < 0, text, data)


def _time(
    seconds: float,
    source_seconds: float,
    decimals: int | None,
    data: _LocaleData,
    fmt: NumberFormat,
) -> str:
    """Scale a duration to the largest fitting time unit.

    Only seconds (and timeticks) scale below their own unit; other sources keep
    small values and zero in the source unit (0 ms, 0.5 h), as Grafana does.
    """

    magnitude = abs(seconds)
    floor = 0.0 if source_seconds in (1, 0.01) else source_seconds
    steps = [step for step in _TIME_STEPS if step[0] >= floor * (1 - 1e-12)]
    size, label = _TIME_STEPS[3] if magnitude == 0 and floor == 0 else steps[0]
    if magnitude > 0:
        for step_size, step_label in steps:
            if magnitude >= step_size * (1 - 1e-12):
                size, label = step_size, step_label
    scaled = magnitude / size
    low, high = _fraction_bounds(scaled, decimals)
    return _signed(seconds < 0, f"{_digits(scaled, low, high, data, fmt)}{NBSP}{label}", data)


def _duration(seconds: float, decimals: int | None) -> str:
    remaining = abs(round(seconds * 1000)) / 1000
    parts: list[str] = []
    limit = decimals if decimals else 2
    for size, label in _DURATION_PARTS:
        if len(parts) >= limit:
            break
        count = math.floor(remaining / size + 1e-9)
        if count or (parts and len(parts) < limit and remaining):
            if count:
                parts.append(f"{count}{label}")
            remaining -= count * size
            remaining = round(remaining, 3)
    text = " ".join(parts) or "0s"
    return f"-{text}" if seconds < 0 and parts else text


def _clock(seconds: float, *, with_days: bool) -> str:
    total = int(abs(round(seconds)))
    days, rest = divmod(total, 86400) if with_days else (0, total)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    text = f"{hours:02d}:{minutes:02d}:{secs:02d}"
    if with_days and days:
        text = f"{days}d {text}"
    return f"-{text}" if seconds < 0 and total else text


def _moment(epoch_ms: float, time_zone: str) -> datetime:
    return datetime.fromtimestamp(epoch_ms / 1000, tz=ZoneInfo(time_zone))


_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _date_pattern(moment: datetime, pattern: str) -> str:
    """Render a moment.js-style pattern (the subset documented for ``time:``)."""

    def token(match: re.Match[str]) -> str:
        text = match.group(0)
        hour12 = moment.hour % 12 or 12
        values = {
            "YYYY": f"{moment.year:04d}",
            "YY": f"{moment.year % 100:02d}",
            "MMMM": _MONTHS[moment.month - 1],
            "MMM": _MONTHS[moment.month - 1][:3],
            "MM": f"{moment.month:02d}",
            "M": str(moment.month),
            "DD": f"{moment.day:02d}",
            "D": str(moment.day),
            "HH": f"{moment.hour:02d}",
            "H": str(moment.hour),
            "hh": f"{hour12:02d}",
            "h": str(hour12),
            "mm": f"{moment.minute:02d}",
            "m": str(moment.minute),
            "ss": f"{moment.second:02d}",
            "s": str(moment.second),
            "SSS": f"{moment.microsecond // 1000:03d}",
            "A": "AM" if moment.hour < 12 else "PM",
            "a": "am" if moment.hour < 12 else "pm",
            "Z": moment.strftime("%z")[:3] + ":" + moment.strftime("%z")[3:],
        }
        if text.startswith("["):
            return text[1:-1]
        return values[text]

    return _TIME_TOKEN_RE.sub(token, pattern)


def _hex(number: float) -> str:
    rounded = int(_round(number, 0))
    return f"-{abs(rounded):X}" if rounded < 0 else f"{rounded:X}"


def _scientific(number: float, decimals: int | None, data: _LocaleData, fmt: NumberFormat) -> str:
    if number == 0:
        return "0"
    exponent = math.floor(math.log10(abs(number)))
    mantissa = abs(number) / 10**exponent
    places = 2 if decimals is None else decimals
    if float(_round(mantissa, places)) >= 10:
        exponent += 1
        mantissa /= 10
    low = places if decimals is not None else 0
    digits = _digits(mantissa, low, places, data, fmt)
    return _signed(number < 0, f"{digits}e{exponent}", data)


def _ordinal(number: float) -> str:
    whole = int(_round(number, 0))
    tail = abs(whole) % 100
    suffix = "th" if 11 <= tail <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(tail % 10, "th")
    return f"{whole}{suffix}"


def _js_number_text(number: float) -> str:
    if number.is_integer() and abs(number) < 1e21:
        return str(int(number))
    return repr(number)
