"""Unit tests for kelva.core.report."""

from __future__ import annotations

import unittest

from kelva.core.managed_block import build_managed_block
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
    DiagnosticFinding,
    HostDoctorSummary,
)
from kelva.core.report import (
    build_doctor_report,
    build_manifest_result,
    determine_severity_and_exit,
    render_doctor_text,
)


class ReportTests(unittest.TestCase):
    def test_exit_code_priority(self) -> None:
        self.assertEqual(determine_severity_and_exit(()), ("GREEN_OK", EXIT_OK))

        warn = DiagnosticFinding("P4_CONTRACT_MISMATCH", "YELLOW_CONFLICT", "agy", "loc", "s", "r")
        self.assertEqual(determine_severity_and_exit((warn,)), ("YELLOW_CONFLICT", EXIT_CONFLICT_OR_FAIL))

        block = DiagnosticFinding("P2_CONFIG_CORRUPTED", "RED_BLOCK", "claude", "loc", "s", "r")
        self.assertEqual(determine_severity_and_exit((warn, block)), ("RED_BLOCK", EXIT_BLOCK_OR_PROTOCOL))

        tamper = DiagnosticFinding(
            "P6_BLOCK_TAMPERED", "RED_BLOCK", "codex", "loc", "s", "r", {"blockCode": "MF_BLOCK_TAMPERED"}
        )
        self.assertEqual(determine_severity_and_exit((block, tamper)), ("RED_BLOCK", EXIT_ABORTED_OR_TAMPERED))

    def test_doctor_report_redacts_and_renders_chinese(self) -> None:
        finding = DiagnosticFinding(
            code="P6_RULE_CONTRADICTION",
            severity="YELLOW_CONFLICT",
            host="repo",
            location="/Users/alice/repo/AGENTS.md:3",
            summary="冲突说明",
            remediation="修复建议",
            evidence={"raw": "/home/bob/x"},
        )
        report = build_doctor_report(
            kelva_version="1.0.0",
            offline=True,
            profile="standard",
            hosts={
                "agy": HostDoctorSummary(schema_status="PASS", enabled_plugins=("delegate",)),
                "claude": HostDoctorSummary(schema_status="OPTIONAL"),
                "codex": HostDoctorSummary(schema_status="OPTIONAL"),
            },
            findings=[finding],
            surface_summary={"diskEstTokens": 1200, "skillCollisionCount": 0},
        )
        payload = report.to_dict()
        self.assertEqual(payload["schema"], "kelva.doctor_report/v1")
        self.assertEqual(payload["exitCode"], EXIT_CONFLICT_OR_FAIL)
        self.assertNotIn("/Users/alice", payload["findings"][0]["location"])
        self.assertNotIn("/home/bob", str(payload["findings"][0]["evidence"]))

        text = render_doctor_text(report)
        self.assertIn("Kelva 预检诊断单", text)
        self.assertIn("人工核对清单", text)
        self.assertIn("P6_RULE_CONTRADICTION", text)

    def test_manifest_result_payload(self) -> None:
        block = build_managed_block(["- rule"], version="1.0.0", profile_label="lite")
        res = build_manifest_result(
            action="render",
            exit_code=0,
            valid=True,
            kit_version="1.0.0",
            host="agy",
            block=block,
        )
        self.assertEqual(res["schema"], "kelva.manifest_result/v1")
        self.assertEqual(res["managedBlock"]["lineCount"], 3)  # type: ignore[index]

        err = build_manifest_result(action="validate", exit_code=2, valid=False, error_code="MF_SCHEMA_INVALID", message="bad")
        self.assertEqual(err["errorCode"], "MF_SCHEMA_INVALID")
        self.assertEqual(err["message"], "bad")

        clean_report = build_doctor_report(
            kelva_version="1.0.0",
            offline=True,
            profile="lite",
            hosts={"agy": HostDoctorSummary(schema_status="OPTIONAL")},
            findings=[],
            surface_summary={"diskEstTokens": 0, "skillCollisionCount": 0},
        )
        self.assertIn("发现项：无", render_doctor_text(clean_report))


if __name__ == "__main__":
    unittest.main()
