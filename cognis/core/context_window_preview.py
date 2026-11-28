"""Derived context limits for agent and runtime-profile context window choices."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from cognis.core.context_budget import (
    prompt_serialization_margin_ratio_for_model,
    resolve_context_budget,
)
from cognis.core.context_projection import ContextProjectionPolicy

# Editor slider axis: rounded anchor ticks, the lowest slider position, and the step.
CONTEXT_WINDOW_LIMIT_ANCHORS: tuple[int, ...] = (
    128_000,
    200_000,
    300_000,
    400_000,
    500_000,
    600_000,
    800_000,
    1_000_000,
)
CONTEXT_WINDOW_SLIDER_MIN_TOKENS = 64_000
CONTEXT_WINDOW_SLIDER_STEP_TOKENS = 8_000


@dataclass(frozen=True, slots=True)
class ContextWindowOption:
    """Budget derived from one context window limit (None means the model maximum)."""

    context_window_limit: int | None
    effective_context_window: int
    available_prompt_tokens: int
    trigger_tokens: int
    cross_turn_target_tokens: int
    within_turn_target_tokens: int

    def as_dict(self) -> dict[str, int | None]:
        """Return an API-safe representation."""

        return asdict(self)


def context_window_option(
    model_info: Any,
    *,
    model_id: str | None,
    agent_max_tokens: int | None,
    context_window_limit: int | None,
) -> ContextWindowOption:
    """Derive the budget a turn would use with ``context_window_limit`` on this model.

    Uses the same resolver and projection policy as context assembly, so the
    values match what the chat context meters report for the next turn.
    """

    budget = resolve_context_budget(
        max_context_tokens=int(getattr(model_info, "context_window", 0) or 0),
        max_input_tokens=getattr(model_info, "max_input_tokens", 0),
        agent_max_tokens=agent_max_tokens,
        model_max_output_tokens=getattr(model_info, "max_output_tokens", 0),
        prompt_serialization_margin_ratio=prompt_serialization_margin_ratio_for_model(
            model_info, model_id
        ),
        context_window_limit=context_window_limit,
    )
    policy = ContextProjectionPolicy.from_budget(budget.available_prompt_tokens)
    return ContextWindowOption(
        context_window_limit=context_window_limit,
        effective_context_window=budget.max_context_tokens,
        available_prompt_tokens=budget.available_prompt_tokens,
        trigger_tokens=policy.trigger_tokens,
        cross_turn_target_tokens=policy.cross_turn_target_tokens,
        within_turn_target_tokens=policy.within_turn_target_tokens,
    )


def _same_budget(left: ContextWindowOption, right: ContextWindowOption) -> bool:
    # Trigger and targets derive from the available prompt budget alone.
    return left.available_prompt_tokens == right.available_prompt_tokens


def context_window_options(
    model_info: Any,
    *,
    model_id: str | None,
    agent_max_tokens: int | None,
    include_limits: list[int] | tuple[int, ...] = (),
) -> list[ContextWindowOption]:
    """Return the slider grid below the catalog window, then the model maximum.

    The grid runs from the slider minimum in fixed steps and includes every
    anchor. ``include_limits`` adds stored values that are off the grid so
    editors can show them unchanged. Limits at or above the catalog window
    collapse into the model-maximum option (``context_window_limit=None``).
    """

    window = int(getattr(model_info, "context_window", 0) or 0)
    grid = range(CONTEXT_WINDOW_SLIDER_MIN_TOKENS, window, CONTEXT_WINDOW_SLIDER_STEP_TOKENS)
    limits = sorted(
        {
            limit
            for limit in (*grid, *CONTEXT_WINDOW_LIMIT_ANCHORS, *include_limits)
            if isinstance(limit, int) and 0 < limit < window
        }
    )
    return [
        context_window_option(
            model_info,
            model_id=model_id,
            agent_max_tokens=agent_max_tokens,
            context_window_limit=limit,
        )
        for limit in (*limits, None)
    ]


def no_effect_from_limit(
    model_info: Any,
    *,
    model_id: str | None,
    agent_max_tokens: int | None,
    minimum_limit: int,
) -> int | None:
    """Return the smallest limit whose derived budget equals the model maximum's.

    Catalog input and output ceilings can cap the budget below the window, so
    every limit from this value up behaves like the model maximum. Returns
    ``None`` when only the full window reaches that budget. Derived values are
    non-decreasing in the limit, so a binary search over the resolver is exact.
    """

    window = int(getattr(model_info, "context_window", 0) or 0)
    if window <= minimum_limit:
        return None

    def option(limit: int | None) -> ContextWindowOption:
        return context_window_option(
            model_info,
            model_id=model_id,
            agent_max_tokens=agent_max_tokens,
            context_window_limit=limit,
        )

    maximum = option(None)
    if not _same_budget(option(window - 1), maximum):
        return None
    low, high = minimum_limit, window - 1
    while low < high:
        middle = (low + high) // 2
        if _same_budget(option(middle), maximum):
            high = middle
        else:
            low = middle + 1
    return low
