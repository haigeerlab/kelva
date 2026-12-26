"""L2 loader for declarative Kelva kit manifests (wheel-bundled first, repo fallback)."""

from __future__ import annotations

import json
from pathlib import Path

from kelva.core.manifest import parse_manifest
from kelva.core.models import EXIT_BLOCK_OR_PROTOCOL, KelvaError, KitManifest


def default_manifest_path(*, anchor: Path | None = None) -> Path:
    """Locate bundled manifest inside installed wheel first, falling back to source repo layout."""
    here = (anchor or Path(__file__)).resolve()
    bundled = here.parent.parent / "_bundled_manifests" / "kelva.json"
    if bundled.is_file():
        return bundled
    return here.parents[3] / "manifests" / "kelva.json"


def load_manifest(manifest_arg: str | None, *, anchor: Path | None = None) -> KitManifest:
    """Load and validate kelva.json from an explicit path or the default manifest location."""
    path = Path(manifest_arg).expanduser() if manifest_arg else default_manifest_path(anchor=anchor)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise KelvaError(
            "MF_SCHEMA_INVALID",
            f"Unable to read manifest file: {exc.strerror or type(exc).__name__}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc
    try:
        raw_doc = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise KelvaError(
            "MF_SCHEMA_INVALID",
            f"Manifest is not valid JSON: {exc}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc
    return parse_manifest(raw_doc)
