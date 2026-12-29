"""Transactional snapshot store, scope-decoupled locking, apply, verify, and rollback."""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from kelva.adapters.fs_safe import (
    IsolatedRoots,
    atomic_write_bytes,
    atomic_write_text,
    refuse_if_symlink_target,
    safe_read_text,
    safe_resolve_under,
    safe_unlink_file,
    sha256_bytes,
    sha256_file,
)
from kelva.adapters.host_cli import format_manual_plugin_command, run_host_plugin_action
from kelva.core.managed_block import inspect_managed_block
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_OK,
    MANAGED_BLOCK_MAX_LINES,
    FileChangePlan,
    KelvaError,
    PluginTransitionRecord,
    TxFileRecord,
    TxManifest,
    TxPlan,
    TxScope,
)
from kelva.core.redact import assert_no_private_leak, redact_text
from kelva.core.tx_planner import (
    compute_backup_rel_path,
    plan_incomplete_rollback_targets,
    verify_rollback_preconditions,
)

_INCOMPLETE_STATES = frozenset({"SNAPSHOT_CREATED", "APPLYING", "VERIFYING", "AUTO_ROLLING_BACK", "MANUAL_ROLLING_BACK"})
_KELVA_EXCLUDE_ENTRY = ".kelva/"
_TX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_BACKUP_REL_RE = re.compile(r"^files/[0-9a-f]{16}\.bak$")
_REPO_ALLOWED_FILES = frozenset({"AGENTS.md", "CLAUDE.md"})


@dataclass(frozen=True)
class TxExecutionResult:
    tx_manifest: TxManifest | None
    exit_code: int
    error_code: str | None
    message: str
    manual_recovery_lines: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema": "kelva.tx_manifest/v1" if self.tx_manifest is not None else "kelva.tx_result/v1",
            "exitCode": self.exit_code,
            "message": redact_text(self.message),
        }
        if self.error_code is not None:
            payload["errorCode"] = self.error_code
        if self.tx_manifest is not None:
            payload.update(self.tx_manifest.to_dict())
            payload["exitCode"] = self.exit_code
        return payload


def _utc_now_compact() -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_tx_id() -> str:
    compact, _ = _utc_now_compact()
    return f"{compact}-{secrets.token_hex(3)}"


def _ensure_safe_kelva_subdir(base: Path, *parts: str) -> Path:
    """Verify base and every .kelva path segment stays under base without symlinks."""
    base_resolved = base.resolve(strict=False)
    cur = base_resolved
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise KelvaError(
                "FS_SYMLINK_REFUSED_WRITE",
                "Refusing to traverse symlink inside .kelva state/lock path",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
        resolved = cur.resolve(strict=False)
        if not resolved.is_relative_to(base_resolved):
            raise KelvaError(
                "FS_SYMLINK_REFUSED_WRITE",
                "Kelva state/lock path escapes boundary root",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
    return cur


def _validate_tx_id(tx_id: str) -> str:
    cleaned = tx_id.strip()
    if not cleaned or ".." in cleaned or not _TX_ID_RE.match(cleaned):
        raise KelvaError(
            "TX_SNAPSHOT_FAILED",
            "Invalid transaction ID format",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return cleaned


def _allowed_logical_paths(roots: IsolatedRoots, scope: TxScope, repo_path: Path | None) -> frozenset[str]:
    if scope == "repo":
        return _REPO_ALLOWED_FILES
    codex_rel = ".codex"
    try:
        codex_rel = roots.codex_home.relative_to(roots.home).as_posix()
    except ValueError:
        codex_rel = ".codex"
    return frozenset({".gemini/GEMINI.md", ".claude/CLAUDE.md", f"{codex_rel}/AGENTS.md"})


def resolve_tx_dir(roots: IsolatedRoots, scope: TxScope, repo_path: Path | None) -> Path:
    if scope == "repo":
        if repo_path is None:
            raise KelvaError("FS_REPO_INVALID", "Repo scope requires --repo", exit_code=EXIT_BLOCK_OR_PROTOCOL)
        return _ensure_safe_kelva_subdir(repo_path, ".kelva", "tx")
    # Global state_dir may be overridden via KELVA_STATE_DIR (already bounded to home in isolated mode).
    state_dir = roots.state_dir
    if state_dir == roots.home / ".kelva" / "tx":
        return _ensure_safe_kelva_subdir(roots.home, ".kelva", "tx")
    if state_dir.is_symlink():
        raise KelvaError(
            "FS_SYMLINK_REFUSED_WRITE",
            "Refusing symlinked KELVA_STATE_DIR",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    if roots.isolated:
        resolved = state_dir.resolve(strict=False)
        if not resolved.is_relative_to(roots.home.resolve(strict=False)):
            raise KelvaError(
                "FS_ISOLATION_ESCAPE",
                "Transaction state directory escapes isolated home root",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
    return state_dir


def resolve_lock_path(roots: IsolatedRoots, scope: TxScope, repo_path: Path | None) -> Path:
    """Derive a canonical scope lock decoupled from KELVA_STATE_DIR."""
    if scope == "repo":
        if repo_path is None:
            raise KelvaError("FS_REPO_INVALID", "Repo scope requires --repo", exit_code=EXIT_BLOCK_OR_PROTOCOL)
        return _ensure_safe_kelva_subdir(repo_path, ".kelva", "locks", "repo.lock")
    return _ensure_safe_kelva_subdir(roots.home, ".kelva", "locks", "global.lock")


@contextmanager
def acquire_scope_lock(roots: IsolatedRoots, scope: TxScope, repo_path: Path | None) -> Iterator[None]:
    """Acquire non-blocking exclusive flock on the canonical scope lock."""
    lock_path = resolve_lock_path(roots, scope, repo_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lock_path.parent, 0o700)
    except OSError:
        pass
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise KelvaError(
                "TX_LOCK_BUSY",
                "Another Kelva write transaction holds the scope lock",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _target_root_and_path(
    roots: IsolatedRoots,
    scope: TxScope,
    repo_path: Path | None,
    logical_path: str,
) -> tuple[Path, Path]:
    if scope == "repo":
        if repo_path is None:
            raise KelvaError("FS_REPO_INVALID", "Repo scope requires --repo", exit_code=EXIT_BLOCK_OR_PROTOCOL)
        repo_root = repo_path.resolve(strict=False)
        return repo_root, repo_root / logical_path
    if logical_path.startswith(".codex/"):
        rel = logical_path[len(".codex/") :]
        base = roots.codex_home if not roots.isolated else roots.home
        return base, (roots.codex_home / rel)
    return roots.home, roots.home / logical_path


def _save_manifest(tx_root: Path, tx_dir: Path, manifest: TxManifest) -> None:
    content = json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(tx_root, tx_dir / "tx_manifest.json", content, default_mode=0o600, dir_mode=0o700)


def _load_manifest(tx_dir: Path) -> TxManifest:
    manifest_path = tx_dir / "tx_manifest.json"
    if manifest_path.is_symlink():
        raise KelvaError(
            "FS_SYMLINK_REFUSED_WRITE",
            "Refusing symlinked transaction manifest",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    manifest_text = safe_read_text(tx_dir, manifest_path)
    if manifest_text is None:
        raise KelvaError("TX_SNAPSHOT_FAILED", "Transaction manifest file not found", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    try:
        raw = json.loads(manifest_text)
    except json.JSONDecodeError as exc:
        raise KelvaError(
            "TX_SNAPSHOT_FAILED",
            f"Transaction manifest corrupted: {type(exc).__name__}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc
    if not isinstance(raw, dict):
        raise KelvaError("TX_SNAPSHOT_FAILED", "Transaction manifest root must be object", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    try:
        return TxManifest.from_dict(raw)
    except (KeyError, TypeError, ValueError) as exc:
        raise KelvaError(
            "TX_SNAPSHOT_FAILED",
            f"Transaction manifest schema invalid: {exc}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc


def _validate_manifest_scope(
    roots: IsolatedRoots,
    scope: TxScope,
    repo_path: Path | None,
    tx_dir: Path,
    resolved_id: str,
    manifest: TxManifest,
) -> None:
    if manifest.tx_id != resolved_id:
        raise KelvaError("TX_SNAPSHOT_FAILED", "Transaction manifest txId mismatch", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    if manifest.scope != scope:
        raise KelvaError("TX_SNAPSHOT_FAILED", "Transaction manifest scope mismatch", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    if scope == "repo" and manifest.plugin_transitions:
        raise KelvaError(
            "TX_SNAPSHOT_FAILED",
            "Repo-scoped transaction manifest must not contain plugin transitions",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    allowed_paths = _allowed_logical_paths(roots, scope, repo_path)
    tx_dir_resolved = tx_dir.resolve(strict=False)
    for rec in manifest.files:
        if rec.logical_path not in allowed_paths:
            raise KelvaError(
                "TX_SNAPSHOT_FAILED",
                "Transaction manifest contains disallowed target path",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
        if rec.backup_rel_path is not None:
            if not _BACKUP_REL_RE.match(rec.backup_rel_path):
                raise KelvaError(
                    "TX_SNAPSHOT_FAILED",
                    "Transaction manifest contains invalid backup path",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )
            bkp_path = tx_dir / rec.backup_rel_path
            if bkp_path.is_symlink() or not bkp_path.resolve(strict=False).is_relative_to(tx_dir_resolved):
                raise KelvaError(
                    "FS_SYMLINK_ESCAPE",
                    "Transaction backup path escapes snapshot directory",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )


def _find_incomplete_tx(tx_root: Path) -> TxManifest | None:
    if not tx_root.is_dir():
        return None
    for child in sorted(tx_root.iterdir(), key=lambda p: p.name, reverse=True):
        if not child.is_dir() or child.is_symlink():
            continue
        manifest_file = child / "tx_manifest.json"
        if not manifest_file.is_file() or manifest_file.is_symlink():
            continue
        try:
            manifest = _load_manifest(child)
        except KelvaError:
            continue
        if manifest.state in _INCOMPLETE_STATES:
            return manifest
    return None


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


def _rollback_snapshot(
    roots: IsolatedRoots,
    scope: TxScope,
    repo_path: Path | None,
    tx_dir: Path,
    manifest: TxManifest,
    applied_file_count: int,
    *,
    is_auto: bool,
    allowed_file_paths: frozenset[str] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Reverse-order rollback of files, intent-recorded plugins, and git info/exclude."""
    ok = True
    manual_lines: list[str] = []

    # 1. Roll back plugins in reverse order (only those with intent_recorded=True).
    for transition in reversed(manifest.plugin_transitions):
        if not transition.intent_recorded:
            continue
        if transition.before == transition.after:
            continue
        reverse_action = "enable" if transition.before == "enabled" else "disable"
        res = run_host_plugin_action(transition.host, reverse_action, transition.plugin, isolated_roots=roots)
        if res.status != "PASS":
            ok = False
            cmd = format_manual_plugin_command(transition.host, reverse_action, transition.plugin)
            manual_lines.append(f"Plugin rollback failed ({transition.host}:{transition.plugin}): {cmd}")

    # 2. Roll back files in reverse order.
    files_to_revert = manifest.files[:applied_file_count] if is_auto else manifest.files
    for rec in reversed(files_to_revert):
        if allowed_file_paths is not None and rec.logical_path not in allowed_file_paths:
            continue
        root, target = _target_root_and_path(roots, scope, repo_path, rec.logical_path)
        try:
            if not rec.existed_before:
                safe_unlink_file(root, target)
            else:
                if rec.backup_rel_path is None:
                    raise KelvaError("TX_ROLLBACK_FAILED", "Missing backup path", exit_code=EXIT_BLOCK_OR_PROTOCOL)
                if not _BACKUP_REL_RE.match(rec.backup_rel_path):
                    raise KelvaError("TX_ROLLBACK_FAILED", "Invalid backup path", exit_code=EXIT_BLOCK_OR_PROTOCOL)
                backup_path = tx_dir / rec.backup_rel_path
                if backup_path.is_symlink() or not backup_path.resolve(strict=False).is_relative_to(
                    tx_dir.resolve(strict=False)
                ):
                    raise KelvaError("TX_ROLLBACK_FAILED", "Backup path escapes snapshot dir", exit_code=EXIT_BLOCK_OR_PROTOCOL)
                raw_bytes = backup_path.read_bytes()
                if rec.before_sha256 is not None and sha256_bytes(raw_bytes) != rec.before_sha256:
                    raise KelvaError("TX_ROLLBACK_FAILED", "Backup digest mismatch", exit_code=EXIT_BLOCK_OR_PROTOCOL)
                mode = int(rec.mode, 8)
                written_sha = atomic_write_bytes(root, target, raw_bytes, mode=mode)
                if rec.before_sha256 is not None and written_sha != rec.before_sha256:
                    raise KelvaError("TX_ROLLBACK_FAILED", "Restored digest mismatch", exit_code=EXIT_BLOCK_OR_PROTOCOL)
        except (KelvaError, OSError, ValueError):
            ok = False
            if rec.backup_rel_path is not None:
                bkp = shlex.quote(str(tx_dir / rec.backup_rel_path))
                dst = shlex.quote(str(target))
                manual_lines.append(f"cp -p {bkp} {dst}")
            else:
                manual_lines.append(f"rm -f {shlex.quote(str(target))}")

    # 3. Roll back repo info/exclude additions if any.
    if scope == "repo" and repo_path is not None and manifest.exclude_entries_added:
        try:
            _remove_repo_exclude_entries(repo_path, manifest.exclude_entries_added)
        except (KelvaError, OSError):
            ok = False
            manual_lines.append(f"Remove added .kelva/ entry from git info/exclude in {shlex.quote(str(repo_path))}")

    return ok, tuple(manual_lines)


def execute_tx_plan(
    roots: IsolatedRoots,
    plan: TxPlan,
    *,
    repo_path: Path | None = None,
    tx_id: str | None = None,
) -> TxExecutionResult:
    """Execute a pre-validated TxPlan with locking, snapshot, apply, verify, and rollback."""
    if not plan.proceed:
        return TxExecutionResult(
            tx_manifest=None,
            exit_code=plan.exit_code,
            error_code=plan.reason_code,
            message=plan.message,
        )

    scope = plan.scope
    tx_root = resolve_tx_dir(roots, scope, repo_path)
    changed_files: tuple[FileChangePlan, ...] = tuple(
        fp for fp in plan.file_changes if fp.before_content != fp.after_content
    )

    with acquire_scope_lock(roots, scope, repo_path):
        incomplete = _find_incomplete_tx(tx_root)
        if incomplete is not None:
            return TxExecutionResult(
                tx_manifest=incomplete,
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
                error_code="TX_SNAPSHOT_FAILED",
                message=f"Incomplete transaction {incomplete.tx_id} detected; run rollback first",
            )

        # Pre-check every target rule file is not a symlink and has not drifted since planning.
        for fp in changed_files:
            root, target = _target_root_and_path(roots, scope, repo_path, fp.logical_path)
            refuse_if_symlink_target(root, target)
            actual_exists = target.exists() or target.is_symlink()
            if actual_exists != fp.existed_before:
                return TxExecutionResult(
                    tx_manifest=None,
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                    error_code="TX_PLAN_STALE",
                    message="Target rule file existence changed after planning; rerun install/reconcile",
                )
            if fp.existed_before:
                expected_before = sha256_bytes(fp.before_content.encode("utf-8"))
                if sha256_file(root, target) != expected_before:
                    return TxExecutionResult(
                        tx_manifest=None,
                        exit_code=EXIT_BLOCK_OR_PROTOCOL,
                        error_code="TX_PLAN_STALE",
                        message="Target rule file changed after planning; rerun install/reconcile",
                    )

        assigned_id = _validate_tx_id(tx_id) if tx_id is not None else _new_tx_id()
        _, created_at = _utc_now_compact()
        tx_dir = tx_root / assigned_id
        files_dir = tx_dir / "files"

        try:
            files_dir.mkdir(parents=True, exist_ok=False)
            os.chmod(tx_root, 0o700)
            os.chmod(tx_dir, 0o700)
            os.chmod(files_dir, 0o700)

            file_records: list[TxFileRecord] = []
            for fp in changed_files:
                root, target = _target_root_and_path(roots, scope, repo_path, fp.logical_path)
                if fp.existed_before and target.exists():
                    raw_bytes = target.read_bytes()
                    mode = oct(target.stat().st_mode & 0o777)
                    before_sha = sha256_bytes(raw_bytes)
                    rel_bkp = compute_backup_rel_path(fp.logical_path)
                    written_bkp_sha = atomic_write_bytes(tx_dir, tx_dir / rel_bkp, raw_bytes, mode=0o600, dir_mode=0o700)
                    if written_bkp_sha != before_sha:
                        raise KelvaError("TX_SNAPSHOT_FAILED", "Snapshot backup SHA mismatch", exit_code=EXIT_BLOCK_OR_PROTOCOL)
                else:
                    mode = "0o644"
                    before_sha = None
                    rel_bkp = None
                file_records.append(
                    TxFileRecord(
                        logical_path=fp.logical_path,
                        existed_before=fp.existed_before,
                        mode=mode,
                        before_sha256=before_sha,
                        after_sha256=None,
                        backup_rel_path=rel_bkp,
                    )
                )

            transitions = [
                PluginTransitionRecord(
                    host=act.host,
                    plugin=act.plugin,
                    before=act.before,
                    after=act.after,
                    method="cli",
                    intent_recorded=False,
                    confirmed=False,
                )
                for act in plan.plugin_actions
            ]

            exclude_added: tuple[str, ...] = ()
            if scope == "repo" and repo_path is not None:
                exclude_added = _ensure_repo_exclude_entry(repo_path)

            manifest = TxManifest(
                tx_id=assigned_id,
                scope=scope,
                strategy=plan.strategy,
                state="SNAPSHOT_CREATED",
                exit_code=EXIT_OK,
                created_at=created_at,
                files=tuple(file_records),
                plugin_transitions=tuple(transitions),
                skipped_actions=(),
                exclude_entries_added=exclude_added,
            )
            _save_manifest(tx_root, tx_dir, manifest)
        except (KelvaError, OSError) as exc:
            raise KelvaError(
                "TX_SNAPSHOT_FAILED",
                f"Failed to create transaction snapshot: {type(exc).__name__}",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            ) from exc

        # Transition to APPLYING.
        manifest = TxManifest(**{**manifest.__dict__, "state": "APPLYING"})
        _save_manifest(tx_root, tx_dir, manifest)
        skipped_actions: list[dict[str, str]] = []
        applied_files = 0
        fail_reason: str | None = None
        fail_code: str | None = None

        try:
            # 1. Execute CLI plugin actions with pre-persisted intent.
            updated_transitions = list(manifest.plugin_transitions)
            for idx, act in enumerate(plan.plugin_actions):
                updated_transitions[idx] = PluginTransitionRecord(
                    host=act.host,
                    plugin=act.plugin,
                    before=act.before,
                    after=act.after,
                    method="cli",
                    intent_recorded=True,
                    confirmed=False,
                )
                manifest = TxManifest(**{**manifest.__dict__, "plugin_transitions": tuple(updated_transitions)})
                _save_manifest(tx_root, tx_dir, manifest)

                cli_res = run_host_plugin_action(act.host, act.action, act.plugin, isolated_roots=roots)
                if cli_res.status == "PASS":
                    updated_transitions[idx] = PluginTransitionRecord(
                        host=act.host,
                        plugin=act.plugin,
                        before=act.before,
                        after=act.after,
                        method="cli",
                        intent_recorded=True,
                        confirmed=True,
                    )
                elif cli_res.status == "SKIPPED":
                    updated_transitions[idx] = PluginTransitionRecord(
                        host=act.host,
                        plugin=act.plugin,
                        before=act.before,
                        after=act.before,
                        method="skipped",
                        intent_recorded=False,
                        confirmed=False,
                    )
                    if act.required_for_strategy:
                        manifest = TxManifest(**{**manifest.__dict__, "plugin_transitions": tuple(updated_transitions)})
                        _save_manifest(tx_root, tx_dir, manifest)
                        fail_code = "TX_HOST_CLI_MISSING"
                        fail_reason = f"Required host CLI missing for {act.host}:{act.plugin}"
                        break
                    skipped_actions.append(
                        {
                            "host": act.host,
                            "plugin": act.plugin,
                            "reason": "cli_missing",
                            "manualCommand": cli_res.manual_command or "",
                        }
                    )
                else:
                    fail_code = "TX_AUTO_ROLLED_BACK"
                    fail_reason = f"Host CLI failed for {act.host}:{act.plugin} ({cli_res.detail})"
                    break
                manifest = TxManifest(
                    **{
                        **manifest.__dict__,
                        "plugin_transitions": tuple(updated_transitions),
                        "skipped_actions": tuple(skipped_actions),
                    }
                )
                _save_manifest(tx_root, tx_dir, manifest)

            # 2. Atomically write rule files (mark file intent BEFORE replace so partial failure rolls back).
            if fail_reason is None:
                updated_records = list(manifest.files)
                for idx, fp in enumerate(changed_files):
                    root, target = _target_root_and_path(roots, scope, repo_path, fp.logical_path)
                    applied_files = idx + 1
                    expected_after_sha = sha256_bytes(fp.after_content.encode("utf-8"))
                    rec = updated_records[idx]
                    updated_records[idx] = TxFileRecord(
                        logical_path=rec.logical_path,
                        existed_before=rec.existed_before,
                        mode=rec.mode,
                        before_sha256=rec.before_sha256,
                        after_sha256=expected_after_sha,
                        backup_rel_path=rec.backup_rel_path,
                    )
                    manifest = TxManifest(**{**manifest.__dict__, "files": tuple(updated_records)})
                    _save_manifest(tx_root, tx_dir, manifest)

                    mode_str, after_sha = atomic_write_text(root, target, fp.after_content)
                    updated_records[idx] = TxFileRecord(
                        logical_path=rec.logical_path,
                        existed_before=rec.existed_before,
                        mode=mode_str,
                        before_sha256=rec.before_sha256,
                        after_sha256=after_sha,
                        backup_rel_path=rec.backup_rel_path,
                    )
                    manifest = TxManifest(**{**manifest.__dict__, "files": tuple(updated_records)})
                    _save_manifest(tx_root, tx_dir, manifest)
        except (KelvaError, OSError) as exc:
            fail_code = "TX_AUTO_ROLLED_BACK"
            fail_reason = f"Write failure during apply: {type(exc).__name__}"

        # VERIFYING phase.
        if fail_reason is None:
            manifest = TxManifest(**{**manifest.__dict__, "state": "VERIFYING"})
            _save_manifest(tx_root, tx_dir, manifest)
            try:
                for rec in manifest.files:
                    root, target = _target_root_and_path(roots, scope, repo_path, rec.logical_path)
                    actual = sha256_file(root, target)
                    if actual != rec.after_sha256:
                        raise KelvaError("TX_VERIFY_FAILED", "File SHA mismatch during verify", exit_code=EXIT_ABORTED_OR_TAMPERED)
                    if plan.strategy != "uninstall":
                        text = target.read_text(encoding="utf-8")
                        insp = inspect_managed_block(text)
                        if insp.status != "CLEAN" or insp.raw_block is None:
                            raise KelvaError("TX_VERIFY_FAILED", "Managed block integrity check failed", exit_code=EXIT_ABORTED_OR_TAMPERED)
                        if len(insp.raw_block.splitlines()) > MANAGED_BLOCK_MAX_LINES:
                            raise KelvaError("MF_BLOCK_OVER_BUDGET", "Managed block exceeds line budget", exit_code=EXIT_ABORTED_OR_TAMPERED)
                        assert_no_private_leak(insp.raw_block, context="managed_block")
            except (KelvaError, OSError) as exc:
                fail_code = "TX_AUTO_ROLLED_BACK"
                fail_reason = f"Post-write verification failed: {exc}"

        if fail_reason is None:
            manifest = TxManifest(**{**manifest.__dict__, "state": "COMMITTED", "exit_code": EXIT_OK})
            _save_manifest(tx_root, tx_dir, manifest)
            atomic_write_text(tx_root, tx_root / "latest", assigned_id + "\n", default_mode=0o600, dir_mode=0o700)
            return TxExecutionResult(
                tx_manifest=manifest,
                exit_code=EXIT_OK,
                error_code=None,
                message=f"事务已提交：{assigned_id}",
            )

        # AUTO_ROLLING_BACK phase.
        manifest = TxManifest(**{**manifest.__dict__, "state": "AUTO_ROLLING_BACK"})
        _save_manifest(tx_root, tx_dir, manifest)
        rb_ok, manual_lines = _rollback_snapshot(
            roots, scope, repo_path, tx_dir, manifest, applied_files, is_auto=True
        )
        if rb_ok:
            manifest = TxManifest(
                **{**manifest.__dict__, "state": "ROLLED_BACK", "exit_code": EXIT_ABORTED_OR_TAMPERED}
            )
            _save_manifest(tx_root, tx_dir, manifest)
            return TxExecutionResult(
                tx_manifest=manifest,
                exit_code=EXIT_ABORTED_OR_TAMPERED,
                error_code=fail_code or "TX_AUTO_ROLLED_BACK",
                message=f"执行失败并已自动回滚（{fail_reason}）",
            )

        manifest = TxManifest(
            **{**manifest.__dict__, "state": "ROLLBACK_FAILED_MANUAL_RECOVERY", "exit_code": EXIT_BLOCK_OR_PROTOCOL}
        )
        _save_manifest(tx_root, tx_dir, manifest)
        return TxExecutionResult(
            tx_manifest=manifest,
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
            error_code="TX_ROLLBACK_FAILED",
            message="自动回滚未完全成功，已保留快照，请按人工恢复指令执行",
            manual_recovery_lines=(f"Snapshot directory: {shlex.quote(str(tx_dir))}", *manual_lines),
        )


def execute_rollback(
    roots: IsolatedRoots,
    target_tx: str = "latest",
    *,
    repo_path: Path | None = None,
) -> TxExecutionResult:
    """Manually roll back a committed (or incomplete) transaction with drift protection."""
    scope: TxScope = "repo" if repo_path is not None else "global"
    tx_root = resolve_tx_dir(roots, scope, repo_path)

    with acquire_scope_lock(roots, scope, repo_path):
        resolved_id = target_tx.strip()
        if resolved_id == "latest":
            latest_text = safe_read_text(tx_root, tx_root / "latest")
            if latest_text is None:
                return TxExecutionResult(
                    tx_manifest=None,
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                    error_code="TX_SNAPSHOT_FAILED",
                    message="未找到可回滚的 latest 事务记录",
                )
            resolved_id = latest_text.strip()

        resolved_id = _validate_tx_id(resolved_id)
        tx_dir = _ensure_safe_kelva_subdir(tx_root, resolved_id)
        manifest = _load_manifest(tx_dir)
        _validate_manifest_scope(roots, scope, repo_path, tx_dir, resolved_id, manifest)
        if manifest.state == "ROLLED_BACK":
            return TxExecutionResult(
                tx_manifest=manifest,
                exit_code=EXIT_OK,
                error_code=None,
                message=f"事务 {manifest.tx_id} 已处于 ROLLED_BACK 状态（幂等成功）",
            )

        was_incomplete = manifest.state != "COMMITTED"
        current_hashes: dict[str, str | None] = {}
        for rec in manifest.files:
            root, path = _target_root_and_path(roots, scope, repo_path, rec.logical_path)
            current_hashes[rec.logical_path] = sha256_file(root, path)

        allowed_file_paths: frozenset[str] | None = None
        if not was_incomplete:
            ok_pre, drifted = verify_rollback_preconditions(manifest, current_hashes)
            if not ok_pre:
                return TxExecutionResult(
                    tx_manifest=manifest,
                    exit_code=EXIT_ABORTED_OR_TAMPERED,
                    error_code="TX_ROLLBACK_DRIFTED",
                    message=f"检测到提交后文件被手动修改（{', '.join(drifted)}），已中止回滚以防抹除新编辑",
                )
        else:
            allowed_file_paths, drifted = plan_incomplete_rollback_targets(manifest, current_hashes)
            if drifted:
                return TxExecutionResult(
                    tx_manifest=manifest,
                    exit_code=EXIT_ABORTED_OR_TAMPERED,
                    error_code="TX_ROLLBACK_DRIFTED",
                    message=f"检测到未完成事务目标文件被手动修改（{', '.join(drifted)}），已中止回滚以防抹除新编辑",
                )

        manifest = TxManifest(**{**manifest.__dict__, "state": "MANUAL_ROLLING_BACK"})
        _save_manifest(tx_root, tx_dir, manifest)

        rb_ok, manual_lines = _rollback_snapshot(
            roots,
            scope,
            repo_path,
            tx_dir,
            manifest,
            len(manifest.files),
            is_auto=False,
            allowed_file_paths=allowed_file_paths,
        )
        if rb_ok:
            manifest = TxManifest(**{**manifest.__dict__, "state": "ROLLED_BACK", "exit_code": EXIT_OK})
            _save_manifest(tx_root, tx_dir, manifest)
            return TxExecutionResult(
                tx_manifest=manifest,
                exit_code=EXIT_OK,
                error_code=None,
                message=f"事务 {manifest.tx_id} 已字节级回滚",
            )

        manifest = TxManifest(
            **{**manifest.__dict__, "state": "ROLLBACK_FAILED_MANUAL_RECOVERY", "exit_code": EXIT_BLOCK_OR_PROTOCOL}
        )
        _save_manifest(tx_root, tx_dir, manifest)
        return TxExecutionResult(
            tx_manifest=manifest,
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
            error_code="TX_ROLLBACK_FAILED",
            message="回滚未完全成功，已保留快照，请按人工恢复指令执行",
            manual_recovery_lines=(f"Snapshot directory: {shlex.quote(str(tx_dir))}", *manual_lines),
        )
