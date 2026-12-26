"""Safe boundary-checked filesystem helpers and isolated HOME resolution."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, KelvaError

_ALLOWED_ENV_KEYS = ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME")


@dataclass(frozen=True)
class IsolatedRoots:
    home: Path
    state_dir: Path
    xdg_config_home: Path
    codex_home: Path
    isolated: bool


def _read_allowed_env(env: Mapping[str, str] | None) -> dict[str, str]:
    source = env if env is not None else os.environ
    return {key: source.get(key, "").strip() for key in _ALLOWED_ENV_KEYS}


def resolve_roots(
    *,
    home_arg: str | None = None,
    env: Mapping[str, str] | None = None,
) -> IsolatedRoots:
    """Resolve user/isolation roots and block any env var escaping an isolated root."""
    allowed = _read_allowed_env(env)
    home_override = (home_arg or "").strip() or allowed["KELVA_HOME_OVERRIDE"]
    isolated = bool(home_override)

    try:
        home_root = Path(home_override).expanduser().resolve() if isolated else Path.home().resolve()
    except (OSError, RuntimeError) as exc:
        raise KelvaError(
            "FS_ISOLATION_ESCAPE",
            f"Unable to resolve home root: {exc}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc

    def _derive(env_key: str, default_rel: str) -> Path:
        raw = allowed[env_key]
        if not raw:
            return home_root / default_rel
        raw_path = Path(raw).expanduser()
        try:
            resolved = raw_path.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise KelvaError(
                "FS_ISOLATION_ESCAPE",
                f"Unable to resolve {env_key}: {exc}",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            ) from exc
        if isolated and not resolved.is_relative_to(home_root):
            raise KelvaError(
                "FS_ISOLATION_ESCAPE",
                f"Environment variable {env_key} points outside isolated home root",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
                details={"envKey": env_key},
            )
        return resolved

    return IsolatedRoots(
        home=home_root,
        state_dir=_derive("KELVA_STATE_DIR", ".kelva/tx"),
        xdg_config_home=_derive("XDG_CONFIG_HOME", ".config"),
        codex_home=_derive("CODEX_HOME", ".codex"),
        isolated=isolated,
    )


def _permission_error(target: Path) -> KelvaError:
    return KelvaError(
        "FS_PERMISSION_DENIED",
        f"Permission denied accessing path: {target.name or '<root>'}",
        exit_code=EXIT_BLOCK_OR_PROTOCOL,
    )


def _safe_stat(target: Path, *, follow_symlinks: bool) -> os.stat_result | None:
    """Call stat/lstat, mapping absence to None and PermissionError/ELOOP to KelvaError."""
    try:
        return os.stat(target) if follow_symlinks else os.lstat(target)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except PermissionError as exc:
        raise _permission_error(target) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise KelvaError(
                "FS_SYMLINK_ESCAPE",
                f"Broken or looping symlink encountered: {target.name or '<root>'}",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
                details={"reason": str(exc)},
            ) from exc
        raise


def safe_path_exists(candidate: Path) -> bool:
    """Check path existence via os.stat so PermissionError is never swallowed (Python 3.14+)."""
    return _safe_stat(candidate, follow_symlinks=True) is not None


def _exists_or_symlink(candidate: Path) -> bool:
    """Check entry presence via os.lstat so PermissionError is never swallowed (Python 3.14+)."""
    return _safe_stat(candidate, follow_symlinks=False) is not None


def _is_symlink(candidate: Path) -> bool:
    st = _safe_stat(candidate, follow_symlinks=False)
    return st is not None and stat.S_ISLNK(st.st_mode)


def safe_resolve_under(root: Path, candidate: Path, *, allow_missing: bool = False) -> Path:
    """Resolve candidate strictly under root, rejecting escaping or broken symlinks."""
    try:
        root_resolved = root.resolve(strict=False)
    except PermissionError as exc:
        raise _permission_error(root) from exc
    except (OSError, RuntimeError) as exc:
        raise KelvaError(
            "FS_SYMLINK_ESCAPE",
            f"Unable to resolve root path: {exc}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc

    strict = _is_symlink(candidate) if not allow_missing else False
    try:
        resolved = candidate.resolve(strict=strict)
    except PermissionError as exc:
        raise _permission_error(candidate) from exc
    except (OSError, RuntimeError) as exc:
        raise KelvaError(
            "FS_SYMLINK_ESCAPE",
            f"Broken or looping symlink encountered: {candidate.name}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
            details={"reason": str(exc)},
        ) from exc

    if not resolved.is_relative_to(root_resolved):
        raise KelvaError(
            "FS_SYMLINK_ESCAPE",
            f"Path escapes allowed boundary root: {candidate.name}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return resolved


def safe_read_text(root: Path, candidate: Path) -> str | None:
    """Read UTF-8 text preserving original line endings if candidate exists safely under root."""
    if not _exists_or_symlink(candidate):
        return None
    resolved = safe_resolve_under(root, candidate, allow_missing=False)
    st = _safe_stat(resolved, follow_symlinks=True)
    if st is None or not stat.S_ISREG(st.st_mode):
        return None
    try:
        return resolved.read_bytes().decode("utf-8", errors="replace")
    except PermissionError as exc:
        raise _permission_error(candidate) from exc


def safe_iter_children(root: Path, base: Path) -> list[Path]:
    """List direct child entries under base after verifying boundary containment."""
    if not _exists_or_symlink(base):
        return []
    resolved_base = safe_resolve_under(root, base, allow_missing=False)
    st = _safe_stat(resolved_base, follow_symlinks=True)
    if st is None or not stat.S_ISDIR(st.st_mode):
        return []
    try:
        entries = sorted(resolved_base.iterdir(), key=lambda p: p.name)
    except PermissionError as exc:
        raise _permission_error(base) from exc
    children: list[Path] = []
    for entry in entries:
        resolved_entry = safe_resolve_under(root, entry, allow_missing=False)
        children.append(resolved_entry)
    return children


def sha256_bytes(data: bytes) -> str:
    """Return full 64-char lowercase hex SHA-256 of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(root: Path, candidate: Path) -> str | None:
    """Return SHA-256 digest of a regular file strictly inside root, or None if absent."""
    if not _exists_or_symlink(candidate):
        return None
    resolved = safe_resolve_under(root, candidate, allow_missing=False)
    st = _safe_stat(resolved, follow_symlinks=True)
    if st is None or not stat.S_ISREG(st.st_mode):
        return None
    try:
        return sha256_bytes(resolved.read_bytes())
    except PermissionError as exc:
        raise _permission_error(candidate) from exc


def _fsync_dir(dir_path: Path) -> None:
    try:
        dir_fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def refuse_if_symlink_target(root: Path, candidate: Path) -> Path:
    """Verify parent stays inside root and reject symlink targets (fail-closed)."""
    if candidate.is_symlink():
        raise KelvaError(
            "FS_SYMLINK_REFUSED_WRITE",
            "Refusing to write through a symlinked rule file (fail-closed)",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    parent_resolved = safe_resolve_under(root, candidate.parent, allow_missing=True)
    root_resolved = root.resolve(strict=False)
    if not parent_resolved.is_relative_to(root_resolved):
        raise KelvaError(
            "FS_SYMLINK_REFUSED_WRITE",
            "Parent directory escapes boundary root",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return parent_resolved / candidate.name


def atomic_write_text(
    root: Path,
    target: Path,
    content: str,
    *,
    default_mode: int = 0o644,
    dir_mode: int = 0o755,
) -> tuple[str, str]:
    """Atomically write UTF-8 text via temp + fsync + copymode + replace + dir fsync.

    Returns (mode_octal_str, written_sha256). Refuses symlink targets fail-closed.
    """
    safe_target = refuse_if_symlink_target(root, target)
    parent = safe_target.parent
    parent.mkdir(parents=True, exist_ok=True)
    if dir_mode != 0o755:
        os.chmod(parent, dir_mode)

    if safe_target.exists():
        mode = stat.S_IMODE(safe_target.stat().st_mode)
    else:
        mode = default_mode

    data = content.encode("utf-8")
    expected_sha = sha256_bytes(data)

    fd, tmp_name = tempfile.mkstemp(prefix=".kelva-tmp-", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, safe_target)
        _fsync_dir(parent)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    actual_sha = sha256_bytes(safe_target.read_bytes())
    if actual_sha != expected_sha:
        raise KelvaError(
            "TX_VERIFY_FAILED",
            "Post-write SHA-256 verification mismatch",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return oct(mode), actual_sha


def atomic_write_bytes(
    root: Path,
    target: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    dir_mode: int = 0o700,
) -> str:
    """Atomically write raw bytes (used for backups restoring exact original bytes)."""
    safe_target = refuse_if_symlink_target(root, target)
    parent = safe_target.parent
    parent.mkdir(parents=True, exist_ok=True)
    if dir_mode != 0o755:
        os.chmod(parent, dir_mode)

    expected_sha = sha256_bytes(data)
    fd, tmp_name = tempfile.mkstemp(prefix=".kelva-tmp-", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, safe_target)
        _fsync_dir(parent)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    actual_sha = sha256_bytes(safe_target.read_bytes())
    if actual_sha != expected_sha:
        raise KelvaError(
            "TX_VERIFY_FAILED",
            "Post-write SHA-256 verification mismatch",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return actual_sha


def safe_unlink_file(root: Path, target: Path) -> None:
    """Remove a non-symlink file strictly contained under root."""
    if not target.exists() and not target.is_symlink():
        return
    safe_target = refuse_if_symlink_target(root, target)
    if safe_target.exists():
        safe_target.unlink()
        _fsync_dir(safe_target.parent)
