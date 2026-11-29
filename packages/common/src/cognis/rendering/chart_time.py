"""Time axis and Grafana-style interval bucketing for rich charts.

Mirrored by ``ui/src/lib/rich-chart-time.ts``; change and test both. Instants are
epoch milliseconds. Calendar work (day, week, month and year boundaries, labels and
ticks) happens on the wall clock of the document timezone.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from babel.dates import format_skeleton

from cognis.rendering.value_format import babel_locale

IntervalUnit = Literal["ms", "s", "m", "h", "d", "w", "M", "y"]
BucketAggregate = Literal["last", "first", "sum", "avg", "min", "max", "count"]
BucketFill = Literal["connect", "null", "zero"]

BUCKET_AGGREGATES: tuple[BucketAggregate, ...] = (
    "last",
    "first",
    "sum",
    "avg",
    "min",
    "max",
    "count",
)
BUCKET_FILLS: tuple[BucketFill, ...] = ("connect", "null", "zero")
DEFAULT_BUCKET_AGGREGATE: BucketAggregate = "avg"
DEFAULT_BUCKET_FILL: BucketFill = "connect"
# Chart types whose x positions can come from time buckets. Lines draw a
# proportional time axis; bars keep category slots labelled by bucket.
TIME_BUCKET_CHART_TYPES = ("line", "area", "sparkline", "bar", "grouped_bar", "stacked_bar")
TIME_AXIS_CHART_TYPES = ("line", "area", "sparkline")
# A filled interval never draws more buckets than this; a finer exact interval is
# widened to the smallest multiple that fits.
MAX_TIME_BUCKETS = 5000
# Auto intervals divide the visible range by the plot width in pixels (Grafana's
# max data points); this is the width when it is unknown.
DEFAULT_TIME_PLOT_WIDTH = 600.0
INTERVAL_PATTERN = r"^(?:auto|>?[1-9][0-9]{0,5}(?:ms|s|m|h|d|w|M|y))$"
INTERVAL_DESCRIPTION = (
    "'auto' (default), a Grafana interval: a positive integer and one of ms, s, m, h, "
    "d, w, M, y (30s, 15m, 6h, 1d, 1w, 3M, 1y) of at most 1000y, or '>' and an "
    "interval for auto with that minimum ('>1d')"
)
# Longest accepted interval, with months as 30 days and years as 365 days.
MAX_INTERVAL_MS = 1000 * 365 * 86_400_000

_INTERVAL_RE = re.compile(r"^(>)?([1-9][0-9]{0,5})(ms|s|m|h|d|w|M|y)$")
# ISO 8601 date, or date and time with optional fraction and offset, in extended or
# basic form. The viewer parses exactly this grammar (rich-chart-time.ts TIME_RE).
_TIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:T\d{2}"
    r"(?:(?::\d{2}(?::\d{2}(?:[.,]\d{1,6})?)?)|(?:\d{2}(?:\d{2}(?:[.,]\d{1,6})?)?))?"
    r"(?:Z|[+-]\d{2}(?::?\d{2})?)?)?$"
)
_DAY_MS = 86_400_000
_UNIT_MS: dict[IntervalUnit, int] = {
    "ms": 1,
    "s": 1000,
    "m": 60_000,
    "h": 3_600_000,
    "d": _DAY_MS,
    "w": 7 * _DAY_MS,
    "M": 30 * _DAY_MS,
    "y": 365 * _DAY_MS,
}
_EPOCH = datetime(1970, 1, 1)
_EPOCH_UTC = _EPOCH.replace(tzinfo=UTC)
_MAX_YEAR = 9999
# 1970-01-05 was a Monday: ISO weeks count from it.
_FIRST_MONDAY = 4


@dataclass(frozen=True, slots=True)
class Interval:
    """A whole number of one unit, e.g. 15 minutes or 3 months."""

    count: int
    unit: IntervalUnit

    @property
    def nominal_ms(self) -> int:
        """Length in milliseconds, months as 30 days and years as 365 days."""
        return self.count * _UNIT_MS[self.unit]

    @property
    def text(self) -> str:
        """Grafana notation, e.g. ``15m``."""
        return f"{self.count}{self.unit}"


@dataclass(frozen=True, slots=True)
class IntervalSpec:
    """Parsed ``time_bucket.interval``: exact, or auto with an optional minimum."""

    exact: Interval | None
    minimum: Interval | None = None


@dataclass(frozen=True, slots=True)
class TimeBucket:
    """A chart's resolved bucketing request."""

    interval: IntervalSpec
    aggregate: BucketAggregate
    fill: BucketFill


@dataclass(frozen=True, slots=True)
class BucketValue:
    """One filled bucket of a series: its start instant, label and value, if any."""

    start: float
    label: str
    value: float | None


# Grafana's rangeutil.roundInterval: thresholds and the interval chosen below each.
# A rounded 30 days and 365 days become calendar months and years.
_ROUNDED_INTERVALS: tuple[tuple[float, Interval], ...] = (
    (15, Interval(10, "ms")),
    (35, Interval(20, "ms")),
    (75, Interval(50, "ms")),
    (150, Interval(100, "ms")),
    (350, Interval(200, "ms")),
    (750, Interval(500, "ms")),
    (1_500, Interval(1, "s")),
    (3_500, Interval(2, "s")),
    (7_500, Interval(5, "s")),
    (12_500, Interval(10, "s")),
    (17_500, Interval(15, "s")),
    (25_000, Interval(20, "s")),
    (45_000, Interval(30, "s")),
    (90_000, Interval(1, "m")),
    (210_000, Interval(2, "m")),
    (450_000, Interval(5, "m")),
    (750_000, Interval(10, "m")),
    (1_050_000, Interval(15, "m")),
    (1_500_000, Interval(20, "m")),
    (2_700_000, Interval(30, "m")),
    (5_400_000, Interval(1, "h")),
    (9_000_000, Interval(2, "h")),
    (16_200_000, Interval(3, "h")),
    (32_400_000, Interval(6, "h")),
    (86_400_000, Interval(12, "h")),
    (604_800_000, Interval(1, "d")),
    (1_814_400_000, Interval(1, "w")),
    (3_628_800_000, Interval(1, "M")),
)
_LONGEST_ROUNDED = Interval(1, "y")

# Axis tick steps, finest first.
_TICK_STEPS: tuple[Interval, ...] = (
    *(Interval(count, "ms") for count in (1, 2, 5, 10, 20, 50, 100, 200, 500)),
    *(Interval(count, "s") for count in (1, 2, 5, 10, 15, 30)),
    *(Interval(count, "m") for count in (1, 2, 5, 10, 15, 30)),
    *(Interval(count, "h") for count in (1, 2, 3, 6, 12)),
    *(Interval(count, "d") for count in (1, 2, 3)),
    *(Interval(count, "w") for count in (1, 2)),
    *(Interval(count, "M") for count in (1, 2, 3, 6)),
    *(Interval(count, "y") for count in (1, 2, 5, 10, 20, 50, 100)),
)
# Pixels per axis tick label.
TICK_SPACING = 90.0
_MAX_TICKS = 1000


def parse_interval(value: str) -> IntervalSpec | None:
    """Parse ``auto``, ``15m`` or ``>15m``; None when it is not one of them."""
    if value == "auto":
        return IntervalSpec(exact=None)
    match = _INTERVAL_RE.fullmatch(value)
    if match is None:
        return None
    interval = Interval(int(match.group(2)), match.group(3))  # type: ignore[arg-type]
    if interval.nominal_ms > MAX_INTERVAL_MS:
        return None
    return IntervalSpec(exact=None, minimum=interval) if match.group(1) else IntervalSpec(interval)


def time_zone(name: str | None) -> tzinfo:
    """The named IANA zone, UTC when it is missing or unknown."""
    if not name:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def parse_time(value: str) -> float | None:
    """Epoch milliseconds of an ISO 8601 date or datetime; naive values are UTC."""
    if _TIME_RE.fullmatch(value) is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    # Whole milliseconds, like the viewer's Date: finer digits are dropped.
    return float((parsed - _EPOCH_UTC) // timedelta(milliseconds=1))


def round_interval(raw_ms: float) -> Interval:
    """Grafana's nice interval for a raw ``range / max data points``."""
    for threshold, interval in _ROUNDED_INTERVALS:
        if raw_ms < threshold:
            return interval
    return _LONGEST_ROUNDED


def resolve_interval(spec: IntervalSpec, low: float, high: float, width: float) -> Interval:
    """The interval that buckets ``[low, high]``: exact, or auto for ``width`` pixels.

    An exact interval that would draw more than ``MAX_TIME_BUCKETS`` is widened to the
    smallest multiple that fits.
    """
    if spec.exact is not None:
        interval = spec.exact
    else:
        interval = round_interval((high - low) / max(1.0, math.floor(width)))
        if spec.minimum is not None and spec.minimum.nominal_ms > interval.nominal_ms:
            interval = spec.minimum
    buckets = (high - low) / interval.nominal_ms
    if buckets > MAX_TIME_BUCKETS:
        interval = Interval(interval.count * math.ceil(buckets / MAX_TIME_BUCKETS), interval.unit)
    return interval


# Like Grafana, fixed intervals (ms, s, m, h) step on absolute time from the epoch,
# and calendar intervals (d, w, M, y) on the document timezone's calendar. A
# calendar bucket is keyed by its start on that zone's wall clock, written as ms
# since 1970-01-01 00:00 of the clock ("wall ms"); a fixed bucket by its instant.
# Keys only grow, so DST changes neither drop nor reorder buckets.
_CALENDAR_UNITS = ("d", "w", "M", "y")
# Calendar buckets start within the Python datetime range: years 1 to 9999.
_FIRST_DAY = (datetime(1, 1, 1) - _EPOCH).days
_LAST_DAY = (datetime(_MAX_YEAR, 12, 31) - _EPOCH).days
_SAFE_LOW = (_FIRST_DAY + 1) * 86_400_000
_SAFE_HIGH = _LAST_DAY * 86_400_000 - 1


def wall_time(instant: float, zone: tzinfo) -> float:
    """Wall ms of the zone's clock at ``instant``.

    The result is clamped to years 1 to 9999, so an instant whose clock in a far
    zone leaves the datetime range lands in the first or last bucket.
    """
    probe = datetime.fromtimestamp(min(max(instant, _SAFE_LOW), _SAFE_HIGH) / 1000, zone)
    offset = probe.utcoffset() or timedelta(0)
    wall = instant + offset / timedelta(milliseconds=1)
    return min(max(wall, _FIRST_DAY * 86_400_000), (_LAST_DAY + 1) * 86_400_000 - 1)


def wall_instant(wall: float, zone: tzinfo) -> float:
    """Instant the zone's clock reads ``wall``: the earlier of two, and for a skipped
    reading the offset before the change."""
    return _naive(wall).replace(tzinfo=zone).timestamp() * 1000


def _naive(wall: float) -> datetime:
    return _EPOCH + timedelta(milliseconds=wall)


def _wall_ms(wall: datetime) -> float:
    return (wall - _EPOCH) / timedelta(milliseconds=1)


def bucket_key(instant: float, interval: Interval, zone: tzinfo) -> float:
    """Key of the bucket holding ``instant``."""
    if interval.unit in _CALENDAR_UNITS:
        return _floor_calendar(wall_time(instant, zone), interval)
    return instant - instant % interval.nominal_ms


def key_instant(key: float, interval: Interval, zone: tzinfo) -> float:
    """Start instant of the bucket with ``key``."""
    return wall_instant(key, zone) if interval.unit in _CALENDAR_UNITS else key


def next_key(key: float, interval: Interval) -> float:
    """Key of the bucket after ``key``; infinity past the last calendar year."""
    if interval.unit not in _CALENDAR_UNITS:
        return key + interval.nominal_ms
    return _index_wall(_calendar_index(key, interval) + 1, interval)


def _floor_calendar(wall: float, interval: Interval) -> float:
    return _index_wall(_calendar_index(wall, interval), interval)


def _calendar_index(wall: float, interval: Interval) -> int:
    """Number of whole intervals from the calendar origin to ``wall``."""
    moment = _naive(wall)
    count, unit = interval.count, interval.unit
    if unit == "y":
        return moment.year // count
    if unit == "M":
        return (moment.year * 12 + moment.month - 1) // count
    day = (moment.date() - _EPOCH.date()).days
    return day // count if unit == "d" else (day - _FIRST_MONDAY) // 7 // count


def _index_wall(index: int, interval: Interval) -> float:
    """Wall start of interval ``index``, clamped to year 1; infinity after year 9999."""
    count, unit = interval.count, interval.unit
    if unit in ("y", "M"):
        months = index * count * (12 if unit == "y" else 1)
        if months // 12 > _MAX_YEAR:
            return math.inf
        months = max(12, months)
        return _wall_ms(datetime(months // 12, months % 12 + 1, 1))
    day = index * count if unit == "d" else index * count * 7 + _FIRST_MONDAY
    if day > _LAST_DAY:
        return math.inf
    return _wall_ms(_EPOCH + timedelta(days=max(day, _FIRST_DAY)))


def bucket_label(key: float, interval: Interval, zone: tzinfo) -> str:
    """Readable label of the bucket with ``key`` for its interval unit.

    A fixed bucket in the second pass of a repeated DST hour adds its UTC offset
    (``01:10 -05:00``) so labels stay unique.
    """
    if interval.unit not in _CALENDAR_UNITS:
        wall_ms = wall_time(key, zone)
        label = _label(_naive(wall_ms), interval)
        # Within a day of the key: a key clamped by wall_time gets no suffix.
        if wall_instant(wall_ms, zone) != key and abs(wall_ms - key) < 86_400_000:
            minutes = round((wall_ms - key) / 60_000)
            sign = "+" if minutes >= 0 else "-"
            label += f" {sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"
        return label
    return _label(_naive(key), interval)


def _label(wall: datetime, interval: Interval) -> str:
    if interval.unit == "y":
        return f"{wall.year:04d}"
    if interval.unit == "M":
        if interval.count == 3:
            return _quarter(wall)
        return f"{wall.year:04d}-{wall.month:02d}"
    # isoformat pads years below 1000, which strftime's %Y does not on every platform.
    text = wall.isoformat(sep=" ", timespec="milliseconds")
    if interval.unit in ("d", "w"):
        return text[:10]
    if interval.unit in ("h", "m"):
        return text[:16]
    return text[:19] if interval.unit == "s" else text


def aggregate(values: Sequence[float], how: BucketAggregate) -> float:
    """Reduce one bucket's values, given in time order."""
    if how == "last":
        return values[-1]
    if how == "first":
        return values[0]
    # Plain left-to-right sums, like the viewer's, so both render the same value.
    if how == "sum":
        return sum(values)
    if how == "avg":
        return sum(values) / len(values)
    if how == "min":
        return min(values)
    if how == "max":
        return max(values)
    return float(len(values))


def bucket_series(
    points: Sequence[tuple[float, float]],
    interval: Interval,
    how: BucketAggregate,
    zone: tzinfo,
) -> dict[float, float]:
    """Aggregate ``(instant, value)`` points, in time order, by bucket key."""
    grouped: dict[float, list[float]] = {}
    for instant, value in points:
        grouped.setdefault(bucket_key(instant, interval, zone), []).append(value)
    return {key: aggregate(values, how) for key, values in grouped.items()}


def bucket_grid(low: float, high: float, interval: Interval, zone: tzinfo) -> list[float]:
    """Every bucket key from the one holding instant ``low`` to the one holding
    instant ``high``."""
    key = bucket_key(low, interval, zone)
    end = bucket_key(high, interval, zone)
    grid: list[float] = []
    while key <= end and len(grid) <= MAX_TIME_BUCKETS:
        # A calendar day a timezone skipped entirely (Pacific/Apia, 2011-12-30) has
        # no instant of its own: its start falls in the next bucket.
        if bucket_key(key_instant(key, interval, zone), interval, zone) == key:
            grid.append(key)
        key = next_key(key, interval)
    return grid


def time_ticks(
    low: float, high: float, width: float, zone: tzinfo, locale: str = "en-US"
) -> tuple[list[float], list[str]]:
    """Axis tick instants inside ``[low, high]`` and their labels.

    The step is the finest one that leaves at least ``TICK_SPACING`` pixels per tick.
    The format follows Grafana's time axis (HH:mm:ss, HH:mm, MM/DD HH:mm, MM/DD,
    YYYY-MM), except that yearly steps show only the year and quarterly steps the
    quarter. Dates and months follow ``locale``.
    """
    ticks, pattern = _time_ticks(low, high, width, zone)
    return ticks, _tick_labels(ticks, pattern, zone, locale, low, high)


def _time_ticks(low: float, high: float, width: float, zone: tzinfo) -> tuple[list[float], str]:
    target = max(2, math.floor(width / TICK_SPACING))
    span = high - low
    step = next(
        (candidate for candidate in _TICK_STEPS if span / candidate.nominal_ms <= target),
        _TICK_STEPS[-1],
    )
    ticks: list[float] = []
    if step.unit in _CALENDAR_UNITS:
        key = bucket_key(low, step, zone)
        for _ in range(_MAX_TICKS):
            tick = key_instant(key, step, zone) if math.isfinite(key) else math.inf
            if tick > high:
                break
            if tick >= low and (not ticks or tick > ticks[-1]):
                ticks.append(tick)
            key = next_key(key, step)
        return ticks, "QQ" if step == Interval(3, "M") else tick_format(step.nominal_ms, span)
    # Fixed steps start on the zone's clock at low (06:00, not 05:00 UTC) and then
    # advance in absolute time, so ticks stay evenly spaced across DST changes.
    first = wall_instant(_floor_fixed(wall_time(low, zone), step), zone)
    tick = (
        first
        if first >= low
        else first + step.nominal_ms * math.ceil((low - first) / step.nominal_ms)
    )
    while tick <= high and len(ticks) < _MAX_TICKS:
        ticks.append(tick)
        tick += step.nominal_ms
    return ticks, tick_format(step.nominal_ms, span)


def _floor_fixed(wall: float, step: Interval) -> float:
    return wall - wall % step.nominal_ms


def tick_format(step_ms: float, span_ms: float) -> str:
    """Grafana's time axis label format for a tick step and visible range."""
    seconds = step_ms / 1000
    if seconds <= 45:
        return "HH:mm:ss"
    if seconds <= 7200 or span_ms <= _DAY_MS:
        return "HH:mm"
    if seconds <= 80000:
        return "MM/DD HH:mm"
    if seconds <= 2_419_200 or span_ms <= 365 * _DAY_MS:
        return "MM/DD"
    if seconds < 31_536_000:
        return "YYYY-MM"
    return "YYYY"


def _tick_labels(
    ticks: Sequence[float], pattern: str, zone: tzinfo, locale: str, low: float, high: float
) -> list[str]:
    """Labels of ticks on the zone's wall clock.

    Dates use the locale's numeric day and month (``30. 11.`` in cs-CZ). When the
    range crosses a year, the first tick and each tick in a new year add the year,
    as Grafana does.
    """
    walls = [_naive(wall_time(tick, zone)) for tick in ticks]
    if pattern == "YYYY":
        return [f"{wall.year:04d}" for wall in walls]
    if pattern == "QQ":
        return [_quarter(wall) for wall in walls]
    if pattern == "YYYY-MM":
        return [format_skeleton("yM", wall, locale=babel_locale(locale)) for wall in walls]
    if pattern == "HH:mm:ss":
        return [wall.strftime("%H:%M:%S") for wall in walls]
    if pattern == "HH:mm":
        return [wall.strftime("%H:%M") for wall in walls]
    crosses_year = _naive(wall_time(low, zone)).year != _naive(wall_time(high, zone)).year
    labels = []
    for index, wall in enumerate(walls):
        with_year = crosses_year and (index == 0 or wall.year != walls[index - 1].year)
        label = format_skeleton("yMd" if with_year else "Md", wall, locale=babel_locale(locale))
        labels.append(f"{label} {wall:%H:%M}" if pattern == "MM/DD HH:mm" else label)
    return labels


def _quarter(wall: datetime) -> str:
    return f"Q{(wall.month - 1) // 3 + 1} {wall.year:04d}"
