"""Pure validation for optional V1.1 ComponentInstallSpec blocks (zero I/O)."""

from __future__ import annotations

import re
from typing import Any

from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, ComponentInstallSpec, InstallDriver, KelvaError

_INSTALL_KEYS = frozenset(
    {
        "driver",
        "marketplaceName",
        "pluginName",
        "agySubdir",
        "claudeSubdir",
        "codexSubdir",
        "packageName",
        "entryBin",
        "postInstallNotes",
    }
)
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _err(msg: str) -> KelvaError:
    return KelvaError("MF_SCHEMA_INVALID", msg, exit_code=EXIT_BLOCK_OR_PROTOCOL)


def _req_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _err(f"Field '{label}' must be a non-empty string")
    return value.strip()


def _req_str_tuple(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise _err(f"Field '{label}' must be a list of non-empty strings")
    return tuple(item.strip() for item in value)


def parse_safe_ident(value: Any, label: str) -> str:
    ident = _req_str(value, label)
    if not _SAFE_IDENT_RE.match(ident):
        raise _err(f"Field '{label}' must match safe identifier pattern (no leading '-')")
    return ident


def parse_safe_subdir(value: Any, label: str) -> str:
    sub = _req_str(value, label)
    if sub == ".":
        return "."
    if sub.startswith("/") or "\\" in sub or any(ord(ch) < 32 for ch in sub):
        raise _err(f"Field '{label}' must be a clean relative path")
    if any(part in ("", ".", "..") for part in sub.split("/")):
        raise _err(f"Field '{label}' must not contain empty, '.', or '..' path segments")
    return sub


def parse_install_spec(raw: Any, comp_id: str) -> ComponentInstallSpec | None:
    """Validate optional component.install block and return ComponentInstallSpec or None."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _err(f"Component '{comp_id}' install must be an object")
    extra = set(raw.keys()) - _INSTALL_KEYS
    if extra:
        raise _err(f"Component '{comp_id}' install has unknown fields: {sorted(extra)}")
    raw_driver = raw.get("driver")
    driver: InstallDriver
    if raw_driver == "host_plugin":
        driver = "host_plugin"
    elif raw_driver == "python_cli":
        driver = "python_cli"
    else:
        raise _err(f"Component '{comp_id}' install.driver must be 'host_plugin' or 'python_cli'")

    notes = _req_str_tuple(raw.get("postInstallNotes", []), f"{comp_id}.install.postInstallNotes")
    if driver == "host_plugin":
        plugin_name = parse_safe_ident(raw.get("pluginName"), f"{comp_id}.install.pluginName")
        mkt_raw = raw.get("marketplaceName")
        marketplace_name = (
            parse_safe_ident(mkt_raw, f"{comp_id}.install.marketplaceName") if mkt_raw is not None else None
        )
        return ComponentInstallSpec(
            driver="host_plugin",
            marketplace_name=marketplace_name,
            plugin_name=plugin_name,
            agy_subdir=parse_safe_subdir(raw["agySubdir"], f"{comp_id}.install.agySubdir") if "agySubdir" in raw else ".",
            claude_subdir=parse_safe_subdir(raw["claudeSubdir"], f"{comp_id}.install.claudeSubdir") if "claudeSubdir" in raw else ".",
            codex_subdir=parse_safe_subdir(raw["codexSubdir"], f"{comp_id}.install.codexSubdir") if "codexSubdir" in raw else ".",
            post_install_notes=notes,
        )

    return ComponentInstallSpec(
        driver="python_cli",
        package_name=parse_safe_ident(raw.get("packageName"), f"{comp_id}.install.packageName"),
        entry_bin=parse_safe_ident(raw.get("entryBin"), f"{comp_id}.install.entryBin"),
        post_install_notes=notes,
    )
