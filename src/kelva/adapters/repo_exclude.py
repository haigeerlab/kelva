"""Read-only git inspection and linked-worktree-safe `.kelva/` info/exclude helpers."""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path

from kelva.adapters.fs_safe import (
    atomic_write_text,
    refuse_if_symlink_target,
    safe_read_text,
    safe_resolve_under,
)

_KELVA_EXCLUDE_ENTRY = ".kelva/"


def _run_repo_git(
    repo_path: Path,
    git_args: list[str],
    *,
    timeout_sec: float = 10.0,
) -> tuple[int | None, str]:
    """Run read-only git inspection on repo_path with hooks/fsmonitor disabled and timeout."""
    cmd = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.pager=cat",
        "-C",
        str(repo_path),
        *git_args,
    ]
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            shell=False,
            start_new_session=True,
        )
        stdout, _ = proc.communicate(timeout=timeout_sec)
        return proc.returncode, stdout.strip()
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


def _resolve_repo_exclude_target(repo_path: Path) -> tuple[Path, Path] | None:
    rc_exc, raw_exclude = _run_repo_git(repo_path, ["rev-parse", "--git-path", "info/exclude"])
    if rc_exc != 0 or not raw_exclude:
        return None
    rc_common, raw_common = _run_repo_git(repo_path, ["rev-parse", "--git-common-dir"])
    if rc_common != 0 or not raw_common:
        return None
    common_dir = Path(raw_common)
    if not common_dir.is_absolute():
        common_dir = repo_path / common_dir
    git_common_root = safe_resolve_under(common_dir, common_dir, allow_missing=False)
    exclude_path = Path(raw_exclude)
    if not exclude_path.is_absolute():
        exclude_path = repo_path / exclude_path
    safe_exclude = refuse_if_symlink_target(git_common_root, exclude_path)
    return git_common_root, safe_exclude


def _ensure_repo_exclude_entry(repo_path: Path) -> tuple[str, ...]:
    """Ensure `.kelva/` is ignored via git info/exclude (linked-worktree safe, never touches .gitignore)."""
    if not (repo_path / ".git").exists():
        return ()
    rc_check, _ = _run_repo_git(repo_path, ["check-ignore", "-q", ".kelva/"])
    if rc_check == 0:
        return ()
    resolved = _resolve_repo_exclude_target(repo_path)
    if resolved is None:
        return ()
    git_common_root, safe_exclude = resolved
    existing = safe_read_text(git_common_root, safe_exclude) or ""
    lines = [line.strip() for line in existing.splitlines()]
    if _KELVA_EXCLUDE_ENTRY in lines:
        return ()
    sep = "" if (not existing or existing.endswith("\n")) else "\n"
    new_text = f"{existing}{sep}{_KELVA_EXCLUDE_ENTRY}\n"
    atomic_write_text(git_common_root, safe_exclude, new_text, default_mode=0o644)
    return (_KELVA_EXCLUDE_ENTRY,)


def _remove_repo_exclude_entries(repo_path: Path, entries: tuple[str, ...]) -> None:
    """Keep `.kelva/` excluded whenever snapshots/logs still reside inside `.kelva/`."""
    if not entries or not (repo_path / ".git").exists():
        return
    if (repo_path / ".kelva").exists():
        return
    resolved = _resolve_repo_exclude_target(repo_path)
    if resolved is None:
        return
    git_common_root, safe_exclude = resolved
    existing = safe_read_text(git_common_root, safe_exclude)
    if existing is None:
        return
    remove_set = set(entries)
    lines = existing.splitlines(keepends=True)
    kept = [line for line in lines if line.strip() not in remove_set]
    atomic_write_text(git_common_root, safe_exclude, "".join(kept), default_mode=0o644)
