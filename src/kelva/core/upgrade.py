"""Pure commit-SHA upgrade planning using strict ownership ledger semantics (zero I/O)."""

from __future__ import annotations

import re
import shlex
from typing import Mapping, Sequence

from kelva.core.host_schema import HostConfigResult
from kelva.core.manage_models import (
    HostPluginOp,
    ManualCliStep,
    OwnershipRecord,
    UpgradeItem,
    UpgradePlan,
)
from kelva.core.manager import (
    _check_preflight_gate,
    _plugin_state_on_host,
    format_host_install_commands,
    format_host_plugin_selector,
    format_host_uninstall_commands,
    format_python_cli_install_cmd,
)
from kelva.core.models import (
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_OK,
    ComponentSpec,
    DoctorReport,
    HostId,
    KelvaError,
    KitManifest,
)


_SHA40_RE = re.compile(r"[0-9a-f]{40}")


def is_active_managed_record(rec: OwnershipRecord | None) -> bool:
    """Return True iff rec represents an active Kelva-managed install with a valid 40-hex SHA."""
    if rec is None:
        return False
    return (
        rec.created_by_kelva is True
        and rec.status == "PASS"
        and rec.detail != "removed"
        and isinstance(rec.commit, str)
        and bool(_SHA40_RE.fullmatch(rec.commit))
    )


def _is_managed_marketplace_record(rec: OwnershipRecord | None) -> bool:
    if rec is None:
        return False
    return (
        rec.created_by_kelva is True
        and rec.status == "PASS"
        and rec.detail != "removed"
        and isinstance(rec.commit, str)
        and bool(_SHA40_RE.fullmatch(rec.commit))
        and isinstance(rec.source_slot, str)
        and bool(rec.source_slot.strip())
    )


def _format_manual_migration_command(host: HostId, comp: ComponentSpec) -> str:
    """Return explicit shell command sequence for migrating an unmanaged host marketplace."""
    inst = comp.install
    mkt_name = inst.marketplace_name if (inst and inst.marketplace_name) else comp.id
    uninstall_cmds = list(format_host_uninstall_commands(host, comp))
    if host == "claude":
        uninstall_cmds.append(f"claude plugin marketplace remove -- {shlex.quote(mkt_name)}")
    elif host == "codex":
        uninstall_cmds.append(f"codex plugin marketplace remove -- {shlex.quote(mkt_name)}")
    uninstall_cmds.append(f"kelva add {shlex.quote(comp.id)} --hosts {host} --yes")
    return " && ".join(uninstall_cmds)


def _index_ownership(
    records: Sequence[OwnershipRecord],
) -> tuple[dict[tuple[HostId, str], OwnershipRecord], dict[tuple[HostId, str], OwnershipRecord]]:
    plugins: dict[tuple[HostId, str], OwnershipRecord] = {}
    marketplaces: dict[tuple[HostId, str], OwnershipRecord] = {}
    for rec in records:
        if rec.kind == "plugin":
            plugins[(rec.host, rec.name)] = rec
        else:
            marketplaces[(rec.host, rec.name)] = rec
    return plugins, marketplaces


def plan_plugin_upgrade(
    manifest: KitManifest,
    doctor_report: DoctorReport,
    *,
    target_hosts: tuple[HostId, ...],
    skipped_hosts: tuple[str, ...],
    host_configs: Mapping[HostId, HostConfigResult],
    ownership_records: Sequence[OwnershipRecord],
    cli_versions: Mapping[str, str | None],
    adopt: bool = False,
    ids_filter: tuple[str, ...] = (),
    source_slot_template: str = "~/.kelva/sources/{id}/{commit}",
) -> UpgradePlan:
    """Plan commit-SHA-locked upgrades without mutating unmanaged marketplaces or disabled plugins."""
    blocked = _check_preflight_gate("upgrade", ids_filter, target_hosts, doctor_report)
    if blocked is not None:
        return UpgradePlan(
            kit_version=manifest.kit_version,
            target_hosts=target_hosts,
            adopt=adopt,
            skipped_hosts=skipped_hosts,
            proceed=False,
            exit_code=blocked.exit_code,
            error_code=blocked.error_code,
            message=blocked.message,
        )

    comp_map = manifest.component_map()
    if ids_filter:
        for cid in ids_filter:
            if cid not in comp_map:
                raise KelvaError(
                    "MF_SCHEMA_INVALID",
                    f"Unknown component id '{cid}'",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )
        selected_comps = [comp_map[cid] for cid in dict.fromkeys(ids_filter)]
    else:
        selected_comps = list(manifest.components)

    plugin_records, mkt_records = _index_ownership(ownership_records)
    items: list[UpgradeItem] = []
    plugin_ops: list[HostPluginOp] = []
    manual_cli_steps: list[ManualCliStep] = []

    for comp in selected_comps:
        inst = comp.install
        if inst is not None and inst.driver == "python_cli":
            entry_bin = inst.entry_bin or comp.id
            present = bool(cli_versions.get(entry_bin))
            manual_cli_steps.append(
                ManualCliStep(
                    component_id=comp.id,
                    entry_bin=entry_bin,
                    status="PASS" if present else "SKIPPED",
                    command=format_python_cli_install_cmd(comp),
                    note=(
                        "Python CLI 组件不自动覆盖全局 bin，如需同步目标 SHA 请手工执行上述命令"
                        if present
                        else "CLI 未安装，请按需手工执行锁 40 位 SHA 命令安装"
                    ),
                )
            )
            continue

        plugin_name = inst.plugin_name if (inst and inst.plugin_name) else comp.id
        mkt_name = inst.marketplace_name if (inst and inst.marketplace_name) else comp.id
        slot_display = source_slot_template.format(id=comp.id, commit=comp.source.commit)

        for host in target_hosts:
            if host not in comp.hosts:
                continue
            cfg = host_configs.get(host)
            state = _plugin_state_on_host(cfg, comp.id, degraded=False) if cfg is not None else "absent"
            if state == "absent":
                continue

            selector = format_host_plugin_selector(host, comp)
            plugin_rec = plugin_records.get((host, selector))
            mkt_rec = mkt_records.get((host, mkt_name))
            current_commit = plugin_rec.commit if is_active_managed_record(plugin_rec) else None

            if state == "disabled":
                items.append(
                    UpgradeItem(
                        component_id=comp.id,
                        host=host,
                        status="skipped_disabled",
                        current_commit=current_commit,
                        target_commit=comp.source.commit,
                        expected_tag=comp.source.tag,
                        reason="plugin_disabled_preserved",
                    )
                )
                continue

            if is_active_managed_record(plugin_rec):
                if current_commit == comp.source.commit:
                    items.append(
                        UpgradeItem(
                            component_id=comp.id,
                            host=host,
                            status="up_to_date",
                            current_commit=current_commit,
                            target_commit=comp.source.commit,
                            expected_tag=comp.source.tag,
                            reason="sha_matches",
                        )
                    )
                    continue
                if host in ("claude", "codex") and not _is_managed_marketplace_record(mkt_rec):
                    items.append(
                        UpgradeItem(
                            component_id=comp.id,
                            host=host,
                            status="manual_migration_required",
                            current_commit=current_commit,
                            target_commit=comp.source.commit,
                            expected_tag=comp.source.tag,
                            reason="unmanaged_marketplace",
                            manual_command=_format_manual_migration_command(host, comp),
                        )
                    )
                    continue
                items.append(
                    UpgradeItem(
                        component_id=comp.id,
                        host=host,
                        status="upgrade",
                        current_commit=current_commit,
                        target_commit=comp.source.commit,
                        expected_tag=comp.source.tag,
                        reason="sha_outdated",
                    )
                )
                plugin_ops.append(
                    HostPluginOp(
                        component_id=comp.id,
                        host=host,
                        action="install",
                        source_repo=comp.source.repo,
                        commit=comp.source.commit,
                        marketplace_name=inst.marketplace_name if inst else None,
                        plugin_name=plugin_name,
                        subdir=inst.subdir_for_host(host) if inst else ".",
                        expected_commands=format_host_install_commands(host, comp, slot_display),
                        reason="upgrade_sha",
                    )
                )
                continue

            # Unmanaged installed plugin (manual install or reinstalled after remove/fail).
            if not adopt:
                items.append(
                    UpgradeItem(
                        component_id=comp.id,
                        host=host,
                        status="skipped_unmanaged",
                        current_commit=None,
                        target_commit=comp.source.commit,
                        expected_tag=comp.source.tag,
                        reason="no_active_ownership_record",
                    )
                )
                continue

            if host in ("claude", "codex") and not _is_managed_marketplace_record(mkt_rec):
                items.append(
                    UpgradeItem(
                        component_id=comp.id,
                        host=host,
                        status="manual_migration_required",
                        current_commit=None,
                        target_commit=comp.source.commit,
                        expected_tag=comp.source.tag,
                        reason="unmanaged_marketplace",
                        manual_command=_format_manual_migration_command(host, comp),
                    )
                )
                continue

            items.append(
                UpgradeItem(
                    component_id=comp.id,
                    host=host,
                    status="adopt_upgrade",
                    current_commit=None,
                    target_commit=comp.source.commit,
                    expected_tag=comp.source.tag,
                    reason="adopt_requested",
                )
            )
            plugin_ops.append(
                HostPluginOp(
                    component_id=comp.id,
                    host=host,
                    action="install",
                    source_repo=comp.source.repo,
                    commit=comp.source.commit,
                    marketplace_name=inst.marketplace_name if inst else None,
                    plugin_name=plugin_name,
                    subdir=inst.subdir_for_host(host) if inst else ".",
                    expected_commands=format_host_install_commands(host, comp, slot_display),
                    reason="adopt_upgrade",
                )
            )

    n_up = len(plugin_ops)
    n_skip = sum(1 for item in items if item.status == "skipped_unmanaged")
    n_mig = sum(1 for item in items if item.status == "manual_migration_required")
    if n_up == 0 and n_skip == 0 and n_mig == 0:
        summary = "所有受管已启用插件均已对齐目标 40 位 Commit SHA（幂等零变更）"
    else:
        summary = f"已规划 {n_up} 项锁 SHA 升级操作、{n_skip} 项手工存量跳过、{n_mig} 项需手工迁移"
    return UpgradePlan(
        kit_version=manifest.kit_version,
        target_hosts=target_hosts,
        adopt=adopt,
        items=tuple(items),
        plugin_ops=tuple(plugin_ops),
        manual_cli_steps=tuple(manual_cli_steps),
        skipped_hosts=skipped_hosts,
        proceed=True,
        exit_code=EXIT_OK,
        message=summary,
    )
