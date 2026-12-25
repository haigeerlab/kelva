"""Report assembly, exit-code mapping, and Chinese diagnostic rendering (zero I/O)."""

from __future__ import annotations

from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
    MANUAL_AUTH_CHECKLIST,
    DiagnosticFinding,
    DoctorReport,
    HostDoctorSummary,
    HostId,
    ManagedBlock,
    Severity,
)
from kelva.core.redact import redact_value


def determine_severity_and_exit(findings: tuple[DiagnosticFinding, ...]) -> tuple[Severity, int]:
    """Compute aggregate severity and canonical exit code from findings."""
    has_tamper = any(
        f.code == "P6_BLOCK_TAMPERED"
        or f.evidence.get("blockCode") in ("MF_BLOCK_TAMPERED", "MF_BLOCK_MALFORMED")
        for f in findings
    )
    if has_tamper:
        return "RED_BLOCK", EXIT_ABORTED_OR_TAMPERED
    if any(f.severity == "RED_BLOCK" for f in findings):
        return "RED_BLOCK", EXIT_BLOCK_OR_PROTOCOL
    if any(f.severity == "YELLOW_CONFLICT" for f in findings):
        return "YELLOW_CONFLICT", EXIT_CONFLICT_OR_FAIL
    return "GREEN_OK", EXIT_OK


def build_doctor_report(
    *,
    kelva_version: str,
    offline: bool,
    profile: str,
    hosts: dict[HostId, HostDoctorSummary],
    findings: list[DiagnosticFinding] | tuple[DiagnosticFinding, ...],
    surface_summary: dict[str, int],
    read_only_verified: bool = True,
) -> DoctorReport:
    """Assemble and redact a canonical kelva.doctor_report/v1 object."""
    redacted_findings = tuple(
        DiagnosticFinding(
            code=f.code,
            severity=f.severity,
            host=f.host,
            location=str(redact_value(f.location)),
            summary=str(redact_value(f.summary)),
            remediation=str(redact_value(f.remediation)),
            evidence=redact_value(dict(f.evidence)),
        )
        for f in findings
    )
    severity, exit_code = determine_severity_and_exit(redacted_findings)
    return DoctorReport(
        kelva_version=kelva_version,
        offline=offline,
        read_only_verified=read_only_verified,
        severity=severity,
        exit_code=exit_code,
        profile=profile,
        hosts=dict(hosts),
        findings=redacted_findings,
        surface_summary=redact_value(dict(surface_summary)),
        manual_auth_checklist=MANUAL_AUTH_CHECKLIST,
    )


def render_doctor_text(report: DoctorReport) -> str:
    """Render a concise Chinese conflict diagnostic report."""
    lines = [
        f"Kelva 预检诊断单（v{report.kelva_version} · profile={report.profile} · offline={report.offline}）",
        f"裁决：{report.severity}（exitCode={report.exit_code}）",
        "宿主状态：",
    ]
    for host, summary in report.hosts.items():
        enabled = ",".join(summary.enabled_plugins) if summary.enabled_plugins else "无"
        retired = ",".join(summary.retired_found) if summary.retired_found else "无"
        lines.append(f"  - {host}: schema={summary.schema_status} | enabled={enabled} | retired={retired}")

    if report.findings:
        lines.append(f"发现项（{len(report.findings)}）：")
        for f in report.findings:
            lines.append(f"  - [{f.severity}] {f.code} ({f.host} @ {f.location})：{f.summary}")
            lines.append(f"    建议：{f.remediation}")
    else:
        lines.append("发现项：无（零阻断、零冲突）")

    lines.append(
        f"表面积估算：diskEstTokens={report.surface_summary.get('diskEstTokens', 0)}, "
        f"skillCollisionCount={report.surface_summary.get('skillCollisionCount', 0)}"
    )
    lines.append("人工核对清单：")
    for item in report.manual_auth_checklist:
        lines.append(f"  - {item}")
    return "\n".join(lines)


def build_manifest_result(
    *,
    action: str,
    exit_code: int,
    valid: bool,
    kit_version: str | None = None,
    block: ManagedBlock | None = None,
    error_code: str | None = None,
    message: str | None = None,
    host: str | None = None,
) -> dict[str, object]:
    """Assemble kelva.manifest_result/v1 JSON payload."""
    payload: dict[str, object] = {
        "schema": "kelva.manifest_result/v1",
        "action": action,
        "valid": valid,
        "exitCode": exit_code,
    }
    if kit_version is not None:
        payload["kitVersion"] = kit_version
    if host is not None:
        payload["host"] = host
    if block is not None:
        payload["managedBlock"] = {
            "version": block.version,
            "profile": block.profile_label,
            "sha256": block.sha256,
            "lineCount": block.line_count,
            "text": block.text,
        }
    if error_code is not None:
        payload["errorCode"] = error_code
    if message is not None:
        payload["message"] = str(redact_value(message))
    return payload
