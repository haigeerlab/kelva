"""Unit tests for kelva.core.tx_planner and TxManifest models."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from kelva.core.managed_block import build_managed_block
from kelva.core.manifest import parse_manifest
from kelva.core.models import (
    EXIT_ABORTED_OR_TAMPERED,
    EXIT_BLOCK_OR_PROTOCOL,
    EXIT_CONFLICT_OR_FAIL,
    EXIT_OK,
    DiagnosticFinding,
    DoctorReport,
    EffectiveHostState,
    HostDoctorSummary,
    PluginTransitionRecord,
    Severity,
    TxFileRecord,
    TxManifest,
)
from kelva.core.tx_planner import (
    compute_backup_rel_path,
    compute_unified_diff,
    plan_incomplete_rollback_targets,
    plan_install,
    plan_reconcile,
    plan_uninstall,
    verify_rollback_preconditions,
)

OFFICIAL_MANIFEST_PATH = Path(__file__).resolve().parent.parent.parent / "manifests" / "kelva.json"


def _make_report(severity: Severity, exit_code: int, findings: tuple[DiagnosticFinding, ...] = ()) -> DoctorReport:
    return DoctorReport(
        kelva_version="1.0.0",
        offline=True,
        read_only_verified=True,
        severity=severity,
        exit_code=exit_code,
        profile="lite",
        hosts={
            "agy": HostDoctorSummary(schema_status="PASS"),
            "claude": HostDoctorSummary(schema_status="PASS"),
            "codex": HostDoctorSummary(schema_status="OPTIONAL"),
        },
        findings=findings,
        surface_summary={"diskEstTokens": 100, "skillCollisionCount": 0},
    )


class TxPlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = parse_manifest(json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8")))
        self.eff = EffectiveHostState(active_ids=("arch-harness", "agent-skills"))

    def test_diff_and_backup_path(self) -> None:
        self.assertEqual(compute_unified_diff("a.md", "same\n", "same\n"), "")
        diff = compute_unified_diff("a.md", "old\n", "new\n")
        self.assertIn("-old", diff)
        self.assertIn("+new", diff)
        p1 = compute_backup_rel_path(".claude/CLAUDE.md")
        p2 = compute_backup_rel_path(".gemini/GEMINI.md")
        self.assertTrue(p1.startswith("files/") and p1.endswith(".bak"))
        self.assertNotEqual(p1, p2)

    def test_plan_install_blocks_red_and_tampered(self) -> None:
        red = _make_report("RED_BLOCK", EXIT_BLOCK_OR_PROTOCOL)
        p_red = plan_install(self.manifest, red, global_targets=(), profile_label="lite", strategy="A")
        self.assertFalse(p_red.proceed)
        self.assertEqual(p_red.exit_code, EXIT_BLOCK_OR_PROTOCOL)
        self.assertEqual(p_red.reason_code, "TX_PREFLIGHT_BLOCKED")

        tamp = _make_report("RED_BLOCK", EXIT_ABORTED_OR_TAMPERED)
        p_tamp = plan_install(self.manifest, tamp, global_targets=(), profile_label="lite", strategy="B")
        self.assertFalse(p_tamp.proceed)
        self.assertEqual(p_tamp.exit_code, EXIT_ABORTED_OR_TAMPERED)

    def test_plan_install_strategies_a_b_c_d_and_outdated_fast_lane(self) -> None:
        retired = DiagnosticFinding(
            code="P3_RETIRED_PLUGIN",
            severity="YELLOW_CONFLICT",
            host="claude",
            location="plugin:module-crew",
            summary="retired",
            remediation="disable",
            evidence={"plugin": "module-crew"},
        )
        collision = DiagnosticFinding(
            code="P5_SKILL_COLLISION",
            severity="YELLOW_CONFLICT",
            host="agy",
            location="a <> b",
            summary="collision",
            remediation="disable",
            evidence={"pluginA": "a", "pluginB": "b"},
        )
        yellow = _make_report("YELLOW_CONFLICT", EXIT_CONFLICT_OR_FAIL, (retired, collision))

        # Default strategy D -> exit 1, zero changes.
        p_d = plan_install(self.manifest, yellow, global_targets=(), profile_label="lite", strategy=None)
        self.assertFalse(p_d.proceed)
        self.assertEqual(p_d.exit_code, EXIT_CONFLICT_OR_FAIL)
        self.assertEqual(p_d.reason_code, "TX_USER_ABORTED_DEFAULT_D")

        # Strategy A requires conflict plugin disabling.
        targets = (("agy", ".gemini/GEMINI.md", True, "# User\n", self.eff),)
        p_a = plan_install(self.manifest, yellow, global_targets=targets, profile_label="lite", strategy="A")
        self.assertTrue(p_a.proceed)
        self.assertTrue(p_a.has_changes)
        self.assertEqual(len(p_a.plugin_actions), 2)
        self.assertTrue(all(a.required_for_strategy for a in p_a.plugin_actions))
        self.assertIn("kelva.tx_plan/v1", p_a.to_dict()["schema"])

        # Strategy C marks plugin disable as optional (non-required).
        p_c = plan_install(self.manifest, yellow, global_targets=targets, profile_label="lite", strategy="C")
        self.assertTrue(p_c.proceed)
        self.assertTrue(all(not a.required_for_strategy for a in p_c.plugin_actions))

        # Strategy B requires repo targets and produces zero plugin actions.
        p_b_missing = plan_install(self.manifest, yellow, global_targets=targets, profile_label="lite", strategy="B")
        self.assertFalse(p_b_missing.proceed)
        self.assertEqual(p_b_missing.exit_code, EXIT_BLOCK_OR_PROTOCOL)

        repo_targets = (("agy", "AGENTS.md", True, "# Repo\n", self.eff),)
        p_b = plan_install(
            self.manifest,
            yellow,
            global_targets=targets,
            repo_targets=repo_targets,
            profile_label="lite",
            strategy="B",
        )
        self.assertTrue(p_b.proceed)
        self.assertEqual(p_b.scope, "repo")
        self.assertEqual(p_b.plugin_actions, ())

        # Only P6_BLOCK_OUTDATED takes fast lane even without explicit strategy.
        outdated = _make_report(
            "YELLOW_CONFLICT",
            EXIT_CONFLICT_OR_FAIL,
            (
                DiagnosticFinding(
                    code="P6_BLOCK_OUTDATED",
                    severity="YELLOW_CONFLICT",
                    host="agy",
                    location=".gemini/GEMINI.md",
                    summary="outdated",
                    remediation="reconcile",
                ),
            ),
        )
        # Explicit strategy D must always zero-write exit 1, even on GREEN_OK or outdated fast lane.
        green = _make_report("GREEN_OK", EXIT_OK)
        p_green_d = plan_install(self.manifest, green, global_targets=targets, profile_label="lite", strategy="D")
        self.assertFalse(p_green_d.proceed)
        self.assertEqual(p_green_d.exit_code, EXIT_CONFLICT_OR_FAIL)
        self.assertEqual(p_green_d.reason_code, "TX_USER_ABORTED_DEFAULT_D")

        p_out_d = plan_install(self.manifest, outdated, global_targets=targets, profile_label="lite", strategy="D")
        self.assertFalse(p_out_d.proceed)
        self.assertEqual(p_out_d.exit_code, EXIT_CONFLICT_OR_FAIL)

        p_fast = plan_install(self.manifest, outdated, global_targets=targets, profile_label="lite", strategy=None)
        self.assertTrue(p_fast.proceed)
        self.assertEqual(p_fast.exit_code, EXIT_OK)

    def test_plan_reconcile_and_uninstall_and_tampered_halt(self) -> None:
        green = _make_report("GREEN_OK", EXIT_OK)
        # Reconcile without --adopt skips files without existing blocks.
        absent_targets = (("agy", ".gemini/GEMINI.md", True, "# Only user\n", self.eff),)
        p_skip = plan_reconcile(self.manifest, green, targets=absent_targets, profile_label="lite", adopt=False)
        self.assertFalse(p_skip.proceed)
        self.assertEqual(p_skip.exit_code, EXIT_OK)

        # Reconcile with --adopt adds the block.
        p_adopt = plan_reconcile(self.manifest, green, targets=absent_targets, profile_label="lite", adopt=True)
        self.assertTrue(p_adopt.proceed)
        installed = p_adopt.file_changes[0].after_content

        # Second reconcile is strictly idempotent.
        clean_targets = (("agy", ".gemini/GEMINI.md", True, installed, self.eff),)
        p_idem = plan_reconcile(self.manifest, green, targets=clean_targets, profile_label="lite", adopt=True)
        self.assertFalse(p_idem.proceed)
        self.assertEqual(p_idem.exit_code, EXIT_OK)

        # Uninstall restores exact original content and reports still-enabled plugins.
        p_un = plan_uninstall(
            ((".gemini/GEMINI.md", True, installed), (".claude/CLAUDE.md", False, "")),
            still_enabled_plugins=("delegate",),
        )
        self.assertTrue(p_un.proceed)
        self.assertEqual(p_un.file_changes[0].after_content, "# Only user\n")
        self.assertEqual(p_un.to_dict()["stillEnabledPlugins"], ["delegate"])

        # Uninstall on absent block does zero writes.
        p_un_none = plan_uninstall(((".gemini/GEMINI.md", True, "# Only user\n"),))
        self.assertFalse(p_un_none.proceed)

        # Tampered block halts reconcile and uninstall with exit 3.
        bad = build_managed_block(["- rule"], version="1.0.0", profile_label="lite").text.replace("- rule", "- hack")
        p_bad_rec = plan_reconcile(
            self.manifest,
            green,
            targets=(("agy", ".gemini/GEMINI.md", True, bad, self.eff),),
            profile_label="lite",
            adopt=True,
        )
        self.assertEqual(p_bad_rec.exit_code, EXIT_ABORTED_OR_TAMPERED)

        p_bad_un = plan_uninstall(((".gemini/GEMINI.md", True, bad),))
        self.assertEqual(p_bad_un.exit_code, EXIT_ABORTED_OR_TAMPERED)

    def test_tx_manifest_roundtrip_and_rollback_drift_check(self) -> None:
        manifest = TxManifest(
            tx_id="20261226T000000Z-abc123",
            scope="repo",
            strategy="B",
            state="COMMITTED",
            exit_code=0,
            created_at="2026-12-26T00:00:00Z",
            files=(
                TxFileRecord(
                    logical_path="AGENTS.md",
                    existed_before=True,
                    mode="0o644",
                    before_sha256="a" * 64,
                    after_sha256="b" * 64,
                    backup_rel_path="files/deadbeefdeadbeef.bak",
                ),
            ),
            plugin_transitions=(
                PluginTransitionRecord(host="claude", plugin="x", before="enabled", after="disabled", intent_recorded=True, confirmed=True),
            ),
            skipped_actions=({"host": "codex", "reason": "cli_missing"},),
            exclude_entries_added=(".kelva/",),
        )
        restored = TxManifest.from_dict(manifest.to_dict())
        self.assertEqual(restored, manifest)

        ok, drifted = verify_rollback_preconditions(manifest, {"AGENTS.md": "b" * 64})
        self.assertTrue(ok)
        self.assertEqual(drifted, ())

        ok_drift, drifted_paths = verify_rollback_preconditions(manifest, {"AGENTS.md": "c" * 64})
        self.assertFalse(ok_drift)
        self.assertEqual(drifted_paths, ("AGENTS.md",))

        already = TxManifest.from_dict({**manifest.to_dict(), "state": "ROLLED_BACK"})
        self.assertEqual(verify_rollback_preconditions(already, {"AGENTS.md": "z" * 64}), (True, ()))

        # Cover additional strategy literals in TxManifest.from_dict and plan_reconcile RED/tampered gates.
        for strat in ("A", "C", "D", "reconcile", "uninstall"):
            self.assertEqual(TxManifest.from_dict({**manifest.to_dict(), "strategy": strat}).strategy, strat)
        for bad_key, bad_val in (("strategy", "unknown"), ("scope", "invalid"), ("state", "BOGUS")):
            with self.assertRaises(ValueError):
                TxManifest.from_dict({**manifest.to_dict(), bad_key: bad_val})

        self.assertEqual(
            plan_reconcile(self.manifest, _make_report("RED_BLOCK", EXIT_BLOCK_OR_PROTOCOL), targets=(), profile_label="lite").exit_code,
            EXIT_BLOCK_OR_PROTOCOL,
        )
        self.assertEqual(
            plan_reconcile(self.manifest, _make_report("RED_BLOCK", EXIT_ABORTED_OR_TAMPERED), targets=(), profile_label="lite").exit_code,
            EXIT_ABORTED_OR_TAMPERED,
        )

    def test_plan_incomplete_rollback_targets_all_branches(self) -> None:
        manifest = TxManifest(
            tx_id="tx-inc-all",
            scope="repo",
            strategy="B",
            state="APPLYING",
            exit_code=0,
            created_at="2026-12-26T00:00:00Z",
            files=(
                TxFileRecord("no-intent.md", False, "0o644", None, None, None),
                TxFileRecord("clean-existing.md", True, "0o644", "1" * 64, "2" * 64, "files/0000000000000001.bak"),
                TxFileRecord("clean-new.md", False, "0o644", None, "3" * 64, None),
                TxFileRecord("applied.md", True, "0o644", "4" * 64, "5" * 64, "files/0000000000000002.bak"),
                TxFileRecord("drifted-existing.md", True, "0o644", "6" * 64, "7" * 64, "files/0000000000000003.bak"),
                TxFileRecord("drifted-new.md", False, "0o644", None, "8" * 64, None),
            ),
        )
        restore, drifted = plan_incomplete_rollback_targets(
            manifest,
            {
                "no-intent.md": "x" * 64,
                "clean-existing.md": "1" * 64,
                "clean-new.md": None,
                "applied.md": "5" * 64,
                "drifted-existing.md": "9" * 64,
                "drifted-new.md": "a" * 64,
            },
        )
        self.assertEqual(restore, frozenset({"applied.md"}))
        self.assertEqual(drifted, ("drifted-existing.md", "drifted-new.md"))


if __name__ == "__main__":
    unittest.main()
