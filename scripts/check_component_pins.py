"""Check official component pins before release. Never used by the Kelva CLI."""

import json
import subprocess
import sys
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "src"))

from kelva.adapters.manifest_store import load_manifest
from kelva.core.models import ComponentSource, KelvaError


def latest_release(repo: str) -> str:
    with urlopen(f"https://api.github.com/repos/{repo}/releases/latest", timeout=15) as response:
        data = json.load(response)
    tag = data.get("tag_name") if isinstance(data, dict) else None
    if not isinstance(tag, str) or not tag.strip():
        raise ValueError("missing GitHub Release metadata")
    return tag


def check_pin(source: ComponentSource) -> str:
    if not source.tag:
        raise ValueError("missing official tag")
    ref = f"refs/tags/{source.tag}"
    peeled = ref + "^{}"
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", f"https://github.com/{source.repo}.git", ref, peeled],
        text=True, timeout=30, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    refs = {name: sha for sha, name in (line.split() for line in output.splitlines())}
    if ref not in refs:
        raise ValueError("missing remote tag")
    # An annotated tag's object ID is not the commit installed by Kelva.
    commit = refs.get(peeled, refs[ref])
    if commit != source.commit:
        raise ValueError(f"commit mismatch: remote {commit}, pinned {source.commit}")
    latest = latest_release(source.repo)
    return "OK" if latest == source.tag else f"REVIEW: latest GitHub Release {latest!r}"


def main() -> int:
    try:
        manifest = load_manifest(str(ROOT / "manifests" / "kelva.json"))
    except KelvaError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    failed = False
    for component in manifest.components:
        source = component.source
        try:
            result = check_pin(source)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result = f"FAIL: {exc}"
            failed = True
        print(f"{component.id} {source.tag} {source.commit} {result}", flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
