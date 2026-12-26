"""Immutable data models for V1.1 plugin status, orchestration, and ownership."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from kelva.core.models import (
    EXIT_OK,
    HOST_IDS,
    CheckStatus,
    ComponentKind,
    HostId,
    PluginActionKind,
    TxPlan,
)

InstallDriver = Literal["host_plugin", "python_cli"]
ManageActionKind = Literal["install", "add", "remove", "setup", "upgrade"]
UpgradeStatus = Literal[
    "upgrade",
    "adopt_upgrade",
    "up_to_date",
    "skipped_unmanaged",
    "skipped_disabled",
    "manual_migration_required",
]
ComponentHostState = Literal[
    "enabled",
    "disabled",
    "absent",
    "version_drift",
    "cli_present",
    "cli_missing",
    "unsupported",
]
OwnershipKind = Literal["plugin", "marketplace"]


@dataclass(frozen=True)
class HostEvidence:
    metadata: Literal["found", "unknown", "ambiguous"] = "unknown"
    package_version: str | None = None
    interface_version: str | None = None
    contract_ok: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "metadata": self.metadata,
            "packageVersion": self.package_version,
            "interfaceVersion": self.interface_version,
            "contractOk": self.contract_ok,
        }


@dataclass(frozen=True)
class ComponentStatusRow:
    id: str
    kind: ComponentKind
    profiles: tuple[str, ...]
    summary: str
    recommended_for: str
    host_states: dict[HostId, ComponentHostState]
    cli_state: ComponentHostState | None
    contract_ok: bool | None
    installed_version: str | None
    expected_tag: str | None
    manual_install_command: str | None = None
    host_evidence: dict[HostId, HostEvidence] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "profiles": list(self.profiles),
            "summary": self.summary,
            "recommendedFor": self.recommended_for,
            "hostStates": {h: self.host_states[h] for h in HOST_IDS if h in self.host_states},
            "hostEvidence": {h: ev.to_dict() for h, ev in self.host_evidence.items()},
            "cliState": self.cli_state,
            "contractOk": self.contract_ok,
            "installedVersion": self.installed_version,
            "expectedTag": self.expected_tag,
            "manualInstallCommand": self.manual_install_command,
        }


@dataclass(frozen=True)
class StatusReport:
    kelva_version: str
    available_hosts: dict[HostId, bool]
    components: tuple[ComponentStatusRow, ...]
    exit_code: int = EXIT_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "kelva.status_report/v1",
            "kelvaVersion": self.kelva_version,
            "availableHosts": {h: bool(self.available_hosts.get(h, False)) for h in HOST_IDS},
            "components": [row.to_dict() for row in self.components],
            "exitCode": self.exit_code,
        }


@dataclass(frozen=True)
class HostPluginOp:
    component_id: str
    host: HostId
    action: PluginActionKind
    source_repo: str
    commit: str
    marketplace_name: str | None
    plugin_name: str
    subdir: str
    expected_commands: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "componentId": self.component_id,
            "host": self.host,
            "action": self.action,
            "sourceRepo": self.source_repo,
            "commit": self.commit,
            "marketplaceName": self.marketplace_name,
            "pluginName": self.plugin_name,
            "subdir": self.subdir,
            "expectedCommands": list(self.expected_commands),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ManualCliStep:
    component_id: str
    entry_bin: str
    status: CheckStatus
    command: str
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "componentId": self.component_id,
            "entryBin": self.entry_bin,
            "status": self.status,
            "command": self.command,
            "note": self.note,
        }


@dataclass(frozen=True)
class OwnershipRecord:
    host: HostId
    kind: OwnershipKind
    name: str
    component_id: str
    created_by_kelva: bool
    commit: str | None = None
    source_slot: str | None = None
    status: str = "PASS"
    detail: str = "ok"
    recovery_command: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "kind": self.kind,
            "name": self.name,
            "componentId": self.component_id,
            "createdByKelva": self.created_by_kelva,
            "commit": self.commit,
            "sourceSlot": self.source_slot,
            "status": self.status,
            "detail": self.detail,
            "recoveryCommand": self.recovery_command,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OwnershipRecord:
        host_raw = str(raw["host"])
        host: HostId = "agy" if host_raw == "agy" else ("claude" if host_raw == "claude" else "codex")
        kind_raw = str(raw["kind"])
        kind: OwnershipKind = "marketplace" if kind_raw == "marketplace" else "plugin"
        return cls(
            host=host,
            kind=kind,
            name=str(raw["name"]),
            component_id=str(raw["componentId"]),
            created_by_kelva=bool(raw.get("createdByKelva", False)),
            commit=str(raw["commit"]) if raw.get("commit") is not None else None,
            source_slot=str(raw["sourceSlot"]) if raw.get("sourceSlot") is not None else None,
            status=str(raw.get("status", "PASS")),
            detail=str(raw.get("detail", "ok")),
            recovery_command=str(raw["recoveryCommand"]) if raw.get("recoveryCommand") is not None else None,
        )


@dataclass(frozen=True)
class ManagePlan:
    action: ManageActionKind
    requested_ids: tuple[str, ...]
    target_hosts: tuple[HostId, ...]
    plugin_ops: tuple[HostPluginOp, ...] = ()
    manual_cli_steps: tuple[ManualCliStep, ...] = ()
    skipped_hosts: tuple[str, ...] = ()
    post_install_notes: tuple[str, ...] = ()
    tx_plan: TxPlan | None = None
    proceed: bool = True
    exit_code: int = EXIT_OK
    error_code: str | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": "kelva.manage_plan/v1",
            "action": self.action,
            "requestedIds": list(self.requested_ids),
            "targetHosts": list(self.target_hosts),
            "pluginOps": [op.to_dict() for op in self.plugin_ops],
            "manualCliSteps": [step.to_dict() for step in self.manual_cli_steps],
            "skippedHosts": list(self.skipped_hosts),
            "postInstallNotes": list(self.post_install_notes),
            "txPlan": self.tx_plan.to_dict() if self.tx_plan is not None else None,
            "proceed": self.proceed,
            "exitCode": self.exit_code,
            "message": self.message,
        }
        if self.error_code is not None:
            payload["errorCode"] = self.error_code
        return payload


@dataclass(frozen=True)
class UpgradeItem:
    component_id: str
    host: HostId
    status: UpgradeStatus
    current_commit: str | None
    target_commit: str
    expected_tag: str | None
    reason: str
    manual_command: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "componentId": self.component_id,
            "host": self.host,
            "status": self.status,
            "currentCommit": self.current_commit,
            "targetCommit": self.target_commit,
            "expectedTag": self.expected_tag,
            "reason": self.reason,
            "manualCommand": self.manual_command,
        }


@dataclass(frozen=True)
class UpgradePlan:
    kit_version: str
    target_hosts: tuple[HostId, ...]
    adopt: bool
    items: tuple[UpgradeItem, ...] = ()
    plugin_ops: tuple[HostPluginOp, ...] = ()
    manual_cli_steps: tuple[ManualCliStep, ...] = ()
    skipped_hosts: tuple[str, ...] = ()
    proceed: bool = True
    exit_code: int = EXIT_OK
    error_code: str | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": "kelva.upgrade_plan/v1",
            "kitVersion": self.kit_version,
            "targetHosts": list(self.target_hosts),
            "adopt": self.adopt,
            "items": [item.to_dict() for item in self.items],
            "pluginOps": [op.to_dict() for op in self.plugin_ops],
            "manualCliSteps": [step.to_dict() for step in self.manual_cli_steps],
            "skippedHosts": list(self.skipped_hosts),
            "proceed": self.proceed,
            "exitCode": self.exit_code,
            "message": self.message,
        }
        if self.error_code is not None:
            payload["errorCode"] = self.error_code
        return payload


@dataclass(frozen=True)
class SetupDiff:
    kit_version: str
    target_hosts: tuple[HostId, ...]
    skipped_hosts: tuple[str, ...]
    to_add: tuple[str, ...] = ()
    to_remove: tuple[str, ...] = ()
    add_ops: tuple[HostPluginOp, ...] = ()
    remove_ops: tuple[HostPluginOp, ...] = ()
    manual_cli_steps: tuple[ManualCliStep, ...] = ()
    post_install_notes: tuple[str, ...] = ()
    proceed: bool = True
    exit_code: int = EXIT_OK
    error_code: str | None = None
    message: str = ""

    @property
    def has_changes(self) -> bool:
        return bool(self.add_ops or self.remove_ops)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": "kelva.setup_plan/v1",
            "kitVersion": self.kit_version,
            "targetHosts": list(self.target_hosts),
            "skippedHosts": list(self.skipped_hosts),
            "toAdd": list(self.to_add),
            "toRemove": list(self.to_remove),
            "addOps": [op.to_dict() for op in self.add_ops],
            "removeOps": [op.to_dict() for op in self.remove_ops],
            "manualCliSteps": [step.to_dict() for step in self.manual_cli_steps],
            "postInstallNotes": list(self.post_install_notes),
            "proceed": self.proceed,
            "exitCode": self.exit_code,
            "message": self.message,
        }
        if self.error_code is not None:
            payload["errorCode"] = self.error_code
        return payload
