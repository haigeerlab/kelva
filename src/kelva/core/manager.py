"""Pure planning, command formatting, and status rendering for plugin management (zero I/O)."""

from __future__ import annotations

import shlex
from typing import Mapping

from kelva.core.conflicts import canonical_plugin_id
from kelva.core.contracts import package_version
from kelva.core.host_schema import HostConfigResult
from kelva.core.manage_models import (
    ComponentHostState,
    ComponentStatusRow,
    HostEvidence,
    HostPluginOp,
    ManageActionKind,
    ManagePlan,
    ManualCliStep,
    StatusReport,
)
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_OK,
    HOST_IDS,
    ComponentSpec,
    DoctorReport,
    HostId,
    KelvaError,
    KitManifest,
    TxPlan,
)


def format_python_cli_install_cmd(comp: ComponentSpec) -> str:
    """Return a commit-pinned pip install command for a python_cli component."""
    url = f"git+https://github.com/{comp.source.repo}.git@{comp.source.commit}"
    return f"python3 -m pip install {shlex.quote(url)}"


def format_python_cli_uninstall_cmd(comp: ComponentSpec) -> str:
    """Return a manual pip uninstall command for a python_cli component."""
    pkg = comp.install.package_name if (comp.install and comp.install.package_name) else comp.id
    return f"python3 -m pip uninstall {shlex.quote(pkg)}"


def format_host_plugin_selector(host: HostId, comp: ComponentSpec) -> str:
    """Return host-specific plugin identifier used by official uninstall/enable/disable CLIs."""
    inst = comp.install
    plugin_name = inst.plugin_name if (inst and inst.plugin_name) else comp.id
    mkt_name = inst.marketplace_name if inst else None
    if host in ("claude", "codex") and mkt_name:
        return f"{plugin_name}@{mkt_name}"
    return plugin_name


def format_host_install_commands(
    host: HostId,
    comp: ComponentSpec,
    source_slot_display: str,
) -> tuple[str, ...]:
    """Return exact official CLI commands to install a host_plugin component from a source slot."""
    inst = comp.install
    subdir = inst.subdir_for_host(host) if inst else "."
    selector = format_host_plugin_selector(host, comp)
    slot_q = shlex.quote(source_slot_display)
    if host == "agy":
        target = source_slot_display if subdir == "." else f"{source_slot_display}/{subdir}"
        return (f"agy plugin install {shlex.quote(target)}",)
    if host == "claude":
        return (
            f"claude plugin marketplace add {slot_q}",
            f"claude plugin install {shlex.quote(selector)}",
        )
    return (
        f"codex plugin marketplace add {slot_q}",
        f"codex plugin add {shlex.quote(selector)}",
    )


def format_host_uninstall_commands(host: HostId, comp: ComponentSpec) -> tuple[str, ...]:
    """Return exact official CLI commands to remove a plugin without touching shared marketplaces."""
    selector = shlex.quote(format_host_plugin_selector(host, comp))
    if host == "agy":
        return (f"agy plugin uninstall {selector}",)
    if host == "claude":
        return (f"claude plugin uninstall -- {selector}",)
    return (f"codex plugin remove -- {selector}",)


def format_host_enable_commands(host: HostId, comp: ComponentSpec) -> tuple[str, ...]:
    """Return official CLI command to re-enable a disabled plugin on hosts that support it."""
    selector = shlex.quote(format_host_plugin_selector(host, comp))
    if host == "agy":
        return (f"agy plugin enable {selector}",)
    if host == "claude":
        return (f"claude plugin enable -- {selector}",)
    return ()


def parse_target_hosts(
    raw: str | None,
    available_hosts: Mapping[HostId, bool],
) -> tuple[tuple[HostId, ...], tuple[str, ...]]:
    """Parse --hosts selector ('auto' or CSV) into (active_targets, skipped_reasons)."""
    if not raw or raw.strip().lower() == "auto":
        targets = tuple(h for h in HOST_IDS if available_hosts.get(h, False))
        skipped = tuple(f"{h}:cli_missing" for h in HOST_IDS if not available_hosts.get(h, False))
        return targets, skipped

    requested: list[HostId] = []
    for token in raw.split(","):
        cleaned = token.strip().lower()
        if not cleaned:
            continue
        if cleaned == "agy":
            host: HostId = "agy"
        elif cleaned == "claude":
            host = "claude"
        elif cleaned == "codex":
            host = "codex"
        else:
            raise KelvaError(
                "MF_SCHEMA_INVALID",
                f"Unsupported host id in --hosts: '{cleaned}' (expected agy, claude, codex, or auto)",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
        if host not in requested:
            requested.append(host)
    if not requested:
        raise KelvaError(
            "MF_SCHEMA_INVALID",
            "Empty --hosts selector",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    targets = tuple(h for h in requested if available_hosts.get(h, False))
    skipped = tuple(f"{h}:cli_missing" for h in requested if not available_hosts.get(h, False))
    return targets, skipped


def _plugin_state_on_host(
    host_cfg: HostConfigResult,
    comp_id: str,
    *,
    degraded: bool,
) -> ComponentHostState:
    found_enabled = False
    found_disabled = False
    for pid, entry in host_cfg.plugins.items():
        if canonical_plugin_id(pid) != comp_id:
            continue
        if entry.enabled is True:
            found_enabled = True
        else:
            found_disabled = True
    if found_enabled:
        return "version_drift" if degraded else "enabled"
    if found_disabled:
        return "disabled"
    return "absent"


def build_status_report(
    manifest: KitManifest,
    *,
    kelva_version: str,
    host_configs: Mapping[HostId, HostConfigResult],
    available_hosts: Mapping[HostId, bool],
    cli_versions: Mapping[str, str | None],
    host_evidence: Mapping[tuple[HostId, str], HostEvidence],
    degraded_by_host: Mapping[HostId, set[str]],
    contract_ok_by_comp: Mapping[str, bool],
) -> StatusReport:
    """Build a read-only overview table of all components across the three hosts and CLIs."""
    profiles_by_comp: dict[str, list[str]] = {c.id: [] for c in manifest.components}
    for prof_name, ids in manifest.profiles.items():
        for cid in ids:
            if cid in profiles_by_comp:
                profiles_by_comp[cid].append(prof_name)

    rows: list[ComponentStatusRow] = []
    for comp in manifest.components:
        is_py_cli = comp.install is not None and comp.install.driver == "python_cli"
        host_states: dict[HostId, ComponentHostState] = {}
        cli_state: ComponentHostState | None = None
        manual_cmd: str | None = None
        evidence: dict[HostId, HostEvidence] = {}
        installed_ver: str | None = None
        contract_ok: bool | None = contract_ok_by_comp.get(comp.id)

        if is_py_cli:
            entry_bin = comp.install.entry_bin if (comp.install and comp.install.entry_bin) else comp.id
            ver = cli_versions.get(entry_bin)
            cli_state = "cli_present" if ver else "cli_missing"
            if ver:
                installed_ver = package_version(ver, entry_bin=entry_bin)
            else:
                manual_cmd = format_python_cli_install_cmd(comp)
            for host in HOST_IDS:
                host_states[host] = "unsupported"
        else:
            for host in HOST_IDS:
                if host not in comp.hosts:
                    host_states[host] = "unsupported"
                    continue
                evidence[host] = host_evidence.get((host, comp.id), HostEvidence())
                cfg = host_configs.get(host)
                if cfg is None:
                    host_states[host] = "absent"
                    continue
                host_states[host] = _plugin_state_on_host(
                    cfg,
                    comp.id,
                    degraded=(comp.id in degraded_by_host.get(host, set())),
                )

            # Include unresolved configured hosts so that one host cannot speak for another.
            relevant = [
                ev for h, ev in evidence.items() if host_states[h] != "absent" or (h, comp.id) in host_evidence
            ]
            versions = {ev.package_version for ev in relevant}
            if len(versions) == 1:
                installed_ver = versions.pop()
            if relevant and contract_ok is not False:
                checks = {ev.contract_ok for ev in relevant}
                contract_ok = False if False in checks else (True if checks == {True} else None)

        rows.append(
            ComponentStatusRow(
                id=comp.id,
                kind=comp.kind,
                profiles=tuple(profiles_by_comp.get(comp.id, [])),
                summary=comp.summary,
                recommended_for=comp.recommended_for,
                host_states=host_states,
                cli_state=cli_state,
                contract_ok=contract_ok,
                installed_version=installed_ver,
                expected_tag=comp.source.tag,
                manual_install_command=manual_cmd,
                host_evidence=evidence,
            )
        )

    return StatusReport(
        kelva_version=kelva_version,
        available_hosts={h: bool(available_hosts.get(h, False)) for h in HOST_IDS},
        components=tuple(rows),
        exit_code=EXIT_OK,
    )


def _check_preflight_gate(
    action: ManageActionKind,
    requested_ids: tuple[str, ...],
    target_hosts: tuple[HostId, ...],
    doctor_report: DoctorReport,
) -> ManagePlan | None:
    if doctor_report.exit_code == EXIT_ABORTED_OR_TAMPERED:
        return ManagePlan(
            action=action,
            requested_ids=requested_ids,
            target_hosts=target_hosts,
            proceed=False,
            exit_code=EXIT_ABORTED_OR_TAMPERED,
            error_code="MF_BLOCK_TAMPERED",
            message="检测到受管块被手改或畸形，已硬停（exit 3）",
        )
    if doctor_report.severity == "RED_BLOCK":
        return ManagePlan(
            action=action,
            requested_ids=requested_ids,
            target_hosts=target_hosts,
            proceed=False,
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
            error_code="TX_PREFLIGHT_BLOCKED",
            message="预检返回 RED_BLOCK，拒绝变更（不提供 --force 强行覆盖）",
        )
    return None


def plan_plugin_install(
    manifest: KitManifest,
    doctor_report: DoctorReport,
    *,
    ordered_ids: tuple[str, ...],
    target_hosts: tuple[HostId, ...],
    skipped_hosts: tuple[str, ...],
    host_configs: Mapping[HostId, HostConfigResult],
    cli_versions: Mapping[str, str | None],
    action: ManageActionKind = "install",
    source_slot_template: str = "~/.kelva/sources/{id}/{commit}",
    tx_plan: TxPlan | None = None,
) -> ManagePlan:
    """Plan idempotent host plugin installations and manual Python CLI steps."""
    blocked = _check_preflight_gate(action, ordered_ids, target_hosts, doctor_report)
    if blocked is not None:
        return blocked

    comp_map = manifest.component_map()
    plugin_ops: list[HostPluginOp] = []
    manual_steps: list[ManualCliStep] = []
    notes: list[str] = []

    for cid in ordered_ids:
        comp = comp_map.get(cid)
        if comp is None:
            continue
        inst = comp.install
        if inst is not None:
            for note in inst.post_install_notes:
                if note not in notes:
                    notes.append(note)

        if inst is not None and inst.driver == "python_cli":
            entry_bin = inst.entry_bin or comp.id
            present = bool(cli_versions.get(entry_bin))
            manual_steps.append(
                ManualCliStep(
                    component_id=comp.id,
                    entry_bin=entry_bin,
                    status="PASS" if present else "SKIPPED",
                    command=format_python_cli_install_cmd(comp),
                    note=(
                        "已检测到 CLI"
                        if present
                        else "按 ADR-005 死守写入边界，请手工执行锁 40 位 SHA 命令安装"
                    ),
                )
            )
            continue

        slot_display = source_slot_template.format(id=comp.id, commit=comp.source.commit)
        plugin_name = inst.plugin_name if (inst and inst.plugin_name) else comp.id
        mkt_name = inst.marketplace_name if inst else None

        for host in target_hosts:
            if host not in comp.hosts:
                continue
            cfg = host_configs.get(host)
            state = _plugin_state_on_host(cfg, comp.id, degraded=False) if cfg is not None else "absent"
            if state == "enabled":
                continue
            if state == "disabled" and host in ("agy", "claude"):
                cmds = format_host_enable_commands(host, comp)
                plugin_ops.append(
                    HostPluginOp(
                        component_id=comp.id,
                        host=host,
                        action="enable",
                        source_repo=comp.source.repo,
                        commit=comp.source.commit,
                        marketplace_name=mkt_name,
                        plugin_name=plugin_name,
                        subdir=inst.subdir_for_host(host) if inst else ".",
                        expected_commands=cmds,
                        reason="disabled_re_enable",
                    )
                )
                continue
            cmds = format_host_install_commands(host, comp, slot_display)
            plugin_ops.append(
                HostPluginOp(
                    component_id=comp.id,
                    host=host,
                    action="install",
                    source_repo=comp.source.repo,
                    commit=comp.source.commit,
                    marketplace_name=mkt_name,
                    plugin_name=plugin_name,
                    subdir=inst.subdir_for_host(host) if inst else ".",
                    expected_commands=cmds,
                    reason="absent_install",
                )
            )

    summary = f"已规划 {len(plugin_ops)} 项宿主插件操作、{len(manual_steps)} 项 Python CLI 状态核对"
    if not plugin_ops and not manual_steps:
        summary = "所选组件在目标宿主均已就绪（幂等零变更）"
    return ManagePlan(
        action=action,
        requested_ids=ordered_ids,
        target_hosts=target_hosts,
        plugin_ops=tuple(plugin_ops),
        manual_cli_steps=tuple(manual_steps),
        skipped_hosts=skipped_hosts,
        post_install_notes=tuple(notes),
        tx_plan=tx_plan,
        proceed=True,
        exit_code=EXIT_OK,
        message=summary,
    )


def plan_plugin_remove(
    manifest: KitManifest,
    doctor_report: DoctorReport,
    *,
    requested_ids: tuple[str, ...],
    target_hosts: tuple[HostId, ...],
    skipped_hosts: tuple[str, ...],
    host_configs: Mapping[HostId, HostConfigResult],
) -> ManagePlan:
    """Plan idempotent host plugin removals without deleting user data or shared marketplaces."""
    blocked = _check_preflight_gate("remove", requested_ids, target_hosts, doctor_report)
    if blocked is not None:
        return blocked

    comp_map = manifest.component_map()
    plugin_ops: list[HostPluginOp] = []
    manual_steps: list[ManualCliStep] = []
    notes: list[str] = []

    for cid in requested_ids:
        if cid not in comp_map:
            raise KelvaError(
                "MF_SCHEMA_INVALID",
                f"Unknown component id '{cid}'",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )
        comp = comp_map[cid]
        inst = comp.install
        if inst is not None and inst.driver == "python_cli":
            entry_bin = inst.entry_bin or comp.id
            manual_steps.append(
                ManualCliStep(
                    component_id=comp.id,
                    entry_bin=entry_bin,
                    status="SKIPPED",
                    command=format_python_cli_uninstall_cmd(comp),
                    note="Python CLI 组件不自动删除全局环境，请按需手工卸载",
                )
            )
            continue

        if comp.id == "kb":
            notes.append("卸载 kb 插件不会删除你的个人知识库或配置文件")
        elif comp.id == "spec-guard":
            notes.append("卸载 spec-guard 插件不会删除项目内的 spec/ 或 tasks/ 目录")

        plugin_name = inst.plugin_name if (inst and inst.plugin_name) else comp.id
        mkt_name = inst.marketplace_name if inst else None
        for host in target_hosts:
            if host not in comp.hosts:
                continue
            cfg = host_configs.get(host)
            state = _plugin_state_on_host(cfg, comp.id, degraded=False) if cfg is not None else "absent"
            if state == "absent":
                continue
            plugin_ops.append(
                HostPluginOp(
                    component_id=comp.id,
                    host=host,
                    action="uninstall",
                    source_repo=comp.source.repo,
                    commit=comp.source.commit,
                    marketplace_name=mkt_name,
                    plugin_name=plugin_name,
                    subdir=inst.subdir_for_host(host) if inst else ".",
                    expected_commands=format_host_uninstall_commands(host, comp),
                    reason="requested_remove",
                )
            )

    summary = f"已规划 {len(plugin_ops)} 项宿主插件卸载操作（完成后自动调和受管规则块）"
    if not plugin_ops and not manual_steps:
        summary = "目标宿主未发现需要卸载的对应插件（幂等零变更）"
    return ManagePlan(
        action="remove",
        requested_ids=requested_ids,
        target_hosts=target_hosts,
        plugin_ops=tuple(plugin_ops),
        manual_cli_steps=tuple(manual_steps),
        skipped_hosts=skipped_hosts,
        post_install_notes=tuple(notes),
        proceed=True,
        exit_code=EXIT_OK,
        message=summary,
    )
