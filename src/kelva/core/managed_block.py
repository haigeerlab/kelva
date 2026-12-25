"""Inline managed block rendering, sentinel parsing, tamper detection, and replacement."""

from __future__ import annotations

import hashlib
import re

from kelva.core.models import (
    EXIT_BLOCK_OR_PROTOCOL,
    MANAGED_BLOCK_MAX_LINES,
    BlockInspection,
    KelvaError,
    ManagedBlock,
    ManagedBlockError,
)
from kelva.core.redact import assert_no_private_leak

_BEGIN_PREFIX = "<!-- kelva:managed:begin"
_END_LITERAL = "<!-- kelva:managed:end -->"
_BEGIN_RE = re.compile(
    r"^<!-- kelva:managed:begin version=(?P<version>[0-9A-Za-z._-]+) "
    r"sha256=(?P<sha256>[0-9a-f]{16}) profile=(?P<profile>[0-9A-Za-z._:,-]+) -->$"
)
_END_RE = re.compile(r"^<!-- kelva:managed:end -->$")
_LOOSE_SENTINEL_RE = re.compile(r"kelva:managed:(?:begin|end)")


def compute_block_sha256(body_text: str, *, version: str, profile_label: str) -> str:
    """Compute the 16-hex tamper-detection digest over header attrs and LF-normalized body."""
    normalized_body = body_text.replace("\r\n", "\n").replace("\r", "\n")
    payload = f"version={version}\nprofile={profile_label}\n---\n{normalized_body}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_managed_block(
    body_lines: tuple[str, ...] | list[str],
    *,
    version: str,
    profile_label: str,
) -> ManagedBlock:
    """Build and validate a canonical LF-delimited managed block (<= 30 lines total)."""
    normalized_lines = [line.replace("\r\n", "\n").replace("\r", "\n") for line in body_lines]
    if any("\n" in line for line in normalized_lines):
        raise KelvaError(
            "MF_SCHEMA_INVALID",
            "Managed block body lines must not contain embedded newlines",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    if any(_LOOSE_SENTINEL_RE.search(line) for line in normalized_lines):
        raise KelvaError(
            "MF_BLOCK_MALFORMED",
            "Managed block body must not contain sentinel markers",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    body_text = "\n".join(normalized_lines)
    digest = compute_block_sha256(body_text, version=version, profile_label=profile_label)
    header = f"<!-- kelva:managed:begin version={version} sha256={digest} profile={profile_label} -->"
    all_lines = [header, *normalized_lines, _END_LITERAL]
    if len(all_lines) > MANAGED_BLOCK_MAX_LINES:
        raise KelvaError(
            "MF_BLOCK_OVER_BUDGET",
            f"Managed block has {len(all_lines)} lines (limit: {MANAGED_BLOCK_MAX_LINES})",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
            details={"lineCount": len(all_lines), "limit": MANAGED_BLOCK_MAX_LINES},
        )
    text = "\n".join(all_lines)
    assert_no_private_leak(text, context="managed_block")
    return ManagedBlock(
        text=text,
        line_count=len(all_lines),
        sha256=digest,
        version=version,
        profile_label=profile_label,
    )


def _iter_lines_with_spans(content: str) -> list[tuple[int, int, str]]:
    """Return (start_offset, end_offset_without_eol, text_without_eol) per line."""
    lines: list[tuple[int, int, str]] = []
    pos = 0
    length = len(content)
    while pos < length:
        nl = content.find("\n", pos)
        if nl == -1:
            raw = content[pos:]
            stripped = raw[:-1] if raw.endswith("\r") else raw
            lines.append((pos, pos + len(stripped), stripped))
            break
        raw = content[pos:nl]
        stripped = raw[:-1] if raw.endswith("\r") else raw
        lines.append((pos, pos + len(stripped), stripped))
        pos = nl + 1
    return lines


def _detect_eol(content: str) -> str:
    if "\r\n" in content:
        return "\r\n"
    return "\n"


def inspect_managed_block(content: str) -> BlockInspection:
    """Inspect a rule file for an inline Kelva managed block."""
    spans = _iter_lines_with_spans(content)
    begin_indices: list[int] = []
    end_indices: list[int] = []
    other_indices: list[int] = []

    for idx, (_, _, line) in enumerate(spans):
        stripped = line.strip()
        if stripped.startswith(_BEGIN_PREFIX):
            begin_indices.append(idx)
        elif stripped.startswith("<!-- kelva:managed:end"):
            end_indices.append(idx)
        elif _LOOSE_SENTINEL_RE.search(line):
            other_indices.append(idx)

    if not begin_indices and not end_indices and not other_indices:
        return BlockInspection(status="ABSENT")

    if other_indices:
        return BlockInspection(status="MALFORMED", reason="unexpected managed sentinel fragment")

    if len(begin_indices) != 1 or len(end_indices) != 1:
        return BlockInspection(status="MALFORMED", reason="expected exactly one begin/end sentinel pair")

    b_idx = begin_indices[0]
    e_idx = end_indices[0]
    if b_idx >= e_idx:
        return BlockInspection(status="MALFORMED", reason="end sentinel appears before begin sentinel")

    begin_match = _BEGIN_RE.match(spans[b_idx][2].strip())
    end_match = _END_RE.match(spans[e_idx][2].strip())
    if begin_match is None or end_match is None:
        return BlockInspection(status="MALFORMED", reason="sentinel header or footer syntax invalid")

    version = begin_match.group("version")
    declared = begin_match.group("sha256")
    profile_label = begin_match.group("profile")
    body_lines = [spans[i][2] for i in range(b_idx + 1, e_idx)]
    computed = compute_block_sha256("\n".join(body_lines), version=version, profile_label=profile_label)

    start_offset = spans[b_idx][0]
    end_offset = spans[e_idx][1]
    raw_block = content[start_offset:end_offset]

    if computed != declared:
        return BlockInspection(
            status="TAMPERED",
            start_offset=start_offset,
            end_offset=end_offset,
            raw_block=raw_block,
            version=version,
            declared_sha256=declared,
            computed_sha256=computed,
            profile_label=profile_label,
            reason="managed block digest mismatch",
        )

    return BlockInspection(
        status="CLEAN",
        start_offset=start_offset,
        end_offset=end_offset,
        raw_block=raw_block,
        version=version,
        declared_sha256=declared,
        computed_sha256=computed,
        profile_label=profile_label,
    )


def replace_managed_block(content: str, block: ManagedBlock | None) -> str:
    """Idempotently append, replace, or remove a clean managed block preserving outer bytes."""
    inspection = inspect_managed_block(content)
    if inspection.status == "TAMPERED":
        raise ManagedBlockError(
            "MF_BLOCK_TAMPERED",
            "Existing managed block was modified manually; refusing to overwrite",
            inspection=inspection,
        )
    if inspection.status == "MALFORMED":
        raise ManagedBlockError(
            "MF_BLOCK_MALFORMED",
            f"Existing managed block sentinels are malformed: {inspection.reason}",
            inspection=inspection,
        )

    eol = _detect_eol(content)
    block_eol = block.text.replace("\n", eol) if block is not None else None

    if inspection.status == "ABSENT":
        if block_eol is None:
            return content
        if not content:
            return block_eol + eol
        if content.endswith(("\n", "\r")):
            return content + eol + block_eol + eol
        return content + eol + block_eol

    assert inspection.start_offset is not None and inspection.end_offset is not None
    prefix = content[: inspection.start_offset]
    suffix = content[inspection.end_offset :]

    if block_eol is not None:
        return prefix + block_eol + suffix

    # Remove cleanly while restoring the exact pre-install trailing newline shape
    # and preserving the line boundary when user content exists on both sides.
    if not prefix and suffix in ("", eol):
        return ""
    if suffix.startswith(eol):
        stripped_suffix = suffix[len(eol) :]
        if not stripped_suffix and prefix.endswith(eol):
            return prefix[: -len(eol)]
        return prefix + stripped_suffix
    if not suffix and prefix.endswith(eol):
        return prefix[: -len(eol)]
    return prefix + suffix
