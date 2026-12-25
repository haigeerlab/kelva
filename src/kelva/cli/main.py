"""Thin L3 CLI entrypoint for Kelva M1 (`manifest` and `doctor`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from kelva import __version__
from kelva.adapters.fs_safe import resolve_roots
from kelva.adapters.host_probe import probe_hosts
from kelva.adapters.online_check import check_remote_versions
from kelva.adapters.runtime_probe import probe_python_version, probe_runtime_clis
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
    EffectiveHostState,
    HostDoctorSummary,
    HostId,
    KelvaError,
    KitManifest,
)
from kelva.core.redact import redact_text
from kelva.core.report import build_doctor_report, build_manifest_result, render_doctor_text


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


def _cmd_doctor(args: argparse.Namespace) -> int:
    try:
        manifest = _load_manifest(args.manifest)
        roots = resolve_roots(home_arg=args.home)
        plugin_tuple = _split_csv(args.plugins)
        profile_label = args.profile or ("custom" if plugin_tuple else "standard")
        if args.profile or plugin_tuple:
            resolve_selection(manifest, profile=args.profile, plugins=plugin_tuple)

        repo_path: Path | None = None
        if args.repo:
            repo_path = Path(args.repo).expanduser()
            if not repo_path.is_dir():
                raise KelvaError(
                    "FS_REPO_INVALID",
                    "Target repository path does not exist or is not a directory",
                    exit_code=EXIT_BLOCK_OR_PROTOCOL,
                )

        snapshot = probe_hosts(roots, repo_path=repo_path)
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

    findings: list[DiagnosticFinding] = []
    # P1: runtime dependencies
    cli_versions = probe_runtime_clis()
    findings.extend(evaluate_runtime_deps(probe_python_version(), cli_versions))

    # P2: host & delegate config schemas
    for host in HOST_IDS:
        findings.extend(snapshot.host_configs[host].findings)
    findings.extend(snapshot.delegate_config.findings)

    # P3: plugin hygiene
    p3_findings, retired_by_host = evaluate_plugin_hygiene(
        snapshot.host_configs,
        manifest.retired_blacklist,
        load_error_markers=snapshot.load_error_markers,
    )
    findings.extend(p3_findings)

    # P4: contract version compatibility
    comp_map = manifest.component_map()
    for obs in snapshot.observed_versions:
        spec = comp_map.get(obs.plugin_id)
        if spec is None:
            continue
        _, finding = check_component_contract(spec, obs.version, host=obs.host, location=obs.location)
        if finding is not None:
            findings.append(finding)

    # P5: skill collisions and surface estimate
    p5_findings, surface_summary = evaluate_skill_collisions_and_surface(
        snapshot.skills,
        rule_bytes_total=snapshot.rule_bytes_total,
    )
    findings.extend(p5_findings)

    # P6: rules and managed block integrity
    findings.extend(evaluate_rules_and_blocks(snapshot.rule_files, kit_version=manifest.kit_version))

    # P7: permissions.deny whole-command checks
    findings.extend(evaluate_command_denies(snapshot.host_configs))

    online_note: str | None = None
    if args.online:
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
        offline=not args.online,
        profile=profile_label,
        hosts=hosts_summary,
        findings=findings,
        surface_summary=surface_summary,
    )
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_BLOCK_OR_PROTOCOL
        return code
    return int(args.func(args))
