"""Optional explicit --online read-only version check (never called offline)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass

from kelva.core.models import CheckStatus, KitManifest


@dataclass(frozen=True)
class OnlineCheckResult:
    status: CheckStatus
    detail: str
    outdated: tuple[str, ...] = ()


def check_remote_versions(manifest: KitManifest, *, timeout_sec: float = 3.0) -> OnlineCheckResult:
    """Query GitHub latest commit SHA for pinned components; return SKIPPED when offline."""
    outdated: list[str] = []
    headers = {"User-Agent": f"kelva/{manifest.kit_version}", "Accept": "application/vnd.github+json"}
    checked = 0
    for comp in manifest.components:
        url = f"https://api.github.com/repos/{comp.source.repo}/commits/HEAD"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                if resp.status != 200:
                    continue
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            return OnlineCheckResult(status="SKIPPED", detail="offline_or_unreachable")
        sha = payload.get("sha") if isinstance(payload, dict) else None
        if isinstance(sha, str) and len(sha) == 40:
            checked += 1
            if sha != comp.source.commit:
                outdated.append(comp.id)
    if checked == 0:
        return OnlineCheckResult(status="SKIPPED", detail="no_remote_data")
    return OnlineCheckResult(
        status="PASS",
        detail=f"checked={checked},outdated={len(outdated)}",
        outdated=tuple(outdated),
    )
