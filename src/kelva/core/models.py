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
TxState = Literal[
    "INIT",
    "PREFLIGHT",
    "SNAPSHOT_CREATED",
    "APPLYING",
    "VERIFYING",
    "COMMITTED",
    "AUTO_ROLLING_BACK",
    "ROLLED_BACK",
    "ROLLBACK_FAILED_MANUAL_RECOVERY",
    "MANUAL_ROLLING_BACK",
]
Strategy = Literal["A", "B", "C", "D", "reconcile", "uninstall"]
TxScope = Literal["global", "repo"]
PluginPresence = Literal["absent", "disabled", "enabled"]
PluginActionKind = Literal["enable", "disable", "install", "uninstall"]
InstallDriver = Literal["host_plugin", "python_cli"]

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
class ComponentInstallSpec:
    driver: InstallDriver
    marketplace_name: str | None = None
    plugin_name: str | None = None
    agy_subdir: str | None = None
    claude_subdir: str | None = None
    codex_subdir: str | None = None
    package_name: str | None = None
    entry_bin: str | None = None
    post_install_notes: tuple[str, ...] = ()

    def subdir_for_host(self, host: HostId) -> str:
        if host == "agy":
            return self.agy_subdir or "."
        if host == "claude":
            return self.claude_subdir or "."
        return self.codex_subdir or "."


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
    summary: str = ""
    recommended_for: str = ""
    install: ComponentInstallSpec | None = None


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


@dataclass(frozen=True)
class FileChangePlan:
    logical_path: str
    existed_before: bool
    before_content: str
    after_content: str
    diff: str
    is_repo_scoped: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "logicalPath": self.logical_path,
            "existedBefore": self.existed_before,
            "changed": self.before_content != self.after_content,
            "unifiedDiff": self.diff,
        }


@dataclass(frozen=True)
class PluginActionPlan:
    host: HostId
    plugin: str
    action: PluginActionKind
    before: PluginPresence
    after: PluginPresence
    required_for_strategy: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "plugin": self.plugin,
            "action": self.action,
            "before": self.before,
            "after": self.after,
            "requiredForStrategy": self.required_for_strategy,
        }


@dataclass(frozen=True)
class TxPlan:
    action: str
    scope: TxScope
    strategy: Strategy
    exit_code: int
    proceed: bool
    reason_code: str | None
    message: str
    file_changes: tuple[FileChangePlan, ...] = ()
    plugin_actions: tuple[PluginActionPlan, ...] = ()
    still_enabled_plugins: tuple[str, ...] = ()
    requires_confirm: bool = False

    @property
    def has_changes(self) -> bool:
        return any(f.before_content != f.after_content for f in self.file_changes) or bool(self.plugin_actions)

    def to_dict(self) -> dict[str, Any]:
        changed_paths = [f.logical_path for f in self.file_changes if f.before_content != f.after_content]
        diffs = {f.logical_path: f.diff for f in self.file_changes if f.diff}
        payload: dict[str, Any] = {
            "schema": "kelva.tx_plan/v1",
            "action": self.action,
            "scope": self.scope,
            "strategy": self.strategy,
            "exitCode": self.exit_code,
            "proceed": self.proceed,
            "message": self.message,
            "changedPaths": changed_paths,
            "unifiedDiff": diffs,
            "pluginActions": [a.to_dict() for a in self.plugin_actions],
        }
        if self.reason_code is not None:
            payload["errorCode"] = self.reason_code
        if self.still_enabled_plugins:
            payload["stillEnabledPlugins"] = list(self.still_enabled_plugins)
        return payload


@dataclass(frozen=True)
class TxFileRecord:
    logical_path: str
    existed_before: bool
    mode: str
    before_sha256: str | None
    after_sha256: str | None
    backup_rel_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "logicalPath": self.logical_path,
            "existedBefore": self.existed_before,
            "mode": self.mode,
            "beforeSha256": self.before_sha256,
            "afterSha256": self.after_sha256,
            "backupRelPath": self.backup_rel_path,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TxFileRecord:
        return cls(
            logical_path=str(raw["logicalPath"]),
            existed_before=bool(raw["existedBefore"]),
            mode=str(raw["mode"]),
            before_sha256=str(raw["beforeSha256"]) if raw.get("beforeSha256") is not None else None,
            after_sha256=str(raw["afterSha256"]) if raw.get("afterSha256") is not None else None,
            backup_rel_path=str(raw["backupRelPath"]) if raw.get("backupRelPath") is not None else None,
        )


_HOST_IDS: dict[str, HostId] = {"agy": "agy", "claude": "claude", "codex": "codex"}
_PLUGIN_PRESENCES: dict[str, PluginPresence] = {"enabled": "enabled", "disabled": "disabled", "absent": "absent"}
_TX_SCOPES: dict[str, TxScope] = {"repo": "repo", "global": "global"}
_STRATEGIES: dict[str, Strategy] = {
    "A": "A", "B": "B", "C": "C", "D": "D", "reconcile": "reconcile", "uninstall": "uninstall",
}
_TX_STATES: dict[str, TxState] = {
    "INIT": "INIT", "PREFLIGHT": "PREFLIGHT", "SNAPSHOT_CREATED": "SNAPSHOT_CREATED",
    "APPLYING": "APPLYING", "VERIFYING": "VERIFYING", "COMMITTED": "COMMITTED",
    "AUTO_ROLLING_BACK": "AUTO_ROLLING_BACK", "ROLLED_BACK": "ROLLED_BACK",
    "ROLLBACK_FAILED_MANUAL_RECOVERY": "ROLLBACK_FAILED_MANUAL_RECOVERY",
    "MANUAL_ROLLING_BACK": "MANUAL_ROLLING_BACK",
}


@dataclass(frozen=True)
class PluginTransitionRecord:
    host: HostId
    plugin: str
    before: PluginPresence
    after: PluginPresence
    method: str = "cli"
    intent_recorded: bool = False
    confirmed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "plugin": self.plugin,
            "before": self.before,
            "after": self.after,
            "method": self.method,
            "intentRecorded": self.intent_recorded,
            "confirmed": self.confirmed,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PluginTransitionRecord:
        if not isinstance(raw, dict):
            raise ValueError("Plugin transition record must be an object")
        host_raw = raw.get("host")
        if not isinstance(host_raw, str) or host_raw not in _HOST_IDS:
            raise ValueError(f"Invalid plugin transition host: {host_raw!r}")
        plugin_raw = raw.get("plugin")
        if not isinstance(plugin_raw, str) or not plugin_raw:
            raise ValueError(f"Invalid plugin transition plugin id: {plugin_raw!r}")
        bef_raw = raw.get("before")
        if not isinstance(bef_raw, str) or bef_raw not in _PLUGIN_PRESENCES:
            raise ValueError(f"Invalid plugin transition before state: {bef_raw!r}")
        aft_raw = raw.get("after")
        if not isinstance(aft_raw, str) or aft_raw not in _PLUGIN_PRESENCES:
            raise ValueError(f"Invalid plugin transition after state: {aft_raw!r}")
        intent_raw = raw.get("intentRecorded", False)
        confirmed_raw = raw.get("confirmed", False)
        if not isinstance(intent_raw, bool) or not isinstance(confirmed_raw, bool):
            raise ValueError("Plugin transition boolean flags must be booleans")
        return cls(
            host=_HOST_IDS[host_raw],
            plugin=plugin_raw,
            before=_PLUGIN_PRESENCES[bef_raw],
            after=_PLUGIN_PRESENCES[aft_raw],
            method=str(raw.get("method", "cli")),
            intent_recorded=intent_raw,
            confirmed=confirmed_raw,
        )


@dataclass(frozen=True)
class TxManifest:
    tx_id: str
    scope: TxScope
    strategy: Strategy
    state: TxState
    exit_code: int
    created_at: str
    files: tuple[TxFileRecord, ...] = ()
    plugin_transitions: tuple[PluginTransitionRecord, ...] = ()
    skipped_actions: tuple[dict[str, str], ...] = ()
    exclude_entries_added: tuple[str, ...] = ()
    exclude_leading_newline: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": "kelva.tx_manifest/v1",
            "txId": self.tx_id,
            "scope": self.scope,
            "strategy": self.strategy,
            "state": self.state,
            "exitCode": self.exit_code,
            "createdAt": self.created_at,
            "files": [f.to_dict() for f in self.files],
            "pluginTransitions": [p.to_dict() for p in self.plugin_transitions],
            "skippedActions": [dict(item) for item in self.skipped_actions],
            "excludeEntriesAdded": list(self.exclude_entries_added),
        }
        if self.exclude_leading_newline:
            payload["excludeLeadingNewline"] = True
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TxManifest:
        scope_raw = raw.get("scope")
        if not isinstance(scope_raw, str) or scope_raw not in _TX_SCOPES:
            raise ValueError(f"Invalid transaction scope: {scope_raw!r}")
        scope: TxScope = _TX_SCOPES[scope_raw]

        strat_raw = raw.get("strategy")
        if not isinstance(strat_raw, str) or strat_raw not in _STRATEGIES:
            raise ValueError(f"Invalid transaction strategy: {strat_raw!r}")
        strategy: Strategy = _STRATEGIES[strat_raw]

        state_raw = raw.get("state")
        if not isinstance(state_raw, str) or state_raw not in _TX_STATES:
            raise ValueError(f"Invalid transaction state: {state_raw!r}")
        state: TxState = _TX_STATES[state_raw]
        excl_nl = raw.get("excludeLeadingNewline", False)
        if not isinstance(excl_nl, bool):
            raise ValueError("excludeLeadingNewline must be a boolean")
        files = tuple(TxFileRecord.from_dict(item) for item in raw.get("files", []))
        transitions = tuple(PluginTransitionRecord.from_dict(item) for item in raw.get("pluginTransitions", []))
        skipped = tuple(
            {str(k): str(v) for k, v in item.items()}
            for item in raw.get("skippedActions", [])
            if isinstance(item, dict)
        )
        excluded = tuple(str(x) for x in raw.get("excludeEntriesAdded", []))
        return cls(
            tx_id=str(raw["txId"]),
            scope=scope,
            strategy=strategy,
            state=state,
            exit_code=int(raw.get("exitCode", 0)),
            created_at=str(raw.get("createdAt", "")),
            files=files,
            plugin_transitions=transitions,
            skipped_actions=skipped,
            exclude_entries_added=excluded,
            exclude_leading_newline=excl_nl,
        )
