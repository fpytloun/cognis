"""Redact complete runtime evidence before any lossy projection.

This is a transport boundary, not a logger or an authorization classifier.
Credential-bearing strings are withheld in full: truncating them first can
destroy the syntax needed by downstream redactors.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.parse
from collections.abc import Iterable
from typing import Any

_SENSITIVE_KEYS = {
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "auth",
    "authorization",
    "credential",
    "credentials",
    "cookie",
    "set-cookie",
}
_CREDENTIAL_TEXT = re.compile(
    r"(?<!\S)(?:--user(?:=|\s+)|-u\s*)['\"]?[^:\s'\"]*:|"
    r"(?i:Bearer\s+\S+|Basic\s+\S+)|"
    r"(?i:(?:password|passwd|api[_-]?key|api[_-]?secret|access[_-]?token|auth[_-]?token|secret[_-]?key)\s*[:=])|"
    r"(?:[a-z]+://)[^/\s]+:[^@\s]+@|"
    r"sk-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|gh[ps]_[A-Za-z0-9]{36,}|"
    r"github_pat_[A-Za-z0-9_]{22,}|glpat-[A-Za-z0-9_-]{20,}|xox[bpras]-[A-Za-z0-9-]+|"
    r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|"
    r"-----BEGIN (?:RSA )?PRIVATE KEY-----"
)
_ASSIGNMENT = re.compile(r"""(?<![\w])([A-Za-z_][\w.-]*)['"]?\s*[:=]""")
_AWS_SECRET = re.compile(r"(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])")


def _credential_key(key: str) -> bool:
    """Recognize credential components in environment, JSON and camel-case labels."""
    normalized = re.sub(r"([a-z])([A-Z])", r"\1_\2", key).lower()
    parts = set(re.split(r"[^a-z0-9]+", normalized))
    return normalized in _SENSITIVE_KEYS or bool(
        parts
        & {
            "password",
            "passwd",
            "pwd",
            "secret",
            "token",
            "credential",
            "credentials",
            "authorization",
            "cookie",
            "auth",
        }
        or "key" in parts
        and parts & {"api", "access", "private"}
    )


def _credential_scalar(value: str) -> bool:
    if _CREDENTIAL_TEXT.search(value) or any(
        _credential_key(match[1]) for match in _ASSIGNMENT.finditer(value)
    ):
        return True
    for match in _AWS_SECRET.finditer(value):
        candidate = match[0]
        if (
            not candidate.startswith("/")
            and candidate.count("/") <= 3
            and any(c.isupper() for c in candidate)
            and any(c.islower() for c in candidate)
            and any(c.isdigit() for c in candidate)
        ):
            return True
    return False


SECRET_VALUE_PLACEHOLDER = "[REDACTED:secret]"


def secret_value_forms(secret: str) -> set[str]:
    """Return the literal, URL-encoded, JSON-escaped and base64 forms of a secret.

    Other encodings, and a secret embedded in a larger encoded value, are not
    recognized; this is a leak reducer, not a security boundary.
    """
    if not secret:
        return set()
    raw = secret.encode("utf-8")
    forms = {
        secret,
        urllib.parse.quote(secret, safe=""),
        urllib.parse.quote_plus(secret),
        json.dumps(secret, ensure_ascii=False)[1:-1],
        json.dumps(secret)[1:-1],
        base64.b64encode(raw).decode("ascii"),
        base64.urlsafe_b64encode(raw).decode("ascii"),
    }
    forms |= {form.rstrip("=") for form in forms}
    return {form for form in forms if form}


def _secret_forms(secrets: Iterable[str]) -> list[str]:
    return sorted(
        {form for secret in secrets for form in secret_value_forms(secret)},
        key=len,
        reverse=True,
    )


def _secret_pattern(forms: list[str]) -> re.Pattern[str] | None:
    """A zero-width lookahead that finds a form at every position, overlaps included."""
    return re.compile("(?=(" + "|".join(map(re.escape, forms)) + "))") if forms else None


def _secret_spans(pattern: re.Pattern[str], text: str) -> list[tuple[int, int]]:
    """Return the merged ranges covered by any form, including overlapping ones."""
    spans: list[tuple[int, int]] = []
    for match in pattern.finditer(text):
        start, end = match.start(1), match.end(1)
        if spans and start < spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


def _replace_spans(text: str, spans: list[tuple[int, int]]) -> str:
    parts: list[str] = []
    position = 0
    for start, end in spans:
        parts.append(text[position:start])
        parts.append(SECRET_VALUE_PLACEHOLDER)
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _redact_text(text: str, forms: list[str], pattern: re.Pattern[str], *, truncated: bool) -> str:
    spans = _secret_spans(pattern, text)
    if truncated:
        # Text cut off in the middle of a secret ends with a prefix of a form,
        # possibly one that starts inside an earlier complete match.
        for size in range(min(len(text), len(forms[0]) - 1), 0, -1):
            if any(form.startswith(text[-size:]) for form in forms):
                start = len(text) - size
                while spans and spans[-1][1] > start:
                    start = min(start, spans.pop()[0])
                spans.append((start, len(text)))
                break
    return _replace_spans(text, spans)


def redact_secret_text(text: str, secrets: Iterable[str], *, truncated: bool = False) -> str:
    """Replace every known form of the secrets in a complete text.

    ``truncated`` marks text that may end in the middle of a secret; a tail
    that could continue into one is replaced as well.
    """
    forms = _secret_forms(secrets)
    pattern = _secret_pattern(forms)
    if pattern is None:
        return text
    return _redact_text(text, forms, pattern, truncated=truncated)


class SecretStreamRedactor:
    """Redact secret values from a text stream that arrives in arbitrary chunks.

    A chunk may end inside a secret. ``feed`` returns the redacted text that is
    safe to release and holds back the raw tail in which a secret could still
    start or continue; ``flush`` releases what is left once the stream ends.
    """

    def __init__(self, secrets: Iterable[str]) -> None:
        self._forms = _secret_forms(secrets)
        self._pattern = _secret_pattern(self._forms)
        self._hold = len(self._forms[0]) if self._forms else 0
        self._raw = ""

    def feed(self, text: str) -> str:
        """Add a chunk and return the redacted text that can be released now."""
        if self._pattern is None:
            return text
        raw = self._raw + text
        # A secret not yet complete starts within the last (longest form - 1)
        # characters. Hold those back, and also a complete secret that reaches
        # into them, because a later one may still overlap it.
        cut = max(0, len(raw) - (self._hold - 1))
        spans = _secret_spans(self._pattern, raw)
        for start, end in spans:
            if start < cut < end:
                cut = start
                break
        self._raw = raw[cut:]
        return _replace_spans(raw[:cut], [span for span in spans if span[1] <= cut])

    def flush(self, *, truncated: bool = False) -> str:
        """Return the held-back tail at the end of the stream.

        When the stream was cut off, a tail that could have continued into a
        secret is replaced as well.
        """
        raw, self._raw = self._raw, ""
        if self._pattern is None:
            return raw
        return _redact_text(raw, self._forms, self._pattern, truncated=truncated)


def redact_secret_values(value: Any, secrets: Iterable[str]) -> Any:
    """Replace every known form of the given secret values in a JSON-like value.

    A number whose digits contain a form is replaced by the placeholder string.
    """
    pattern = _secret_pattern(_secret_forms(secrets))
    if pattern is None:
        return value

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return _replace_spans(item, _secret_spans(pattern, item))
        if isinstance(item, int | float) and not isinstance(item, bool):
            return SECRET_VALUE_PLACEHOLDER if pattern.search(json.dumps(item)) else item
        if isinstance(item, dict):
            return {walk(key): walk(child) for key, child in item.items()}
        if isinstance(item, list):
            return [walk(child) for child in item]
        if isinstance(item, tuple):
            return tuple(walk(child) for child in item)
        return item

    return walk(value)


def contains_secret_value(value: Any, secrets: Iterable[str]) -> bool:
    """Whether any form of the given secrets occurs in a string or number of a JSON-like value."""
    pattern = _secret_pattern(_secret_forms(secrets))
    if pattern is None:
        return False

    def found(item: Any) -> bool:
        if isinstance(item, str):
            return pattern.search(item) is not None
        if isinstance(item, int | float) and not isinstance(item, bool):
            return pattern.search(json.dumps(item)) is not None
        if isinstance(item, dict):
            return any(found(key) or found(child) for key, child in item.items())
        if isinstance(item, list | tuple):
            return any(found(child) for child in item)
        return False

    return found(value)


def redact_runtime_evidence(value: Any) -> Any:
    """Return a redacted copy; never require closing quotes for credential detection."""
    if isinstance(value, str):
        return "[REDACTED:credential-bearing-text]" if _credential_scalar(value) else value
    if isinstance(value, dict):
        return {
            key: "[REDACTED:credential]"
            if _credential_key(str(key))
            else redact_runtime_evidence(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_runtime_evidence(item) for item in value]
    return value
