"""L3 CLI handlers for `kelva setup` (interactive wizard) and `kelva upgrade` (SHA sync)."""

from __future__ import annotations

import argparse
from typing import TextIO

from kelva import __version__
from kelva.adapters.fs_safe import resolve_roots
from kelva.adapters.host_cli import detect_available_host_clis
from kelva.adapters.manifest_store import load_manifest
from kelva.adapters.ownership_store import load_ownership_ledger
from kelva.adapters.tty_ui import run_setup_interactive
from kelva.adapters.tx_store import execute_tx_plan
from kelva.cli.common import (
    build_global_targets,
    emit_error,
    emit_json,
    resolve_source_root,
    run_preflight,
)
from kelva.cli.plugin_exec import emit_manage_result, execute_plugin_ops
from kelva.core.manage_models import HostPluginOp, OwnershipRecord
from kelva.core.manager import build_status_report, parse_target_hosts
from kelva.core.manager_render import render_upgrade_plan_text
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
    KelvaError,
)
from kelva.core.setup_state import compute_setup_diff, init_setup_state
from kelva.core.tx_planner import plan_reconcile
from kelva.core.upgrade import plan_plugin_upgrade

_UPGRADE_REPLACE_REASONS: frozenset[str] = frozenset({"upgrade_sha", "adopt_upgrade"})


def _op_signature(ops: tuple[HostPluginOp, ...]) -> tuple[tuple[str, str, str, str], ...]:
    return tuple((op.host, op.component_id, op.action, op.commit) for op in ops)


def _ledger_signature(
    records: list[OwnershipRecord],
    ops: tuple[HostPluginOp, ...],
) -> tuple[tuple[str, str, str, bool, str | None, str | None, str, str], ...]:
    touched = {(op.host, op.component_id) for op in ops}
    matched = [
        (r.host, r.kind, r.name, r.created_by_kelva, r.commit, r.source_slot, r.status, r.detail)
        for r in records
        if (r.host, r.component_id) in touched
    ]
    return tuple(sorted(matched))


def _observed_host_signature(
    snapshot: object,
    ops: tuple[HostPluginOp, ...],
) -> tuple[
    tuple[tuple[str, str, str | None, str], ...],
    tuple[tuple[str, str, bool | None, str | None, str | None, bool, str], ...],
]:
    from kelva.adapters.host_probe import HostProbeSnapshot

    if not isinstance(snapshot, HostProbeSnapshot):
        return (), ()
    touched = {(op.host, op.component_id) for op in ops}
    obs_rows: list[tuple[str, str, str | None, str]] = []
    for obs in snapshot.observed_versions:
        if (obs.host, obs.plugin_id) in touched:
            obs_rows.append((obs.host, obs.plugin_id, obs.version, obs.location))
    cfg_rows: list[tuple[str, str, bool | None, str | None, str | None, bool, str]] = []
    for host, cfg in snapshot.host_configs.items():
        for pid, entry in cfg.plugins.items():
            if any(h == host and (pid == cid or pid.startswith(f"{cid}@")) for h, cid in touched):
                cfg_rows.append((host, pid, entry.enabled, entry.version, entry.source, entry.load_error, cfg.schema_status))
    return tuple(sorted(obs_rows)), tuple(sorted(cfg_rows))


def cmd_setup(
    args: argparse.Namespace,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Run interactive checkbox setup wizard with plain numbered fallback and TOCTOU re-check."""
    try:
        manifest = load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        source_root = resolve_source_root(args.source_root)
        available = detect_available_host_clis()
        target_hosts, skipped_hosts = parse_target_hosts(args.hosts, available)
        initial_ledger = load_ownership_ledger(roots)
        snapshot, report, _, degraded_by_host, cli_versions, contract_ok_by_comp = run_preflight(
            manifest, roots, repo_path=None, profile_label="setup"
        )
        # Fail-closed before entering TUI if rules are tampered or RED_BLOCK.
        state = init_setup_state(
            manifest,
            snapshot.host_configs,
            available,
            cli_versions,
            target_hosts,
            skipped_hosts=skipped_hosts,
        )
        initial_diff = compute_setup_diff(manifest, state, report, snapshot.host_configs, cli_versions)
        if not initial_diff.proceed:
            if args.json:
                emit_json(initial_diff.to_dict())
            else:
                print(f"[{initial_diff.error_code}] {initial_diff.message}")
            return initial_diff.exit_code

        # Never emit TUI frames when --json is requested.
        if args.json and (args.dry_run or not args.yes):
            emit_json(initial_diff.to_dict())
            return initial_diff.exit_code
        if args.json and args.yes:
            raise KelvaError(
                "MF_SCHEMA_INVALID",
                "kelva setup --json only supports read-only preview; use add/remove/install --yes for scripted writes",
                exit_code=EXIT_BLOCK_OR_PROTOCOL,
            )

        observed_map: dict[str, str | None] = {}
        for obs in snapshot.observed_versions:
            if obs.version and obs.plugin_id not in observed_map:
                observed_map[obs.plugin_id] = obs.version
        status_report = build_status_report(
            manifest,
            kelva_version=__version__,
            host_configs=snapshot.host_configs,
            available_hosts=available,
            cli_versions=cli_versions,
            observed_versions=observed_map,
            degraded_by_host=degraded_by_host,
            contract_ok_by_comp=contract_ok_by_comp,
        )

        final_state, diff = run_setup_interactive(
            manifest,
            state,
            status_report,
            report,
            snapshot.host_configs,
            cli_versions,
            plain=args.plain,
            stdin=stdin,
            stdout=stdout,
        )
        if final_state.cancelled or not final_state.confirmed or args.dry_run:
            if final_state.notice:
                print(final_state.notice)
            elif args.dry_run:
                print("当前为 --dry-run 预览模式，零写入退出。")
            return EXIT_OK

        if not diff.has_changes:
            print(diff.message)
            for step in diff.manual_cli_steps:
                print(f"  - CLI {step.component_id} ({step.status}): {step.command}")
            return EXIT_OK

        # Re-verify preflight, ledger ownership, and plan inside the global lock to prevent TOCTOU drift.
        confirmed_ops = diff.remove_ops + diff.add_ops
        confirmed_ledger_sig = _ledger_signature(initial_ledger, confirmed_ops)
        confirmed_obs_sig = _observed_host_signature(snapshot, confirmed_ops)
        locked_cli_versions = cli_versions

        def _setup_lock_guard(latest_ledger: list[OwnershipRecord]) -> tuple[HostPluginOp, ...]:
            nonlocal locked_cli_versions
            snap_check, rep_check, _, _, cli_check, _ = run_preflight(
                manifest, roots, repo_path=None, profile_label="setup-recheck"
            )
            locked_cli_versions = cli_check
            if rep_check.exit_code == EXIT_ABORTED_OR_TAMPERED or rep_check.severity == "RED_BLOCK":
                code = "MF_BLOCK_TAMPERED" if rep_check.exit_code == EXIT_ABORTED_OR_TAMPERED else "TX_PREFLIGHT_BLOCKED"
                exit_c = rep_check.exit_code if rep_check.exit_code != EXIT_OK else EXIT_BLOCK_OR_PROTOCOL
                raise KelvaError(code, "确认期间检测到环境变化，已中止写入。", exit_code=exit_c)
            if _ledger_signature(latest_ledger, confirmed_ops) != confirmed_ledger_sig:
                raise KelvaError(
                    "TX_PREFLIGHT_BLOCKED",
                    "确认期间插件所有权台账已变化（可能被外部替换或撤销），已中止写入；请重新运行 kelva setup。",
                    exit_code=EXIT_ABORTED_OR_TAMPERED,
                )
            if _observed_host_signature(snap_check, confirmed_ops) != confirmed_obs_sig:
                raise KelvaError(
                    "TX_PREFLIGHT_BLOCKED",
                    "确认期间宿主插件版本或配置指纹已变化，已中止写入；请重新运行 kelva setup。",
                    exit_code=EXIT_ABORTED_OR_TAMPERED,
                )
            recomputed = compute_setup_diff(manifest, final_state, rep_check, snap_check.host_configs, cli_check)
            if not recomputed.proceed:
                raise KelvaError(
                    recomputed.error_code or "TX_PREFLIGHT_BLOCKED",
                    recomputed.message,
                    exit_code=recomputed.exit_code,
                )
            recomputed_ops = recomputed.remove_ops + recomputed.add_ops
            if _op_signature(recomputed_ops) != _op_signature(confirmed_ops):
                raise KelvaError(
                    "TX_PREFLIGHT_BLOCKED",
                    "确认期间宿主状态已变化，当前计划与确认内容不一致；请重新运行 kelva setup。",
                    exit_code=EXIT_ABORTED_OR_TAMPERED,
                )
            return recomputed_ops

        had_failure, records, op_results, recovery_lines = execute_plugin_ops(
            roots,
            manifest,
            confirmed_ops,
            source_root=source_root,
            locked_plan_guard=_setup_lock_guard,
        )
        tx_result_dict: dict[str, object] | None = None
        exit_code = EXIT_CONFLICT_OR_FAIL if had_failure else EXIT_OK
        error_code: str | None = "HOST_CLI_FAILED" if had_failure else None
        message = (
            "部分插件变更失败，已停在实况；请按恢复建议处理后重跑"
            if had_failure
            else f"已完成 {len(op_results)} 项插件变更"
        )
        # Reconcile even after partial failure if any remove succeeded, keeping managed blocks honest.
        any_removed_ok = any(op["action"] == "uninstall" and op["status"] == "PASS" for op in op_results)
        if not args.no_reconcile and (not had_failure or any_removed_ok):
            snap2, rep2, _, deg2, _, _ = run_preflight(
                manifest, roots, repo_path=None, profile_label="reconcile", cli_versions=locked_cli_versions
            )
            targets = build_global_targets(roots, snap2, manifest, None, deg2)
            adopt_block = bool(diff.add_ops) and not had_failure
            rec_plan = plan_reconcile(manifest, rep2, targets=targets, profile_label="reconcile", scope="global", adopt=adopt_block)
            if rec_plan.proceed:
                tx_res = execute_tx_plan(roots, rec_plan, repo_path=None)
                tx_result_dict = tx_res.to_dict()
                recovery_lines.extend(tx_res.manual_recovery_lines)
                if tx_res.exit_code != EXIT_OK and not had_failure:
                    exit_code, error_code, message = tx_res.exit_code, tx_res.error_code, tx_res.message
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json, schema="kelva.setup_plan/v1")

    return emit_manage_result(
        action="setup",
        exit_code=exit_code,
        error_code=error_code,
        message=message,
        op_results=op_results,
        records=records,
        manual_steps=[s.to_dict() for s in diff.manual_cli_steps],
        skipped_hosts=diff.skipped_hosts,
        post_install_notes=diff.post_install_notes,
        tx_result=tx_result_dict,
        recovery_lines=recovery_lines,
        as_json=False,
    )


def cmd_upgrade(args: argparse.Namespace) -> int:
    """Compare active ownership.json commit SHAs against manifest and upgrade managed plugins."""
    try:
        manifest = load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        source_root = resolve_source_root(args.source_root)
        ids_filter = tuple(dict.fromkeys(args.ids))
        ownership_records = load_ownership_ledger(roots)
        snapshot, report, _, _, cli_versions, _ = run_preflight(
            manifest, roots, repo_path=None, profile_label="upgrade"
        )
        target_hosts, skipped_hosts = parse_target_hosts(args.hosts, detect_available_host_clis())
        upgrade_plan = plan_plugin_upgrade(
            manifest,
            report,
            target_hosts=target_hosts,
            skipped_hosts=skipped_hosts,
            host_configs=snapshot.host_configs,
            ownership_records=ownership_records,
            cli_versions=cli_versions,
            adopt=args.adopt,
            ids_filter=ids_filter,
        )
        if args.dry_run or not upgrade_plan.proceed or not args.yes:
            if args.json:
                emit_json(upgrade_plan.to_dict())
            else:
                print(render_upgrade_plan_text(upgrade_plan))
                if upgrade_plan.proceed and not args.yes and not args.dry_run:
                    print("未传入 --yes 确认写入，已按预览模式零写入退出。")
            return upgrade_plan.exit_code

        locked_plan = upgrade_plan
        locked_cli_versions = cli_versions

        def _upgrade_lock_guard(latest_ledger: list[OwnershipRecord]) -> tuple[HostPluginOp, ...]:
            nonlocal locked_plan, locked_cli_versions
            snap_l, rep_l, _, _, cli_l, _ = run_preflight(manifest, roots, repo_path=None, profile_label="upgrade-recheck")
            locked_cli_versions = cli_l
            recomputed = plan_plugin_upgrade(
                manifest,
                rep_l,
                target_hosts=target_hosts,
                skipped_hosts=skipped_hosts,
                host_configs=snap_l.host_configs,
                ownership_records=latest_ledger,
                cli_versions=cli_l,
                adopt=args.adopt,
                ids_filter=ids_filter,
            )
            if not recomputed.proceed:
                raise KelvaError(
                    recomputed.error_code or "TX_PREFLIGHT_BLOCKED",
                    recomputed.message,
                    exit_code=recomputed.exit_code,
                )
            locked_plan = recomputed
            return recomputed.plugin_ops

        had_failure, records, op_results, recovery_lines = execute_plugin_ops(
            roots,
            manifest,
            upgrade_plan.plugin_ops,
            source_root=source_root,
            replace_existing_reasons=_UPGRADE_REPLACE_REASONS,
            fail_on_missing_slot=True,
            locked_plan_guard=_upgrade_lock_guard,
        )
        upgrade_plan = locked_plan
        manual_migrations = [
            item.to_dict() for item in upgrade_plan.items if item.status == "manual_migration_required"
        ]
        migration_notes = [
            f"需手工迁移 [{item.host}] {item.component_id}：{item.manual_command}"
            for item in upgrade_plan.items
            if item.status == "manual_migration_required" and item.manual_command
        ]
        n_ok = sum(1 for item in op_results if item["status"] == "PASS")
        n_fail = sum(1 for item in op_results if item["status"] == "FAIL")
        n_skip = sum(1 for item in op_results if item["status"] == "SKIPPED")
        tx_result_dict: dict[str, object] | None = None
        exit_code = EXIT_CONFLICT_OR_FAIL if had_failure else EXIT_OK
        error_code: str | None = "HOST_CLI_FAILED" if had_failure else None
        message = (
            f"部分插件升级失败（成功 {n_ok} · 失败 {n_fail} · 跳过 {n_skip} · 手工迁移 {len(manual_migrations)}），已停在实况"
            if had_failure
            else f"已完成锁 SHA 升级（成功 {n_ok} · 跳过 {n_skip} · 手工迁移 {len(manual_migrations)}）"
        )
        if not had_failure and not args.no_reconcile:
            snap2, rep2, _, deg2, _, _ = run_preflight(
                manifest, roots, repo_path=None, profile_label="reconcile", cli_versions=locked_cli_versions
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
        return emit_error(exc, as_json=args.json, schema="kelva.upgrade_plan/v1")

    return emit_manage_result(
        action="upgrade",
        exit_code=exit_code,
        error_code=error_code,
        message=message,
        op_results=op_results,
        records=records,
        manual_steps=[s.to_dict() for s in upgrade_plan.manual_cli_steps],
        skipped_hosts=upgrade_plan.skipped_hosts,
        post_install_notes=(),
        tx_result=tx_result_dict,
        recovery_lines=recovery_lines,
        as_json=args.json,
        extra_fields={"manualMigrations": manual_migrations},
        extra_notes=migration_notes,
    )


def register_setup_upgrade_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach `setup` and `upgrade` subcommands to the root parser."""
    p_setup = sub.add_parser("setup", help="Interactive checkbox wizard to select components across hosts.")
    p_setup.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_setup.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_setup.add_argument("--hosts", default="auto", help="Target hosts ('auto' or CSV of agy,claude,codex).")
    p_setup.add_argument("--source-root", default=None, help="Offline local git source root directory.")
    p_setup.add_argument("--no-reconcile", action="store_true", help="Skip managed block reconcile after applying.")
    p_setup.add_argument("--plain", action="store_true", help="Force plain numbered menu instead of raw ANSI TTY.")
    p_setup.add_argument("--dry-run", action="store_true", help="Preview without applying changes.")
    p_setup.add_argument("--yes", action="store_true", help="Reserved flag (setup always requires confirmation).")
    p_setup.add_argument("--json", action="store_true", help="Emit kelva.setup_plan/v1 JSON (read-only preview).")
    p_setup.set_defaults(func=cmd_setup)

    p_up = sub.add_parser("upgrade", help="Upgrade managed plugins to manifest-locked 40-char commit SHAs.")
    p_up.add_argument("ids", nargs="*", help="Optional component IDs to check/upgrade.")
    p_up.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_up.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_up.add_argument("--hosts", default="auto", help="Target hosts ('auto' or CSV of agy,claude,codex).")
    p_up.add_argument("--source-root", default=None, help="Offline local git source root directory.")
    p_up.add_argument("--adopt", action="store_true", help="Explicitly adopt unmanaged installs (safe hosts/marketplaces).")
    p_up.add_argument("--no-reconcile", action="store_true", help="Skip managed block reconcile after upgrading.")
    p_up.add_argument("--dry-run", action="store_true", help="Preview SHA upgrade plan without writing.")
    p_up.add_argument("--yes", action="store_true", help="Confirm execution.")
    p_up.add_argument("--json", action="store_true", help="Emit kelva.upgrade_plan/v1 JSON.")
    p_up.set_defaults(func=cmd_upgrade)
