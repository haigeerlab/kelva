"""Read-only git inspection and linked-worktree-safe `.kelva/` info/exclude helpers."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
from pathlib import Path

from kelva.adapters.fs_safe import (
    _exists_or_symlink,
    _safe_stat,
    atomic_write_bytes,
    refuse_if_symlink_target,
    safe_resolve_under,
)

_KELVA_EXCLUDE_BYTES = b".kelva/"
_GIT_REPO_OVERRIDE_KEYS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)


def _read_raw_exclude(git_common_root: Path, safe_exclude: Path) -> tuple[bytes, int] | None:
    if not _exists_or_symlink(safe_exclude):
        return None
    resolved = safe_resolve_under(git_common_root, safe_exclude, allow_missing=False)
    st = _safe_stat(resolved, follow_symlinks=True)
    if st is None or not stat.S_ISREG(st.st_mode):
        return None
    return resolved.read_bytes(), stat.S_IMODE(st.st_mode)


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
    child_env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_OVERRIDE_KEYS}
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            env=child_env,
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


def _ensure_repo_exclude_entry_with_meta(repo_path: Path) -> tuple[tuple[str, ...], bool]:
    """Ensure `.kelva/` is ignored via git info/exclude, reporting whether a leading newline was added."""
    if not (repo_path / ".git").exists():
        return (), False
    rc_check, _ = _run_repo_git(repo_path, ["check-ignore", "-q", ".kelva/"])
    if rc_check == 0:
        return (), False
    resolved = _resolve_repo_exclude_target(repo_path)
    if resolved is None:
        return (), False
    git_common_root, safe_exclude = resolved
    existing_info = _read_raw_exclude(git_common_root, safe_exclude)
    existing, file_mode = existing_info if existing_info is not None else (b"", 0o644)
    if any(line.strip() == _KELVA_EXCLUDE_BYTES for line in existing.splitlines()):
        return (), False
    added_leading_newline = bool(existing) and not existing.endswith(b"\n")
    sep = b"\n" if added_leading_newline else b""
    new_bytes = existing + sep + _KELVA_EXCLUDE_BYTES + b"\n"
    atomic_write_bytes(git_common_root, safe_exclude, new_bytes, mode=file_mode, dir_mode=0o755)
    return (".kelva/",), added_leading_newline


def _ensure_repo_exclude_entry(repo_path: Path) -> tuple[str, ...]:
    """Ensure `.kelva/` is ignored via git info/exclude (linked-worktree safe, never touches .gitignore)."""
    entries, _ = _ensure_repo_exclude_entry_with_meta(repo_path)
    return entries


def _remove_repo_exclude_entries(
    repo_path: Path,
    entries: tuple[str, ...],
    *,
    leading_newline: bool = False,
) -> None:
    """Keep `.kelva/` excluded whenever snapshots/logs still reside inside `.kelva/`."""
    if not entries or not (repo_path / ".git").exists():
        return
    if (repo_path / ".kelva").exists():
        return
    resolved = _resolve_repo_exclude_target(repo_path)
    if resolved is None:
        return
    git_common_root, safe_exclude = resolved
    existing_info = _read_raw_exclude(git_common_root, safe_exclude)
    if existing_info is None:
        return
    existing, file_mode = existing_info
    remove_set = {entry.encode("utf-8") for entry in entries}
    lines = existing.splitlines(keepends=True)
    removed_last = bool(lines) and lines[-1].strip() in remove_set
    kept = [line for line in lines if line.strip() not in remove_set]
    out = b"".join(kept)
    if leading_newline and removed_last and out.endswith(b"\n"):
        out = out[:-1]
    atomic_write_bytes(git_common_root, safe_exclude, out, mode=file_mode, dir_mode=0o755)
