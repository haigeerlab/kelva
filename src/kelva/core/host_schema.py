"""Fail-closed whitelist schema parsers for three hosts and delegate config (zero I/O)."""

from __future__ import annotations

import importlib
import json
from dataclasses import dataclass, field
from typing import Any

from kelva.core.models import DiagnosticFinding, HostId, HostSchemaStatus
from kelva.core.toml_fallback import (
    _parse_toml_py310_fallback,
    _TomlSyntaxError,
    _TomlUnsupportedError,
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
