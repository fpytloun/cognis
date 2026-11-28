"""Tests for middle-truncation utility."""

from __future__ import annotations

from cognis.core.truncation import middle_truncate


def test_short_text_not_truncated() -> None:
    text = "Hello, world!"
    result, was_truncated = middle_truncate(text, 1000)
    assert result == text
    assert was_truncated is False


def test_exact_limit_not_truncated() -> None:
    text = "x" * 500
    result, was_truncated = middle_truncate(text, 500)
    assert result == text
    assert was_truncated is False


def test_char_budget_fast_path_skips_token_counter() -> None:
    calls = 0

    def count_tokens(_: str) -> int:
        nonlocal calls
        calls += 1
        return 1

    text = "x" * 500
    result, was_truncated = middle_truncate(
        text,
        1000,
        token_counter=count_tokens,
        max_tokens=10,
    )

    assert result == text
    assert was_truncated is False
    assert calls == 0


def test_token_budget_is_met_by_counting_only_bounded_candidates() -> None:
    max_chars = 2000

    def count_words(value: str) -> int:
        # A tokenizer that cannot afford the whole multi-megabyte output.
        if len(value) > max_chars:
            raise ValueError("input longer than the character budget")
        return len(value.split())

    text = "word " * 20_000
    result, was_truncated = middle_truncate(
        text, max_chars, token_counter=count_words, max_tokens=100
    )

    assert was_truncated is True
    assert len(result.split()) <= 100
    assert result.startswith("word word")
    assert result.rstrip().endswith("word word")
    assert "100,000 chars total" in result


def test_output_ending_in_its_only_newline_stays_within_the_budget() -> None:
    text = "word " * 20_000 + "\n"

    result, was_truncated = middle_truncate(text, 4000)

    assert was_truncated is True
    assert len(result) <= 4000
    assert result.startswith("word word")


def test_long_text_middle_truncated() -> None:
    text = "A" * 200 + "B" * 600 + "C" * 200
    result, was_truncated = middle_truncate(text, 500)
    assert was_truncated is True
    assert result.startswith("A")
    assert result.endswith("C")
    assert "middle truncated" in result
    assert "1,000 chars total" in result
    assert len(result) <= 500


def test_call_id_included_in_marker() -> None:
    text = "x" * 2000
    result, was_truncated = middle_truncate(text, 500, call_id="call_abc123")
    assert was_truncated is True
    assert "list_tool_output_anchors" not in result
    assert "read_tool_output_anchor" not in result
    assert "anchor='result:1'" not in result
    assert "read_tool_output(call_id='call_abc123')" in result
    assert result.count("call_abc123") == 1


def test_call_id_omitted_when_none() -> None:
    text = "x" * 2000
    result, _ = middle_truncate(text, 500, call_id=None)
    assert "read_tool_output" not in result


def test_head_ratio_adjusts_split() -> None:
    text = "H" * 500 + "M" * 500 + "T" * 500
    # 70% head, 30% tail
    result, _ = middle_truncate(text, 600, head_ratio=0.7)
    head_portion = result.split("...")[0]
    tail_portion = result.split("...")[-1]
    # Head should have more H's than tail has T's
    assert head_portion.count("H") > tail_portion.count("T")


def test_preserves_head_and_tail_content() -> None:
    head = "=== START OF OUTPUT ===\nLine 1\nLine 2\n"
    middle = "x\n" * 500
    tail = "\nLine 999\nLine 1000\n=== END OF OUTPUT ==="
    text = head + middle + tail
    result, was_truncated = middle_truncate(text, 500)
    assert was_truncated is True
    assert "START OF OUTPUT" in result
    assert "END OF OUTPUT" in result


def test_very_small_max_chars_falls_back_to_head() -> None:
    text = "x" * 1000
    result, was_truncated = middle_truncate(text, 200)
    # Below _MIN_TRUNCATION_SIZE, returns unchanged
    assert result == text
    assert was_truncated is False


def test_marker_lists_real_anchors_when_provided() -> None:
    text = "x" * 5000
    result, was_truncated = middle_truncate(
        text,
        800,
        call_id="call_xyz",
        anchors=["error:1", "result:1", "summary"],
    )
    assert was_truncated is True
    assert "read_tool_output(call_id='call_xyz')" in result
    assert "Anchors: error:1, result:1, summary" in result
    assert result.count("call_xyz") == 1


def test_marker_caps_inline_anchor_list() -> None:
    text = "x" * 5000
    anchors = [f"section:{i}" for i in range(10)]
    result, _ = middle_truncate(text, 800, call_id="call_xyz", anchors=anchors)
    assert "section:0" in result
    assert "section:4" in result
    assert "+5 more" in result
    # Anchors past the cap should not be inlined
    assert "section:9" not in result.split("Anchors:")[1]


def test_marker_does_not_invent_anchor_when_no_anchors() -> None:
    text = "x" * 5000
    result, _ = middle_truncate(text, 800, call_id="call_xyz", anchors=[])
    assert "read_tool_output_anchor" not in result
    assert "anchor='result:1'" not in result
    assert "Anchors:" not in result
