from __future__ import annotations

from cognis.core.context_window_preview import (
    ContextWindowOption,
    context_window_options,
    no_effect_from_limit,
)
from cognis.models.agent import MIN_CONTEXT_WINDOW_LIMIT
from cognis.models.config import ModelInfo

_OPUS = ModelInfo(
    model_id="claude-opus-5-5",
    context_window=1_000_000,
    max_input_tokens=872_000,
    max_output_tokens=128_000,
)
_LUNA = ModelInfo(
    model_id="gpt-6-luna",
    context_window=400_000,
    max_input_tokens=272_000,
    max_output_tokens=128_000,
    supports_responses_api=True,
)


def _by_limit(
    model: ModelInfo, include_limits: tuple[int, ...] = ()
) -> dict[int | None, ContextWindowOption]:
    options = context_window_options(
        model, model_id=model.model_id, agent_max_tokens=None, include_limits=include_limits
    )
    return {option.context_window_limit: option for option in options}


def test_options_cover_the_slider_grid_and_report_the_projection_policy() -> None:
    options = _by_limit(_OPUS)

    limits = [limit for limit in options if limit is not None]
    # 64k to 992k in 8k steps (117 values) plus the off-grid 300k and 500k anchors.
    assert limits[0] == 64_000
    assert limits[-1] == 992_000
    assert len(limits) == 119
    assert {300_000, 500_000} <= set(limits)
    assert list(options)[-1] is None
    assert options[200_000].available_prompt_tokens == 168_000
    assert options[400_000].available_prompt_tokens == 352_543
    assert options[600_000].available_prompt_tokens == 544_543
    assert options[None].available_prompt_tokens == 839_232
    assert options[None].effective_context_window == 1_000_000

    limited = options[272_000]
    assert limited.available_prompt_tokens == 229_663
    # 85% trigger, 25% turn-start and 35% within-turn targets of the prompt budget.
    assert limited.trigger_tokens == 195_213
    assert limited.cross_turn_target_tokens == 57_415
    assert limited.within_turn_target_tokens == 80_382


def test_options_keep_off_grid_stored_values_and_drop_values_above_the_window() -> None:
    options = _by_limit(_LUNA, include_limits=(300_500, 900_000))

    assert 300_500 in options
    assert options[300_500].effective_context_window == 300_500
    assert 900_000 not in options
    assert max(limit for limit in options if limit is not None) == 392_000


def test_no_effect_starts_where_catalog_input_caps_the_budget() -> None:
    # 400k window, 272k input: the 32,768 output reserve leaves the full 272k input
    # from a 304,768 window; the rounded serialization margin absorbs one more token.
    boundary = no_effect_from_limit(
        _LUNA,
        model_id=_LUNA.model_id,
        agent_max_tokens=None,
        minimum_limit=MIN_CONTEXT_WINDOW_LIMIT,
    )
    options = _by_limit(_LUNA, include_limits=(304_766, 304_767))

    assert boundary == 304_767
    assert options[304_767].trigger_tokens == options[None].trigger_tokens
    assert options[304_766].trigger_tokens < options[None].trigger_tokens

    # 1M window, 872k input: 872,000 + 32,768.
    assert (
        no_effect_from_limit(
            _OPUS,
            model_id=_OPUS.model_id,
            agent_max_tokens=None,
            minimum_limit=MIN_CONTEXT_WINDOW_LIMIT,
        )
        == 904_768
    )


def test_no_effect_starts_at_the_window_without_an_input_cap() -> None:
    window_only = ModelInfo(model_id="window-only", context_window=200_000, max_output_tokens=8_000)

    # Only margin rounding makes the last token below the window equivalent.
    assert (
        no_effect_from_limit(
            window_only,
            model_id=window_only.model_id,
            agent_max_tokens=None,
            minimum_limit=MIN_CONTEXT_WINDOW_LIMIT,
        )
        == 199_999
    )
