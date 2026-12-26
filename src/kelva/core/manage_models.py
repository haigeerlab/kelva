"""Immutable data models for V1.1 plugin status, orchestration, and ownership."""

from __future__ import annotations

from dataclasses import dataclass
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
ManageActionKind = Literal["install", "add", "remove"]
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "profiles": list(self.profiles),
            "summary": self.summary,
            "recommendedFor": self.recommended_for,
            "hostStates": {h: self.host_states[h] for h in HOST_IDS if h in self.host_states},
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
