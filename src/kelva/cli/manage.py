"""L3 CLI handlers for plugin status, add, remove, and orchestrated install."""

from __future__ import annotations

import argparse
import sys

from kelva import __version__
from kelva.adapters.fs_safe import resolve_roots
from kelva.adapters.host_cli import detect_available_host_clis
from kelva.adapters.host_probe import probe_status_evidence
from kelva.adapters.manifest_store import load_manifest
from kelva.adapters.tx_store import execute_tx_plan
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
from kelva.cli.plugin_exec import emit_manage_result as _emit_manage_result
from kelva.cli.plugin_exec import execute_plugin_ops as _execute_plugin_ops
from kelva.core.manage_models import ManagePlan
from kelva.core.manager import (
    build_status_report,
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
)
from kelva.core.redact import redact_text
from kelva.core.tx_planner import plan_install, plan_reconcile


def _emit_manage_plan(plan: ManagePlan, *, as_json: bool) -> int:
    if as_json:
        emit_json(plan.to_dict())
    else:
        print(render_manage_plan_text(plan))
    return plan.exit_code


def cmd_status(args: argparse.Namespace) -> int:
    try:
        manifest = load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        snapshot, _, _, degraded_by_host, cli_versions, contract_ok_by_comp = run_preflight(
            manifest, roots, repo_path=None, profile_label="status", offline=True
        )
        report = build_status_report(
            manifest,
            kelva_version=__version__,
            host_configs=snapshot.host_configs,
            available_hosts=detect_available_host_clis(),
            cli_versions=cli_versions,
            host_evidence=probe_status_evidence(roots, manifest, snapshot),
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
            roots, manifest, manage_plan.plugin_ops, source_root=source_root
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
            snap2, rep2, _, deg2, _, _ = run_preflight(
                manifest, roots, repo_path=None, profile_label="reconcile", cli_versions=cli_versions
            )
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
        snapshot, report, _, _, cli_versions, _ = run_preflight(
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
            roots, manifest, manage_plan.plugin_ops, source_root=None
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
            snap2, rep2, _, deg2, _, _ = run_preflight(
                manifest, roots, repo_path=None, profile_label="reconcile", cli_versions=cli_versions
            )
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
                roots, manifest, manage_plan.plugin_ops, source_root=source_root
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
            snap2, rep2, _, deg2, _, _ = run_preflight(
                manifest, roots, repo_path=repo_path, profile_label=profile_label, cli_versions=cli_versions
            )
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
        if manage_plan is not None and result is not None and result.exit_code == EXIT_OK:
            for step in manage_plan.manual_cli_steps:
                if step.status == "SKIPPED":
                    print(f"待手工安装 {step.component_id}：{redact_text(step.command)}")
            if manage_plan.skipped_hosts:
                print(f"跳过宿主（缺 CLI）：{', '.join(manage_plan.skipped_hosts)}")
            for note in manage_plan.post_install_notes:
                print(f"后续提醒：{redact_text(note)}")
    if result is not None:
        for line in result.manual_recovery_lines:
            print(line, file=sys.stderr)
    return result.exit_code if result is not None else plan.exit_code
