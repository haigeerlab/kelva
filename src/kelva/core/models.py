"""Immutable data models, constants, and unified errors for Kelva."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

HostId = Literal["agy", "claude", "codex"]
DiagnosticHost = Literal["agy", "claude", "codex", "global", "repo"]
ProfileId = Literal["lite", "standard", "full"]
Severity = Literal["RED_BLOCK", "YELLOW_CONFLICT", "GREEN_OK"]
CheckStatus = Literal["PASS", "FAIL", "WARN", "BLOCKED", "SKIPPED", "OPTIONAL", "NA"]
HostSchemaStatus = Literal["PASS", "FAIL", "OPTIONAL", "BLOCKED"]
BlockStatus = Literal["ABSENT", "CLEAN", "TAMPERED", "MALFORMED"]
ComponentKind = Literal["plugin", "cli", "upstream"]
ContractType = Literal["interface_json", "semver_range"]

HOST_IDS: tuple[HostId, ...] = ("agy", "claude", "codex")
PROFILE_IDS: tuple[ProfileId, ...] = ("lite", "standard", "full")
COMPONENT_KINDS: frozenset[str] = frozenset({"plugin", "cli", "upstream"})
CONTRACT_TYPES: frozenset[str] = frozenset({"interface_json", "semver_range"})
MANAGED_BLOCK_MAX_LINES = 30

# Canonical exit codes from docs/GLOSSARY.md.
EXIT_OK = 0
EXIT_CONFLICT_OR_FAIL = 1
EXIT_BLOCK_OR_PROTOCOL = 2
EXIT_ABORTED_OR_TAMPERED = 3

MANUAL_AUTH_CHECKLIST: tuple[str, ...] = (
    "gh auth status",
    "delegate review backend auth",
    "browser permission",
)


class KelvaError(Exception):
    """Structured error carrying a canonical diagnostic code and exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_BLOCK_OR_PROTOCOL,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = dict(details) if details else {}


@dataclass(frozen=True)
class ComponentSource:
    repo: str
    commit: str
    tag: str | None = None


@dataclass(frozen=True)
class ComponentContract:
    type: ContractType
    major: int | None = None
    min_minor: int | None = None
    min_version: str | None = None
    max_exclusive: str | None = None


@dataclass(frozen=True)
class ComponentSpec:
    id: str
    kind: ComponentKind
    hosts: tuple[HostId, ...]
    depends_on: tuple[str, ...]
    source: ComponentSource
    contract: ComponentContract
    capabilities: tuple[str, ...]
    fallback_skills: tuple[str, ...]
    fallback_agents: tuple[str, ...]
    optional: bool = False


@dataclass(frozen=True)
class KitManifest:
    schema_version: int
    kit_version: str
    profiles: dict[str, tuple[str, ...]]
    retired_blacklist: tuple[str, ...]
    components: tuple[ComponentSpec, ...]

    def component_map(self) -> dict[str, ComponentSpec]:
        return {comp.id: comp for comp in self.components}


@dataclass(frozen=True)
class ResolvedSelection:
    profile: str | None
    requested_ids: tuple[str, ...]
    ordered_ids: tuple[str, ...]
    components: tuple[ComponentSpec, ...]


@dataclass(frozen=True)
class EffectiveHostState:
    active_ids: tuple[str, ...]
    degraded_ids: tuple[str, ...] = ()
    available_fallbacks: tuple[str, ...] = ()


@dataclass(frozen=True)
class ManagedBlock:
    text: str
    line_count: int
    sha256: str
    version: str
    profile_label: str


@dataclass(frozen=True)
class BlockInspection:
    status: BlockStatus
    start_offset: int | None = None
    end_offset: int | None = None
    raw_block: str | None = None
    version: str | None = None
    declared_sha256: str | None = None
    computed_sha256: str | None = None
    profile_label: str | None = None
    reason: str | None = None


class ManagedBlockError(KelvaError):
    """Error raised when a managed block is tampered or malformed."""

    def __init__(self, code: str, message: str, *, inspection: BlockInspection) -> None:
        super().__init__(
            code,
            message,
            exit_code=EXIT_ABORTED_OR_TAMPERED,
            details={"status": inspection.status, "reason": inspection.reason or ""},
        )
        self.inspection = inspection


@dataclass(frozen=True)
class DiagnosticFinding:
    code: str
    severity: Severity
    host: DiagnosticHost
    location: str
    summary: str
    remediation: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "host": self.host,
            "location": self.location,
            "summary": self.summary,
            "remediation": self.remediation,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class HostDoctorSummary:
    schema_status: HostSchemaStatus
    enabled_plugins: tuple[str, ...] = ()
    retired_found: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaStatus": self.schema_status,
            "enabledPlugins": list(self.enabled_plugins),
            "retiredFound": list(self.retired_found),
        }


@dataclass(frozen=True)
class DoctorReport:
    kelva_version: str
    offline: bool
    read_only_verified: bool
    severity: Severity
    exit_code: int
    profile: str
    hosts: dict[HostId, HostDoctorSummary]
    findings: tuple[DiagnosticFinding, ...]
    surface_summary: dict[str, Any]
    manual_auth_checklist: tuple[str, ...] = MANUAL_AUTH_CHECKLIST

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "kelva.doctor_report/v1",
            "kelvaVersion": self.kelva_version,
            "offline": self.offline,
            "readOnlyVerified": self.read_only_verified,
            "severity": self.severity,
            "exitCode": self.exit_code,
            "profile": self.profile,
            "hosts": {host: summary.to_dict() for host, summary in self.hosts.items()},
            "findings": [item.to_dict() for item in self.findings],
            "surfaceSummary": dict(self.surface_summary),
            "manualAuthChecklist": list(self.manual_auth_checklist),
        }
