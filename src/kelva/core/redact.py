"""Pure static privacy/secret detection and redaction (zero I/O)."""

from __future__ import annotations

import re
from typing import Any

from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, KelvaError

_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("unix_users_path", re.compile(r"/Users/[A-Za-z0-9._-]+(?:/[^\s\"'`)>,;]+)*"), "<HOME>"),
    ("unix_home_path", re.compile(r"/home/[A-Za-z0-9._-]+(?:/[^\s\"'`)>,;]+)*"), "<HOME>"),
    ("windows_abs_path", re.compile(r"[A-Za-z]:\\(?:[^\s\"'`)>,;\\]+\\?)+"), "<HOME>"),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "<REDACTED_TOKEN>"),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "<REDACTED_TOKEN>"),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "<REDACTED_KEY>"),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "<REDACTED_KEY>"),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "<REDACTED_TOKEN>"),
    (
        "private_key_block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"),
        "<REDACTED_PRIVATE_KEY>",
    ),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE), "Bearer <REDACTED_TOKEN>"),
    (
        "secret_assignment",
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|password|secret)\b"
            r"(\s*[:=]\s*[\"']?)([^\s\"',;\}]{8,})([\"']?)"
        ),
        r"\1\2<REDACTED>\4",
    ),
)


def find_private_leaks(text: str) -> tuple[str, ...]:
    """Return matched privacy/secret rule names without echoing matched values."""
    matched: list[str] = []
    for name, pattern, _ in _LEAK_PATTERNS:
        if pattern.search(text):
            matched.append(name)
    return tuple(matched)


def assert_no_private_leak(text: str, *, context: str = "content") -> None:
    """Raise MF_PRIVACY_LEAK if text contains local absolute paths or secrets."""
    rules = find_private_leaks(text)
    if rules:
        joined = ", ".join(rules)
        raise KelvaError(
            "MF_PRIVACY_LEAK",
            f"Privacy or secret pattern detected in {context}: {joined}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
            details={"rules": list(rules), "context": context},
        )


def redact_text(text: str) -> str:
    """Replace local absolute paths and secret tokens with safe placeholders."""
    result = text
    for _, pattern, replacement in _LEAK_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_value(value: Any) -> Any:
    """Recursively redact strings inside nested JSON-compatible structures."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return value
