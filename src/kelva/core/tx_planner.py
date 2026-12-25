"""Pure transactional install, reconcile, uninstall, and rollback planning (zero I/O)."""

from __future__ import annotations

import difflib
import hashlib

from kelva.core.managed_block import inspect_managed_block, replace_managed_block
from kelva.core.manifest import render_managed_block
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
    DoctorReport,
    EffectiveHostState,
    FileChangePlan,
    HostId,
    KitManifest,
    ManagedBlockError,
    PluginActionPlan,
    Strategy,
    TxManifest,
    TxPlan,
)

_RECONCILE_HINT = (
    "请先手工将所需自定义规则移至哨兵外、删除 kelva:managed 起止哨兵后，重新执行 kelva reconcile --adopt"
)


def compute_unified_diff(logical_path: str, before: str, after: str) -> str:
    """Compute a deterministic unified diff between two text snapshots."""
    if before == after:
        return ""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{logical_path}",
        tofile=f"b/{logical_path}",
    )
    return "".join(lines)


def compute_backup_rel_path(logical_path: str) -> str:
    """Derive a collision-free relative backup file name inside a tx snapshot."""
    digest = hashlib.sha256(logical_path.encode("utf-8")).hexdigest()[:16]
    return f"files/{digest}.bak"


def _is_only_outdated_conflict(report: DoctorReport) -> bool:
    yellow = [f for f in report.findings if f.severity == "YELLOW_CONFLICT"]
    return bool(yellow) and all(f.code == "P6_BLOCK_OUTDATED" for f in yellow)


def _extract_conflict_plugins(report: DoctorReport) -> tuple[tuple[HostId, str], ...]:
    """Extract unique (host, plugin_id) pairs that should be disabled by strategy A/C."""
    seen: set[tuple[HostId, str]] = set()
    ordered: list[tuple[HostId, str]] = []
    for finding in report.findings:
        if finding.host not in ("agy", "claude", "codex"):
            continue
        host: HostId = "agy" if finding.host == "agy" else ("claude" if finding.host == "claude" else "codex")
        if finding.code == "P3_RETIRED_PLUGIN":
            raw_plugin = str(finding.evidence.get("plugin") or finding.evidence.get("canonicalId") or "").strip()
            if raw_plugin and (host, raw_plugin) not in seen:
                seen.add((host, raw_plugin))
                ordered.append((host, raw_plugin))
        elif finding.code == "P5_SKILL_COLLISION":
            plugin_b = str(finding.evidence.get("pluginB") or "").strip()
            if plugin_b and (host, plugin_b) not in seen:
                seen.add((host, plugin_b))
                ordered.append((host, plugin_b))
    return tuple(ordered)


def _build_rule_file_plans(
    manifest: KitManifest,
    targets: tuple[tuple[HostId, str, bool, str, EffectiveHostState], ...],
    profile_label: str,
    *,
    is_repo_scoped: bool,
    only_existing_blocks: bool = False,
) -> tuple[list[FileChangePlan], TxPlan | None]:
    """Build managed-block replacement plans, halting on tampered/malformed sentinels."""
    plans: list[FileChangePlan] = []
    for host, logical_path, existed, before, eff_state in targets:
        if only_existing_blocks and inspect_managed_block(before).status == "ABSENT":
            continue
        block = render_managed_block(manifest, eff_state, host, profile_label)
        try:
            after = replace_managed_block(before, block)
        except ManagedBlockError as exc:
            return [], TxPlan(
                action="plan",
                scope="repo" if is_repo_scoped else "global",
                strategy="reconcile" if only_existing_blocks else "A",
                exit_code=EXIT_ABORTED_OR_TAMPERED,
                proceed=False,
                reason_code=exc.code,
                message=f"{logical_path} 受管块异常（{exc.code}）。{_RECONCILE_HINT}",
            )
        plans.append(
            FileChangePlan(
                logical_path=logical_path,
                existed_before=existed,
                before_content=before,
                after_content=after,
                diff=compute_unified_diff(logical_path, before, after),
                is_repo_scoped=is_repo_scoped,
            )
        )
    return plans, None


def plan_install(
    manifest: KitManifest,
    doctor_report: DoctorReport,
    *,
    global_targets: tuple[tuple[HostId, str, bool, str, EffectiveHostState], ...],
    repo_targets: tuple[tuple[HostId, str, bool, str, EffectiveHostState], ...] = (),
    profile_label: str,
    strategy: str | None = None,
) -> TxPlan:
    """Plan an installation based on preflight findings and chosen conflict strategy."""
    chosen: Strategy
    if strategy is None:
        chosen = "D"
    elif strategy == "A":
        chosen = "A"
    elif strategy == "B":
        chosen = "B"
    elif strategy == "C":
        chosen = "C"
    else:
        chosen = "D"

    if doctor_report.exit_code == EXIT_ABORTED_OR_TAMPERED:
        return TxPlan(
            action="install",
            scope="repo" if chosen == "B" else "global",
            strategy=chosen,
            exit_code=EXIT_ABORTED_OR_TAMPERED,
            proceed=False,
            reason_code="MF_BLOCK_TAMPERED",
            message=f"检测到受管块被手改或畸形，已硬停。{_RECONCILE_HINT}",
        )

    if doctor_report.severity == "RED_BLOCK":
        return TxPlan(
            action="install",
            scope="repo" if chosen == "B" else "global",
            strategy=chosen,
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
            proceed=False,
            reason_code="TX_PREFLIGHT_BLOCKED",
            message="预检返回 RED_BLOCK，拒绝安装（不提供 --force 强行覆盖）",
        )

    is_outdated_fast_lane = _is_only_outdated_conflict(doctor_report)
    needs_strategy = doctor_report.severity == "YELLOW_CONFLICT" and not is_outdated_fast_lane

    if strategy == "D" or (needs_strategy and chosen == "D"):
        return TxPlan(
            action="install",
            scope="global",
            strategy="D",
            exit_code=EXIT_CONFLICT_OR_FAIL,
            proceed=False,
            reason_code="TX_USER_ABORTED_DEFAULT_D",
            message="按策略 D 零写入退出；请审阅诊断单后显式指定 --strategy A|B|C",
        )

    effective_strategy: Strategy = chosen if strategy is not None else "A"
    if effective_strategy == "B":
        if not repo_targets:
            return TxPlan(
                action="install",
                scope="repo",
                strategy="B",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
                proceed=False,
                reason_code="FS_REPO_INVALID",
                message="策略 B（单仓沙箱）需要有效的 --repo 目标仓库目录",
            )
        file_plans, err_plan = _build_rule_file_plans(
            manifest, repo_targets, profile_label, is_repo_scoped=True
        )
        if err_plan is not None:
            return TxPlan(
                action="install",
                scope="repo",
                strategy="B",
                exit_code=err_plan.exit_code,
                proceed=False,
                reason_code=err_plan.reason_code,
                message=err_plan.message,
            )
        return TxPlan(
            action="install",
            scope="repo",
            strategy="B",
            exit_code=EXIT_OK,
            proceed=True,
            reason_code=None,
            message="策略 B（单仓沙箱）计划已生成：零触碰全局宿主目录",
            file_changes=tuple(file_plans),
            plugin_actions=(),
            requires_confirm=True,
        )

    # Strategies A and C (and GREEN_OK / outdated fast lane) operate on global rule files.
    plugin_actions: list[PluginActionPlan] = []
    if needs_strategy and effective_strategy in ("A", "C"):
        for host, plugin_id in _extract_conflict_plugins(doctor_report):
            plugin_actions.append(
                PluginActionPlan(
                    host=host,
                    plugin=plugin_id,
                    action="disable",
                    before="enabled",
                    after="disabled",
                    required_for_strategy=(effective_strategy == "A"),
                )
            )

    file_plans, err_plan = _build_rule_file_plans(
        manifest, global_targets, profile_label, is_repo_scoped=False
    )
    if err_plan is not None:
        return TxPlan(
            action="install",
            scope="global",
            strategy=effective_strategy,
            exit_code=err_plan.exit_code,
            proceed=False,
            reason_code=err_plan.reason_code,
            message=err_plan.message,
        )
    return TxPlan(
        action="install",
        scope="global",
        strategy=effective_strategy,
        exit_code=EXIT_OK,
        proceed=True,
        reason_code=None,
        message="安装计划已生成（仅替换或追加受管块，保留哨兵外全部用户规则）",
        file_changes=tuple(file_plans),
        plugin_actions=tuple(plugin_actions),
        requires_confirm=True,
    )


def plan_reconcile(
    manifest: KitManifest,
    doctor_report: DoctorReport,
    *,
    targets: tuple[tuple[HostId, str, bool, str, EffectiveHostState], ...],
    profile_label: str,
    scope: str = "global",
    adopt: bool = False,
) -> TxPlan:
    """Plan an idempotent managed-block reconcile based on current enabled/compatible state."""
    tx_scope = "repo" if scope == "repo" else "global"
    if doctor_report.exit_code == EXIT_ABORTED_OR_TAMPERED:
        return TxPlan(
            action="reconcile",
            scope=tx_scope,
            strategy="reconcile",
            exit_code=EXIT_ABORTED_OR_TAMPERED,
            proceed=False,
            reason_code="MF_BLOCK_TAMPERED",
            message=f"受管块被手改或畸形，reconcile 已硬停。{_RECONCILE_HINT}",
        )
    if doctor_report.severity == "RED_BLOCK":
        return TxPlan(
            action="reconcile",
            scope=tx_scope,
            strategy="reconcile",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
            proceed=False,
            reason_code="TX_PREFLIGHT_BLOCKED",
            message="预检返回 RED_BLOCK，reconcile 已阻断（Fail-Closed）",
        )

    file_plans, err_plan = _build_rule_file_plans(
        manifest,
        targets,
        profile_label,
        is_repo_scoped=(tx_scope == "repo"),
        only_existing_blocks=not adopt,
    )
    if err_plan is not None:
        return TxPlan(
            action="reconcile",
            scope=tx_scope,
            strategy="reconcile",
            exit_code=err_plan.exit_code,
            proceed=False,
            reason_code=err_plan.reason_code,
            message=err_plan.message,
        )

    changed = tuple(fp for fp in file_plans if fp.before_content != fp.after_content)
    if not changed:
        return TxPlan(
            action="reconcile",
            scope=tx_scope,
            strategy="reconcile",
            exit_code=EXIT_OK,
            proceed=False,
            reason_code=None,
            message="受管块已是最新状态（严格幂等，零写入且不生成空快照）",
            file_changes=(),
        )
    return TxPlan(
        action="reconcile",
        scope=tx_scope,
        strategy="reconcile",
        exit_code=EXIT_OK,
        proceed=True,
        reason_code=None,
        message=f"调和计划已生成：将更新 {len(changed)} 个规则文件的受管块",
        file_changes=changed,
        requires_confirm=True,
    )


def plan_uninstall(
    targets: tuple[tuple[str, bool, str], ...],
    *,
    scope: str = "global",
    still_enabled_plugins: tuple[str, ...] = (),
) -> TxPlan:
    """Plan removal of clean managed blocks without uninstalling third-party plugins."""
    tx_scope = "repo" if scope == "repo" else "global"
    file_plans: list[FileChangePlan] = []
    for logical_path, existed, before in targets:
        if not existed:
            continue
        inspection = inspect_managed_block(before)
        if inspection.status == "ABSENT":
            continue
        try:
            after = replace_managed_block(before, None)
        except ManagedBlockError as exc:
            return TxPlan(
                action="uninstall",
                scope=tx_scope,
                strategy="uninstall",
                exit_code=EXIT_ABORTED_OR_TAMPERED,
                proceed=False,
                reason_code=exc.code,
                message=f"{logical_path} 受管块异常（{exc.code}），无法安全卸载。{_RECONCILE_HINT}",
                still_enabled_plugins=still_enabled_plugins,
            )
        if after != before:
            file_plans.append(
                FileChangePlan(
                    logical_path=logical_path,
                    existed_before=existed,
                    before_content=before,
                    after_content=after,
                    diff=compute_unified_diff(logical_path, before, after),
                    is_repo_scoped=(tx_scope == "repo"),
                )
            )
    if not file_plans:
        return TxPlan(
            action="uninstall",
            scope=tx_scope,
            strategy="uninstall",
            exit_code=EXIT_OK,
            proceed=False,
            reason_code=None,
            message="未发现需要移除的受管块（零写入）",
            still_enabled_plugins=still_enabled_plugins,
        )
    return TxPlan(
        action="uninstall",
        scope=tx_scope,
        strategy="uninstall",
        exit_code=EXIT_OK,
        proceed=True,
        reason_code=None,
        message=f"卸载计划已生成：仅移除 {len(file_plans)} 个文件中的受管块（不卸载已有插件）",
        file_changes=tuple(file_plans),
        still_enabled_plugins=still_enabled_plugins,
        requires_confirm=True,
    )


def verify_rollback_preconditions(
    tx_manifest: TxManifest,
    current_hashes: dict[str, str | None],
) -> tuple[bool, tuple[str, ...]]:
    """Verify every recorded file still matches afterSha256 before restoring."""
    if tx_manifest.state == "ROLLED_BACK":
        return True, ()
    drifted: list[str] = []
    for rec in tx_manifest.files:
        if rec.after_sha256 is None:
            continue
        actual = current_hashes.get(rec.logical_path)
        if actual != rec.after_sha256:
            drifted.append(rec.logical_path)
    return (len(drifted) == 0), tuple(drifted)


def plan_incomplete_rollback_targets(
    tx_manifest: TxManifest,
    current_hashes: dict[str, str | None],
) -> tuple[frozenset[str], tuple[str, ...]]:
    """Classify intended files in an incomplete tx into safe-to-restore vs drifted."""
    restore_paths: set[str] = set()
    drifted: list[str] = []
    for rec in tx_manifest.files:
        if rec.after_sha256 is None:
            continue
        actual = current_hashes.get(rec.logical_path)
        clean_before = (
            (not rec.existed_before and actual is None)
            or (rec.existed_before and rec.before_sha256 is not None and actual == rec.before_sha256)
        )
        if clean_before:
            continue
        if actual == rec.after_sha256:
            restore_paths.add(rec.logical_path)
        else:
            drifted.append(rec.logical_path)
    return frozenset(restore_paths), tuple(drifted)
