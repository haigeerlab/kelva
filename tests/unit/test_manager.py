"""Pure unit tests for kelva.core.manager."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from kelva.core.host_schema import HostConfigResult, ParsedPluginEntry
from kelva.core.manage_models import HostEvidence, OwnershipRecord
from kelva.core.manager import (
    build_status_report,
    format_host_enable_commands,
    format_host_install_commands,
    format_host_plugin_selector,
    format_host_uninstall_commands,
    format_python_cli_install_cmd,
    format_python_cli_uninstall_cmd,
    parse_target_hosts,
    plan_plugin_install,
    plan_plugin_remove,
)
from kelva.core.manager_render import render_manage_plan_text, render_status_text
from kelva.core.manifest import parse_manifest
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_OK,
    DoctorReport,
    HostDoctorSummary,
    KelvaError,
    Severity,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
OFFICIAL_MANIFEST_PATH = REPO_ROOT / "manifests" / "kelva.json"


def _manifest():
    return parse_manifest(json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8")))


def _doctor_report(*, severity: Severity = "GREEN_OK", exit_code: int = EXIT_OK) -> DoctorReport:
    return DoctorReport(
        kelva_version="1.0.1",
        offline=True,
        read_only_verified=True,
        severity=severity,
        exit_code=exit_code,
        profile="standard",
        hosts={
            "agy": HostDoctorSummary(schema_status="PASS"),
            "claude": HostDoctorSummary(schema_status="PASS"),
            "codex": HostDoctorSummary(schema_status="PASS"),
        },
        findings=(),
        surface_summary={},
    )


def _cfg(plugins: dict[str, bool] | None = None) -> HostConfigResult:
    entries = {k: ParsedPluginEntry(id=k, enabled=v) for k, v in (plugins or {}).items()}
    return HostConfigResult(host="agy", schema_status="PASS", plugins=entries)


class ManagerCoreTests(unittest.TestCase):
    def test_command_formatters_match_three_host_clis(self) -> None:
        manifest = _manifest()
        cmap = manifest.component_map()
        delegate = cmap["delegate"]
        arch = cmap["arch-harness"]
        skills = cmap["agent-skills"]

        self.assertIn(arch.source.commit, format_python_cli_install_cmd(arch))
        self.assertEqual(format_python_cli_uninstall_cmd(arch), "python3 -m pip uninstall arch-harness")

        self.assertEqual(format_host_plugin_selector("agy", delegate), "delegate")
        self.assertEqual(format_host_plugin_selector("claude", delegate), "delegate@delegate-marketplace")
        self.assertEqual(format_host_plugin_selector("codex", delegate), "delegate@delegate-marketplace")

        self.assertEqual(
            format_host_install_commands("agy", delegate, "/slot"),
            ("agy plugin install /slot/plugins/delegate",),
        )
        self.assertEqual(
            format_host_install_commands("agy", skills, "/slot"),
            ("agy plugin install /slot",),
        )
        self.assertEqual(
            format_host_install_commands("claude", delegate, "/slot"),
            ("claude plugin marketplace add /slot", "claude plugin install delegate@delegate-marketplace"),
        )
        self.assertEqual(
            format_host_install_commands("codex", delegate, "/slot"),
            ("codex plugin marketplace add /slot", "codex plugin add delegate@delegate-marketplace"),
        )

        self.assertEqual(format_host_uninstall_commands("agy", delegate), ("agy plugin uninstall delegate",))
        self.assertEqual(
            format_host_uninstall_commands("claude", delegate),
            ("claude plugin uninstall -- delegate@delegate-marketplace",),
        )
        self.assertEqual(
            format_host_uninstall_commands("codex", delegate),
            ("codex plugin remove -- delegate@delegate-marketplace",),
        )

        self.assertEqual(format_host_enable_commands("agy", delegate), ("agy plugin enable delegate",))
        self.assertEqual(
            format_host_enable_commands("claude", delegate),
            ("claude plugin enable -- delegate@delegate-marketplace",),
        )
        self.assertEqual(format_host_enable_commands("codex", delegate), ())

    def test_parse_target_hosts(self) -> None:
        avail = {"agy": True, "claude": False, "codex": True}
        targets, skipped = parse_target_hosts("auto", avail)
        self.assertEqual(targets, ("agy", "codex"))
        self.assertEqual(skipped, ("claude:cli_missing",))

        targets2, skipped2 = parse_target_hosts("claude,codex,codex", avail)
        self.assertEqual(targets2, ("codex",))
        self.assertEqual(skipped2, ("claude:cli_missing",))

        with self.assertRaises(KelvaError):
            parse_target_hosts("windows", avail)
        with self.assertRaises(KelvaError):
            parse_target_hosts(" , ", avail)

    def test_status_report_and_text_render(self) -> None:
        manifest = _manifest()
        report = build_status_report(
            manifest,
            kelva_version="1.0.1",
            host_configs={
                "agy": _cfg({"delegate": True, "kb": False}),
                "claude": _cfg({"delegate@delegate-marketplace": True}),
                "codex": _cfg({}),
            },
            available_hosts={"agy": True, "claude": True, "codex": False},
            cli_versions={"arch-harness": "arch-harness 0.4.0", "role-hub": None},
            host_evidence={},
            degraded_by_host={"claude": {"delegate"}},
            contract_ok_by_comp={"delegate": False},
        )
        data = report.to_dict()
        self.assertEqual(data["schema"], "kelva.status_report/v1")
        self.assertEqual(len(data["components"]), 8)
        by_id = {row.id: row for row in report.components}
        self.assertEqual(by_id["delegate"].host_states["agy"], "enabled")
        self.assertEqual(by_id["delegate"].host_states["claude"], "version_drift")
        self.assertEqual(by_id["delegate"].host_states["codex"], "absent")
        self.assertEqual(by_id["kb"].host_states["agy"], "disabled")
        self.assertEqual(by_id["arch-harness"].cli_state, "cli_present")
        self.assertEqual(by_id["role-hub"].cli_state, "cli_missing")
        self.assertIn("role-hub.git@", by_id["role-hub"].manual_install_command or "")

        text = render_status_text(report)
        self.assertIn("Kelva 生态组件总览", text)
        self.assertIn("缺失 Python CLI", text)
        self.assertIn("role-hub", text)

    def test_host_evidence_order_and_ambiguous_versions(self) -> None:
        def status(pairs):
            return build_status_report(
                _manifest(), kelva_version="1.2.2",
                host_configs={"codex": _cfg({"delegate": True}), "claude": _cfg({"delegate": True})},
                available_hosts={}, cli_versions={}, host_evidence=dict(pairs),
                degraded_by_host={}, contract_ok_by_comp={},
            )

        a = (("claude", "delegate"), HostEvidence("found", "0.24.1", "1.15", True))
        b = (("codex", "delegate"), HostEvidence("found", "0.24.0", "1.14", False))
        report = status([a, b])
        self.assertEqual(report.to_dict(), status([b, a]).to_dict())
        self.assertIn("宿主版本不一致", render_status_text(report))
        self.assertIn("契约不兼容", render_status_text(report))
        self.assertIn("多个候选", render_status_text(status([a, (b[0], HostEvidence("ambiguous"))])))
        agreed = status([a, (b[0], a[1])])
        row = next(c for c in agreed.components if c.id == "delegate")
        self.assertEqual(row.installed_version, "0.24.1")
        self.assertTrue(row.contract_ok)

    def test_status_only_displays_recognized_cli_versions(self) -> None:
        for version, expected in (("role-hub 0.1.11", "0.1.11"), ("v0.1.11", "0.1.11"),
                                  ("present", None), ("Python 3.10.2", None), ("usage: role-hub", None)):
            with self.subTest(version=version):
                report = build_status_report(
                    _manifest(), kelva_version="1.2.2", host_configs={}, available_hosts={},
                    cli_versions={"role-hub": version}, host_evidence={}, degraded_by_host={}, contract_ok_by_comp={},
                )
                role = next(c for c in report.components if c.id == "role-hub")
                self.assertEqual(role.cli_state, "cli_present")
                self.assertEqual(role.installed_version, expected)
                self.assertNotIn("已就绪", render_status_text(report))

    def test_plan_install_and_remove_idempotency_and_gates(self) -> None:
        manifest = _manifest()
        # RED_BLOCK and TAMPERED hard gates.
        blocked = plan_plugin_install(
            manifest,
            _doctor_report(severity="RED_BLOCK", exit_code=EXIT_BLOCK_OR_PROTOCOL),
            ordered_ids=("delegate",),
            target_hosts=("agy",),
            skipped_hosts=(),
            host_configs={"agy": _cfg({})},
            cli_versions={},
        )
        self.assertFalse(blocked.proceed)
        self.assertEqual(blocked.error_code, "TX_PREFLIGHT_BLOCKED")

        tampered = plan_plugin_remove(
            manifest,
            _doctor_report(severity="RED_BLOCK", exit_code=EXIT_ABORTED_OR_TAMPERED),
            requested_ids=("delegate",),
            target_hosts=("agy",),
            skipped_hosts=(),
            host_configs={"agy": _cfg({})},
        )
        self.assertFalse(tampered.proceed)
        self.assertEqual(tampered.error_code, "MF_BLOCK_TAMPERED")

        # Install plan: agy enabled (skip), claude disabled (enable), codex disabled (re-add), arch-harness (manual).
        plan = plan_plugin_install(
            manifest,
            _doctor_report(),
            ordered_ids=("arch-harness", "delegate"),
            target_hosts=("agy", "claude", "codex"),
            skipped_hosts=(),
            host_configs={
                "agy": _cfg({"delegate": True}),
                "claude": _cfg({"delegate@delegate-marketplace": False}),
                "codex": _cfg({"delegate@delegate-marketplace": False}),
            },
            cli_versions={"arch-harness": None},
            action="add",
        )
        self.assertTrue(plan.proceed)
        self.assertEqual([(op.host, op.action) for op in plan.plugin_ops], [("claude", "enable"), ("codex", "install")])
        self.assertEqual(len(plan.manual_cli_steps), 1)
        self.assertEqual(plan.manual_cli_steps[0].status, "SKIPPED")
        plan_text = render_manage_plan_text(plan)
        self.assertIn("codex plugin add", plan_text)
        self.assertIn("Python CLI 组件核对", plan_text)
        self.assertEqual(plan.to_dict()["schema"], "kelva.manage_plan/v1")

        # Remove plan: only removes present plugins; emits data-retention notes for kb/spec-guard.
        rm_plan = plan_plugin_remove(
            manifest,
            _doctor_report(),
            requested_ids=("delegate", "kb", "spec-guard", "role-hub"),
            target_hosts=("agy", "claude", "codex"),
            skipped_hosts=(),
            host_configs={
                "agy": _cfg({"delegate": True}),
                "claude": _cfg({}),
                "codex": _cfg({"delegate@delegate-marketplace": True}),
            },
        )
        self.assertEqual([(op.host, op.action) for op in rm_plan.plugin_ops], [("agy", "uninstall"), ("codex", "uninstall")])
        self.assertEqual(len(rm_plan.manual_cli_steps), 1)
        self.assertTrue(any("kb" in note for note in rm_plan.post_install_notes))
        self.assertTrue(any("spec-guard" in note for note in rm_plan.post_install_notes))

        with self.assertRaises(KelvaError):
            plan_plugin_remove(
                manifest,
                _doctor_report(),
                requested_ids=("nonexistent",),
                target_hosts=("agy",),
                skipped_hosts=(),
                host_configs={"agy": _cfg({})},
            )

        # OwnershipRecord round-trip.
        rec = OwnershipRecord(
            host="claude",
            kind="marketplace",
            name="delegate-marketplace",
            component_id="delegate",
            created_by_kelva=True,
            commit="a" * 40,
        )
        restored = OwnershipRecord.from_dict(rec.to_dict())
        self.assertEqual(restored, rec)
