"""Strict Python 3.10 TOML fallback parser for Codex config.toml (zero I/O)."""

from __future__ import annotations

import re
from typing import Any

_INT_RE = re.compile(r"^[+-]?\d+$")
_BASE_INT_RE = re.compile(r"^0(?:x[0-9a-fA-F]+|o[0-7]+|b[01]+)$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?$|^[+-]?\d+[eE][+-]?\d+$|^[+-]?(?:inf|nan)$")
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})?)?$"
    r"|^\d{2}:\d{2}:\d{2}(?:\.\d+)?$"
)


class _TomlSyntaxError(ValueError):
    """Syntax corruption in TOML input."""


class _TomlUnsupportedError(ValueError):
    """Unsupported TOML construct under Python 3.10 fallback."""


def _strip_toml_comment_outside_quotes(line: str) -> str:
    in_q: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if in_q == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
        elif in_q == "'":
            if ch == "'":
                in_q = None
        else:
            if ch in ('"', "'"):
                in_q = ch
            elif ch == "#":
                return line[:idx].strip()
    if in_q is not None:
        raise _TomlSyntaxError("unclosed TOML string")
    return line.strip()


_TOML_SIMPLE_ESCAPES: dict[str, str] = {
    "b": "\b",
    "t": "\t",
    "n": "\n",
    "f": "\f",
    "r": "\r",
    '"': '"',
    "\\": "\\",
}
_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")


def _decode_toml_basic_string(inner: str) -> str:
    """Decode TOML 1.0 basic-string escape sequences strictly."""
    out: list[str] = []
    idx = 0
    length = len(inner)
    while idx < length:
        ch = inner[idx]
        if ch != "\\":
            out.append(ch)
            idx += 1
            continue
        if idx + 1 >= length:
            raise _TomlSyntaxError("dangling backslash in TOML basic string")
        esc = inner[idx + 1]
        if esc in _TOML_SIMPLE_ESCAPES:
            out.append(_TOML_SIMPLE_ESCAPES[esc])
            idx += 2
        elif esc in ("u", "U"):
            width = 4 if esc == "u" else 8
            hex_part = inner[idx + 2 : idx + 2 + width]
            if len(hex_part) != width or not _HEX_RE.match(hex_part):
                raise _TomlSyntaxError(f"invalid TOML unicode escape '\\{esc}{hex_part}'")
            codepoint = int(hex_part, 16)
            if 0xD800 <= codepoint <= 0xDFFF or codepoint > 0x10FFFF:
                raise _TomlSyntaxError(f"invalid TOML unicode scalar value U+{codepoint:X}")
            out.append(chr(codepoint))
            idx += 2 + width
        else:
            raise _TomlSyntaxError(f"unsupported TOML escape sequence '\\{esc}'")
    return "".join(out)


def _parse_toml_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        raise _TomlSyntaxError("empty TOML value")
    if s == "true":
        return True
    if s == "false":
        return False
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        inner = s[1:-1]
        if s[0] == '"':
            return _decode_toml_basic_string(inner)
        return inner
    if _INT_RE.match(s.replace("_", "")):
        return int(s.replace("_", ""))
    if _FLOAT_RE.match(s.replace("_", "")):
        return float(s.replace("_", ""))
    if s.startswith("[") and s.endswith("]"):
        return _parse_inline_toml_array(s)
    if s.startswith("{") and s.endswith("}"):
        return _parse_inline_toml_dict(s)
    raise _TomlSyntaxError(f"invalid TOML scalar: {s!r}")


def _split_top_level_commas(inner: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_q: str | None = None
    escaped = False
    depth = 0
    for ch in inner:
        if in_q == '"':
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
            continue
        if in_q == "'":
            cur.append(ch)
            if ch == "'":
                in_q = None
            continue
        if ch in ('"', "'"):
            in_q = ch
            cur.append(ch)
        elif ch in "{[":
            depth += 1
            cur.append(ch)
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                raise _TomlSyntaxError("unbalanced inline TOML brackets")
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if in_q is not None or depth != 0:
        raise _TomlSyntaxError("unclosed inline TOML value")
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return [p for p in parts if p]


def _split_toml_kv(line: str) -> tuple[str, str]:
    in_q: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if in_q == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
        elif in_q == "'":
            if ch == "'":
                in_q = None
        else:
            if ch in ('"', "'"):
                in_q = ch
            elif ch == "=":
                return line[:idx].strip(), line[idx + 1 :].strip()
    raise _TomlSyntaxError("missing '=' in TOML assignment")


def _parse_inline_toml_array(raw: str) -> list[Any]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    return [_parse_toml_scalar(item) for item in _split_top_level_commas(inner)]


def _parse_inline_toml_dict(raw: str) -> dict[str, Any]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return {}
    out: dict[str, Any] = {}
    for item in _split_top_level_commas(inner):
        k, v = _split_toml_kv(item)
        key_segs = _split_toml_table_path(k)
        val = _parse_toml_scalar(v)
        _set_nested_toml_value(out, key_segs, val)
    return out


def _split_toml_table_path(sec: str) -> list[str]:
    segs: list[str] = []
    cur: list[str] = []
    in_q: str | None = None
    escaped = False
    for ch in sec:
        if in_q == '"':
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
            continue
        if in_q == "'":
            cur.append(ch)
            if ch == "'":
                in_q = None
            continue
        if ch in ('"', "'"):
            in_q = ch
            cur.append(ch)
        elif ch == ".":
            part = "".join(cur).strip()
            if not part:
                raise _TomlSyntaxError("empty TOML table path segment")
            segs.append(_parse_toml_key_segment(part))
            cur = []
        else:
            cur.append(ch)
    if in_q is not None:
        raise _TomlSyntaxError("unclosed quote in TOML table header")
    tail = "".join(cur).strip()
    if not tail:
        raise _TomlSyntaxError("empty TOML table path segment")
    segs.append(_parse_toml_key_segment(tail))
    return segs


def _parse_toml_key_segment(part: str) -> str:
    if len(part) >= 2 and part[0] == part[-1] and part[0] in ('"', "'"):
        inner = part[1:-1]
        if part[0] == '"':
            return _decode_toml_basic_string(inner)
        return inner
    if not re.match(r"^[A-Za-z0-9_-]+$", part):
        raise _TomlSyntaxError(f"invalid bare TOML key: {part!r}")
    return part


def _set_nested_toml_value(root: dict[str, Any], path: list[str], val: Any) -> None:
    cur = root
    for seg in path[:-1]:
        nxt = cur.get(seg)
        if nxt is None:
            nxt = {}
            cur[seg] = nxt
        elif not isinstance(nxt, dict):
            raise _TomlSyntaxError(f"conflicting non-table segment {seg!r}")
        cur = nxt
    leaf = path[-1]
    if leaf in cur:
        raise _TomlSyntaxError(f"duplicate TOML key {leaf!r}")
    cur[leaf] = val


def _toml_bracket_delta(fragment: str) -> int:
    delta = 0
    in_q: str | None = None
    escaped = False
    for ch in fragment:
        if in_q == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_q = None
        elif in_q == "'":
            if ch == "'":
                in_q = None
        else:
            if ch in ('"', "'"):
                in_q = ch
            elif ch == "#":
                break
            elif ch == "[":
                delta += 1
            elif ch == "]":
                delta -= 1
    return delta


def _find_ml_close(line: str, delim: str) -> int:
    pos = 0
    while pos < len(line):
        idx = line.find(delim, pos)
        if idx == -1:
            return -1
        if delim == '"""':
            bs = 0
            k = idx - 1
            while k >= 0 and line[k] == "\\":
                bs += 1
                k -= 1
            if bs % 2 == 1:
                pos = idx + 3
                continue
        return idx
    return -1


def _validate_non_relevant_toml_value(raw: str) -> None:
    s = raw.strip()
    if not s:
        raise _TomlSyntaxError("empty TOML value")
    if s in ("true", "false"):
        return
    if s[0] in ('"', "'"):
        _parse_toml_scalar(s)
        return
    if s.startswith("["):
        if not s.endswith("]"):
            raise _TomlSyntaxError("unclosed inline TOML array")
        inner_arr = s[1:-1].strip()
        if inner_arr:
            for item in _split_top_level_commas(inner_arr):
                _validate_non_relevant_toml_value(item)
        return
    if s.startswith("{"):
        if not s.endswith("}"):
            raise _TomlSyntaxError("incomplete inline TOML table")
        inner_tbl = s[1:-1].strip()
        if inner_tbl:
            for item in _split_top_level_commas(inner_tbl):
                k, v = _split_toml_kv(item)
                _split_toml_table_path(k)
                _validate_non_relevant_toml_value(v)
        return
    compact = s.replace("_", "")
    if _INT_RE.match(compact) or _BASE_INT_RE.match(compact) or _FLOAT_RE.match(compact):
        return
    if _ISO_DATETIME_RE.match(s):
        return
    raise _TomlSyntaxError(f"invalid TOML scalar: {s!r}")


def _parse_toml_py310_fallback(text: str) -> dict[str, Any]:
    """Strict Python 3.10 TOML parser for Codex config.toml white-listed keys."""
    root_doc: dict[str, Any] = {}
    current_path: list[str] = []
    explicit_tables: set[tuple[str, ...]] = set()
    in_ml_delim: str | None = None
    array_depth = 0
    array_buf: list[str] = []

    for raw_line in text.splitlines():
        if array_depth > 0:
            cleaned_arr_line = _strip_toml_comment_outside_quotes(raw_line)
            array_depth += _toml_bracket_delta(cleaned_arr_line)
            if array_depth < 0:
                raise _TomlSyntaxError("unbalanced TOML array brackets")
            if cleaned_arr_line:
                array_buf.append(cleaned_arr_line)
            if array_depth == 0:
                joined_arr = " ".join(array_buf)
                array_buf = []
                if not joined_arr.endswith("]"):
                    raise _TomlSyntaxError("unexpected trailing tokens after TOML array")
                _validate_non_relevant_toml_value(joined_arr)
            continue

        if in_ml_delim is not None:
            close_idx = _find_ml_close(raw_line, in_ml_delim)
            if close_idx != -1:
                in_ml_delim = None
                rest = _strip_toml_comment_outside_quotes(raw_line[close_idx + 3 :])
                if rest:
                    raise _TomlSyntaxError("unexpected trailing tokens after multiline string")
            continue

        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if stripped.startswith("["):
            cleaned = _strip_toml_comment_outside_quotes(stripped)
            if not cleaned.endswith("]"):
                raise _TomlSyntaxError("unclosed TOML table header")
            is_array = cleaned.startswith("[[") and cleaned.endswith("]]")
            sec = (cleaned[2:-2] if is_array else cleaned[1:-1]).strip()
            current_path = _split_toml_table_path(sec)
            if is_array:
                if current_path and current_path[0] == "plugins":
                    raise _TomlUnsupportedError("array-of-tables under [plugins] is unsupported")
                continue
            table_key = tuple(current_path)
            if table_key in explicit_tables:
                raise _TomlSyntaxError(f"duplicate TOML table header {'.'.join(current_path)!r}")
            explicit_tables.add(table_key)
            cur = root_doc
            for seg in current_path:
                nxt = cur.get(seg)
                if nxt is None:
                    nxt = {}
                    cur[seg] = nxt
                elif not isinstance(nxt, dict):
                    raise _TomlSyntaxError(f"conflicting table header {seg!r}")
                cur = nxt
            continue

        raw_key, raw_rhs = _split_toml_kv(stripped)
        key_path = _split_toml_table_path(raw_key)
        full_path = current_path + key_path
        is_relevant = (
            (len(full_path) == 1 and full_path[0] in ("approval_policy", "sandbox_mode"))
            or (full_path and full_path[0] == "plugins")
        )

        val: Any
        matched_ml = False
        for ml in ('"""', "'''"):
            if raw_rhs.startswith(ml):
                matched_ml = True
                tail = raw_rhs[3:]
                close_idx = _find_ml_close(tail, ml)
                if close_idx == -1:
                    if is_relevant:
                        raise _TomlUnsupportedError("multiline string in whitelisted key is unsupported")
                    in_ml_delim = ml
                    val = ""
                else:
                    after = _strip_toml_comment_outside_quotes(tail[close_idx + 3 :])
                    if after:
                        raise _TomlSyntaxError("unexpected tokens after multiline string")
                    inner_ml = tail[:close_idx]
                    val = _decode_toml_basic_string(inner_ml) if ml == '"""' else inner_ml
                break
        if matched_ml:
            if is_relevant:
                _set_nested_toml_value(root_doc, full_path, val)
            continue

        rhs_lstrip = raw_rhs.lstrip()
        if rhs_lstrip.startswith("["):
            delta = _toml_bracket_delta(raw_rhs)
            if delta < 0:
                raise _TomlSyntaxError("unbalanced TOML array brackets")
            if delta > 0:
                if is_relevant:
                    raise _TomlUnsupportedError("multiline array in whitelisted key is unsupported")
                array_depth = delta
                array_buf = [_strip_toml_comment_outside_quotes(raw_rhs)]
                continue
            rhs_clean = _strip_toml_comment_outside_quotes(raw_rhs)
            if not rhs_clean.endswith("]"):
                raise _TomlSyntaxError("unexpected trailing tokens after TOML array")
            if not is_relevant:
                _validate_non_relevant_toml_value(rhs_clean)
                continue
            val = _parse_inline_toml_array(rhs_clean)
        elif rhs_lstrip.startswith("{"):
            rhs_clean = _strip_toml_comment_outside_quotes(raw_rhs)
            if not rhs_clean.endswith("}"):
                if is_relevant:
                    raise _TomlUnsupportedError("multiline inline table in whitelisted key is unsupported")
                raise _TomlSyntaxError("incomplete inline TOML table")
            if not is_relevant:
                _validate_non_relevant_toml_value(rhs_clean)
                continue
            val = _parse_inline_toml_dict(rhs_clean)
        else:
            rhs_clean = _strip_toml_comment_outside_quotes(raw_rhs)
            if not is_relevant:
                _validate_non_relevant_toml_value(rhs_clean)
                continue
            val = _parse_toml_scalar(rhs_clean)

        _set_nested_toml_value(root_doc, full_path, val)

    if in_ml_delim is not None or array_depth != 0:
        raise _TomlSyntaxError("unclosed multiline TOML value")
    return root_doc
