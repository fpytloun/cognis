"""Constrained rendering primitives for deterministic workflow definitions."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from typing import Any, Never, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.relativedelta import relativedelta
from jinja2 import StrictUndefined, Undefined, nodes, pass_eval_context
from jinja2.exceptions import SecurityError, TemplateError, UndefinedError
from jinja2.filters import do_default, do_tojson
from jinja2.nodes import EvalContext
from jinja2.sandbox import SandboxedEnvironment

from cognis import json_codec as json
from cognis.models.workflow import DeterministicOutputConfig, StepOutput

MAX_RENDER_INPUT_BYTES = 256_000
MAX_RENDER_OUTPUT_BYTES = 256_000
MAX_METADATA_BYTES = 64_000
MAX_AUDIT_BYTES = 16_000
MAX_DETERMINISTIC_JUMPS = 100
MAX_CONTEXT_STRING_BYTES = 32_000
MAX_TEMPLATE_NODES = 256

_EXACT_EXPRESSION = re.compile(r"^\s*\{\{\s*(.*?)\s*\}\}\s*$", re.DOTALL)
_SENSITIVE_KEY = re.compile(
    r"(?:password|passwd|secret|token|credential|authorization|api[_-]?key|cookie|session)",
    re.IGNORECASE,
)
_FORBIDDEN_NODES = (
    nodes.Import,
    nodes.FromImport,
    nodes.Include,
    nodes.Extends,
    nodes.Macro,
    nodes.CallBlock,
    nodes.Block,
    nodes.For,
    nodes.Assign,
    nodes.AssignBlock,
    nodes.Mul,
    nodes.Pow,
    nodes.Mod,
    nodes.Concat,
)
_JSON_SCALARS = (str, int, float, bool, type(None))


class WorkflowRenderError(ValueError):
    """A bounded, context-free workflow rendering failure."""


class TruncatedToolOutputError(WorkflowRenderError):
    """A field lookup failed on a truncated deterministic tool result."""

    def __init__(self, step_name: str, field: str | None, original_bytes: int) -> None:
        label = f"field {field!r:.160}" if field is not None else "the requested field"
        super().__init__(
            f"Tool result from step {step_name!r} was truncated ({original_bytes} bytes); "
            f"{label} is unavailable. Return a small explicit tool result with an "
            "artifact or tool-output reference, or map available fields in the tool step's "
            "explicit outputs."
        )


class TruncatedStepOutputs(dict[str, Any]):
    """Default step outputs with truncation provenance for template lookups."""

    def __init__(self, outputs: dict[str, Any], step_name: str, original_bytes: int) -> None:
        super().__init__(outputs)
        self.step_name = step_name
        self.original_bytes = original_bytes


class TruncatedToolResultValue(str):
    """A string preview that cannot supply structured fields in templates."""

    step_name: str
    original_bytes: int

    def __new__(cls, preview: str, step_name: str, original_bytes: int) -> TruncatedToolResultValue:
        value = super().__new__(cls, preview)
        value.step_name = step_name
        value.original_bytes = original_bytes
        return value

    def __getitem__(self, key: object, /) -> Never:
        # Jinja emits direct Python slicing, bypassing the sandbox's getitem.
        raise TruncatedToolOutputError(self.step_name, None, self.original_bytes)


def _json_size(value: Any) -> int:
    try:
        return len(
            json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise WorkflowRenderError("workflow render data must be JSON-serializable") from exc


def _validate_json_like(
    value: Any, *, path: str = "$", depth: int = 0, for_context: bool = False
) -> Any:
    if depth > 32:
        raise WorkflowRenderError("workflow render data exceeds maximum nesting depth")
    if isinstance(value, Undefined):
        raise WorkflowRenderError(f"workflow template references an undefined value at {path}")
    if isinstance(value, _JSON_SCALARS):
        if isinstance(value, str) and len(value.encode()) > MAX_CONTEXT_STRING_BYTES:
            raise WorkflowRenderError(
                f"workflow render string exceeds size limit at {path} "
                f"({len(value.encode())} > {MAX_CONTEXT_STRING_BYTES} bytes)"
            )
        if isinstance(value, float) and not (-float("inf") < value < float("inf")):
            raise WorkflowRenderError(f"workflow render data contains non-finite number at {path}")
        return (
            str(value) if isinstance(value, TruncatedToolResultValue) and not for_context else value
        )
    if isinstance(value, list):
        return [
            _validate_json_like(
                item, path=f"{path}[{index}]", depth=depth + 1, for_context=for_context
            )
            for index, item in enumerate(value)
        ]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise WorkflowRenderError(f"workflow render data has non-string key at {path}")
            result[key] = _validate_json_like(
                item, path=f"{path}.{key}", depth=depth + 1, for_context=for_context
            )
        if for_context and isinstance(value, TruncatedStepOutputs):
            return TruncatedStepOutputs(result, value.step_name, value.original_bytes)
        return result
    raise WorkflowRenderError(f"workflow render data contains unsafe value at {path}")


def _timezone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except ZoneInfoNotFoundError as exc:
        raise WorkflowRenderError("invalid IANA timezone") from exc


def _datetime(value: str, *, fallback_timezone: str = "UTC") -> datetime:
    if not isinstance(value, str):
        raise WorkflowRenderError("datetime helper input must be an ISO 8601 string")
    try:
        result = datetime.fromisoformat(value)
    except ValueError as exc:
        raise WorkflowRenderError("invalid ISO 8601 datetime") from exc
    return (
        result if result.tzinfo is not None else result.replace(tzinfo=_timezone(fallback_timezone))
    )


def _now(timezone: str = "UTC") -> str:
    return datetime.now(tz=_timezone(timezone)).isoformat()


def _date_delta(value: str, *, subtract: bool, **parts: int) -> str:
    allowed = {"years", "months", "weeks", "days", "hours", "minutes", "seconds"}
    if set(parts) - allowed or any(not isinstance(amount, int) for amount in parts.values()):
        raise WorkflowRenderError("date helper duration contains unsupported values")
    delta = relativedelta(**parts)
    result = _datetime(value) - delta if subtract else _datetime(value) + delta
    return cast(str, result.isoformat())


def _convert_timezone(value: str, from_timezone: str, to_timezone: str) -> str:
    source = _timezone(from_timezone)
    target = _timezone(to_timezone)
    parsed = _datetime(value, fallback_timezone=from_timezone)
    return parsed.astimezone(source).astimezone(target).isoformat()


def _format_datetime(value: str, format: str = "iso", timezone: str | None = None) -> str:
    parsed = _datetime(value)
    if timezone is not None:
        parsed = parsed.astimezone(_timezone(timezone))
    formats = {
        "iso": lambda: parsed.isoformat(),
        "human": lambda: parsed.strftime("%A, %B %d, %Y at %H:%M:%S %Z"),
        "date_only": lambda: parsed.strftime("%Y-%m-%d"),
        "time_only": lambda: parsed.strftime("%H:%M:%S %Z").strip(),
    }
    if format not in formats:
        raise WorkflowRenderError("unsupported datetime format")
    return formats[format]()


_HELPERS = {
    "now": _now,
    "date_add": lambda value, **parts: _date_delta(value, subtract=False, **parts),
    "date_sub": lambda value, **parts: _date_delta(value, subtract=True, **parts),
    "convert_timezone": _convert_timezone,
    "format_datetime": _format_datetime,
}


def has_template_syntax(source: str) -> bool:
    """Return whether text contains Jinja expression, statement or comment syntax."""
    return any(marker in source for marker in ("{{", "{%", "{#"))


class _WorkflowSandbox(SandboxedEnvironment):
    @staticmethod
    def _check_truncated_field(obj: Any, field: object, *, diagnostic_field: str | None) -> None:
        if isinstance(obj, TruncatedToolResultValue) or (
            isinstance(obj, TruncatedStepOutputs) and isinstance(field, str) and field not in obj
        ):
            raise TruncatedToolOutputError(obj.step_name, diagnostic_field, obj.original_bytes)

    def getattr(self, obj: Any, attribute: str) -> Any:
        self._check_truncated_field(obj, attribute, diagnostic_field=attribute)
        if isinstance(obj, dict) and attribute in obj:
            return obj[attribute]
        return self.undefined(obj=obj, name=attribute)

    def getitem(self, obj: Any, argument: Any) -> Any:
        self._check_truncated_field(obj, argument, diagnostic_field=None)
        return super().getitem(obj, argument)

    def is_safe_attribute(self, obj: Any, attr: str, value: Any) -> bool:
        del value
        return isinstance(obj, dict) and attr in obj

    def is_safe_callable(self, obj: Any) -> bool:
        return obj in _HELPERS.values()


def _bounded_join(values: list[Any], separator: str = "") -> str:
    if not isinstance(values, list) or not isinstance(separator, str):
        raise WorkflowRenderError("join requires a JSON array and string separator")
    parts = [str(value) for value in values]
    size = sum(len(part.encode("utf-8")) for part in parts)
    size += max(0, len(parts) - 1) * len(separator.encode("utf-8"))
    if size > MAX_RENDER_OUTPUT_BYTES:
        raise WorkflowRenderError("workflow rendered output exceeds size limit")
    return separator.join(parts)


@pass_eval_context
def _tojson_text(context: EvalContext, value: Any, indent: int | None = None) -> str:
    # Workflow arguments are JSON data, not HTML; do not leak Jinja's Markup subtype.
    return str(do_tojson(context, value, indent))


class WorkflowRenderer:
    """Render workflow templates against an immutable JSON-like context."""

    def __init__(self) -> None:
        self._environment = _WorkflowSandbox(
            undefined=StrictUndefined,
            autoescape=False,
            loader=None,
        )
        self._environment.filters.clear()
        self._environment.filters["length"] = len
        # Bounded JSON-like contexts make these pure formatting filters safe for
        # conditions and evidence-bearing prompts as well as workflow templates.
        from jinja2.filters import do_lower, do_trim, do_upper

        self._environment.filters.update(
            {
                "lower": do_lower,
                "upper": do_upper,
                "trim": do_trim,
                "tojson": _tojson_text,
            }
        )
        self._environment.filters["join"] = _bounded_join
        self._environment.filters["default"] = do_default
        self._environment.globals.clear()
        self._environment.globals.update(_HELPERS)

    def validate_template(self, source: str) -> None:
        """Validate template syntax and sandbox limits without requiring runtime values."""
        self._prepare(source, {})
        try:
            self._environment.from_string(source)
        except TemplateError as exc:
            raise WorkflowRenderError("invalid workflow template") from exc

    def _prepare(self, source: str, context: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(source, str):
            raise WorkflowRenderError("workflow template must be a string")
        safe_context = _validate_json_like(dict(context), for_context=True)
        if _json_size({"template": source, "context": safe_context}) > MAX_RENDER_INPUT_BYTES:
            raise WorkflowRenderError("workflow render input exceeds size limit")
        try:
            parsed = self._environment.parse(source)
        except (TemplateError, RecursionError) as exc:
            raise WorkflowRenderError("invalid workflow template") from exc
        if any(parsed.find_all(_FORBIDDEN_NODES)):
            raise WorkflowRenderError("workflow template uses a forbidden construct")
        if sum(1 for _ in parsed.find_all(nodes.Node)) > MAX_TEMPLATE_NODES:
            raise WorkflowRenderError("workflow template exceeds complexity limit")
        return cast(dict[str, Any], safe_context)

    def _bounded(self, value: Any, *, limit: int | None = None) -> Any:
        safe = _validate_json_like(value)
        if _json_size(safe) > (MAX_RENDER_OUTPUT_BYTES if limit is None else limit):
            raise WorkflowRenderError("workflow rendered output exceeds size limit")
        return safe

    def render_text(self, source: str, context: Mapping[str, Any]) -> str:
        safe_context = self._prepare(source, context)
        try:
            rendered = self._environment.from_string(source).render(safe_context)
        except TruncatedToolOutputError:
            raise
        except (
            TemplateError,
            SecurityError,
            TypeError,
            ValueError,
            OverflowError,
            RecursionError,
        ) as exc:
            raise WorkflowRenderError("workflow text rendering failed") from exc
        return cast(str, self._bounded(rendered))

    def render_expression(self, source: str, context: Mapping[str, Any]) -> bool:
        match = _EXACT_EXPRESSION.fullmatch(source)
        expression = match.group(1) if match else source
        safe_context = self._prepare(f"{{{{ {expression} }}}}", context)
        try:
            value = self._environment.compile_expression(expression, undefined_to_none=False)(
                **safe_context
            )
        except TruncatedToolOutputError:
            raise
        except (
            TemplateError,
            SecurityError,
            TypeError,
            ValueError,
            OverflowError,
            RecursionError,
        ) as exc:
            raise WorkflowRenderError("workflow expression rendering failed") from exc
        if type(value) is not bool:
            raise WorkflowRenderError("workflow expression must evaluate to a boolean")
        return value

    def render_native(self, value: Any, context: Mapping[str, Any]) -> Any:
        safe_context = _validate_json_like(dict(context), for_context=True)
        if _json_size({"value": value, "context": safe_context}) > MAX_RENDER_INPUT_BYTES:
            raise WorkflowRenderError("workflow render input exceeds size limit")
        return self._bounded(self._render_native_value(value, safe_context))

    def _render_native_value(self, value: Any, context: Mapping[str, Any], path: str = "$") -> Any:
        if isinstance(value, str):
            match = _EXACT_EXPRESSION.fullmatch(value)
            if match:
                expression = match.group(1)
                self._prepare(value, context)
                try:
                    rendered = self._environment.compile_expression(
                        expression, undefined_to_none=False
                    )(**context)
                except TruncatedToolOutputError:
                    raise
                except UndefinedError as exc:
                    raise WorkflowRenderError(
                        f"workflow template references an undefined value at {path}"
                    ) from exc
                except (
                    TemplateError,
                    SecurityError,
                    TypeError,
                    ValueError,
                    OverflowError,
                    RecursionError,
                ) as exc:
                    raise WorkflowRenderError("workflow native rendering failed") from exc
                return _validate_json_like(rendered, path=path)
            try:
                return self.render_text(value, context)
            except WorkflowRenderError as exc:
                if isinstance(exc.__cause__, UndefinedError):
                    raise WorkflowRenderError(
                        f"workflow template references an undefined value at {path}"
                    ) from exc.__cause__
                raise
        if isinstance(value, list):
            return [
                self._render_native_value(item, context, f"{path}[{index}]")
                for index, item in enumerate(value)
            ]
        if isinstance(value, dict):
            return {
                key: self._render_native_value(item, context, f"{path}.{key}")
                for key, item in value.items()
            }
        return _validate_json_like(value, path=path)


# Analytics may multiply numbers (rates x days); repetition of strings or lists stays
# impossible, and magnitude bounds keep chained products from growing unbounded.
_ANALYTICS_FORBIDDEN_NODES = tuple(node for node in _FORBIDDEN_NODES if node is not nodes.Mul)
_MAX_EXACT_INT = 2**53


class _AnalyticsSandbox(_WorkflowSandbox):
    intercepted_binops = frozenset({"*"})

    def is_safe_callable(self, obj: Any) -> bool:
        return any(obj is helper for helper in self.globals.values())

    def call_binop(self, context: Any, operator: str, left: Any, right: Any) -> Any:
        for operand in (left, right):
            if type(operand) not in (int, float) or (
                type(operand) is int and abs(operand) > _MAX_EXACT_INT
            ):
                raise WorkflowRenderError("analytics multiplication requires bounded numbers")
        return super().call_binop(context, operator, left, right)


def _date_bucket(value: str, unit: str = "day", timezone: str = "UTC") -> str:
    date = _datetime(value, fallback_timezone=timezone).astimezone(_timezone(timezone))
    formats = {"day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y", "week": "%G-W%V"}
    if unit not in formats:
        raise WorkflowRenderError("invalid date bucket")
    return date.strftime(formats[unit])


_ANALYTICS_HELPERS = {
    "date_bucket": _date_bucket,
    "days_between": lambda start, end: (_datetime(end) - _datetime(start)).total_seconds() / 86400,
}


def _evaluation_clock(now: str) -> Callable[..., str]:
    instant = _datetime(now)

    def current_time(timezone: str = "UTC") -> str:
        return instant.astimezone(_timezone(timezone)).isoformat()

    return current_time


class AnalyticsRenderer(WorkflowRenderer):
    """Workflow sandbox configured for bounded analytics, not workflow execution.

    `now` is the evaluation's single instant: every binding of one evaluation, and
    its date presets, see the same time instead of reading the wall clock.
    """

    def __init__(self, *, now: str) -> None:
        from jinja2 import pass_context

        self._environment = _AnalyticsSandbox(undefined=StrictUndefined, autoescape=False)
        raw_filters = _AnalyticsSandbox(undefined=StrictUndefined, autoescape=False)
        names = (
            "sum",
            "min",
            "max",
            "round",
            "selectattr",
            "rejectattr",
            "map",
            "sort",
            "groupby",
            "unique",
            "first",
            "last",
            "count",
            "list",
        )
        self._work = 0

        def wrapper(name: str) -> Any:
            @pass_context
            def apply(context: Any, value: Any, *args: Any, **kwargs: Any) -> Any:
                result = raw_filters.call_filter(name, value, args, kwargs, context=context)
                if name in {"first", "last"} and isinstance(result, Undefined):
                    # An empty selection, such as no row for the current parameter, is
                    # null like an empty query result, so `x if sel | first else y` works.
                    return None
                return self._normalize(result)

            return apply

        self._environment.filters.clear()
        self._environment.filters.update({name: wrapper(name) for name in names})
        self._environment.filters["avg"] = lambda values: (
            sum(values) / len(values) if values else None
        )
        self._environment.globals.clear()
        self._environment.globals.update({**_ANALYTICS_HELPERS, "now": _evaluation_clock(now)})

    def _normalize(self, value: Any, depth: int = 0) -> Any:
        self._work += 1
        if depth > 32 or self._work > 200_000:
            raise WorkflowRenderError("analytics work budget exceeded")
        if isinstance(value, tuple) and hasattr(value, "grouper"):
            value = {"grouper": value[0], "list": value[1]}
        if isinstance(value, (list, tuple, Iterator)):
            result: list[Any] = []
            for item in value:
                if len(result) >= 20_000:
                    raise WorkflowRenderError("analytics row budget exceeded")
                result.append(self._normalize(item, depth + 1))
            return result
        if isinstance(value, dict):
            return {key: self._normalize(item, depth + 1) for key, item in value.items()}
        return _validate_json_like(value)

    def _prepare(self, source: str, context: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(source, str) or len(source.encode()) > 8192:
            raise WorkflowRenderError("analytics template exceeds size limit")
        safe = self._normalize(dict(context))
        if _json_size(safe) > 16_000_000:
            raise WorkflowRenderError("analytics input exceeds size limit")
        parsed = self._environment.parse(source)
        if any(parsed.find_all(_ANALYTICS_FORBIDDEN_NODES)):
            raise WorkflowRenderError("analytics template uses a forbidden construct")
        if sum(1 for _ in parsed.find_all(nodes.Node)) > MAX_TEMPLATE_NODES:
            raise WorkflowRenderError("analytics template exceeds complexity limit")
        return cast(dict[str, Any], safe)

    def render_native(self, value: Any, context: Mapping[str, Any]) -> Any:
        self._work = 0
        return self._bounded(self._render_native_value(value, context), limit=2_000_000)


def normalize_deterministic_output(
    config: DeterministicOutputConfig,
    renderer: WorkflowRenderer,
    context: Mapping[str, Any],
    *,
    step_type: str,
) -> StepOutput:
    """Render a deterministic output into the existing StepOutput contract."""

    metadata = renderer.render_native(config.metadata, context)
    metadata = {**metadata, "deterministic_step": True, "step_type": step_type}
    if _json_size(metadata) > MAX_METADATA_BYTES:
        raise WorkflowRenderError("workflow output metadata exceeds size limit")
    return StepOutput(
        summary=renderer.render_text(config.summary, context),
        content=renderer.render_text(config.content, context) if config.content is not None else "",
        outputs=renderer.render_native(config.outputs, context),
        metadata=metadata,
    )


def build_render_audit_record(
    *,
    template: Any,
    rendered: Any,
    redact_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Build a bounded redacted audit summary without retaining raw context."""

    explicit = {key.lower() for key in (redact_keys or set())}
    from cognis.core.workflow_step_scope import canonical_digest

    rendered_args_digest = canonical_digest(rendered)

    def redact(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                str(key): (
                    "[redacted]"
                    if _SENSITIVE_KEY.search(str(key)) or str(key).lower() in explicit
                    else redact(item)
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    record = {
        "rendered_args_digest": rendered_args_digest,
        "template_digest": hashlib.sha256(
            json.dumps(template, sort_keys=True, default=str).encode()
        ).hexdigest(),
        "rendered": redact(_validate_json_like(rendered)),
    }
    encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) <= MAX_AUDIT_BYTES:
        return record
    return {
        "rendered_args_digest": rendered_args_digest,
        "template_digest": record["template_digest"],
        "rendered_digest": hashlib.sha256(encoded.encode()).hexdigest(),
        "truncated": True,
    }
