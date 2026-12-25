"""Safe boundary-checked filesystem helpers and isolated HOME resolution."""

from __future__ import annotations

import os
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


def safe_resolve_under(root: Path, candidate: Path, *, allow_missing: bool = False) -> Path:
    """Resolve candidate strictly under root, rejecting escaping or broken symlinks."""
    try:
        root_resolved = root.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise KelvaError(
            "FS_SYMLINK_ESCAPE",
            f"Unable to resolve root path: {exc}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc

    strict = candidate.is_symlink() if not allow_missing else False
    try:
        resolved = candidate.resolve(strict=strict)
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
    """Read UTF-8 text if candidate exists safely under root; return None when absent."""
    if not candidate.exists() and not candidate.is_symlink():
        return None
    resolved = safe_resolve_under(root, candidate, allow_missing=False)
    if not resolved.is_file():
        return None
    return resolved.read_text(encoding="utf-8", errors="replace")


def safe_iter_children(root: Path, base: Path) -> list[Path]:
    """List direct child entries under base after verifying boundary containment."""
    if not base.exists() and not base.is_symlink():
        return []
    resolved_base = safe_resolve_under(root, base, allow_missing=False)
    if not resolved_base.is_dir():
        return []
    children: list[Path] = []
    for entry in sorted(resolved_base.iterdir(), key=lambda p: p.name):
        resolved_entry = safe_resolve_under(root, entry, allow_missing=False)
        children.append(resolved_entry)
    return children
