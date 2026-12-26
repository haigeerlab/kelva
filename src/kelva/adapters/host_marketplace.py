"""Host marketplace source verification and Kelva-owned slot replacement helpers."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Callable

from kelva.adapters.fs_safe import IsolatedRoots
from kelva.core.models import HostId

_SHA40_RE = re.compile(r"[0-9a-f]{40}")
_SAFE_COMP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

SubprocRunner = Callable[..., tuple[int | None, str, str, str | None]]


def extract_marketplace_source(payload: object, mkt_name: str) -> str | None:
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
            if isinstance(raw, str) and raw:
                return raw
            if isinstance(raw, dict):
                for sub_key in ("path", "root"):
                    sub_val = raw.get(sub_key)
                    if isinstance(sub_val, str) and sub_val:
                        return sub_val
    return None


def inspect_existing_marketplace_source(
    exe: str,
    mkt_name: str,
    *,
    run_subprocess: SubprocRunner,
    isolated_roots: IsolatedRoots | None,
    timeout_sec: float,
) -> tuple[bool, str | None, str]:
    """Query host CLI for mkt_name's configured source string."""
    rc, stdout, _, err_tag = run_subprocess(
        [exe, "plugin", "marketplace", "list", "--json"],
        isolated_roots=isolated_roots,
        timeout_sec=min(timeout_sec, 15.0),
    )
    if err_tag is not None or rc != 0 or not stdout:
        return False, None, "marketplace_source_unverified"
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return False, None, "marketplace_source_unverified"
    raw_src = extract_marketplace_source(payload, mkt_name)
    if not raw_src:
        return False, None, "marketplace_source_unverified"
    return True, raw_src, "ok"


def is_strict_kelva_slot_path(roots: IsolatedRoots | None, comp_id: str, raw_src: str) -> Path | None:
    """Return resolved path iff raw_src strictly equals <home>/.kelva/sources/<comp_id>/<40-hex-sha>."""
    if roots is None or not _SAFE_COMP_ID_RE.match(comp_id):
        return None
    if "://" in raw_src or raw_src != raw_src.strip() or any(ord(ch) < 32 for ch in raw_src):
        return None
    candidate = Path(raw_src)
    if not candidate.is_absolute():
        return None
    if candidate.is_symlink():
        return None
    try:
        base_dir = (roots.home / ".kelva" / "sources" / comp_id).resolve(strict=False)
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(base_dir):
        return None
    if resolved.parent != base_dir or not _SHA40_RE.fullmatch(resolved.name):
        return None
    return resolved


def verify_existing_marketplace_source(
    exe: str,
    mkt_name: str,
    expected_slot: Path,
    *,
    run_subprocess: SubprocRunner,
    isolated_roots: IsolatedRoots | None,
    timeout_sec: float,
) -> tuple[bool, str]:
    """Verify an already-registered marketplace strictly points at expected_slot."""
    ok, raw_src, err = inspect_existing_marketplace_source(
        exe, mkt_name, run_subprocess=run_subprocess, isolated_roots=isolated_roots, timeout_sec=timeout_sec
    )
    if not ok or raw_src is None:
        return False, err
    if "://" in raw_src or raw_src != raw_src.strip() or any(ord(ch) < 32 for ch in raw_src) or not Path(raw_src).is_absolute():
        return False, "marketplace_source_mismatch"
    actual_resolved = Path(raw_src).resolve(strict=False)
    if actual_resolved != expected_slot.resolve(strict=False):
        return False, "marketplace_source_mismatch"
    return True, "reused"


def replace_kelva_marketplace(
    exe: str,
    binary: str,
    host: HostId,
    mkt_name: str,
    selector: str,
    old_slot: Path,
    new_slot: Path,
    *,
    run_subprocess: SubprocRunner,
    isolated_roots: IsolatedRoots | None,
    timeout_sec: float,
) -> tuple[bool, str, tuple[str, ...], str | None]:
    """Safely uninstall plugin, remove Kelva-owned old marketplace, and add new_slot.

    Returns (ok, detail, commands_run, recovery_command).
    """
    cmds: list[str] = []
    rm_plugin_sub = "uninstall" if host == "claude" else "remove"
    restore_cmd = f"{binary} plugin marketplace add {shlex.quote(str(old_slot))}"

    un_argv = [exe, "plugin", rm_plugin_sub, "--", selector]
    cmds.append(" ".join(shlex.quote(p) for p in un_argv))
    rc_un, out_un, err_un, tag_un = run_subprocess(un_argv, isolated_roots=isolated_roots, timeout_sec=timeout_sec)
    if tag_un is not None or rc_un != 0:
        msg = tag_un or ((err_un or out_un).splitlines()[0][:120] if (err_un or out_un) else f"exit_{rc_un}")
        return False, f"upgrade_uninstall_failed:{msg}", tuple(cmds), f"{binary} plugin {rm_plugin_sub} -- {shlex.quote(selector)}"

    rm_mkt_argv = [exe, "plugin", "marketplace", "remove", "--", mkt_name]
    cmds.append(" ".join(shlex.quote(p) for p in rm_mkt_argv))
    rc_rm, out_rm, err_rm, tag_rm = run_subprocess(rm_mkt_argv, isolated_roots=isolated_roots, timeout_sec=timeout_sec)
    if tag_rm is not None or rc_rm != 0:
        msg = tag_rm or ((err_rm or out_rm).splitlines()[0][:120] if (err_rm or out_rm) else f"exit_{rc_rm}")
        return False, f"marketplace_remove_failed:{msg}", tuple(cmds), restore_cmd

    add_argv = [exe, "plugin", "marketplace", "add", str(new_slot)]
    cmds.append(" ".join(shlex.quote(p) for p in add_argv))
    rc_add, out_add, err_add, tag_add = run_subprocess(add_argv, isolated_roots=isolated_roots, timeout_sec=timeout_sec)
    if tag_add is not None or rc_add != 0:
        msg = tag_add or ((err_add or out_add).splitlines()[0][:120] if (err_add or out_add) else f"exit_{rc_add}")
        return False, f"marketplace_replace_add_failed:{msg}", tuple(cmds), restore_cmd

    return True, "replaced", tuple(cmds), None
