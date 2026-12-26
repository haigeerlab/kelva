"""Shared L3 CLI helpers for preflight, target building, and output formatting."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from kelva import __version__
from kelva.adapters.fs_safe import IsolatedRoots, safe_read_text
from kelva.adapters.host_probe import HostProbeSnapshot, probe_hosts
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
from kelva.core.models import (
    EXIT_BLOCK_OR_PROTOCOL,
    HOST_IDS,
    DiagnosticFinding,
    DoctorReport,
    EffectiveHostState,
    HostDoctorSummary,
    HostId,
    KelvaError,
    KitManifest,
    TxPlan,
)
from kelva.core.redact import redact_text
from kelva.core.report import build_doctor_report


def split_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def emit_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def emit_error(exc: KelvaError, *, as_json: bool, schema: str = "kelva.tx_result/v1") -> int:
    safe_message = redact_text(exc.message)
    if as_json:
        emit_json(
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


def resolve_repo_path(repo_arg: str | None) -> Path | None:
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


def resolve_source_root(source_root_arg: str | None) -> Path | None:
    if not source_root_arg:
        return None
    sr = Path(source_root_arg).expanduser()
    if not sr.is_dir():
        raise KelvaError(
            "SRC_FETCH_FAILED",
            "Offline --source-root directory does not exist",
            exit_code=EXIT_BLOCK_OR_PROTOCOL,
        )
    return sr


def run_preflight(
    manifest: KitManifest,
    roots: IsolatedRoots,
    *,
    repo_path: Path | None,
    profile_label: str,
    offline: bool = True,
    cli_versions: dict[str, str | None] | None = None,
) -> tuple[HostProbeSnapshot, DoctorReport, str | None, dict[HostId, set[str]], dict[str, str | None], dict[str, bool]]:
    """Run P1-P7 read-only preflight and return diagnostics plus CLI/contract maps."""
    snapshot = probe_hosts(roots, repo_path=repo_path)
    findings: list[DiagnosticFinding] = []
    resolved_cli_versions = probe_runtime_clis() if cli_versions is None else dict(cli_versions)
    findings.extend(evaluate_runtime_deps(probe_python_version(), resolved_cli_versions))

    for host in HOST_IDS:
        findings.extend(snapshot.host_configs[host].findings)
    findings.extend(snapshot.delegate_config.findings)

    p3_findings, retired_by_host = evaluate_plugin_hygiene(
        snapshot.host_configs,
        manifest.retired_blacklist,
        load_error_markers=snapshot.load_error_markers,
        cross_host_components={c.id: c.hosts for c in manifest.components if len(c.hosts) >= 2},
    )
    findings.extend(p3_findings)

    comp_map = manifest.component_map()
    degraded_by_host: dict[HostId, set[str]] = {h: set() for h in HOST_IDS}
    contract_ok_by_comp: dict[str, bool] = {}
    for obs in snapshot.observed_versions:
        spec = comp_map.get(obs.plugin_id)
        if spec is None:
            continue
        ok, finding = check_component_contract(spec, obs.version, host=obs.host, location=obs.location)
        contract_ok_by_comp[obs.plugin_id] = contract_ok_by_comp.get(obs.plugin_id, True) and ok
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
    return snapshot, report, online_note, degraded_by_host, resolved_cli_versions, contract_ok_by_comp


def build_global_targets(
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


def build_repo_targets(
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


def print_plan(plan_obj: TxPlan, *, as_json: bool) -> None:
    if as_json:
        emit_json(plan_obj.to_dict())
        return
    print(f"[{plan_obj.action}] scope={plan_obj.scope} strategy={plan_obj.strategy} exit={plan_obj.exit_code}")
    print(plan_obj.message)
    for fp in plan_obj.file_changes:
        if fp.diff:
            print(fp.diff, end="" if fp.diff.endswith("\n") else "\n")
