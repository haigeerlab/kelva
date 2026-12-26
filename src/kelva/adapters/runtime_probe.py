"""Controlled read-only runtime and CLI version probing with process-group timeouts."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile

DEFAULT_PROBE_CLIS: tuple[str, ...] = ("git", "gh", "ruff", "node", "arch-harness", "role-hub", "claude", "codex")


def probe_python_version() -> tuple[int, int, int]:
    """Return current runtime Python version triple."""
    info = sys.version_info
    return int(info.major), int(info.minor), int(info.micro)


def probe_cli_version(cli_name: str, *, timeout_sec: float = 5.0) -> str | None:
    """Return first line of `<cli> --version` if available on PATH, else None."""
    exe = shutil.which(cli_name)
    if not exe:
        return None
    proc: subprocess.Popen[str] | None = None
    try:
        # Isolate CLI version probes so tools like `gh --version` never write state files into HOME.
        with tempfile.TemporaryDirectory() as probe_tmp:
            env = dict(os.environ)
            env["HOME"] = probe_tmp
            env["XDG_STATE_HOME"] = probe_tmp
            env["XDG_CONFIG_HOME"] = probe_tmp
            env["GH_CONFIG_DIR"] = probe_tmp
            env["GH_NO_UPDATE_NOTIFIER"] = "1"
            proc = subprocess.Popen(
                [exe, "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
                env=env,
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
        return None
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    combined = (stdout or stderr).strip()
    if not combined:
        return "present"
    return combined.splitlines()[0].strip()


def probe_runtime_clis(names: tuple[str, ...] = DEFAULT_PROBE_CLIS) -> dict[str, str | None]:
    """Probe version strings for all specified CLI names."""
    return {name: probe_cli_version(name) for name in names}
