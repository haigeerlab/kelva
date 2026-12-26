"""L3 CLI handlers for plugin status, add, remove, and orchestrated install."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from kelva import __version__
from kelva.adapters.fs_safe import IsolatedRoots, resolve_roots
from kelva.adapters.host_cli import (
    detect_available_host_clis,
    run_host_plugin_action,
    run_host_plugin_install,
    run_host_plugin_uninstall,
)
from kelva.adapters.manifest_store import load_manifest
from kelva.adapters.ownership_store import save_ownership_records, validate_ownership_ledger
from kelva.adapters.source_cache import ensure_source_slot
from kelva.adapters.tx_store import acquire_scope_lock, execute_tx_plan
from kelva.cli.common import (
    build_global_targets,
    build_repo_targets,
    emit_error,
    emit_json,
    print_plan,
    resolve_repo_path,
    resolve_source_root,
    run_preflight,
    split_csv,
)
from kelva.core.manage_models import ManagePlan, OwnershipRecord
from kelva.core.manager import (
    build_status_report,
    format_host_plugin_selector,
    parse_target_hosts,
    plan_plugin_install,
    plan_plugin_remove,
)
from kelva.core.manager_render import render_manage_plan_text, render_status_text
from kelva.core.manifest import resolve_selection
from kelva.core.models import (
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
    EffectiveHostState,
    HostId,
    KelvaError,
    KitManifest,
)
from kelva.core.redact import redact_text
from kelva.core.tx_planner import plan_install, plan_reconcile


def _persist_records_safe(
    roots: IsolatedRoots,
    records: tuple[OwnershipRecord, ...],
    recovery_lines: list[str],
    context: str,
) -> bool:
    if not records:
        return True
    try:
        save_ownership_records(roots, records)
        return True
    except (KelvaError, OSError) as exc:
        recovery_lines.append(f"所有权台账写入失败（{context}）：{exc}；请核对已完成宿主变更后重跑 status")
        return False


def _execute_plugin_ops(
    roots: IsolatedRoots,
    manifest: KitManifest,
    plan: ManagePlan,
    *,
    source_root: Path | None,
) -> tuple[bool, list[OwnershipRecord], list[dict[str, object]], list[str]]:
    """Run planned host CLI plugin operations under global lock without fake rollback."""
    comp_map = manifest.component_map()
    all_records: list[OwnershipRecord] = []
    op_results: list[dict[str, object]] = []
    recovery_lines: list[str] = []
    had_failure = False

    with acquire_scope_lock(roots, "global", None):
        # Validate ledger path & existing contents BEFORE mutating any host plugin state.
        validate_ownership_ledger(roots)
        for op in plan.plugin_ops:
            comp = comp_map[op.component_id]
            if op.action == "install":
                slot_res = ensure_source_slot(roots, comp, hosts=(op.host,), source_root=source_root)
                if slot_res.status == "SKIPPED" or slot_res.slot_dir is None:
                    op_results.append(
                        {"host": op.host, "componentId": op.component_id, "action": op.action, "status": "SKIPPED", "detail": slot_res.detail}
                    )
                    continue
                res = run_host_plugin_install(op.host, comp, slot_res.slot_dir, isolated_roots=roots)
                all_records.extend(res.ownership_records)
                ledger_ok = _persist_records_safe(roots, res.ownership_records, recovery_lines, f"{op.host}:{op.component_id}")
                op_results.append(
                    {
                        "host": op.host,
                        "componentId": op.component_id,
                        "action": op.action,
                        "status": res.status,
                        "detail": res.detail,
                        "commandsRun": list(res.commands_run),
                    }
                )
                if res.status == "FAIL" or not ledger_ok:
                    had_failure = True
                    if res.manual_command:
                        recovery_lines.append(f"恢复建议（{op.host}:{op.component_id}）：{res.manual_command}")
                    break
            elif op.action == "enable":
                selector = format_host_plugin_selector(op.host, comp)
                res_en = run_host_plugin_action(op.host, "enable", selector, isolated_roots=roots)
                op_results.append(
                    {"host": op.host, "componentId": op.component_id, "action": op.action, "status": res_en.status, "detail": res_en.detail}
                )
                if res_en.status == "FAIL":
                    had_failure = True
                    if res_en.manual_command:
                        recovery_lines.append(f"恢复建议（{op.host}:{op.component_id}）：{res_en.manual_command}")
                    break
            elif op.action == "uninstall":
                res_un = run_host_plugin_uninstall(op.host, comp, isolated_roots=roots)
                all_records.extend(res_un.ownership_records)
                ledger_ok = _persist_records_safe(roots, res_un.ownership_records, recovery_lines, f"{op.host}:{op.component_id}")
                op_results.append(
                    {
                        "host": op.host,
                        "componentId": op.component_id,
                        "action": op.action,
                        "status": res_un.status,
                        "detail": res_un.detail,
                        "commandsRun": list(res_un.commands_run),
                    }
                )
                if res_un.status == "FAIL" or not ledger_ok:
                    had_failure = True
                    if res_un.manual_command:
                        recovery_lines.append(f"恢复建议（{op.host}:{op.component_id}）：{res_un.manual_command}")
                    break

    return had_failure, all_records, op_results, recovery_lines


def _emit_manage_plan(plan: ManagePlan, *, as_json: bool) -> int:
    if as_json:
        emit_json(plan.to_dict())
    else:
        print(render_manage_plan_text(plan))
    return plan.exit_code


def _emit_manage_result(
    *,
    action: str,
    exit_code: int,
    error_code: str | None,
    message: str,
    op_results: list[dict[str, object]],
    records: list[OwnershipRecord],
    manual_steps: list[dict[str, object]],
    skipped_hosts: tuple[str, ...],
    post_install_notes: tuple[str, ...],
    tx_result: dict[str, object] | None,
    recovery_lines: list[str],
    as_json: bool,
) -> int:
    if as_json:
        payload: dict[str, object] = {
            "schema": "kelva.manage_result/v1",
            "action": action,
            "exitCode": exit_code,
            "message": redact_text(message),
            "pluginOps": op_results,
            "ownershipRecords": [rec.to_dict() for rec in records],
            "manualCliSteps": manual_steps,
            "skippedHosts": list(skipped_hosts),
            "postInstallNotes": list(post_install_notes),
            "txResult": tx_result,
        }
        if error_code is not None:
            payload["errorCode"] = error_code
        emit_json(payload)
    else:
        print(redact_text(message))
        for item in op_results:
            print(f"  - [{item['host']}] {item['componentId']} ({item['action']}): {item['status']} ({item['detail']})")
        for step in manual_steps:
            print(f"  - CLI {step['componentId']} ({step['status']}): {step['command']}")
        for note in post_install_notes:
            print(f"  - 提醒：{note}")
    for line in recovery_lines:
        print(line, file=sys.stderr)
    return exit_code


def cmd_status(args: argparse.Namespace) -> int:
    try:
        manifest = load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        snapshot, _, _, degraded_by_host, cli_versions, contract_ok_by_comp = run_preflight(
            manifest, roots, repo_path=None, profile_label="status", offline=True
        )
        observed_map: dict[str, str | None] = {}
        for obs in snapshot.observed_versions:
            if obs.version and obs.plugin_id not in observed_map:
                observed_map[obs.plugin_id] = obs.version
        report = build_status_report(
            manifest,
            kelva_version=__version__,
            host_configs=snapshot.host_configs,
            available_hosts=detect_available_host_clis(),
            cli_versions=cli_versions,
            observed_versions=observed_map,
            degraded_by_host=degraded_by_host,
            contract_ok_by_comp=contract_ok_by_comp,
        )
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json, schema="kelva.status_report/v1")

    if args.json:
        emit_json(report.to_dict())
    else:
        print(render_status_text(report))
    return report.exit_code


def cmd_add(args: argparse.Namespace) -> int:
    try:
        manifest = load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        selection = resolve_selection(manifest, plugins=tuple(args.ids))
        source_root = resolve_source_root(args.source_root)
        snapshot, report, _, _, cli_versions, _ = run_preflight(
            manifest, roots, repo_path=None, profile_label=f"add:{','.join(selection.ordered_ids)}"
        )
        target_hosts, skipped_hosts = parse_target_hosts(args.hosts, detect_available_host_clis())
        manage_plan = plan_plugin_install(
            manifest,
            report,
            ordered_ids=selection.ordered_ids,
            target_hosts=target_hosts,
            skipped_hosts=skipped_hosts,
            host_configs=snapshot.host_configs,
            cli_versions=cli_versions,
            action="add",
        )
        if args.dry_run or not manage_plan.proceed or not args.yes:
            if not args.json and manage_plan.proceed and not args.yes and not args.dry_run:
                _emit_manage_plan(manage_plan, as_json=False)
                print("未传入 --yes 确认写入，已按预览模式零写入退出。")
                return EXIT_OK
            return _emit_manage_plan(manage_plan, as_json=args.json)

        had_failure, records, op_results, recovery_lines = _execute_plugin_ops(
            roots, manifest, manage_plan, source_root=source_root
        )
        tx_result_dict: dict[str, object] | None = None
        exit_code = EXIT_CONFLICT_OR_FAIL if had_failure else EXIT_OK
        error_code: str | None = "HOST_CLI_FAILED" if had_failure else None
        message = (
            "部分宿主插件操作失败，已停在实况（未盲删既有 marketplace）；请按恢复建议处理后重跑"
            if had_failure
            else f"已完成 {len(op_results)} 项插件操作"
        )
        if not had_failure and not args.no_reconcile:
            snap2, rep2, _, deg2, _, _ = run_preflight(manifest, roots, repo_path=None, profile_label="reconcile")
            targets = build_global_targets(roots, snap2, manifest, None, deg2)
            rec_plan = plan_reconcile(manifest, rep2, targets=targets, profile_label="reconcile", scope="global", adopt=True)
            if rec_plan.proceed:
                tx_res = execute_tx_plan(roots, rec_plan, repo_path=None)
                tx_result_dict = tx_res.to_dict()
                recovery_lines.extend(tx_res.manual_recovery_lines)
                if tx_res.exit_code != EXIT_OK:
                    exit_code, error_code, message = tx_res.exit_code, tx_res.error_code, tx_res.message
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json, schema="kelva.manage_result/v1")

    return _emit_manage_result(
        action="add",
        exit_code=exit_code,
        error_code=error_code,
        message=message,
        op_results=op_results,
        records=records,
        manual_steps=[s.to_dict() for s in manage_plan.manual_cli_steps],
        skipped_hosts=manage_plan.skipped_hosts,
        post_install_notes=manage_plan.post_install_notes,
        tx_result=tx_result_dict,
        recovery_lines=recovery_lines,
        as_json=args.json,
    )


def cmd_remove(args: argparse.Namespace) -> int:
    try:
        manifest = load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        requested = tuple(dict.fromkeys(args.ids))
        snapshot, report, _, _, _, _ = run_preflight(
            manifest, roots, repo_path=None, profile_label=f"remove:{','.join(requested)}"
        )
        target_hosts, skipped_hosts = parse_target_hosts(args.hosts, detect_available_host_clis())
        manage_plan = plan_plugin_remove(
            manifest,
            report,
            requested_ids=requested,
            target_hosts=target_hosts,
            skipped_hosts=skipped_hosts,
            host_configs=snapshot.host_configs,
        )
        if args.dry_run or not manage_plan.proceed or not args.yes:
            if not args.json and manage_plan.proceed and not args.yes and not args.dry_run:
                _emit_manage_plan(manage_plan, as_json=False)
                print("未传入 --yes 确认写入，已按预览模式零写入退出。")
                return EXIT_OK
            return _emit_manage_plan(manage_plan, as_json=args.json)

        had_failure, records, op_results, recovery_lines = _execute_plugin_ops(
            roots, manifest, manage_plan, source_root=None
        )
        tx_result_dict: dict[str, object] | None = None
        exit_code = EXIT_CONFLICT_OR_FAIL if had_failure else EXIT_OK
        error_code: str | None = "HOST_CLI_FAILED" if had_failure else None
        message = (
            "部分宿主插件卸载失败，已停在实况；请按恢复建议处理后重跑"
            if had_failure
            else f"已完成 {len(op_results)} 项插件卸载操作"
        )
        if not had_failure:
            snap2, rep2, _, deg2, _, _ = run_preflight(manifest, roots, repo_path=None, profile_label="reconcile")
            targets = build_global_targets(roots, snap2, manifest, None, deg2)
            rec_plan = plan_reconcile(manifest, rep2, targets=targets, profile_label="reconcile", scope="global", adopt=False)
            if rec_plan.proceed:
                tx_res = execute_tx_plan(roots, rec_plan, repo_path=None)
                tx_result_dict = tx_res.to_dict()
                recovery_lines.extend(tx_res.manual_recovery_lines)
                if tx_res.exit_code != EXIT_OK:
                    exit_code, error_code, message = tx_res.exit_code, tx_res.error_code, tx_res.message
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json, schema="kelva.manage_result/v1")

    return _emit_manage_result(
        action="remove",
        exit_code=exit_code,
        error_code=error_code,
        message=message,
        op_results=op_results,
        records=records,
        manual_steps=[s.to_dict() for s in manage_plan.manual_cli_steps],
        skipped_hosts=manage_plan.skipped_hosts,
        post_install_notes=manage_plan.post_install_notes,
        tx_result=tx_result_dict,
        recovery_lines=recovery_lines,
        as_json=args.json,
    )


def cmd_install(args: argparse.Namespace) -> int:
    try:
        manifest = load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        plugin_tuple = split_csv(args.plugins)
        selection = (
            resolve_selection(manifest, profile=args.profile, plugins=plugin_tuple)
            if (args.profile or plugin_tuple)
            else resolve_selection(manifest, profile="standard")
        )
        profile_label = args.profile or f"custom:{','.join(selection.ordered_ids)}"
        repo_path = resolve_repo_path(args.repo)
        source_root = resolve_source_root(args.source_root)
        snapshot, report, _, degraded_by_host, cli_versions, _ = run_preflight(
            manifest, roots, repo_path=repo_path, profile_label=profile_label
        )
        global_targets = build_global_targets(roots, snapshot, manifest, selection.ordered_ids, degraded_by_host)
        repo_targets = (
            build_repo_targets(repo_path, snapshot, selection.ordered_ids, degraded_by_host)
            if repo_path is not None
            else ()
        )
        plan = plan_install(
            manifest, report, global_targets=global_targets, repo_targets=repo_targets,
            profile_label=profile_label, strategy=args.strategy,
        )
        orchestrate_plugins = (
            plan.proceed and not args.rules_only and args.strategy != "B" and (source_root is not None or not roots.isolated)
        )
        manage_plan: ManagePlan | None = None
        if orchestrate_plugins:
            target_hosts, skipped_hosts = parse_target_hosts(args.hosts, detect_available_host_clis())
            manage_plan = plan_plugin_install(
                manifest, report, ordered_ids=selection.ordered_ids, target_hosts=target_hosts,
                skipped_hosts=skipped_hosts, host_configs=snapshot.host_configs,
                cli_versions=cli_versions, action="install", tx_plan=plan,
            )

        if args.dry_run or not plan.proceed or not args.yes:
            if args.json:
                payload = plan.to_dict()
                if manage_plan is not None:
                    payload["pluginOrchestrationPlan"] = manage_plan.to_dict()
                emit_json(payload)
            else:
                if manage_plan is not None:
                    print(render_manage_plan_text(manage_plan))
                print_plan(plan, as_json=False)
                if plan.proceed and not args.yes and not args.dry_run:
                    print("未传入 --yes 确认写入，已按预览模式零写入退出。")
            return plan.exit_code if (args.dry_run or not plan.proceed) else EXIT_OK

        plugin_orch_summary: dict[str, object] | None = None
        if manage_plan is not None:
            had_fail, records, op_results, orch_recovery = _execute_plugin_ops(
                roots, manifest, manage_plan, source_root=source_root
            )
            plugin_orch_summary = {
                "pluginOps": op_results,
                "ownershipRecords": [r.to_dict() for r in records],
                "manualCliSteps": [s.to_dict() for s in manage_plan.manual_cli_steps],
                "skippedHosts": list(manage_plan.skipped_hosts),
                "postInstallNotes": list(manage_plan.post_install_notes),
            }
            if had_fail:
                return _emit_manage_result(
                    action="install", exit_code=EXIT_CONFLICT_OR_FAIL, error_code="HOST_CLI_FAILED",
                    message="宿主插件安装中断，已停在实况（未写入受管规则块）；请按恢复建议处理后重跑",
                    op_results=op_results, records=records,
                    manual_steps=[s.to_dict() for s in manage_plan.manual_cli_steps],
                    skipped_hosts=manage_plan.skipped_hosts, post_install_notes=manage_plan.post_install_notes,
                    tx_result=None, recovery_lines=orch_recovery, as_json=args.json,
                )
            # Re-probe hosts after plugin installs and intersect with requested selection
            # so managed blocks mention only selected + actually enabled components while
            # preserving strategy A/C conflict-disable actions.
            snap2, rep2, _, deg2, _, _ = run_preflight(manifest, roots, repo_path=repo_path, profile_label=profile_label)
            raw_targets = build_global_targets(roots, snap2, manifest, None, deg2)
            selected_set = set(selection.ordered_ids)
            actual_targets: list[tuple[HostId, str, bool, str, EffectiveHostState]] = []
            for host, rel_path, existed, before, eff in raw_targets:
                intersected = tuple(cid for cid in eff.active_ids if cid in selected_set)
                actual_targets.append(
                    (
                        host,
                        rel_path,
                        existed,
                        before,
                        EffectiveHostState(
                            active_ids=intersected,
                            degraded_ids=eff.degraded_ids,
                            available_fallbacks=eff.available_fallbacks,
                        ),
                    )
                )
            plan = plan_install(
                manifest,
                rep2,
                global_targets=tuple(actual_targets),
                repo_targets=(),
                profile_label=profile_label,
                strategy=args.strategy,
            )

        result = execute_tx_plan(roots, plan, repo_path=repo_path) if plan.proceed else None
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json)

    if args.json:
        if result is not None:
            out = result.to_dict()
        else:
            out = plan.to_dict()
        if plugin_orch_summary is not None:
            out["pluginOrchestration"] = plugin_orch_summary
        emit_json(out)
    else:
        print(result.message if result is not None else plan.message)
    if result is not None:
        for line in result.manual_recovery_lines:
            print(line, file=sys.stderr)
    return result.exit_code if result is not None else plan.exit_code
