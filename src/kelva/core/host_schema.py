"""Fail-closed whitelist schema parsers for three hosts and delegate config (zero I/O)."""

from __future__ import annotations

import importlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from kelva.core.models import DiagnosticFinding, HostId, HostSchemaStatus

_INT_RE = re.compile(r"^[+-]?\d+$")
_BASE_INT_RE = re.compile(r"^0(?:x[0-9a-fA-F]+|o[0-7]+|b[01]+)$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?$|^[+-]?\d+[eE][+-]?\d+$|^[+-]?(?:inf|nan)$")
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})?)?$"
    r"|^\d{2}:\d{2}:\d{2}(?:\.\d+)?$"
)


@dataclass(frozen=True)
class ParsedPluginEntry:
    id: str
    enabled: bool | None = None
    version: str | None = None
    source: str | None = None
    load_error: bool = False


@dataclass(frozen=True)
class HostConfigResult:
    host: HostId
    schema_status: HostSchemaStatus
    plugins: dict[str, ParsedPluginEntry] = field(default_factory=dict)
    deny_rules: tuple[str, ...] = ()
    approval_policy: str | None = None
    sandbox_mode: str | None = None
    findings: tuple[DiagnosticFinding, ...] = ()


@dataclass(frozen=True)
class DelegateConfigResult:
    schema_status: HostSchemaStatus
    review_backend: str | None = None
    review_backend_by_host: dict[str, str] = field(default_factory=dict)
    findings: tuple[DiagnosticFinding, ...] = ()


def _corrupted(host: HostId, location: str, detail: str) -> DiagnosticFinding:
    return DiagnosticFinding(
        code="P2_CONFIG_CORRUPTED",
        severity="RED_BLOCK",
        host=host,
        location=location,
        summary=f"配置文件语法损坏：{detail}",
        remediation="先修复配置文件语法错误后再运行预检或安装（Fail-Closed）",
    )


def _unknown(host: HostId, location: str, detail: str) -> DiagnosticFinding:
    return DiagnosticFinding(
        code="P2_HOST_SCHEMA_UNKNOWN",
        severity="RED_BLOCK",
        host=host,
        location=location,
        summary=f"宿主配置 Schema 不符合白名单：{detail}",
        remediation="请人工核对宿主新版本配置结构并更新白名单后再运行",
    )


def _parse_json_object(raw_text: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Return (obj, corrupted_reason, unknown_reason)."""
    try:
        doc = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, f"JSON 解析失败（第 {exc.lineno} 行第 {exc.colno} 列）", None
    if not isinstance(doc, dict):
        return None, None, "顶层结构必须为 JSON 对象"
    return doc, None, None


def _extract_plugin_meta_fields(
    entry: dict[str, Any],
    plugin_id: str,
    host: HostId,
    location: str,
) -> tuple[ParsedPluginEntry | None, DiagnosticFinding | None]:
    enabled_raw = entry.get("enabled")
    if enabled_raw is not None and not isinstance(enabled_raw, bool):
        return None, _unknown(host, location, f"插件 '{plugin_id}' 的 enabled 必须为布尔值")
    version_raw = entry.get("version")
    if version_raw is not None and not isinstance(version_raw, str):
        return None, _unknown(host, location, f"插件 '{plugin_id}' 的 version 必须为字符串")
    source_raw = entry.get("source")
    if source_raw is not None and not isinstance(source_raw, str):
        return None, _unknown(host, location, f"插件 '{plugin_id}' 的 source 必须为字符串")
    status_raw = entry.get("status")
    load_error_raw = entry.get("loadError")
    has_load_error = (
        (isinstance(status_raw, str) and "failed to load" in status_raw.lower())
        or (isinstance(load_error_raw, str) and bool(load_error_raw.strip()))
        or (load_error_raw is True)
    )
    return (
        ParsedPluginEntry(
            id=plugin_id,
            enabled=enabled_raw,
            version=version_raw,
            source=source_raw,
            load_error=has_load_error,
        ),
        None,
    )


def parse_agy_config(raw_text: str | None, *, location: str = ".gemini/config/config.json") -> HostConfigResult:
    """Parse AGY config.json using strict whitelist extraction (drops userSettings etc.)."""
    if raw_text is None:
        return HostConfigResult(host="agy", schema_status="OPTIONAL")
    doc, corr, unk = _parse_json_object(raw_text)
    if corr:
        return HostConfigResult(host="agy", schema_status="FAIL", findings=(_corrupted("agy", location, corr),))
    if unk or doc is None:
        return HostConfigResult(
            host="agy", schema_status="FAIL", findings=(_unknown("agy", location, unk or "invalid root"),)
        )

    plugins_out: dict[str, ParsedPluginEntry] = {}
    if "plugins" in doc:
        raw_plugins = doc["plugins"]
        if not isinstance(raw_plugins, dict):
            return HostConfigResult(
                host="agy",
                schema_status="FAIL",
                findings=(_unknown("agy", location, "plugins 字段必须为对象"),),
            )
        for pid, entry in raw_plugins.items():
            if not isinstance(pid, str) or not isinstance(entry, dict):
                return HostConfigResult(
                    host="agy",
                    schema_status="FAIL",
                    findings=(_unknown("agy", location, "plugins 项必须为对象"),),
                )
            parsed, err = _extract_plugin_meta_fields(entry, pid, "agy", location)
            if err is not None or parsed is None:
                return HostConfigResult(host="agy", schema_status="FAIL", findings=(err,) if err else ())
            plugins_out[pid] = parsed
    # Drop entire doc; only whitelisted ParsedPluginEntry objects survive.
    return HostConfigResult(host="agy", schema_status="PASS", plugins=plugins_out)


def parse_claude_config(raw_text: str | None, *, location: str = ".claude/settings.json") -> HostConfigResult:
    """Parse Claude settings.json extracting only enabledPlugins and permissions.deny."""
    if raw_text is None:
        return HostConfigResult(host="claude", schema_status="OPTIONAL")
    doc, corr, unk = _parse_json_object(raw_text)
    if corr:
        return HostConfigResult(host="claude", schema_status="FAIL", findings=(_corrupted("claude", location, corr),))
    if unk or doc is None:
        return HostConfigResult(
            host="claude", schema_status="FAIL", findings=(_unknown("claude", location, unk or "invalid root"),)
        )

    plugins_out: dict[str, ParsedPluginEntry] = {}
    if "enabledPlugins" in doc:
        raw_ep = doc["enabledPlugins"]
        if not isinstance(raw_ep, dict):
            return HostConfigResult(
                host="claude",
                schema_status="FAIL",
                findings=(_unknown("claude", location, "enabledPlugins 必须为对象"),),
            )
        for pid, entry in raw_ep.items():
            if not isinstance(pid, str):
                return HostConfigResult(
                    host="claude",
                    schema_status="FAIL",
                    findings=(_unknown("claude", location, "enabledPlugins 键必须为字符串"),),
                )
            if isinstance(entry, bool):
                plugins_out[pid] = ParsedPluginEntry(id=pid, enabled=entry)
            elif isinstance(entry, dict):
                parsed, err = _extract_plugin_meta_fields(entry, pid, "claude", location)
                if err is not None or parsed is None:
                    return HostConfigResult(host="claude", schema_status="FAIL", findings=(err,) if err else ())
                plugins_out[pid] = parsed
            else:
                return HostConfigResult(
                    host="claude",
                    schema_status="FAIL",
                    findings=(_unknown("claude", location, f"enabledPlugins['{pid}'] 必须为布尔值或对象"),),
                )

    deny_rules: tuple[str, ...] = ()
    if "permissions" in doc:
        perms = doc["permissions"]
        if not isinstance(perms, dict):
            return HostConfigResult(
                host="claude",
                schema_status="FAIL",
                findings=(_unknown("claude", location, "permissions 必须为对象"),),
            )
        if "deny" in perms:
            raw_deny = perms["deny"]
            if not isinstance(raw_deny, list) or not all(isinstance(item, str) for item in raw_deny):
                return HostConfigResult(
                    host="claude",
                    schema_status="FAIL",
                    findings=(_unknown("claude", location, "permissions.deny 必须为字符串数组"),),
                )
            deny_rules = tuple(raw_deny)

    return HostConfigResult(host="claude", schema_status="PASS", plugins=plugins_out, deny_rules=deny_rules)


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


def _validate_non_relevant_toml_scalar(raw: str) -> None:
    s = raw.strip()
    if not s:
        raise _TomlSyntaxError("empty TOML value")
    if s in ("true", "false"):
        return
    if s[0] in ('"', "'"):
        _parse_toml_scalar(s)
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
    skip_array = False

    for raw_line in text.splitlines():
        if array_depth > 0:
            array_depth += _toml_bracket_delta(raw_line)
            if array_depth < 0:
                raise _TomlSyntaxError("unbalanced TOML array brackets")
            if array_depth == 0:
                skip_array = False
            continue

        if in_ml_delim is not None:
            pos = 0
            while pos < len(raw_line):
                idx = raw_line.find(in_ml_delim, pos)
                if idx == -1:
                    break
                if in_ml_delim == '"""':
                    bs = 0
                    k = idx - 1
                    while k >= 0 and raw_line[k] == "\\":
                        bs += 1
                        k -= 1
                    if bs % 2 == 1:
                        pos = idx + 3
                        continue
                in_ml_delim = None
                rest = _strip_toml_comment_outside_quotes(raw_line[idx + 3 :])
                if rest:
                    raise _TomlSyntaxError("unexpected trailing tokens after multiline string")
                break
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
                skip_array = True
                continue
            rhs_clean = _strip_toml_comment_outside_quotes(raw_rhs)
            if not rhs_clean.endswith("]"):
                raise _TomlSyntaxError("unexpected trailing tokens after TOML array")
            if not is_relevant:
                _split_top_level_commas(rhs_clean[1:-1])
                continue
            val = _parse_inline_toml_array(rhs_clean)
        elif rhs_lstrip.startswith("{"):
            rhs_clean = _strip_toml_comment_outside_quotes(raw_rhs)
            if not rhs_clean.endswith("}"):
                if is_relevant:
                    raise _TomlUnsupportedError("multiline inline table in whitelisted key is unsupported")
                raise _TomlSyntaxError("incomplete inline TOML table")
            if not is_relevant:
                inner_tbl = rhs_clean[1:-1].strip()
                if inner_tbl:
                    for item in _split_top_level_commas(inner_tbl):
                        k, _ = _split_toml_kv(item)
                        _split_toml_table_path(k)
                continue
            val = _parse_inline_toml_dict(rhs_clean)
        else:
            rhs_clean = _strip_toml_comment_outside_quotes(raw_rhs)
            if not is_relevant:
                _validate_non_relevant_toml_scalar(rhs_clean)
                continue
            val = _parse_toml_scalar(rhs_clean)

        _set_nested_toml_value(root_doc, full_path, val)

    if in_ml_delim is not None or array_depth != 0 or skip_array:
        raise _TomlSyntaxError("unclosed multiline TOML value")
    return root_doc


def _load_toml_document(text: str, *, force_py310_fallback: bool) -> dict[str, Any]:
    if not force_py310_fallback:
        try:
            tomllib_mod = importlib.import_module("tomllib")
        except ModuleNotFoundError:
            return _parse_toml_py310_fallback(text)
        try:
            doc = tomllib_mod.loads(text)
        except Exception as exc:
            raise _TomlSyntaxError(str(exc)) from exc
        if not isinstance(doc, dict):
            raise _TomlSyntaxError("TOML root must be a table")
        return doc
    return _parse_toml_py310_fallback(text)


def parse_codex_config(
    raw_text: str | None,
    *,
    location: str = ".codex/config.toml",
    force_py310_fallback: bool = False,
) -> HostConfigResult:
    """Parse Codex config.toml with stdlib tomllib (3.11+) or strict 3.10 fallback."""
    if raw_text is None:
        return HostConfigResult(host="codex", schema_status="OPTIONAL")
    try:
        doc = _load_toml_document(raw_text, force_py310_fallback=force_py310_fallback)
    except _TomlUnsupportedError as exc:
        return HostConfigResult(
            host="codex", schema_status="FAIL", findings=(_unknown("codex", location, str(exc)),)
        )
    except _TomlSyntaxError as exc:
        return HostConfigResult(
            host="codex", schema_status="FAIL", findings=(_corrupted("codex", location, str(exc)),)
        )

    approval_policy = doc.get("approval_policy")
    if approval_policy is not None and not isinstance(approval_policy, str):
        return HostConfigResult(
            host="codex",
            schema_status="FAIL",
            findings=(_unknown("codex", location, "approval_policy 必须为字符串"),),
        )
    sandbox_mode = doc.get("sandbox_mode")
    if sandbox_mode is not None and not isinstance(sandbox_mode, str):
        return HostConfigResult(
            host="codex",
            schema_status="FAIL",
            findings=(_unknown("codex", location, "sandbox_mode 必须为字符串"),),
        )

    plugins_out: dict[str, ParsedPluginEntry] = {}
    if "plugins" in doc:
        raw_plugins = doc["plugins"]
        if not isinstance(raw_plugins, dict):
            return HostConfigResult(
                host="codex",
                schema_status="FAIL",
                findings=(_unknown("codex", location, "[plugins] 必须为表"),),
            )
        for pid, entry in raw_plugins.items():
            if not isinstance(pid, str) or not isinstance(entry, dict):
                return HostConfigResult(
                    host="codex",
                    schema_status="FAIL",
                    findings=(_unknown("codex", location, f"[plugins.{pid}] 必须为表"),),
                )
            parsed, err = _extract_plugin_meta_fields(entry, pid, "codex", location)
            if err is not None or parsed is None:
                return HostConfigResult(host="codex", schema_status="FAIL", findings=(err,) if err else ())
            plugins_out[pid] = parsed

    return HostConfigResult(
        host="codex",
        schema_status="PASS",
        plugins=plugins_out,
        approval_policy=approval_policy,
        sandbox_mode=sandbox_mode,
    )


def parse_delegate_config(
    raw_text: str | None,
    *,
    location: str = ".config/delegate/config.json",
) -> DelegateConfigResult:
    """Parse delegate/config.json extracting only review_backend and review_backend_by_host."""
    if raw_text is None:
        return DelegateConfigResult(schema_status="OPTIONAL")
    doc, corr, unk = _parse_json_object(raw_text)
    if corr:
        return DelegateConfigResult(schema_status="FAIL", findings=(_corrupted("global", location, corr),))
    if unk or doc is None:
        return DelegateConfigResult(
            schema_status="FAIL", findings=(_unknown("global", location, unk or "invalid root"),)
        )

    backend = doc.get("review_backend")
    if backend is not None and not isinstance(backend, str):
        return DelegateConfigResult(
            schema_status="FAIL",
            findings=(_unknown("global", location, "review_backend 必须为字符串"),),
        )
    by_host: dict[str, str] = {}
    if "review_backend_by_host" in doc:
        raw_map = doc["review_backend_by_host"]
        if not isinstance(raw_map, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_map.items()
        ):
            return DelegateConfigResult(
                schema_status="FAIL",
                findings=(_unknown("global", location, "review_backend_by_host 必须为字符串映射"),),
            )
        by_host = dict(raw_map)
    return DelegateConfigResult(schema_status="PASS", review_backend=backend, review_backend_by_host=by_host)
