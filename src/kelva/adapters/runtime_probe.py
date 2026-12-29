"""Controlled read-only runtime and CLI version probing with process-group timeouts."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile

DEFAULT_PROBE_CLIS: tuple[str, ...] = ("git", "gh", "ruff", "node", "arch-harness", "role-hub", "claude", "codex")
_USER_SITE_PYTHON_CLIS: frozenset[str] = frozenset({"arch-harness", "role-hub"})


def probe_python_version() -> tuple[int, int, int]:
    """Return current runtime Python version triple."""
    info = sys.version_info
    return int(info.major), int(info.minor), int(info.micro)


def _run_isolated_probe(
    exe: str,
    flag: str,
    *,
    timeout_sec: float,
    isolate_home: bool = True,
) -> tuple[int | None, str]:
    """Run `<exe> <flag>` with isolated XDG dirs (and HOME by default) and killpg timeout handling."""
    proc: subprocess.Popen[str] | None = None
    try:
        # Redirect XDG/gh state dirs so probes never pollute HOME while keeping user-site Python CLIs importable.
        with tempfile.TemporaryDirectory() as probe_tmp:
            env = dict(os.environ)
            if isolate_home:
                env["HOME"] = probe_tmp
            env["XDG_STATE_HOME"] = probe_tmp
            env["XDG_CONFIG_HOME"] = probe_tmp
            env["XDG_CACHE_HOME"] = probe_tmp
            env["GH_CONFIG_DIR"] = probe_tmp
            env["GH_NO_UPDATE_NOTIFIER"] = "1"
            try:
                proc = subprocess.Popen(
                    [exe, flag],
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
                return None, ""
    except OSError:
        return None, ""
    combined = (stdout or stderr).strip()
    return proc.returncode, combined


def probe_cli_version(cli_name: str, *, timeout_sec: float = 5.0) -> str | None:
    """Return first line of `<cli> --version`, falling back to `--help` for presence."""
    exe = shutil.which(cli_name)
    if not exe:
        return None
    isolate_home = cli_name not in _USER_SITE_PYTHON_CLIS
    rc, combined = _run_isolated_probe(exe, "--version", timeout_sec=timeout_sec, isolate_home=isolate_home)
    if rc == 0:
        if not combined:
            return "present"
        return combined.splitlines()[0].strip()
    if rc is None:
        return None
    help_rc, _ = _run_isolated_probe(exe, "--help", timeout_sec=timeout_sec, isolate_home=isolate_home)
    if help_rc == 0:
        return "present"
    return None


def probe_runtime_clis(names: tuple[str, ...] = DEFAULT_PROBE_CLIS) -> dict[str, str | None]:
    """Probe version strings for all specified CLI names."""
    return {name: probe_cli_version(name) for name in names}
