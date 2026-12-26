"""CLI-first plugin operations adapter (no direct JSON/TOML or private cache writes)."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

from kelva.adapters.fs_safe import IsolatedRoots, safe_resolve_under
from kelva.core.manage_models import OwnershipRecord
from kelva.core.manager import format_host_plugin_selector
from kelva.core.models import (
    HOST_IDS,
    ComponentSpec,
    HostId,
    KelvaError,
    PluginActionKind,
)

_HOST_CLI_BIN: dict[HostId, str] = {
    "agy": "agy",
    "claude": "claude",
    "codex": "codex",
}
_SAFE_PLUGIN_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$")


@dataclass(frozen=True)
class HostCliResult:
    status: str  # "PASS" | "SKIPPED" | "FAIL"
    detail: str
    manual_command: str | None = None


@dataclass(frozen=True)
class HostPluginOpResult:
    status: str  # "PASS" | "SKIPPED" | "FAIL"
    detail: str
    commands_run: tuple[str, ...] = ()
    ownership_records: tuple[OwnershipRecord, ...] = ()
    manual_command: str | None = None


def detect_available_host_clis() -> dict[HostId, bool]:
    """Read-only PATH check for official host CLIs."""
    return {host: bool(shutil.which(_HOST_CLI_BIN[host])) for host in HOST_IDS}


_HOST_ENV_STRIP_KEYS: tuple[str, ...] = (
    "CLAUDE_CONFIG_DIR",
    "GEMINI_CONFIG_DIR",
    "ANTIGRAVITY_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "CODEX_HOME",
)


def _build_subprocess_env(isolated_roots: IsolatedRoots | None) -> dict[str, str] | None:
    """When running against an isolated HOME, strip host overrides and force isolated paths."""
    if isolated_roots is None or not isolated_roots.isolated:
        return None
    env = {k: v for k, v in os.environ.items() if k not in _HOST_ENV_STRIP_KEYS}
    env["HOME"] = str(isolated_roots.home)
    env["XDG_CONFIG_HOME"] = str(isolated_roots.xdg_config_home)
    env["CODEX_HOME"] = str(isolated_roots.codex_home)
    env["CLAUDE_CONFIG_DIR"] = str(isolated_roots.home / ".claude")
    return env


def _run_subprocess(
    cmd: list[str],
    *,
    isolated_roots: IsolatedRoots | None = None,
    timeout_sec: float = 30.0,
) -> tuple[int | None, str, str, str | None]:
    """Run argv with shell=False, session isolation, and process-group timeout cleanup."""
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            env=_build_subprocess_env(isolated_roots),
            start_new_session=True,
        )
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        return proc.returncode, stdout.strip(), stderr.strip(), None
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.communicate()
        return None, "", "", "cli_timeout"
    except OSError as exc:
        return None, "", "", f"cli_os_error:{exc.strerror or type(exc).__name__}"


def _format_cmd_display(argv: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in argv)


def _extract_marketplace_source(payload: object, mkt_name: str) -> str | None:
    """Extract configured root/path for mkt_name from host marketplace list --json output."""
    items: list[object] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("marketplaces", "sources", "items", "data"):
            val = payload.get(key)
            if isinstance(val, list):
                items = val
                break
        else:
            if mkt_name in payload and isinstance(payload[mkt_name], dict):
                items = [{"name": mkt_name, **payload[mkt_name]}]
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("id")
        if name != mkt_name:
            continue
        for path_key in ("path", "root", "sourcePath", "source"):
            raw = item.get(path_key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
            if isinstance(raw, dict):
                for sub_key in ("path", "root"):
                    sub_val = raw.get(sub_key)
                    if isinstance(sub_val, str) and sub_val.strip():
                        return sub_val.strip()
    return None


def _verify_existing_marketplace_source(
    exe: str,
    mkt_name: str,
    expected_slot: Path,
    *,
    isolated_roots: IsolatedRoots | None,
    timeout_sec: float,
) -> tuple[bool, str]:
    """Verify an already-registered marketplace strictly points at expected_slot."""
    rc, stdout, _, err_tag = _run_subprocess(
        [exe, "plugin", "marketplace", "list", "--json"],
        isolated_roots=isolated_roots,
        timeout_sec=min(timeout_sec, 15.0),
    )
    if err_tag is not None or rc != 0 or not stdout:
        return False, "marketplace_source_unverified"
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return False, "marketplace_source_unverified"
    raw_src = _extract_marketplace_source(payload, mkt_name)
    if not raw_src:
        return False, "marketplace_source_unverified"
    actual_resolved = Path(raw_src).expanduser().resolve(strict=False)
    if actual_resolved != expected_slot.resolve(strict=False):
        return False, "marketplace_source_mismatch"
    return True, "reused"


def _is_already_exists_output(stdout: str, stderr: str) -> bool:
    combined = f"{stdout}\n{stderr}".lower()
    return "already exists" in combined or "already added" in combined or "already configured" in combined


def _validate_selector(plugin_id: str) -> bool:
    return bool(_SAFE_PLUGIN_ARG_RE.match(plugin_id))


def format_manual_plugin_command(host: HostId, action: PluginActionKind, plugin_id: str) -> str:
    """Return a shell-quoted equivalent manual command for the target host CLI."""
    binary = _HOST_CLI_BIN[host]
    if host == "codex":
        if action in ("enable", "disable"):
            return f"codex plugin remove -- {shlex.quote(plugin_id)}"
        if action == "install":
            return f"codex plugin add -- {shlex.quote(plugin_id)}"
        return f"codex plugin remove -- {shlex.quote(plugin_id)}"
    if host == "agy":
        return " ".join([binary, "plugin", action, shlex.quote(plugin_id)])
    return " ".join([binary, "plugin", action, "--", shlex.quote(plugin_id)])


def run_host_plugin_action(
    host: HostId,
    action: PluginActionKind,
    plugin_id: str,
    *,
    isolated_roots: IsolatedRoots | None = None,
    timeout_sec: float = 15.0,
) -> HostCliResult:
    """Invoke official host CLI for enable/disable with honest Codex capability gating."""
    binary = _HOST_CLI_BIN[host]
    manual = format_manual_plugin_command(host, action, plugin_id)
    if host == "codex" and action in ("enable", "disable"):
        return HostCliResult(
            status="SKIPPED",
            detail="unsupported_disable_on_codex",
            manual_command=manual,
        )
    if not _validate_selector(plugin_id):
        return HostCliResult(status="FAIL", detail="invalid_plugin_id", manual_command=manual)

    exe = shutil.which(binary)
    if not exe:
        return HostCliResult(status="SKIPPED", detail="cli_missing", manual_command=manual)

    # Verified live: claude/codex accept `--`; agy treats `--` as a literal plugin name.
    argv = [exe, "plugin", action, plugin_id] if host == "agy" else [exe, "plugin", action, "--", plugin_id]
    rc, stdout, stderr, err_tag = _run_subprocess(argv, isolated_roots=isolated_roots, timeout_sec=timeout_sec)
    if err_tag is not None:
        return HostCliResult(status="FAIL", detail=err_tag, manual_command=manual)
    if rc != 0:
        msg = (stderr or stdout).splitlines()
        summary = msg[0][:120] if msg else f"exit_{rc}"
        return HostCliResult(status="FAIL", detail=summary, manual_command=manual)
    return HostCliResult(status="PASS", detail="ok", manual_command=manual)


def run_host_plugin_install(
    host: HostId,
    comp: ComponentSpec,
    source_slot_dir: Path,
    *,
    isolated_roots: IsolatedRoots | None = None,
    timeout_sec: float = 60.0,
) -> HostPluginOpResult:
    """Install a host_plugin component from an immutable verified source slot."""
    binary = _HOST_CLI_BIN[host]
    exe = shutil.which(binary)
    selector = format_host_plugin_selector(host, comp)
    inst = comp.install
    subdir = inst.subdir_for_host(host) if inst else "."
    if source_slot_dir.is_symlink():
        return HostPluginOpResult(status="FAIL", detail="FS_SYMLINK_ESCAPE")
    slot_path = source_slot_dir.resolve(strict=False)
    manual_uninstall = format_manual_plugin_command(host, "uninstall", selector)
    if not exe:
        return HostPluginOpResult(
            status="SKIPPED",
            detail="cli_missing",
            manual_command=f"{binary} plugin install {shlex.quote(selector)}",
        )
    if not _validate_selector(selector):
        return HostPluginOpResult(status="FAIL", detail="invalid_plugin_selector")

    records: list[OwnershipRecord] = []
    commands_run: list[str] = []

    if host == "agy":
        try:
            target_dir = slot_path if subdir == "." else safe_resolve_under(slot_path, slot_path / subdir, allow_missing=False)
        except KelvaError as exc:
            return HostPluginOpResult(status="FAIL", detail=exc.code)
        argv = [exe, "plugin", "install", str(target_dir)]
        commands_run.append(_format_cmd_display(argv))
        rc, stdout, stderr, err_tag = _run_subprocess(argv, isolated_roots=isolated_roots, timeout_sec=timeout_sec)
        if err_tag is not None or rc != 0:
            detail = err_tag or ((stderr or stdout).splitlines()[0][:120] if (stderr or stdout) else f"exit_{rc}")
            return HostPluginOpResult(status="FAIL", detail=detail, commands_run=tuple(commands_run), manual_command=manual_uninstall)
        records.append(
            OwnershipRecord(
                host="agy",
                kind="plugin",
                name=selector,
                component_id=comp.id,
                created_by_kelva=True,
                commit=comp.source.commit,
                source_slot=str(slot_path),
                status="PASS",
                detail="installed",
                recovery_command=manual_uninstall,
            )
        )
        return HostPluginOpResult(status="PASS", detail="installed", commands_run=tuple(commands_run), ownership_records=tuple(records))

    # Claude / Codex: register local immutable marketplace slot first, then install/add plugin.
    mkt_name = inst.marketplace_name if (inst and inst.marketplace_name) else comp.id
    mkt_argv = [exe, "plugin", "marketplace", "add", str(slot_path)]
    commands_run.append(_format_cmd_display(mkt_argv))
    rc_mkt, out_mkt, err_mkt, err_tag_mkt = _run_subprocess(mkt_argv, isolated_roots=isolated_roots, timeout_sec=timeout_sec)
    if err_tag_mkt is not None:
        return HostPluginOpResult(status="FAIL", detail=err_tag_mkt, commands_run=tuple(commands_run))
    mkt_reused = False
    if rc_mkt != 0:
        if _is_already_exists_output(out_mkt, err_mkt):
            ok_src, src_detail = _verify_existing_marketplace_source(
                exe, mkt_name, slot_path, isolated_roots=isolated_roots, timeout_sec=timeout_sec
            )
            if not ok_src:
                return HostPluginOpResult(
                    status="FAIL",
                    detail=src_detail,
                    commands_run=tuple(commands_run),
                    manual_command=f"{binary} plugin marketplace list --json",
                )
            mkt_reused = True
        else:
            detail = (err_mkt or out_mkt).splitlines()[0][:120] if (err_mkt or out_mkt) else f"exit_{rc_mkt}"
            return HostPluginOpResult(status="FAIL", detail=f"marketplace_add_failed:{detail}", commands_run=tuple(commands_run))
    records.append(
        OwnershipRecord(
            host=host,
            kind="marketplace",
            name=mkt_name,
            component_id=comp.id,
            created_by_kelva=(not mkt_reused),
            commit=comp.source.commit,
            source_slot=str(slot_path),
            status="PASS",
            detail="reused" if mkt_reused else "added",
            recovery_command=(
                f"{binary} plugin marketplace remove -- {shlex.quote(mkt_name)}" if not mkt_reused else None
            ),
        )
    )

    install_sub = "install" if host == "claude" else "add"
    inst_argv = [exe, "plugin", install_sub, "--", selector]
    commands_run.append(_format_cmd_display(inst_argv))
    rc_inst, out_inst, err_inst, err_tag_inst = _run_subprocess(inst_argv, isolated_roots=isolated_roots, timeout_sec=timeout_sec)
    if err_tag_inst is not None or rc_inst != 0:
        detail = err_tag_inst or ((err_inst or out_inst).splitlines()[0][:120] if (err_inst or out_inst) else f"exit_{rc_inst}")
        records.append(
            OwnershipRecord(
                host=host,
                kind="plugin",
                name=selector,
                component_id=comp.id,
                created_by_kelva=False,
                commit=comp.source.commit,
                source_slot=str(slot_path),
                status="FAIL",
                detail=detail,
                recovery_command=manual_uninstall,
            )
        )
        return HostPluginOpResult(
            status="FAIL",
            detail=detail,
            commands_run=tuple(commands_run),
            ownership_records=tuple(records),
            manual_command=manual_uninstall,
        )
    records.append(
        OwnershipRecord(
            host=host,
            kind="plugin",
            name=selector,
            component_id=comp.id,
            created_by_kelva=True,
            commit=comp.source.commit,
            source_slot=str(slot_path),
            status="PASS",
            detail="installed",
            recovery_command=manual_uninstall,
        )
    )
    return HostPluginOpResult(
        status="PASS",
        detail="installed",
        commands_run=tuple(commands_run),
        ownership_records=tuple(records),
    )


def run_host_plugin_uninstall(
    host: HostId,
    comp: ComponentSpec,
    *,
    isolated_roots: IsolatedRoots | None = None,
    timeout_sec: float = 30.0,
) -> HostPluginOpResult:
    """Uninstall/remove a host_plugin component without deleting shared marketplaces."""
    binary = _HOST_CLI_BIN[host]
    exe = shutil.which(binary)
    selector = format_host_plugin_selector(host, comp)
    manual = format_manual_plugin_command(host, "uninstall", selector)
    if not exe:
        return HostPluginOpResult(status="SKIPPED", detail="cli_missing", manual_command=manual)
    if not _validate_selector(selector):
        return HostPluginOpResult(status="FAIL", detail="invalid_plugin_selector", manual_command=manual)

    if host == "agy":
        argv = [exe, "plugin", "uninstall", selector]
    elif host == "claude":
        argv = [exe, "plugin", "uninstall", "--", selector]
    else:
        argv = [exe, "plugin", "remove", "--", selector]

    rc, stdout, stderr, err_tag = _run_subprocess(argv, isolated_roots=isolated_roots, timeout_sec=timeout_sec)
    cmd_str = _format_cmd_display(argv)
    if err_tag is not None or rc != 0:
        detail = err_tag or ((stderr or stdout).splitlines()[0][:120] if (stderr or stdout) else f"exit_{rc}")
        return HostPluginOpResult(status="FAIL", detail=detail, commands_run=(cmd_str,), manual_command=manual)
    return HostPluginOpResult(
        status="PASS",
        detail="removed",
        commands_run=(cmd_str,),
        ownership_records=(
            OwnershipRecord(
                host=host,
                kind="plugin",
                name=selector,
                component_id=comp.id,
                created_by_kelva=False,
                commit=comp.source.commit,
                status="PASS",
                detail="removed",
            ),
        ),
    )
