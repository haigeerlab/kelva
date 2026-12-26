"""Immutable SHA-pinned local source mirror cache with git RCE hardening."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

from kelva.adapters.fs_safe import IsolatedRoots, safe_resolve_under
from kelva.core.models import (
    EXIT_BLOCK_OR_PROTOCOL,
    ComponentSpec,
    HostId,
    KelvaError,
)

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_COMP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

_BASE_GIT_SAFETY: tuple[str, ...] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    "-c",
    "core.autocrlf=false",
    "-c",
    "diff.external=",
    "-c",
    "filter.lfs.smudge=",
    "-c",
    "filter.lfs.process=",
    "-c",
    "submodule.recurse=false",
)

_SAFE_GIT_ENV_KEYS = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL")


_ALLOWED_GIT_CONFIG_KEYS: dict[str, frozenset[str]] = {
    "core": frozenset({"repositoryformatversion", "filemode", "bare", "logallrefupdates", "symlinks", "ignorecase", "precomposeunicode"}),
    "remote": frozenset({"url", "fetch"}),
    "branch": frozenset({"remote", "merge"}),
}


def _build_safe_git_env(*, allow_local_file: bool) -> dict[str, str]:
    """Construct a minimal git environment blocking inherited config/hook/exec overrides."""
    env: dict[str, str] = {}
    for key in _SAFE_GIT_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ALLOW_PROTOCOL"] = "https:file" if allow_local_file else "https"
    return env


def _verify_safe_local_git_config(slot_dir: Path) -> None:
    """Allowlist-validate local .git/config (rejects include/hooks/fsmonitor/filters/aliases)."""
    git_dir = slot_dir / ".git"
    if git_dir.is_symlink():
        raise KelvaError("FS_SYMLINK_ESCAPE", "Refusing symlinked .git directory in source slot")
    cfg_path = git_dir / "config"
    if cfg_path.is_symlink():
        raise KelvaError("FS_SYMLINK_ESCAPE", "Refusing symlinked .git/config in source slot")
    if not cfg_path.is_file():
        return
    section: str | None = None
    for raw_line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip()
            sec_name = header.split()[0].strip('"').lower() if header else ""
            if sec_name not in _ALLOWED_GIT_CONFIG_KEYS:
                raise KelvaError(
                    "SRC_DIRTY_TREE",
                    f"Source slot .git/config contains disallowed section '{sec_name}'",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )
            section = sec_name
            continue
        if "=" not in line or section is None:
            raise KelvaError(
                "SRC_DIRTY_TREE",
                "Source slot .git/config contains unrecognized directive",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
        key = line.split("=", 1)[0].strip().lower()
        if key not in _ALLOWED_GIT_CONFIG_KEYS[section]:
            raise KelvaError(
                "SRC_DIRTY_TREE",
                f"Source slot .git/config contains disallowed key '{section}.{key}'",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )


@dataclass(frozen=True)
class SourceSlotResult:
    status: str  # "PASS" | "SKIPPED"
    slot_dir: Path | None
    detail: str
    reused: bool = False


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    allow_local_file: bool = False,
    timeout_sec: float = 60.0,
) -> tuple[int, str, str]:
    git_bin = shutil.which("git")
    if not git_bin:
        raise KelvaError("SRC_FETCH_FAILED", "git binary not found on PATH", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    proto = "always" if allow_local_file else "never"
    cmd = [git_bin, *_BASE_GIT_SAFETY, "-c", f"protocol.file.allow={proto}", *args]
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            env=_build_safe_git_env(allow_local_file=allow_local_file),
            start_new_session=True,
        )
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        return proc.returncode, stdout.strip(), stderr.strip()
    except subprocess.TimeoutExpired as exc:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.communicate()
        raise KelvaError("SRC_FETCH_FAILED", "git command timed out", exit_code=EXIT_BLOCK_OR_PROTOCOL) from exc
    except OSError as exc:
        raise KelvaError(
            "SRC_FETCH_FAILED",
            f"git execution error: {exc.strerror or type(exc).__name__}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc


def _ensure_safe_dir_chain(base: Path, *parts: str) -> Path:
    base_resolved = base.resolve(strict=False)
    cur = base_resolved
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise KelvaError(
                "FS_SYMLINK_ESCAPE",
                "Refusing symlink inside Kelva source cache path",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
        if not cur.resolve(strict=False).is_relative_to(base_resolved):
            raise KelvaError(
                "FS_SYMLINK_ESCAPE",
                "Kelva source cache path escapes boundary root",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
    return cur


def _verify_tree_no_escaping_symlinks(slot_dir: Path) -> None:
    """Reject any symlink anywhere under slot_dir that escapes slot_dir or is broken."""
    slot_resolved = slot_dir.resolve(strict=False)
    for dirpath, dirnames, filenames in os.walk(slot_dir, followlinks=False):
        parent = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = parent / name
            if entry.is_symlink():
                safe_resolve_under(slot_resolved, entry, allow_missing=False)


def verify_source_slot(
    slot_dir: Path,
    expected_commit: str,
    *,
    required_subdirs: tuple[str, ...] = (".",),
) -> None:
    """Run triple verification: HEAD==sha, clean working tree, and contained symlinks/subdirs."""
    if not _COMMIT_SHA_RE.match(expected_commit):
        raise KelvaError("SRC_SHA_MISMATCH", "Expected commit must be a 40-char lowercase hex SHA")
    if not slot_dir.is_dir() or slot_dir.is_symlink():
        raise KelvaError("SRC_FETCH_FAILED", "Source slot directory missing or symlinked")

    _verify_tree_no_escaping_symlinks(slot_dir)
    _verify_safe_local_git_config(slot_dir)

    rc, head_sha, err = _run_git(["rev-parse", "HEAD"], cwd=slot_dir)
    if rc != 0 or head_sha != expected_commit:
        raise KelvaError(
            "SRC_SHA_MISMATCH",
            f"Source slot HEAD mismatch (expected {expected_commit[:12]}, got {head_sha[:12] or err or 'error'})",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )

    rc_status, status_out, err_status = _run_git(
        ["status", "--porcelain", "--ignored=matching", "--untracked-files=all"],
        cwd=slot_dir,
    )
    if rc_status != 0 or status_out:
        detail = status_out.splitlines()[0][:80] if status_out else (err_status or "status_failed")
        raise KelvaError(
            "SRC_DIRTY_TREE",
            f"Source slot working tree is not clean ({detail})",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )

    slot_resolved = slot_dir.resolve(strict=False)
    for subdir in required_subdirs:
        target = slot_resolved if subdir == "." else (slot_resolved / subdir)
        resolved_target = safe_resolve_under(slot_resolved, target, allow_missing=False)
        if not resolved_target.is_dir():
            raise KelvaError(
                "SRC_SUBDIR_INVALID",
                f"Required host install subdir '{subdir}' does not exist or is not a directory",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )


def _locate_local_source_repo(source_root: Path, comp: ComponentSpec) -> Path:
    root_resolved = source_root.resolve(strict=False)
    if not root_resolved.is_dir():
        raise KelvaError("SRC_FETCH_FAILED", "Offline --source-root directory does not exist")
    repo_basename = comp.source.repo.split("/")[-1]
    candidates = [root_resolved / comp.id]
    if repo_basename != comp.id:
        candidates.append(root_resolved / repo_basename)
    for cand in candidates:
        if not cand.exists() and not cand.is_symlink():
            continue
        resolved = safe_resolve_under(root_resolved, cand, allow_missing=False)
        if resolved.is_dir():
            return resolved
    raise KelvaError(
        "SRC_FETCH_FAILED",
        f"Component '{comp.id}' repository not found under --source-root",
        exit_code=EXIT_BLOCK_OR_PROTOCOL,
    )


def ensure_source_slot(
    roots: IsolatedRoots,
    comp: ComponentSpec,
    *,
    hosts: tuple[HostId, ...],
    source_root: Path | None = None,
) -> SourceSlotResult:
    """Ensure immutable `<home>/.kelva/sources/<id>/<sha>/` exists and passes triple verification."""
    if not _SAFE_COMP_ID_RE.match(comp.id):
        raise KelvaError("MF_SCHEMA_INVALID", f"Unsafe component id '{comp.id}'")
    commit = comp.source.commit
    if not _COMMIT_SHA_RE.match(commit):
        raise KelvaError("MF_UNPINNED_SOURCE", f"Component '{comp.id}' commit is not pinned 40-char hex")

    subdirs = tuple(
        sorted({comp.install.subdir_for_host(h) for h in hosts if comp.install is not None})
    ) or (".",)

    comp_cache_dir = _ensure_safe_dir_chain(roots.home, ".kelva", "sources", comp.id)
    slot_dir = comp_cache_dir / commit
    if slot_dir.is_symlink():
        raise KelvaError("FS_SYMLINK_ESCAPE", "Refusing symlinked source cache slot")
    if slot_dir.exists():
        verify_source_slot(slot_dir, commit, required_subdirs=subdirs)
        return SourceSlotResult(status="PASS", slot_dir=slot_dir, detail="reused", reused=True)

    if source_root is None and roots.isolated:
        return SourceSlotResult(status="SKIPPED", slot_dir=None, detail="isolated_requires_source_root")

    comp_cache_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(comp_cache_dir.parent.parent, 0o700)
    os.chmod(comp_cache_dir.parent, 0o700)
    os.chmod(comp_cache_dir, 0o700)

    tmp_dir = comp_cache_dir / f".tmp-{commit[:12]}-{secrets.token_hex(4)}"
    allow_local = source_root is not None
    clone_url = (
        str(_locate_local_source_repo(source_root, comp))
        if source_root is not None
        else f"https://github.com/{comp.source.repo}.git"
    )
    try:
        rc, _, err = _run_git(
            ["clone", "--no-checkout", "--no-recurse-submodules", "--", clone_url, str(tmp_dir)],
            allow_local_file=allow_local,
        )
        if rc != 0:
            raise KelvaError(
                "SRC_FETCH_FAILED",
                f"git clone failed for {comp.id}: {err.splitlines()[0][:120] if err else f'exit_{rc}'}",
            )
        rc_fetch, _, _ = _run_git(
            ["fetch", "--depth", "1", "origin", commit],
            cwd=tmp_dir,
            allow_local_file=allow_local,
        )
        if rc_fetch != 0:
            rc_full, _, err_full = _run_git(
                ["fetch", "origin"],
                cwd=tmp_dir,
                allow_local_file=allow_local,
            )
            if rc_full != 0:
                raise KelvaError(
                    "SRC_FETCH_FAILED",
                    f"git fetch failed for {comp.id}: {err_full.splitlines()[0][:120] if err_full else f'exit_{rc_full}'}",
                )
        rc_co, _, err_co = _run_git(
            ["checkout", "--detach", commit],
            cwd=tmp_dir,
            allow_local_file=allow_local,
        )
        if rc_co != 0:
            raise KelvaError(
                "SRC_SHA_MISMATCH",
                f"git checkout failed for {comp.id}@{commit[:12]}: {err_co.splitlines()[0][:120] if err_co else f'exit_{rc_co}'}",
            )

        verify_source_slot(tmp_dir, commit, required_subdirs=subdirs)
        os.rename(tmp_dir, slot_dir)
    except Exception:
        if tmp_dir.exists() or tmp_dir.is_symlink():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    return SourceSlotResult(status="PASS", slot_dir=slot_dir, detail="fetched", reused=False)
