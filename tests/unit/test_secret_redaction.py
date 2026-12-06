"""Credential redaction for program tool output: overlaps, chunking, truncation."""

from __future__ import annotations

from cognis.guardrails_redaction import (
    SecretStreamRedactor,
    contains_secret_value,
    redact_secret_text,
    redact_secret_values,
)

# The end of the first credential is the start of the second.
_FIRST = "abcXYZ12"
_SECOND = "XYZ12qrs"
_TEXT = "pre abcXYZ12qrs post"


def test_overlapping_credentials_are_redacted_as_one_range() -> None:
    assert redact_secret_values(_TEXT, [_FIRST, _SECOND]) == "pre [REDACTED:secret] post"


def test_stream_split_anywhere_releases_no_credential_fragment() -> None:
    for split in range(len(_TEXT) + 1):
        redactor = SecretStreamRedactor([_FIRST, _SECOND])
        released = redactor.feed(_TEXT[:split]) + redactor.feed(_TEXT[split:]) + redactor.flush()
        assert released == "pre [REDACTED:secret] post", split


def test_a_truncated_stream_does_not_release_a_credential_prefix() -> None:
    redactor = SecretStreamRedactor([_FIRST])
    released = redactor.feed("pre abcX")

    assert released + redactor.flush(truncated=True) == "pre [REDACTED:secret]"


def test_truncation_inside_an_overlapping_credential_releases_no_fragment() -> None:
    cut = "pre abcXYZ12qr"
    redactor = SecretStreamRedactor([_FIRST, _SECOND])
    streamed = redactor.feed(cut) + redactor.flush(truncated=True)

    assert streamed == "pre [REDACTED:secret]"
    assert redact_secret_text(cut, [_FIRST, _SECOND], truncated=True) == "pre [REDACTED:secret]"


def test_a_credential_equal_to_the_placeholder_is_still_detected() -> None:
    assert contains_secret_value({"note": "[REDACTED:secret]"}, ["[REDACTED:secret]"])
    assert contains_secret_value([84213977], ["84213977"])
    assert not contains_secret_value({"note": "nothing"}, ["84213977"])
