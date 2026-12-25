"""CLI-first plugin operations adapter (no direct JSON/TOML or private cache writes)."""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
from dataclasses import dataclass

from kelva.core.models import HostId, PluginActionKind

_HOST_CLI_BIN: dict[HostId, str] = {
    "agy": "agy",
    "claude": "claude",
    "codex": "codex",
}


@dataclass(frozen=True)
class HostCliResult:
    status: str  # "PASS" | "SKIPPED" | "FAIL"
    detail: str
    manual_command: str | None = None


def format_manual_plugin_command(host: HostId, action: PluginActionKind, plugin_id: str) -> str:
    """Return a shell-quoted equivalent manual command for the target host CLI."""
    binary = _HOST_CLI_BIN[host]
    return " ".join([binary, "plugin", action, "--", shlex.quote(plugin_id)])


def run_host_plugin_action(
    host: HostId,
    action: PluginActionKind,
    plugin_id: str,
    *,
    timeout_sec: float = 15.0,
) -> HostCliResult:
    """Invoke official host CLI with explicit `--` separator and process-group timeout."""
    binary = _HOST_CLI_BIN[host]
    manual = format_manual_plugin_command(host, action, plugin_id)
    exe = shutil.which(binary)
    if not exe:
        return HostCliResult(status="SKIPPED", detail="cli_missing", manual_command=manual)

    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [exe, "plugin", action, "--", plugin_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            start_new_session=True,
        )
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.communicate()
        return HostCliResult(status="FAIL", detail="cli_timeout", manual_command=manual)
    except OSError as exc:
        return HostCliResult(
            status="FAIL",
            detail=f"cli_os_error:{exc.strerror or type(exc).__name__}",
            manual_command=manual,
        )

    if proc.returncode != 0:
        msg = (stderr or stdout or "").strip().splitlines()
        summary = msg[0][:120] if msg else f"exit_{proc.returncode}"
        return HostCliResult(status="FAIL", detail=summary, manual_command=manual)
    return HostCliResult(status="PASS", detail="ok", manual_command=manual)
