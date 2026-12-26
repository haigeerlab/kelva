"""Pure cross-plugin interface.json and SemVer contract checks (zero I/O)."""

from __future__ import annotations

import json
import re

from kelva.core.models import ComponentSpec, DiagnosticFinding, DiagnosticHost

_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?")
_INTERFACE_RE = re.compile(r"^(\d+)\.(\d+)$")
_PYPROJECT_VER_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"\s*$')

ParsedSemVer = tuple[int, int, int, tuple[str, ...]]


def package_version(raw: str | None, *, entry_bin: str = "") -> str | None:
    """Accept a package version or the exact '<CLI> <version>' form, never a generic presence marker."""
    version = (raw or "").strip()
    if entry_bin:
        version = version.removeprefix(entry_bin + " ").strip()
    return version.removeprefix("v") if _SEMVER_RE.fullmatch(version) else None


def parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    """Extract first SemVer triple (major, minor, patch) from a version string."""
    parsed = parse_semver_full(raw)
    if parsed is None:
        return None
    return parsed[0], parsed[1], parsed[2]


def parse_semver_full(raw: str | None) -> ParsedSemVer | None:
    """Extract (major, minor, patch, prerelease_identifiers) from a version string."""
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.search(raw.strip())
    if match is None:
        return None
    pre_raw = match.group(4)
    prerelease = tuple(part for part in pre_raw.split(".") if part) if pre_raw else ()
    return int(match.group(1)), int(match.group(2)), int(match.group(3)), prerelease


def compare_semver(left: ParsedSemVer, right: ParsedSemVer) -> int:
    """Compare two parsed SemVer versions following SemVer 2.0.0 §11 precedence."""
    if left[:3] != right[:3]:
        return -1 if left[:3] < right[:3] else 1
    pre_l, pre_r = left[3], right[3]
    if not pre_l and not pre_r:
        return 0
    if not pre_l:
        return 1
    if not pre_r:
        return -1
    for id_l, id_r in zip(pre_l, pre_r):
        if id_l == id_r:
            continue
        num_l, num_r = id_l.isdigit(), id_r.isdigit()
        if num_l and num_r:
            return -1 if int(id_l) < int(id_r) else 1
        if num_l != num_r:
            return -1 if num_l else 1
        return -1 if id_l < id_r else 1
    if len(pre_l) == len(pre_r):
        return 0
    return -1 if len(pre_l) < len(pre_r) else 1


def parse_interface_version(raw: str | None) -> tuple[int, int] | None:
    """Parse interface.json version formatted as '<major>.<minor>'."""
    if not isinstance(raw, str):
        return None
    match = _INTERFACE_RE.match(raw.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def extract_interface_version(raw_json: str | None) -> str | None:
    """Read 'interface' version string from raw interface.json text."""
    if not raw_json:
        return None
    try:
        doc = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    if isinstance(doc, dict) and isinstance(doc.get("interface"), str):
        return doc["interface"].strip()
    return None


def extract_plugin_metadata(raw_json: str | None) -> tuple[str | None, str | None]:
    """Read only the declared plugin name and package version."""
    try:
        doc = json.loads(raw_json or "{}")
    except json.JSONDecodeError:
        return None, None
    if not isinstance(doc, dict):
        return None, None
    name, version = doc.get("name"), doc.get("version")
    return name if isinstance(name, str) else None, version.strip() if isinstance(version, str) else None


def extract_plugin_version(raw_json: str | None) -> str | None:
    """Read 'version' string from raw plugin.json text."""
    return extract_plugin_metadata(raw_json)[1]


def extract_pyproject_version(raw_toml: str | None) -> str | None:
    """Read [project].version from pyproject.toml text without external deps."""
    if not raw_toml:
        return None
    in_project = False
    for line in raw_toml.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_project = stripped == "[project]"
            continue
        if in_project:
            match = _PYPROJECT_VER_RE.match(stripped)
            if match is not None:
                return match.group(1).strip()
    return None


def check_component_contract(
    spec: ComponentSpec,
    observed_version: str | None,
    *,
    host: DiagnosticHost,
    location: str,
) -> tuple[bool, DiagnosticFinding | None]:
    """Check one installed component version against its manifest contract.

    Returns (is_compatible, finding_or_none). Missing version for agent-skills
    does not produce a false-positive conflict.
    """
    if observed_version is None:
        if spec.id == "agent-skills":
            return True, None
        return False, DiagnosticFinding(
            code="P4_CONTRACT_MISMATCH",
            severity="YELLOW_CONFLICT",
            host=host,
            location=location,
            summary=f"组件 '{spec.id}' 缺少契约版本元数据，已按降级态处理",
            remediation=f"建议升级目标组件 '{spec.id}' 至符合基线契约的版本",
            evidence={"component": spec.id, "observed": None},
        )

    contract = spec.contract
    if contract.type == "interface_json":
        parsed = parse_interface_version(observed_version)
        assert contract.major is not None and contract.min_minor is not None
        if parsed is None or parsed[0] != contract.major or parsed[1] < contract.min_minor:
            return False, DiagnosticFinding(
                code="P4_CONTRACT_MISMATCH",
                severity="YELLOW_CONFLICT",
                host=host,
                location=location,
                summary=(
                    f"组件 '{spec.id}' interface.json 版本 '{observed_version}' 不兼容"
                    f"（要求 {contract.major}.{contract.min_minor}+，已降级回落）"
                ),
                remediation=f"建议升级 '{spec.id}' 以满足 interface.json {contract.major}.{contract.min_minor}+",
                evidence={
                    "component": spec.id,
                    "observed": observed_version,
                    "required": f"{contract.major}.{contract.min_minor}+",
                },
            )
        return True, None

    semver = parse_semver_full(observed_version)
    min_ver = parse_semver_full(contract.min_version)
    max_exc = parse_semver_full(contract.max_exclusive)
    assert min_ver is not None and max_exc is not None
    if semver is None or compare_semver(semver, min_ver) < 0 or compare_semver(semver, max_exc) >= 0:
        return False, DiagnosticFinding(
            code="P4_CONTRACT_MISMATCH",
            severity="YELLOW_CONFLICT",
            host=host,
            location=location,
            summary=(
                f"组件 '{spec.id}' 版本 '{observed_version}' 超出兼容范围"
                f"（要求 >={contract.min_version}, <{contract.max_exclusive}，已降级回落）"
            ),
            remediation=f"建议升级 '{spec.id}' 至 [{contract.min_version}, {contract.max_exclusive}) 范围",
            evidence={
                "component": spec.id,
                "observed": observed_version,
                "required": f">={contract.min_version},<{contract.max_exclusive}",
            },
        )
    return True, None
