"""Tests for content-free provider prompt-prefix divergence diagnostics."""

from __future__ import annotations

import logging

import pytest

from cognis.providers.llm.prefix_divergence import (
    PromptPrefixTracker,
    first_difference_path,
    item_kind,
)


def _observe(tracker: PromptPrefixTracker, items: list, *, head: object = "tools-a", model="m"):
    return tracker.observe(
        session_id="sess_1",
        channel="responses_input",
        provider_id="codex",
        model=model,
        llm_request_id="llmr_1",
        head=head,
        items=items,
    )


def test_append_only_requests_do_not_report_divergence() -> None:
    tracker = PromptPrefixTracker()
    first = [{"role": "user", "content": "a"}]
    assert _observe(tracker, first) is None
    assert _observe(tracker, [*first, {"role": "assistant", "content": "b"}]) is None


def test_rewritten_history_reports_first_changed_item_without_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracker = PromptPrefixTracker()
    secret = "super secret prompt text"
    _observe(
        tracker,
        [
            {"role": "system", "content": "env"},
            {"role": "developer", "content": secret},
            {"role": "user", "content": "q1"},
        ],
    )
    with caplog.at_level(logging.INFO, logger="cognis.providers.llm.prefix_divergence"):
        result = _observe(
            tracker,
            [
                {"role": "system", "content": "env"},
                {"role": "user", "content": "q1"},
                {"role": "user", "content": "q2"},
            ],
        )

    assert result is not None
    assert result["divergence_index"] == 1
    assert result["previous_item_kind"] == "developer"
    assert result["item_kind"] == "user"
    assert result["item_found_in_previous_at"] == [2]
    assert result["difference_path"] == ".content<str@0 len 24->2>"
    assert secret not in caplog.text
    assert "q1" not in caplog.text


def test_moving_cache_breakpoints_is_not_reported_and_real_change_names_the_notice() -> None:
    tracker = PromptPrefixTracker()
    marker = {"type": "ephemeral", "ttl": "1h"}
    notice = '<system-notice source="tool_reminder" hidden="true">\nfinish\n</system-notice>'
    _observe(
        tracker,
        [
            {"role": "user", "content": "q1"},
            {
                "role": "user",
                "content": [{"type": "text", "text": notice, "cache_control": marker}],
            },
        ],
    )
    # The breakpoint moved off the notice: same cached content, no divergence.
    assert (
        _observe(
            tracker,
            [
                {"role": "user", "content": "q1"},
                {"role": "user", "content": notice},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "q2", "cache_control": marker}],
                },
            ],
        )
        is None
    )

    result = _observe(
        tracker,
        [
            {"role": "user", "content": "q1"},
            {"role": "user", "content": "q2"},
        ],
    )

    assert result is not None
    assert result["divergence_index"] == 1
    assert result["previous_notice_source"] == "tool_reminder"
    assert result["notice_source"] is None


def test_truncated_request_reports_divergence_at_new_end() -> None:
    tracker = PromptPrefixTracker()
    _observe(tracker, [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
    result = _observe(tracker, [{"role": "user", "content": "a"}])
    assert result is not None
    assert result["divergence_index"] == 1
    assert result["item_kind"] is None


def test_other_model_or_tool_head_does_not_replace_main_baseline() -> None:
    tracker = PromptPrefixTracker()
    main = [{"role": "user", "content": "a"}]
    _observe(tracker, main)
    assert _observe(tracker, [{"role": "user", "content": "aux"}], head="tools-b") is None
    assert _observe(tracker, [{"role": "user", "content": "aux"}], model="other") is None
    assert _observe(tracker, [*main, {"role": "assistant", "content": "b"}]) is None


def test_every_unverified_or_head_changing_request_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A turn-start rebuild must never be silent: a request either extends the
    previous prefix or leaves a log that says why it could not be compared."""

    main = [{"role": "user", "content": "a"}]
    with caplog.at_level(logging.INFO, logger="cognis.providers.llm.prefix_divergence"):
        # A replica that has not served this session since it started.
        _observe(PromptPrefixTracker(), main)
        tracker = PromptPrefixTracker()
        _observe(tracker, main)
        # Promoted tools change the head of the next request.
        _observe(tracker, [*main, {"role": "assistant", "content": "b"}], head="tools-b")

    assert [
        (record.getMessage(), record.extra_data.get("reason"))  # type: ignore[attr-defined]
        for record in caplog.records
    ] == [
        ("LLM prompt prefix unverified", "no_baseline"),
        ("LLM prompt prefix unverified", "no_baseline"),
        ("LLM prompt prefix head changed", None),
    ]


def test_missing_session_is_ignored() -> None:
    tracker = PromptPrefixTracker()
    assert (
        tracker.observe(
            session_id=None,
            channel="messages",
            provider_id="p",
            model="m",
            llm_request_id=None,
            head=None,
            items=[{"role": "user", "content": "a"}],
        )
        is None
    )


def test_tracker_bounds_tracked_sessions() -> None:
    tracker = PromptPrefixTracker(max_tracked=2)
    for session in ("s1", "s2", "s3"):
        tracker.observe(
            session_id=session,
            channel="messages",
            provider_id="p",
            model="m",
            llm_request_id=None,
            head=None,
            items=[{"role": "user", "content": session}],
        )
    assert len(tracker._snapshots) == 2


def test_content_bearing_keys_are_redacted_in_structured_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracker = PromptPrefixTracker()
    secret_key = "alice@example.com"
    _observe(tracker, [{"role": "assistant", "_envelope": {"input": {"to": "x"}}}])
    with caplog.at_level(logging.INFO, logger="cognis.providers.llm.prefix_divergence"):
        result = _observe(
            tracker,
            [{"role": "assistant", "_envelope": {"input": {"to": "x", secret_key: "y"}}}],
        )
    assert result is not None
    assert result["difference_path"] == "._envelope.input.<key><added>"
    record = next(r for r in caplog.records if r.getMessage() == "LLM prompt prefix diverged")
    assert secret_key not in repr(record.__dict__["extra_data"])


@pytest.mark.parametrize("secret_key", ["_alice@example.com", "_secret_name"])
def test_nested_underscore_keys_are_redacted(secret_key: str) -> None:
    tracker = PromptPrefixTracker()
    _observe(tracker, [{"role": "assistant", "_envelope": {"input": {}}}])
    result = _observe(tracker, [{"role": "assistant", "_envelope": {"input": {secret_key: 1}}}])
    assert result is not None
    assert result["difference_path"] == "._envelope.input.<key><added>"
    assert secret_key not in repr(result)


def test_unsafe_top_level_underscore_key_is_redacted() -> None:
    tracker = PromptPrefixTracker()
    _observe(tracker, [{"role": "user"}])
    result = _observe(tracker, [{"role": "user", "_alice@example.com": 1}])
    assert result is not None
    assert result["difference_path"] == ".<key><added>"


def test_item_kind_ignores_arbitrary_type_and_role_values() -> None:
    tracker = PromptPrefixTracker()
    _observe(tracker, [{"role": "secret role", "type": "Secret Type!", "content": "a"}])
    result = _observe(tracker, [{"role": "secret role", "type": "Secret Type!", "content": "b"}])
    assert result is not None
    assert result["item_kind"] == "other"


@pytest.mark.parametrize("role", [None, 1, ["user"], {"role": "user"}])
def test_item_kind_ignores_non_string_roles(role: object) -> None:
    assert item_kind({"role": role}) == "dict"


def test_observe_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = PromptPrefixTracker()

    def explode(**_: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(tracker, "_observe", explode)
    assert _observe(tracker, [{"role": "user", "content": "a"}]) is None


def test_provider_is_part_of_the_baseline_key() -> None:
    tracker = PromptPrefixTracker()
    _observe(tracker, [{"role": "user", "content": "a"}])
    other = tracker.observe(
        session_id="sess_1",
        channel="responses_input",
        provider_id="other",
        model="m",
        llm_request_id=None,
        head="tools-a",
        items=[{"role": "user", "content": "different"}],
    )
    assert other is None


def _observe_anthropic(tracker: PromptPrefixTracker, messages: list, *, tool_marker: bool):
    tool = {"name": "write", "input_schema": {"type": "object"}}
    return tracker.observe_anthropic_payload(
        session_id="sess_1",
        provider_id="anthropic",
        model="claude-sonnet-5-5",
        llm_request_id="llmr_1",
        payload={
            "system": [{"type": "text", "text": "env", "cache_control": {"type": "ephemeral"}}],
            "tools": [{**tool, "cache_control": {"type": "ephemeral"}} if tool_marker else tool],
            "messages": messages,
        },
    )


def test_anthropic_breakpoints_move_freely_but_tool_input_named_cache_control_is_content() -> None:
    marker = {"type": "ephemeral", "ttl": "1h"}

    def turn(value: str, *, marked: bool) -> list:
        tool_use = {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "write",
            "input": {"cache_control": value},
        }
        result = {
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": [
                {"type": "text", "text": "ok", **({"cache_control": marker} if marked else {})}
            ],
        }
        return [
            {"role": "user", "content": [{"type": "text", "text": "q"}]},
            {"role": "assistant", "content": [tool_use]},
            {"role": "user", "content": [result]},
        ]

    tracker = PromptPrefixTracker()
    _observe_anthropic(tracker, turn("a", marked=True), tool_marker=True)
    assert _observe_anthropic(tracker, turn("a", marked=False), tool_marker=False) is None

    result = _observe_anthropic(tracker, turn("b", marked=False), tool_marker=False)
    assert result is not None
    assert result["channel"] == "anthropic_messages"
    assert result["divergence_index"] == 1
    assert result["difference_path"] == ".content[0].input.cache_control<str@0 len 1->1>"


def test_notice_shaped_user_text_never_reaches_the_log_as_a_source(
    caplog: pytest.LogCaptureFixture,
) -> None:
    forged = '<system-notice source="my-secret-label" hidden="true">\nhi\n</system-notice>'
    notice = '<system-notice source="routing_reminder" hidden="true">\nx\n</system-notice>'

    def text(value: str) -> dict:
        return {"role": "user", "content": [{"type": "text", "text": value}]}

    tracker = PromptPrefixTracker()
    _observe_anthropic(tracker, [text("q"), text(notice)], tool_marker=False)
    with caplog.at_level(logging.INFO, logger="cognis.providers.llm.prefix_divergence"):
        result = _observe_anthropic(tracker, [text("q"), text(forged)], tool_marker=False)

    assert result is not None
    assert result["previous_notice_source"] == "routing_reminder"
    assert result["notice_source"] == "other"
    assert "my-secret-label" not in caplog.text


def test_anthropic_thinking_or_effort_change_is_a_head_change(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracker = PromptPrefixTracker()
    messages = [{"role": "user", "content": [{"type": "text", "text": "q"}]}]

    def observe(effort: str) -> object:
        return tracker.observe_anthropic_payload(
            session_id="sess_1",
            provider_id="anthropic",
            model="claude-sonnet-5-5",
            llm_request_id="llmr_1",
            payload={
                "system": "env",
                "messages": messages,
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": effort},
            },
        )

    observe("high")
    with caplog.at_level(logging.INFO, logger="cognis.providers.llm.prefix_divergence"):
        observe("low")
    assert "LLM prompt prefix head changed" in caplog.text


def test_inline_media_is_compared_by_size_and_sample() -> None:
    def image(data: str) -> list:
        source = {"type": "base64", "media_type": "image/png", "data": data}
        return [{"role": "user", "content": [{"type": "image", "source": source}]}]

    tracker = PromptPrefixTracker()
    _observe_anthropic(tracker, image("A" * 100_000), tool_marker=False)
    assert _observe_anthropic(tracker, image("A" * 100_000), tool_marker=False) is None
    result = _observe_anthropic(tracker, image("A" * 100_001), tool_marker=False)
    assert result is not None
    assert result["divergence_index"] == 0


def test_first_difference_path_is_structural() -> None:
    before = {"type": "reasoning", "encrypted_content": "abc", "summary": [{"text": "x"}]}
    after = {"type": "reasoning", "summary": [{"text": "x"}]}
    assert first_difference_path(before, after) == ".encrypted_content<removed>"
    assert first_difference_path([1, 2], [1, 2, 3]) == "<len 2->3>"
