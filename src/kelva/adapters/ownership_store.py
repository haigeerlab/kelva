"""Atomic ownership ledger persistence under <home>/.kelva/ownership.json."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from kelva.adapters.fs_safe import IsolatedRoots, atomic_write_text, safe_read_text
from kelva.core.manage_models import OwnershipRecord
from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, KelvaError


def _ownership_path(roots: IsolatedRoots) -> tuple[Path, Path]:
    base = roots.home.resolve(strict=False)
    kelva_dir = base / ".kelva"
    ledger = kelva_dir / "ownership.json"
    if kelva_dir.is_symlink() or ledger.is_symlink():
        raise KelvaError(
            "FS_SYMLINK_REFUSED_WRITE",
            "Refusing symlinked ownership ledger path",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    if not ledger.resolve(strict=False).is_relative_to(base):
        raise KelvaError(
            "FS_SYMLINK_REFUSED_WRITE",
            "Ownership ledger escapes home root",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return base, ledger


def _opt_str(raw: dict[str, object], key: str) -> str | None:
    val = raw.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise KelvaError("TX_SNAPSHOT_FAILED", f"Ownership record field '{key}' must be string or null", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    return val


def _parse_strict_record(raw: object) -> OwnershipRecord:
    if not isinstance(raw, dict):
        raise KelvaError("TX_SNAPSHOT_FAILED", "Ownership ledger record must be an object", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    host = raw.get("host")
    if host not in ("agy", "claude", "codex"):
        raise KelvaError("TX_SNAPSHOT_FAILED", f"Invalid ownership record host: {host!r}", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    kind = raw.get("kind")
    if kind not in ("plugin", "marketplace"):
        raise KelvaError("TX_SNAPSHOT_FAILED", f"Invalid ownership record kind: {kind!r}", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    created = raw.get("createdByKelva")
    if not isinstance(created, bool):
        raise KelvaError("TX_SNAPSHOT_FAILED", "Ownership record createdByKelva must be boolean", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    name = raw.get("name")
    comp_id = raw.get("componentId")
    if not isinstance(name, str) or not name or not isinstance(comp_id, str) or not comp_id:
        raise KelvaError("TX_SNAPSHOT_FAILED", "Ownership record missing name/componentId", exit_code=EXIT_BLOCK_OR_PROTOCOL)
    status = _opt_str(raw, "status")
    detail = _opt_str(raw, "detail")
    return OwnershipRecord(
        host=host,
        kind=kind,
        name=name,
        component_id=comp_id,
        created_by_kelva=created,
        commit=_opt_str(raw, "commit"),
        source_slot=_opt_str(raw, "sourceSlot"),
        status=status if status is not None else "PASS",
        detail=detail if detail is not None else "ok",
        recovery_command=_opt_str(raw, "recoveryCommand"),
    )


def load_ownership_ledger(roots: IsolatedRoots) -> list[OwnershipRecord]:
    """Load and strictly validate ownership ledger; never overwrite corrupted files."""
    base, ledger = _ownership_path(roots)
    text = safe_read_text(base, ledger)
    if text is None:
        return []
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise KelvaError(
            "TX_SNAPSHOT_FAILED",
            f"Ownership ledger corrupted (refusing to overwrite): {type(exc).__name__}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc
    if not isinstance(raw, dict) or raw.get("schema") != "kelva.ownership_ledger/v1":
        raise KelvaError(
            "TX_SNAPSHOT_FAILED",
            "Ownership ledger schema invalid (refusing to overwrite)",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    records_raw = raw.get("records")
    if not isinstance(records_raw, list):
        raise KelvaError(
            "TX_SNAPSHOT_FAILED",
            "Ownership ledger records field must be a list",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return [_parse_strict_record(item) for item in records_raw]


def validate_ownership_ledger(roots: IsolatedRoots) -> None:
    """Fail-closed preflight check for ownership ledger path and existing contents."""
    load_ownership_ledger(roots)


def save_ownership_records(roots: IsolatedRoots, updates: tuple[OwnershipRecord, ...]) -> None:
    """Merge ownership updates by (host, kind, name) and persist atomically (0o600)."""
    if not updates:
        return
    base, ledger = _ownership_path(roots)
    existing = load_ownership_ledger(roots)
    by_key: dict[tuple[str, str, str], OwnershipRecord] = {
        (rec.host, rec.kind, rec.name): rec for rec in existing
    }
    for rec in updates:
        key = (rec.host, rec.kind, rec.name)
        prev = by_key.get(key)
        # Preserve original createdByKelva=True if Kelva created it earlier and is only updating metadata.
        if prev is not None and prev.created_by_kelva and not rec.created_by_kelva and rec.detail == "reused":
            by_key[key] = OwnershipRecord(
                host=rec.host,
                kind=rec.kind,
                name=rec.name,
                component_id=rec.component_id,
                created_by_kelva=True,
                commit=rec.commit or prev.commit,
                source_slot=rec.source_slot or prev.source_slot,
                status=rec.status,
                detail=rec.detail,
                recovery_command=rec.recovery_command,
            )
        else:
            by_key[key] = rec

    payload = {
        "schema": "kelva.ownership_ledger/v1",
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "records": [by_key[k].to_dict() for k in sorted(by_key)],
    }
    atomic_write_text(
        base,
        ledger,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        default_mode=0o600,
        dir_mode=0o700,
    )
