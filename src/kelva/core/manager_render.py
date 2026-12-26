"""Pure Chinese text rendering helpers for V1.1 status and manage plans (zero I/O)."""

from __future__ import annotations

from kelva.core.manage_models import ComponentHostState, ComponentStatusRow, HostEvidence, ManagePlan, StatusReport, UpgradePlan
from kelva.core.models import HOST_IDS, HostId

_HOST_LABELS: dict[HostId, str] = {"agy": "agy", "claude": "claude", "codex": "codex"}

_STATE_BADGE: dict[ComponentHostState, str] = {
    "enabled": "已配置启用",
    "disabled": "已停用",
    "absent": "未配置",
    "version_drift": "已配置启用，预检已降级",
    "cli_present": "已检测到 CLI",
    "cli_missing": "未安装",
    "unsupported": "不支持",
}


def _host_status(row: ComponentStatusRow, host: HostId) -> str:
    state = row.host_states.get(host, "absent")
    ev = row.host_evidence.get(host, HostEvidence())
    parts = [_STATE_BADGE[state]]
    if ev.metadata == "ambiguous":
        parts.append("多个候选，版本未确认")
    elif ev.package_version:
        parts.append(f"包 {ev.package_version}")
    elif state not in ("absent", "unsupported"):
        parts.append("安装未确认")
    if ev.interface_version:
        parts.append(f"接口 {ev.interface_version}")
    if ev.contract_ok is not None:
        parts.append("兼容" if ev.contract_ok else "契约不兼容")
    elif ev.package_version or state == "version_drift":
        parts.append("契约未确认")
    return "，".join(parts)


def render_status_text(report: StatusReport) -> str:
    """Render StatusReport as a concise, human-readable Chinese overview table."""
    host_bits = [f"{h}={'可用' if report.available_hosts.get(h) else '缺失'}" for h in HOST_IDS]
    lines: list[str] = [
        f"Kelva 生态组件总览（v{report.kelva_version}）· 宿主 CLI：{', '.join(host_bits)}",
        "",
        "组件（目标版本） | 分档 | AGY | Claude | Codex | CLI | 用途",
        "---|---|---|---|---|---|---",
    ]
    missing_cli_cmds: list[tuple[str, str]] = []
    for row in report.components:
        prof = "/".join(row.profiles) if row.profiles else "-"
        if row.cli_state is not None:
            agy_s = claude_s = codex_s = "-"
            cli_s = _STATE_BADGE[row.cli_state]
            if row.installed_version:
                cli_s += f" {row.installed_version}"
            if row.manual_install_command:
                missing_cli_cmds.append((row.id, row.manual_install_command))
        else:
            agy_s, claude_s, codex_s = (_host_status(row, host) for host in HOST_IDS)
            cli_s = "-"
        name = f"{row.id} {row.expected_tag or ''}".strip()
        lines.append(f"{name} | {prof} | {agy_s} | {claude_s} | {codex_s} | {cli_s} | {row.summary or '-'}")
        if len({ev.package_version for ev in row.host_evidence.values() if ev.package_version}) > 1:
            lines.append(f"  提醒：{row.id} 宿主版本不一致")
    lines.append("本次仅核对配置和版本元数据，插件加载及服务运行状态未验证。")

    if missing_cli_cmds:
        lines.append("")
        lines.append("缺失 Python CLI（需手工执行锁 SHA 命令，Kelva 不自动写入全局 bin）：")
        for cid, cmd in missing_cli_cmds:
            lines.append(f"  - {cid}: {cmd}")
    return "\n".join(lines)


def render_manage_plan_text(plan: ManagePlan) -> str:
    """Render a ManagePlan into clear Chinese preview text."""
    lines: list[str] = [f"[{plan.action}] exit={plan.exit_code} · {plan.message}"]
    if plan.skipped_hosts:
        lines.append(f"跳过宿主（缺 CLI）：{', '.join(plan.skipped_hosts)}")
    if plan.plugin_ops:
        lines.append("将执行的官方宿主 CLI 操作：")
        for op in plan.plugin_ops:
            lines.append(f"  - [{_HOST_LABELS[op.host]}] {op.component_id} ({op.action}):")
            for cmd in op.expected_commands:
                lines.append(f"      $ {cmd}")
    if plan.manual_cli_steps:
        lines.append("Python CLI 组件核对（不自动写全局 bin）：")
        for step in plan.manual_cli_steps:
            status_cn = "已存在" if step.status == "PASS" else "待手工安装/卸载"
            lines.append(f"  - {step.component_id} ({status_cn}): {step.command}")
    if plan.post_install_notes:
        lines.append("后续提醒：")
        for note in plan.post_install_notes:
            lines.append(f"  - {note}")
    return "\n".join(lines)


def render_upgrade_plan_text(plan: UpgradePlan) -> str:
    """Render an UpgradePlan grouped by actionable upgrades, current, skipped, and manual migration."""
    lines = [
        f"Kelva 清单锁版本升级预览（目标清单 v{plan.kit_version} · 仅同步 40 位 Commit SHA）",
        "─" * 78,
    ]
    if not plan.proceed:
        lines.append(f"[{plan.error_code or 'BLOCKED'}] exit={plan.exit_code} · {plan.message}")
        return "\n".join(lines)
    if plan.skipped_hosts:
        lines.append(f"跳过宿主（缺 CLI）：{', '.join(plan.skipped_hosts)}")

    groups = (
        ("↑ 待升级（已纳管，SHA 落后）", ("upgrade",)),
        ("⊕ 待纳管升级（手工存量 --adopt）", ("adopt_upgrade",)),
        ("✓ 已是目标锁版本", ("up_to_date",)),
        ("⚠ 保守跳过（手工安装，追加 --adopt 纳管）", ("skipped_unmanaged",)),
        ("○ 已停用跳过（保留停用态）", ("skipped_disabled",)),
        ("! 需手工迁移（未受管 marketplace）", ("manual_migration_required",)),
    )
    for title, statuses in groups:
        matched = [item for item in plan.items if item.status in statuses]
        if not matched:
            continue
        lines.append(f"{title}（{len(matched)} 项）")
        for item in matched:
            cur = item.current_commit[:7] if item.current_commit else "unmanaged"
            tgt = item.target_commit[:7]
            lines.append(f"  - [{item.host}] {item.component_id}  {cur} → {tgt}")
            if item.manual_command:
                lines.append(f"      手工命令：{item.manual_command}")

    if plan.manual_cli_steps:
        lines.append("Python CLI 手工升级提示（不自动写入全局 bin）：")
        for step in plan.manual_cli_steps:
            lines.append(f"  - {step.component_id} ({step.status}): {step.command}")
    lines.append("─" * 78)
    lines.append(plan.message)
    return "\n".join(lines)
