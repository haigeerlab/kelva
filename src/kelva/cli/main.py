"""Thin L3 CLI entrypoint for Kelva M1 (`manifest` and `doctor`)."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Sequence

from kelva import __version__
from kelva.adapters.fs_safe import IsolatedRoots, resolve_roots, safe_read_text
from kelva.adapters.host_probe import HostProbeSnapshot, probe_hosts
from kelva.adapters.live_smoke import run_live_probes
from kelva.adapters.online_check import check_remote_versions
from kelva.adapters.runtime_probe import probe_python_version, probe_runtime_clis
from kelva.adapters.tx_store import execute_rollback, execute_tx_plan
from kelva.core.conflicts import (
    canonical_plugin_id,
    evaluate_command_denies,
    evaluate_plugin_hygiene,
    evaluate_rules_and_blocks,
    evaluate_runtime_deps,
    evaluate_skill_collisions_and_surface,
)
from kelva.core.contracts import check_component_contract
from kelva.core.manifest import parse_manifest, render_managed_block, resolve_selection
from kelva.core.models import (
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_OK,
    HOST_IDS,
    DiagnosticFinding,
    DoctorReport,
    EffectiveHostState,
    HostDoctorSummary,
    HostId,
    KelvaError,
    KitManifest,
    TxScope,
)
from kelva.core.redact import redact_text
from kelva.core.report import build_doctor_report, build_manifest_result, render_doctor_text
from kelva.core.smoke_normalize import SmokeTrace, normalize_trace_jsonl
from kelva.core.smoke_rules import PROBE_IDS, build_smoke_report
from kelva.core.tx_planner import plan_install, plan_reconcile, plan_uninstall


def _default_manifest_path() -> Path:
    return Path(__file__).resolve().parent.parent.parent.parent / "manifests" / "kelva.json"


def _load_manifest(manifest_arg: str | None) -> KitManifest:
    path = Path(manifest_arg).expanduser() if manifest_arg else _default_manifest_path()
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise KelvaError(
            "MF_SCHEMA_INVALID",
            f"Unable to read manifest file: {exc.strerror or type(exc).__name__}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc
    try:
        raw_doc = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise KelvaError(
            "MF_SCHEMA_INVALID",
            f"Manifest is not valid JSON: {exc}",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        ) from exc
    return parse_manifest(raw_doc)


def _split_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _emit_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _cmd_manifest_validate(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
    except KelvaError as exc:
        if args.json:
            _emit_json(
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
        _emit_json(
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
        plugin_tuple = _split_csv(args.plugins)
        degraded_tuple = _split_csv(args.degraded)
        fallback_tuple = _split_csv(args.fallbacks)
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
            _emit_json(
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
        _emit_json(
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


def _run_preflight(
    manifest: KitManifest,
    roots: IsolatedRoots,
    *,
    repo_path: Path | None,
    profile_label: str,
    offline: bool = True,
) -> tuple[HostProbeSnapshot, DoctorReport, str | None, dict[HostId, set[str]]]:
    """Run P1-P7 read-only preflight and return snapshot, report, online note, and degraded IDs per host."""
    snapshot = probe_hosts(roots, repo_path=repo_path)
    findings: list[DiagnosticFinding] = []
    cli_versions = probe_runtime_clis()
    findings.extend(evaluate_runtime_deps(probe_python_version(), cli_versions))

    for host in HOST_IDS:
        findings.extend(snapshot.host_configs[host].findings)
    findings.extend(snapshot.delegate_config.findings)

    p3_findings, retired_by_host = evaluate_plugin_hygiene(
        snapshot.host_configs, manifest.retired_blacklist, load_error_markers=snapshot.load_error_markers,
        cross_host_components={c.id: c.hosts for c in manifest.components if len(c.hosts) >= 2},
    )
    findings.extend(p3_findings)

    comp_map = manifest.component_map()
    degraded_by_host: dict[HostId, set[str]] = {h: set() for h in HOST_IDS}
    for obs in snapshot.observed_versions:
        spec = comp_map.get(obs.plugin_id)
        if spec is None:
            continue
        ok, finding = check_component_contract(spec, obs.version, host=obs.host, location=obs.location)
        if not ok:
            degraded_by_host[obs.host].add(obs.plugin_id)
        if finding is not None:
            findings.append(finding)

    p5_findings, surface_summary = evaluate_skill_collisions_and_surface(
        snapshot.skills,
        rule_bytes_total=snapshot.rule_bytes_total,
    )
    findings.extend(p5_findings)
    findings.extend(evaluate_rules_and_blocks(snapshot.rule_files, kit_version=manifest.kit_version))
    findings.extend(evaluate_command_denies(snapshot.host_configs))

    online_note: str | None = None
    if not offline:
        online_res = check_remote_versions(manifest)
        online_note = f"{online_res.status}:{online_res.detail}"

    hosts_summary: dict[HostId, HostDoctorSummary] = {}
    for host in HOST_IDS:
        cfg = snapshot.host_configs[host]
        enabled = tuple(
            sorted(
                canonical_plugin_id(pid)
                for pid, entry in cfg.plugins.items()
                if entry.enabled is True
            )
        )
        hosts_summary[host] = HostDoctorSummary(
            schema_status=cfg.schema_status,
            enabled_plugins=enabled,
            retired_found=retired_by_host.get(host, ()),
        )

    report = build_doctor_report(
        kelva_version=__version__,
        offline=offline,
        profile=profile_label,
        hosts=hosts_summary,
        findings=findings,
        surface_summary=surface_summary,
    )
    return snapshot, report, online_note, degraded_by_host


def _resolve_repo_path(repo_arg: str | None) -> Path | None:
    if not repo_arg:
        return None
    repo_path = Path(repo_arg).expanduser()
    if not repo_path.is_dir():
        raise KelvaError(
            "FS_REPO_INVALID",
            "Target repository path does not exist or is not a directory",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return repo_path


def _emit_error(exc: KelvaError, *, as_json: bool, schema: str = "kelva.tx_result/v1") -> int:
    safe_message = redact_text(exc.message)
    if as_json:
        _emit_json(
            {
                "schema": schema,
                "exitCode": exc.exit_code,
                "errorCode": exc.code,
                "message": safe_message,
            }
        )
    else:
        print(f"[{exc.code}] {safe_message}", file=sys.stderr)
    return exc.exit_code


def _build_global_targets(
    roots: IsolatedRoots,
    snapshot: HostProbeSnapshot,
    manifest: KitManifest,
    requested_ids: tuple[str, ...] | None,
    degraded_by_host: dict[HostId, set[str]],
) -> tuple[tuple[HostId, str, bool, str, EffectiveHostState], ...]:
    codex_rel = ".codex"
    try:
        codex_rel = roots.codex_home.relative_to(roots.home).as_posix()
    except ValueError:
        codex_rel = ".codex"
    layout: tuple[tuple[HostId, Path, str, Path], ...] = (
        ("agy", roots.home, ".gemini/GEMINI.md", roots.home / ".gemini/GEMINI.md"),
        ("claude", roots.home, ".claude/CLAUDE.md", roots.home / ".claude/CLAUDE.md"),
        (
            "codex",
            roots.codex_home if not roots.isolated else roots.home,
            f"{codex_rel}/AGENTS.md",
            roots.codex_home / "AGENTS.md",
        ),
    )
    comp_map = manifest.component_map()
    targets: list[tuple[HostId, str, bool, str, EffectiveHostState]] = []
    for host, root, rel_path, abs_path in layout:
        existing = safe_read_text(root, abs_path) if not abs_path.is_symlink() else ""
        existed = abs_path.exists() or abs_path.is_symlink()
        before = existing if (existing is not None and not abs_path.is_symlink()) else ""
        available_fallbacks = tuple(sorted({sk.skill_name for sk in snapshot.skills if sk.host == host}))
        if requested_ids is not None:
            active_ids = requested_ids
        else:
            cfg = snapshot.host_configs[host]
            detected = [
                canonical_plugin_id(pid)
                for pid, entry in cfg.plugins.items()
                if entry.enabled is True and canonical_plugin_id(pid) in comp_map
            ]
            active_ids = tuple(sorted(set(detected)))
        degraded = tuple(sorted(degraded_by_host.get(host, set())))
        eff = EffectiveHostState(
            active_ids=active_ids,
            degraded_ids=degraded,
            available_fallbacks=available_fallbacks,
        )
        targets.append((host, rel_path, existed, before, eff))
    return tuple(targets)


def _build_repo_targets(
    repo_path: Path,
    snapshot: HostProbeSnapshot,
    requested_ids: tuple[str, ...],
    degraded_by_host: dict[HostId, set[str]],
) -> tuple[tuple[HostId, str, bool, str, EffectiveHostState], ...]:
    repo_root = repo_path.resolve(strict=False)
    available_fallbacks = tuple(sorted({sk.skill_name for sk in snapshot.skills}))
    degraded_all: set[str] = set()
    for dset in degraded_by_host.values():
        degraded_all |= dset
    eff = EffectiveHostState(
        active_ids=requested_ids,
        degraded_ids=tuple(sorted(degraded_all)),
        available_fallbacks=available_fallbacks,
    )
    targets: list[tuple[HostId, str, bool, str, EffectiveHostState]] = []
    for rel_name in ("AGENTS.md", "CLAUDE.md"):
        cand = repo_root / rel_name
        if rel_name == "CLAUDE.md" and not (cand.exists() or cand.is_symlink()):
            continue
        existed = cand.exists() or cand.is_symlink()
        existing = safe_read_text(repo_root, cand) if not cand.is_symlink() else ""
        before = existing if (existing is not None and not cand.is_symlink()) else ""
        targets.append(("agy", rel_name, existed, before, eff))
    return tuple(targets)


def _print_plan(plan_obj: object, *, as_json: bool) -> None:
    if as_json:
        from kelva.core.models import TxPlan

        assert isinstance(plan_obj, TxPlan)
        _emit_json(plan_obj.to_dict())
        return
    from kelva.core.models import TxPlan

    assert isinstance(plan_obj, TxPlan)
    print(f"[{plan_obj.action}] scope={plan_obj.scope} strategy={plan_obj.strategy} exit={plan_obj.exit_code}")
    print(plan_obj.message)
    for fp in plan_obj.file_changes:
        if fp.diff:
            print(fp.diff, end="" if fp.diff.endswith("\n") else "\n")


def _cmd_doctor(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        plugin_tuple = _split_csv(args.plugins)
        profile_label = args.profile or ("custom" if plugin_tuple else "standard")
        if args.profile or plugin_tuple:
            resolve_selection(manifest, profile=args.profile, plugins=plugin_tuple)
        repo_path = _resolve_repo_path(args.repo)
        _, report, online_note, _ = _run_preflight(
            manifest,
            roots,
            repo_path=repo_path,
            profile_label=profile_label,
            offline=not args.online,
        )
    except KelvaError as exc:
        safe_message = redact_text(exc.message)
        if args.json:
            _emit_json(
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
        _emit_json(payload)
    else:
        print(render_doctor_text(report))
        if online_note is not None:
            print(f"在线核查：{online_note}")
    return report.exit_code


def _cmd_install(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        plugin_tuple = _split_csv(args.plugins)
        if args.profile or plugin_tuple:
            selection = resolve_selection(manifest, profile=args.profile, plugins=plugin_tuple)
        else:
            selection = resolve_selection(manifest, profile="standard")
        profile_label = args.profile or f"custom:{','.join(selection.ordered_ids)}"
        repo_path = _resolve_repo_path(args.repo)
        snapshot, report, _, degraded_by_host = _run_preflight(
            manifest, roots, repo_path=repo_path, profile_label=profile_label
        )
        global_targets = _build_global_targets(roots, snapshot, manifest, selection.ordered_ids, degraded_by_host)
        repo_targets = (
            _build_repo_targets(repo_path, snapshot, selection.ordered_ids, degraded_by_host)
            if repo_path is not None
            else ()
        )
        plan = plan_install(
            manifest,
            report,
            global_targets=global_targets,
            repo_targets=repo_targets,
            profile_label=profile_label,
            strategy=args.strategy,
        )
        if args.dry_run or not plan.proceed:
            _print_plan(plan, as_json=args.json)
            return plan.exit_code
        if not args.yes:
            if not args.json:
                _print_plan(plan, as_json=False)
                print("未传入 --yes 确认写入，已按预览模式零写入退出。")
            else:
                _print_plan(plan, as_json=True)
            return EXIT_OK

        result = execute_tx_plan(roots, plan, repo_path=repo_path)
    except KelvaError as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _emit_json(result.to_dict())
    else:
        print(result.message)
    for line in result.manual_recovery_lines:
        print(line, file=sys.stderr)
    return result.exit_code


def _cmd_reconcile(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        repo_path = _resolve_repo_path(args.repo)
        scope = "repo" if repo_path is not None else "global"
        snapshot, report, _, degraded_by_host = _run_preflight(
            manifest, roots, repo_path=repo_path, profile_label="reconcile"
        )
        if scope == "repo" and repo_path is not None:
            comp_map = manifest.component_map()
            active_set: set[str] = set()
            for cfg in snapshot.host_configs.values():
                for pid, entry in cfg.plugins.items():
                    cid = canonical_plugin_id(pid)
                    if entry.enabled is True and cid in comp_map:
                        active_set.add(cid)
            targets = _build_repo_targets(repo_path, snapshot, tuple(sorted(active_set)), degraded_by_host)
            profile_label = f"reconcile:{','.join(sorted(active_set))}" if active_set else "reconcile:none"
        else:
            targets = _build_global_targets(roots, snapshot, manifest, None, degraded_by_host)
            profile_label = "reconcile"
        plan = plan_reconcile(
            manifest,
            report,
            targets=targets,
            profile_label=profile_label,
            scope=scope,
            adopt=args.adopt,
        )
        if args.dry_run or not plan.proceed:
            _print_plan(plan, as_json=args.json)
            return plan.exit_code
        if not args.yes:
            _print_plan(plan, as_json=args.json)
            return EXIT_OK
        result = execute_tx_plan(roots, plan, repo_path=repo_path)
    except KelvaError as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _emit_json(result.to_dict())
    else:
        print(result.message)
    for line in result.manual_recovery_lines:
        print(line, file=sys.stderr)
    return result.exit_code


def _cmd_uninstall(args: argparse.Namespace) -> int:
    try:
        roots = resolve_roots(home_arg=args.home)
        repo_path = _resolve_repo_path(args.repo)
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
            codex_rel = ".codex"
            try:
                codex_rel = roots.codex_home.relative_to(roots.home).as_posix()
            except ValueError:
                codex_rel = ".codex"
            for root, rel_name, abs_path in (
                (roots.home, ".gemini/GEMINI.md", roots.home / ".gemini/GEMINI.md"),
                (roots.home, ".claude/CLAUDE.md", roots.home / ".claude/CLAUDE.md"),
                (roots.codex_home if not roots.isolated else roots.home, f"{codex_rel}/AGENTS.md", roots.codex_home / "AGENTS.md"),
            ):
                if abs_path.exists() and not abs_path.is_symlink():
                    raw_targets.append((rel_name, True, safe_read_text(root, abs_path) or ""))
        plan = plan_uninstall(tuple(raw_targets), scope=scope, still_enabled_plugins=tuple(still_enabled))
        if args.dry_run or not plan.proceed:
            _print_plan(plan, as_json=args.json)
            return plan.exit_code
        if not args.yes:
            _print_plan(plan, as_json=args.json)
            return EXIT_OK
        result = execute_tx_plan(roots, plan, repo_path=repo_path)
    except KelvaError as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _emit_json(result.to_dict())
    else:
        print(result.message)
    for line in result.manual_recovery_lines:
        print(line, file=sys.stderr)
    return result.exit_code


def _cmd_rollback(args: argparse.Namespace) -> int:
    try:
        roots = resolve_roots(home_arg=args.home)
        repo_path = _resolve_repo_path(args.repo)
        result = execute_rollback(roots, args.tx_id, repo_path=repo_path)
    except KelvaError as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _emit_json(result.to_dict())
    else:
        print(result.message)
    for line in result.manual_recovery_lines:
        print(line, file=sys.stderr)
    return result.exit_code


def _cmd_smoke(args: argparse.Namespace) -> int:
    try:
        roots = resolve_roots(home_arg=args.home)
        repo_path = _resolve_repo_path(args.repo)
        scope: TxScope = "repo" if repo_path is not None else "global"
        snapshot = probe_hosts(roots, repo_path=repo_path)

        installed: set[str] = set()
        host_cfg = snapshot.host_configs[args.host]
        for pid, entry in host_cfg.plugins.items():
            if entry.enabled is True:
                installed.add(canonical_plugin_id(pid))
        if args.plugins:
            installed.update(_split_csv(args.plugins))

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
            if not traces_dir.is_dir():
                raise KelvaError(
                    "SMK_TRACE_MISSING",
                    "Traces directory does not exist or is not a directory",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )
            for pid in PROBE_IDS:
                cand = traces_dir / f"{pid}.jsonl"
                if cand.is_file():
                    traces[pid] = normalize_trace_jsonl(pid, cand.read_text(encoding="utf-8", errors="replace"))
                else:
                    traces[pid] = None
    except KelvaError as exc:
        return _emit_error(exc, as_json=args.json, schema="kelva.smoke_report/v1")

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
        _emit_json(report.to_dict())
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
        description="Kelva — three-host AI collaboration baseline toolkit (M1 read-only baseline).",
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

    p_doc = sub.add_parser("doctor", help="Run read-only offline preflight checks (P1-P7).")
    p_doc.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_doc.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_doc.add_argument("--repo", default=None, help="Optional target repository directory.")
    p_doc.add_argument("--profile", default=None, help="Target profile (lite, standard, full).")
    p_doc.add_argument("--plugins", default=None, help="Comma-separated component IDs.")
    p_doc.add_argument("--online", action="store_true", help="Explicitly run read-only remote version check.")
    p_doc.add_argument("--json", action="store_true", help="Emit kelva.doctor_report/v1 JSON.")
    p_doc.set_defaults(func=_cmd_doctor)

    p_inst = sub.add_parser("install", help="Install managed blocks with preflight gating and tx snapshots.")
    p_inst.add_argument("--manifest", default=None, help="Path to kelva.json manifest.")
    p_inst.add_argument("--home", default=None, help="Isolated user HOME directory.")
    p_inst.add_argument("--repo", default=None, help="Optional target repository directory.")
    p_inst.add_argument("--profile", default=None, help="Target profile (lite, standard, full).")
    p_inst.add_argument("--plugins", default=None, help="Comma-separated component IDs.")
    p_inst.add_argument("--strategy", default=None, choices=("A", "B", "C", "D"), help="Conflict resolution strategy.")
    p_inst.add_argument("--dry-run", action="store_true", help="Preview plan and unified diff without writing.")
    p_inst.add_argument("--yes", action="store_true", help="Confirm execution when plan is allowed to proceed.")
    p_inst.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_inst.set_defaults(func=_cmd_install)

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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_BLOCK_OR_PROTOCOL
        return code
    return int(args.func(args))
