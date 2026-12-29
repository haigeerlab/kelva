"""Thin L3 CLI entrypoint for Kelva."""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path
from typing import Sequence

from kelva import __version__
from kelva.adapters.fs_safe import resolve_roots, safe_read_text
from kelva.adapters.host_probe import probe_hosts
from kelva.adapters.live_smoke import run_live_probes
from kelva.adapters.manifest_store import load_manifest as _load_manifest
from kelva.adapters.tx_store import execute_rollback, execute_tx_plan
from kelva.cli.common import (
    build_global_targets,
    build_repo_targets,
    emit_error,
    emit_json,
    print_plan,
    resolve_repo_path,
    run_preflight,
    split_csv,
)
from kelva.cli.manage import cmd_add, cmd_install, cmd_remove, cmd_status
from kelva.cli.setup_upgrade import register_setup_upgrade_subparsers
from kelva.core.conflicts import canonical_plugin_id
from kelva.core.manifest import render_managed_block, resolve_selection
from kelva.core.models import (
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_OK,
    HOST_IDS,
    EffectiveHostState,
    KelvaError,
    TxScope,
)
from kelva.core.redact import redact_text
from kelva.core.report import build_manifest_result, render_doctor_text
from kelva.core.smoke_normalize import SmokeTrace, normalize_trace_jsonl
from kelva.core.smoke_rules import PROBE_IDS, build_smoke_report
from kelva.core.tx_planner import plan_reconcile, plan_uninstall


def _cmd_manifest_validate(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
    except KelvaError as exc:
        if args.json:
            emit_json(
                build_manifest_result(
                    action="validate",
                    exit_code=exc.exit_code,
                    valid=False,
                    error_code=exc.code,
                    message=exc.message,
                )
            )
        else:
            print(f"[{exc.code}] {redact_text(exc.message)}", file=sys.stderr)
        return exc.exit_code

    if args.json:
        emit_json(
            build_manifest_result(
                action="validate",
                exit_code=EXIT_OK,
                valid=True,
                kit_version=manifest.kit_version,
            )
        )
    else:
        print(f"OK: kelva.json v{manifest.kit_version}（{len(manifest.components)} 个组件均已锁 40 位 commit）")
    return EXIT_OK


def _cmd_manifest_render(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
        plugin_tuple = split_csv(args.plugins)
        degraded_tuple = split_csv(args.degraded)
        fallback_tuple = split_csv(args.fallbacks)
        selection = resolve_selection(manifest, profile=args.profile, plugins=plugin_tuple)
        degraded_set = set(degraded_tuple)
        effective_ids = tuple(cid for cid in selection.ordered_ids if cid not in degraded_set)
        profile_label = args.profile or (f"custom:{','.join(effective_ids)}" if effective_ids else "custom:none")
        block = render_managed_block(
            manifest,
            EffectiveHostState(
                active_ids=selection.ordered_ids,
                degraded_ids=degraded_tuple,
                available_fallbacks=fallback_tuple,
            ),
            args.host,
            profile_label,
        )
    except KelvaError as exc:
        if args.json:
            emit_json(
                build_manifest_result(
                    action="render",
                    exit_code=exc.exit_code,
                    valid=False,
                    error_code=exc.code,
                    message=exc.message,
                    host=args.host,
                )
            )
        else:
            print(f"[{exc.code}] {redact_text(exc.message)}", file=sys.stderr)
        return exc.exit_code

    if args.json:
        emit_json(
            build_manifest_result(
                action="render",
                exit_code=EXIT_OK,
                valid=True,
                kit_version=manifest.kit_version,
                block=block,
                host=args.host,
            )
        )
    else:
        print(block.text)
    return EXIT_OK


def _cmd_doctor(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        plugin_tuple = split_csv(args.plugins)
        profile_label = args.profile or ("custom" if plugin_tuple else "standard")
        if args.profile or plugin_tuple:
            resolve_selection(manifest, profile=args.profile, plugins=plugin_tuple)
        repo_path = resolve_repo_path(args.repo)
        _, report, online_note, _, _, _ = run_preflight(
            manifest,
            roots,
            repo_path=repo_path,
            profile_label=profile_label,
            offline=not args.online,
        )
    except KelvaError as exc:
        safe_message = redact_text(exc.message)
        if args.json:
            emit_json(
                {
                    "schema": "kelva.doctor_report/v1",
                    "kelvaVersion": __version__,
                    "offline": not args.online,
                    "readOnlyVerified": True,
                    "severity": "RED_BLOCK",
                    "exitCode": exc.exit_code,
                    "errorCode": exc.code,
                    "message": safe_message,
                }
            )
        else:
            print(f"[{exc.code}] {safe_message}", file=sys.stderr)
        return exc.exit_code

    if args.json:
        payload = report.to_dict()
        if online_note is not None:
            payload["onlineCheck"] = online_note
        emit_json(payload)
    else:
        print(render_doctor_text(report))
        if online_note is not None:
            print(f"在线核查：{online_note}")
    return report.exit_code


def _cmd_reconcile(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        repo_path = resolve_repo_path(args.repo)
        scope = "repo" if repo_path is not None else "global"
        snapshot, report, _, degraded_by_host, _, _ = run_preflight(
            manifest, roots, repo_path=repo_path, profile_label="reconcile"
        )
        if scope == "repo" and repo_path is not None:
            comp_map = manifest.component_map()
            active_set = {
                canonical_plugin_id(pid)
                for cfg in snapshot.host_configs.values()
                for pid, entry in cfg.plugins.items()
                if entry.enabled is True and canonical_plugin_id(pid) in comp_map
            }
            targets = build_repo_targets(repo_path, snapshot, tuple(sorted(active_set)), degraded_by_host)
            profile_label = f"reconcile:{','.join(sorted(active_set))}" if active_set else "reconcile:none"
        else:
            targets = build_global_targets(roots, snapshot, manifest, None, degraded_by_host)
            profile_label = "reconcile"
        plan = plan_reconcile(
            manifest, report, targets=targets, profile_label=profile_label, scope=scope, adopt=args.adopt
        )
        if args.dry_run or not plan.proceed or not args.yes:
            print_plan(plan, as_json=args.json)
            return plan.exit_code if (args.dry_run or not plan.proceed) else EXIT_OK
        result = execute_tx_plan(roots, plan, repo_path=repo_path)
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json)

    if args.json:
        emit_json(result.to_dict())
    else:
        print(result.message)
    for line in result.manual_recovery_lines:
        print(line, file=sys.stderr)
    return result.exit_code


def _cmd_uninstall(args: argparse.Namespace) -> int:
    try:
        roots = resolve_roots(home_arg=args.home)
        repo_path = resolve_repo_path(args.repo)
        scope = "repo" if repo_path is not None else "global"
        snapshot = probe_hosts(roots, repo_path=repo_path)
        still_enabled = sorted(
            {
                canonical_plugin_id(pid)
                for cfg in snapshot.host_configs.values()
                for pid, entry in cfg.plugins.items()
                if entry.enabled is True
            }
        )
        raw_targets: list[tuple[str, bool, str]] = []
        if scope == "repo" and repo_path is not None:
            repo_root = repo_path.resolve(strict=False)
            for rel_name in ("AGENTS.md", "CLAUDE.md"):
                cand = repo_root / rel_name
                if cand.exists() and not cand.is_symlink():
                    raw_targets.append((rel_name, True, safe_read_text(repo_root, cand) or ""))
        else:
            try:
                codex_rel = roots.codex_home.relative_to(roots.home).as_posix()
            except ValueError:
                codex_rel = ".codex"
            codex_root = roots.codex_home if not roots.isolated else roots.home
            for root, rel_name, abs_path in (
                (roots.home, ".gemini/GEMINI.md", roots.home / ".gemini/GEMINI.md"),
                (roots.home, ".claude/CLAUDE.md", roots.home / ".claude/CLAUDE.md"),
                (codex_root, f"{codex_rel}/AGENTS.md", roots.codex_home / "AGENTS.md"),
            ):
                if abs_path.exists() and not abs_path.is_symlink():
                    raw_targets.append((rel_name, True, safe_read_text(root, abs_path) or ""))
        plan = plan_uninstall(tuple(raw_targets), scope=scope, still_enabled_plugins=tuple(still_enabled))
        if args.dry_run or not plan.proceed or not args.yes:
            print_plan(plan, as_json=args.json)
            return plan.exit_code if (args.dry_run or not plan.proceed) else EXIT_OK
        result = execute_tx_plan(roots, plan, repo_path=repo_path)
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json)

    if args.json:
        emit_json(result.to_dict())
    else:
        print(result.message)
    for line in result.manual_recovery_lines:
        print(line, file=sys.stderr)
    return result.exit_code


def _cmd_rollback(args: argparse.Namespace) -> int:
    try:
        roots = resolve_roots(home_arg=args.home)
        repo_path = resolve_repo_path(args.repo)
        result = execute_rollback(roots, args.tx_id, repo_path=repo_path)
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json)

    if args.json:
        emit_json(result.to_dict())
    else:
        print(result.message)
    for line in result.manual_recovery_lines:
        print(line, file=sys.stderr)
    return result.exit_code


def _cmd_smoke(args: argparse.Namespace) -> int:
    try:
        roots = resolve_roots(home_arg=args.home)
        repo_path = resolve_repo_path(args.repo)
        scope: TxScope = "repo" if repo_path is not None else "global"
        snapshot = probe_hosts(roots, repo_path=repo_path)
        installed = {
            canonical_plugin_id(pid)
            for pid, entry in snapshot.host_configs[args.host].plugins.items()
            if entry.enabled is True
        }
        if args.plugins:
            installed.update(split_csv(args.plugins))

        traces: dict[str, SmokeTrace | None] = {}
        live_blocked = False
        mode = "live" if args.run_live else "offline"
        if args.run_live:
            live_blocked, traces, _ = run_live_probes(args.host, roots=roots, repo_path=repo_path)
        else:
            if not args.traces:
                raise KelvaError(
                    "SMK_TRACE_MISSING",
                    "Offline smoke mode requires --traces <dir> (or explicit --run-live)",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )
            traces_dir = Path(args.traces).expanduser()
            try:
                traces_root = traces_dir.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise KelvaError(
                    "SMK_TRACE_MISSING",
                    "Traces directory does not exist or cannot be resolved",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                    details={"reason": str(exc)},
                ) from exc
            if not traces_root.is_dir():
                raise KelvaError(
                    "SMK_TRACE_MISSING",
                    "Traces directory does not exist or is not a directory",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )
            for pid in PROBE_IDS:
                try:
                    raw_trace = safe_read_text(traces_root, traces_root / f"{pid}.jsonl")
                except OSError as exc:
                    raise KelvaError(
                        "FS_READ_FAILED",
                        f"Failed to read trace file for probe {pid}",
                        exit_code=EXIT_BLOCK_OR_PROTOCOL,
                        details={"reason": str(exc)},
                    ) from exc
                traces[pid] = normalize_trace_jsonl(pid, raw_trace) if raw_trace is not None else None
    except KelvaError as exc:
        return emit_error(exc, as_json=args.json, schema="kelva.smoke_report/v1")

    report = build_smoke_report(
        mode=mode,
        host=args.host,
        traces=traces,
        installed_components=frozenset(installed),
        tx_id=args.tx_id,
        scope=scope,
        live_blocked=live_blocked,
    )
    if args.json:
        emit_json(report.to_dict())
    else:
        print(f"Kelva 装后验活（mode={report.mode} · host={report.host}）：{report.overall_status}（exitCode={report.exit_code}）")
        for p in report.probes:
            codes = ",".join(p.reason_codes) if p.reason_codes else "无"
            print(f"  - {p.probe_id}: {p.status} | reasons={codes}")

    if report.rollback_recommended and args.tx_id:
        if scope == "repo" and repo_path is not None:
            rb_cmd = f"kelva rollback --repo {shlex.quote(str(repo_path))} {shlex.quote(args.tx_id)}"
        else:
            rb_cmd = f"kelva rollback {shlex.quote(args.tx_id)}"
        print(f"建议立即回滚：{rb_cmd}", file=sys.stderr)
    return report.exit_code


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kelva",
        description="Kelva — three-host AI collaboration baseline & plugin manager.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_manifest = sub.add_parser("manifest", help="Validate or render declarative kit manifests.")
    manifest_sub = p_manifest.add_subparsers(dest="manifest_command", required=True)

    p_val = manifest_sub.add_parser("validate", help="Validate kelva.json schema and commit locks.")
    p_val.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_val.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_val.set_defaults(func=_cmd_manifest_validate)

    p_ren = manifest_sub.add_parser("render", help="Render an inline managed block for one host.")
    p_ren.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_ren.add_argument("--profile", default=None, help="Named profile (lite, standard, full).")
    p_ren.add_argument("--plugins", default=None, help="Comma-separated component IDs.")
    p_ren.add_argument("--degraded", default=None, help="Comma-separated degraded component IDs.")
    p_ren.add_argument("--fallbacks", default=None, help="Comma-separated available fallback skill/agent IDs.")
    p_ren.add_argument("--host", required=True, choices=HOST_IDS, help="Target host ID.")
    p_ren.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ren.set_defaults(func=_cmd_manifest_render)

    p_status = sub.add_parser("status", aliases=["list"], help="Show read-only overview of all components across hosts.")
    p_status.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_status.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_status.add_argument("--json", action="store_true", help="Emit kelva.status_report/v1 JSON.")
    p_status.set_defaults(func=cmd_status)

    p_add = sub.add_parser("add", help="Install selected plugin components via official host CLIs and reconcile rules.")
    p_add.add_argument("ids", nargs="+", help="Component IDs to add.")
    p_add.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_add.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_add.add_argument("--hosts", default="auto", help="Target hosts ('auto' or CSV of agy,claude,codex).")
    p_add.add_argument("--source-root", default=None, help="Offline local git source root directory.")
    p_add.add_argument("--no-reconcile", action="store_true", help="Skip managed block reconcile after plugin install.")
    p_add.add_argument("--dry-run", action="store_true", help="Preview commands without writing.")
    p_add.add_argument("--yes", action="store_true", help="Confirm execution.")
    p_add.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_add.set_defaults(func=cmd_add)

    p_rm = sub.add_parser("remove", help="Uninstall selected plugin components via official host CLIs and reconcile rules.")
    p_rm.add_argument("ids", nargs="+", help="Component IDs to remove.")
    p_rm.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_rm.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_rm.add_argument("--hosts", default="auto", help="Target hosts ('auto' or CSV of agy,claude,codex).")
    p_rm.add_argument("--dry-run", action="store_true", help="Preview commands without writing.")
    p_rm.add_argument("--yes", action="store_true", help="Confirm execution.")
    p_rm.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_rm.set_defaults(func=cmd_remove)

    p_doc = sub.add_parser("doctor", help="Run read-only offline preflight checks (P1-P7).")
    p_doc.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_doc.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_doc.add_argument("--repo", default=None, help="Optional target repository directory.")
    p_doc.add_argument("--profile", default=None, help="Target profile (lite, standard, full).")
    p_doc.add_argument("--plugins", default=None, help="Comma-separated component IDs.")
    p_doc.add_argument("--online", action="store_true", help="Explicitly run read-only remote version check.")
    p_doc.add_argument("--json", action="store_true", help="Emit kelva.doctor_report/v1 JSON.")
    p_doc.set_defaults(func=_cmd_doctor)

    p_inst = sub.add_parser("install", help="Install plugins/managed blocks with preflight gating and tx snapshots.")
    p_inst.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_inst.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_inst.add_argument("--repo", default=None, help="Optional target repository directory.")
    p_inst.add_argument("--profile", default=None, help="Target profile (lite, standard, full).")
    p_inst.add_argument("--plugins", default=None, help="Comma-separated component IDs.")
    p_inst.add_argument("--hosts", default="auto", help="Target hosts ('auto' or CSV of agy,claude,codex).")
    p_inst.add_argument("--source-root", default=None, help="Offline local git source root directory.")
    p_inst.add_argument("--rules-only", action="store_true", help="Only update managed blocks (skip host CLI installs).")
    p_inst.add_argument("--strategy", default=None, choices=("A", "B", "C", "D"), help="Conflict resolution strategy.")
    p_inst.add_argument("--dry-run", action="store_true", help="Preview plan and unified diff without writing.")
    p_inst.add_argument("--yes", action="store_true", help="Confirm execution when plan is allowed to proceed.")
    p_inst.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_inst.set_defaults(func=cmd_install)

    p_rec = sub.add_parser("reconcile", help="Idempotently recompute and update managed blocks.")
    p_rec.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_rec.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_rec.add_argument("--repo", default=None, help="Optional target repository directory (repo-scoped).")
    p_rec.add_argument("--adopt", action="store_true", help="Append managed block if absent.")
    p_rec.add_argument("--dry-run", action="store_true", help="Preview unified diff without writing.")
    p_rec.add_argument("--yes", action="store_true", help="Confirm execution.")
    p_rec.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_rec.set_defaults(func=_cmd_reconcile)

    p_un = sub.add_parser("uninstall", help="Safely remove clean managed blocks.")
    p_un.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_un.add_argument("--repo", default=None, help="Optional target repository directory (repo-scoped).")
    p_un.add_argument("--dry-run", action="store_true", help="Preview unified diff without writing.")
    p_un.add_argument("--yes", action="store_true", help="Confirm execution.")
    p_un.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_un.set_defaults(func=_cmd_uninstall)

    p_rb = sub.add_parser("rollback", help="Roll back a transaction snapshot byte-for-byte.")
    p_rb.add_argument("tx_id", nargs="?", default="latest", help="Transaction ID or 'latest'.")
    p_rb.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_rb.add_argument("--repo", default=None, help="Optional target repository directory (repo-scoped).")
    p_rb.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_rb.set_defaults(func=_cmd_rollback)

    p_smk = sub.add_parser("smoke", help="Run 5-probe post-install smoke evaluation (offline or --run-live).")
    p_smk.add_argument("--traces", default=None, help="Directory containing 0A.jsonl..5E.jsonl.")
    p_smk.add_argument("--run-live", action="store_true", help="Explicitly execute live read-only host probes.")
    p_smk.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_smk.add_argument("--host", default="agy", choices=HOST_IDS, help="Target host ID.")
    p_smk.add_argument("--plugins", default=None, help="Override comma-separated installed component IDs.")
    p_smk.add_argument("--tx-id", default=None, help="Bind rollback recommendation to a concrete transaction ID.")
    p_smk.add_argument("--repo", default=None, help="Optional target repository directory (repo-scoped).")
    p_smk.add_argument("--json", action="store_true", help="Emit kelva.smoke_report/v1 JSON.")
    p_smk.set_defaults(func=_cmd_smoke)
    register_setup_upgrade_subparsers(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_BLOCK_OR_PROTOCOL
    return int(args.func(args))
