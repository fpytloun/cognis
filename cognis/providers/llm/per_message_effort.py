"""Reasoning-effort changes sent in place instead of in the cached request head.

Anthropic caches messages under the top-level ``output_config.effort``, so a
profile switch that changed it re-wrote the whole history. Models with
per-message effort accept the change as an effort-only ``system`` message at
the point of the switch while the top-level effort stays at the session's
first value.

The agent loop records the effort of a session's first request on a model (its
baseline) and every later change as canonical messages carrying
:data:`REASONING_EFFORT_SETTING`. Replay restores them in place, so the base and
the effort in force come from canonical history alone.
:func:`apply_per_message_effort` is the single dispatch decision: it renders
the changes as wire markers and pins the top-level effort to the baseline, or
removes them and keeps the request's own effort, which is the behaviour without
per-message effort. Baselines never reach the wire.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from cognis.providers.llm.anthropic.integration import ANTHROPIC_OUTPUT_CONFIG_KEY
from cognis.providers.llm.anthropic.model_policy import anthropic_model_policy
from cognis.providers.llm.reasoning import apply_reasoning_config

REASONING_EFFORT_SETTING = "_reasoning_effort_setting"
# Audit source and developer_message event field of a recorded setting.
REASONING_EFFORT_SETTING_SOURCE = "reasoning_effort_setting"
REASONING_EFFORT_SETTING_EVENT_FIELD = "reasoning_effort_setting"
# Request kwarg carrying the wire effort the request uses without markers
# (``None`` for the model default); consumed by the native Anthropic transport.
FALLBACK_EFFORT_KWARG = "cognis_per_message_effort_fallback"


def _setting_message(model: str, effort: str | None, *, baseline: bool) -> dict[str, Any]:
    label = "baseline" if baseline else "changed to"
    return {
        "role": "system",
        "content": f"Reasoning effort {label} {effort or 'default'}.",
        REASONING_EFFORT_SETTING: {"model": model, "effort": effort, "baseline": baseline},
    }


def _settings(messages: list[dict[str, Any]], model: str) -> list[Mapping[str, Any]]:
    return [
        setting
        for message in messages
        if isinstance(message, Mapping)
        and isinstance(setting := message.get(REASONING_EFFORT_SETTING), Mapping)
        and setting.get("model") == model
    ]


def next_reasoning_effort_settings(
    messages: list[dict[str, Any]],
    *,
    requested: str | None,
    previous: tuple[str | None] | None,
    model: str,
) -> list[dict[str, Any]]:
    """Return the setting messages the next request on ``model`` needs.

    Without a recorded setting for the model, the first one is its baseline:
    ``previous`` holds the effort this session's previous request used on the
    model (``None`` inside means the model default), which is what a session
    recorded before baselines cached under; otherwise the requested effort.
    """

    if not anthropic_model_policy(model).supports_per_message_effort:
        return []
    settings = _settings(messages, model)
    if settings:
        if settings[-1].get("effort") == requested:
            return []
        return [_setting_message(model, requested, baseline=False)]
    base = previous[0] if previous is not None else requested
    recorded = [_setting_message(model, base, baseline=True)]
    if requested != base:
        recorded.append(_setting_message(model, requested, baseline=False))
    return recorded


@dataclass(frozen=True, slots=True)
class PerMessageEffort:
    """Messages and request kwargs after the dispatch decision."""

    messages: list[dict[str, Any]]
    request_kwargs: dict[str, Any]
    cache_breakpoint_index: Any
    applied: bool


def apply_per_message_effort(
    messages: list[dict[str, Any]],
    request_kwargs: dict[str, Any],
    *,
    cache_breakpoint_index: Any,
    enabled: bool,
    model_id: str,
    provider_preset: str,
    model_info: Any,
) -> PerMessageEffort:
    """Render this model's recorded changes for the request or remove them.

    The base is the model's first setting that resolves to adaptive thinking;
    it stays the top-level effort and is never rendered, so whether a setting
    renders never depends on settings recorded after it. Later adaptive
    changes render only when ``enabled`` (a provider and transport that accept
    them) and the last setting matches the request's own adaptive effort.
    Non-adaptive changes, baselines and other models' settings are removed,
    and breakpoints that pointed at removed messages move to the preceding one.
    """

    if not any(REASONING_EFFORT_SETTING in message for message in messages):
        return PerMessageEffort(messages, request_kwargs, cache_breakpoint_index, False)
    requested = request_kwargs.get("reasoning_effort")
    settings = _settings(messages, model_id)
    rendered_efforts: dict[int, str] = {}
    base: str | None = None
    fallback: str | None = None
    resolved_requested = (
        _adaptive_effort(requested, model_id, provider_preset, model_info)
        if enabled and settings and settings[-1].get("effort") == requested
        else None
    )
    if resolved_requested is not None:
        fallback = resolved_requested[1]
        base_found = False
        for index, message in enumerate(messages):
            setting = message.get(REASONING_EFFORT_SETTING)
            if not isinstance(setting, Mapping) or setting.get("model") != model_id:
                continue
            resolved = _adaptive_effort(
                setting.get("effort"), model_id, provider_preset, model_info
            )
            if resolved is None:
                continue
            if not base_found:
                base_found = True
                base = setting.get("effort")
            elif not setting.get("baseline"):
                rendered_efforts[index] = resolved[0]
    applied = bool(rendered_efforts)
    kept: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if index in rendered_efforts:
            kept.append(
                {
                    "role": "system",
                    "content": "",
                    ANTHROPIC_OUTPUT_CONFIG_KEY: {"effort": rendered_efforts[index]},
                }
            )
        elif REASONING_EFFORT_SETTING not in message:
            kept.append(message)
    breakpoints = _remap_breakpoints(messages, set(rendered_efforts), cache_breakpoint_index)
    if not applied:
        return PerMessageEffort(kept, request_kwargs, breakpoints, False)
    kwargs = dict(request_kwargs)
    if base is None:
        kwargs.pop("reasoning_effort", None)
    else:
        kwargs["reasoning_effort"] = base
    kwargs[FALLBACK_EFFORT_KWARG] = fallback
    return PerMessageEffort(kept, kwargs, breakpoints, True)


def without_rendered_effort(
    messages: list[dict[str, Any]], request_kwargs: dict[str, Any], fallback_effort: str | None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return the request as it is sent without per-message effort.

    Used when a provider rejects the markers. ``fallback_effort`` is the
    request's own wire effort (``None`` for the model default), so the result
    equals what a provider gated off would send.
    """

    kept = [message for message in messages if ANTHROPIC_OUTPUT_CONFIG_KEY not in message]
    kwargs = dict(request_kwargs)
    output_config = dict(kwargs.get("output_config") or {})
    if fallback_effort is None:
        output_config.pop("effort", None)
    else:
        output_config["effort"] = fallback_effort
    if output_config:
        kwargs["output_config"] = output_config
    else:
        kwargs.pop("output_config", None)
    return kept, kwargs


def _adaptive_effort(
    effort: Any, model_id: str, provider_preset: str, model_info: Any
) -> tuple[str, str | None] | None:
    """Return ``(marker value, wire value)`` when ``effort`` uses adaptive thinking.

    The wire value is ``None`` when the request leaves effort to the model
    default; the marker then names that default explicitly.
    """

    try:
        prepared = apply_reasoning_config(
            {"reasoning_effort": effort},
            model_id=model_id,
            provider_preset=provider_preset,
            model_info=model_info,
        )
    except ValueError:
        return None
    thinking = prepared.request_kwargs.get("thinking")
    if not isinstance(thinking, Mapping) or thinking.get("type") != "adaptive":
        return None
    output_config = prepared.request_kwargs.get("output_config")
    value = output_config.get("effort") if isinstance(output_config, Mapping) else None
    wire = value if isinstance(value, str) else None
    return wire or anthropic_model_policy(model_id).default_effort, wire


def _remap_breakpoints(messages: list[dict[str, Any]], rendered: set[int], value: Any) -> Any:
    """Re-index breakpoints after removing unrendered setting messages."""

    def remap(index: int) -> int:
        kept_through = sum(
            1
            for position, message in enumerate(messages[: index + 1])
            if position in rendered or REASONING_EFFORT_SETTING not in message
        )
        return kept_through - 1

    if isinstance(value, int) and not isinstance(value, bool):
        return remap(value) if value >= 0 else value
    if not isinstance(value, list):
        return value
    remapped: list[Any] = []
    for item in value:
        if isinstance(item, int) and not isinstance(item, bool):
            remapped.append(remap(item))
        elif isinstance(item, dict) and isinstance(item.get("index"), int):
            remapped.append({**item, "index": remap(item["index"])})
        else:
            remapped.append(item)
    return remapped
