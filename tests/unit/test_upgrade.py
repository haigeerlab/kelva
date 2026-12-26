"""Unit tests for pure commit-SHA upgrade planning and ownership record filtering."""

from __future__ import annotations

import unittest

from kelva.core.host_schema import HostConfigResult, ParsedPluginEntry
from kelva.core.manage_models import OwnershipRecord
from kelva.core.manager_render import render_upgrade_plan_text
from kelva.core.manifest import parse_manifest
from kelva.core.models import DoctorReport, HostDoctorSummary, KelvaError
from kelva.core.upgrade import is_active_managed_record, plan_plugin_upgrade

SHA_OLD = "1" * 40
SHA_NEW = "2" * 40
SHA_CLI = "3" * 40


def _sample_manifest(commit: str = SHA_NEW):
    raw = {
        "schemaVersion": 1,
        "kitVersion": "1.2.0",
        "profiles": {"lite": ["arch-harness", "agent-skills"], "standard": ["arch-harness", "agent-skills", "autopilot"]},
        "components": [
            {
                "id": "arch-harness",
                "kind": "cli",
                "source": {"repo": "haigeerlab/arch-harness", "commit": SHA_CLI, "tag": "v0.4.0"},
                "contract": {"type": "semver_range", "minVersion": "0.4.0", "maxExclusive": "1.0.0"},
                "hosts": ["agy", "claude", "codex"],
                "dependsOn": [],
                "summary": "Core harness CLI",
                "install": {"driver": "python_cli", "entryBin": "arch-harness", "packageName": "arch-harness"},
            },
            {
                "id": "agent-skills",
                "kind": "upstream",
                "source": {"repo": "example/agent-skills", "commit": commit, "tag": "0.6.21"},
                "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                "hosts": ["agy", "claude", "codex"],
                "dependsOn": [],
                "summary": "Upstream skills",
                "install": {"driver": "host_plugin", "marketplaceName": "agent-skills", "pluginName": "agent-skills"},
            },
            {
                "id": "autopilot",
                "kind": "plugin",
                "source": {"repo": "haigeerlab/autopilot-hub", "commit": commit, "tag": "v0.3.0"},
                "contract": {"type": "semver_range", "minVersion": "0.1.0", "maxExclusive": "2.0.0"},
                "hosts": ["agy", "claude", "codex"],
                "dependsOn": ["agent-skills"],
                "summary": "Governance",
                "install": {
                    "driver": "host_plugin",
                    "marketplaceName": "autopilot-marketplace",
                    "pluginName": "autopilot",
                    "agySubdir": "plugins/autopilot",
                    "claudeSubdir": ".",
                    "codexSubdir": ".",
                },
            },
        ],
        "retiredBlacklist": [],
    }
    return parse_manifest(raw)


def _ok_doctor() -> DoctorReport:
    return DoctorReport(
        kelva_version="1.2.0",
        offline=True,
        read_only_verified=True,
        severity="GREEN_OK",
        exit_code=0,
        profile="upgrade",
        hosts={
            "agy": HostDoctorSummary(schema_status="PASS"),
            "claude": HostDoctorSummary(schema_status="PASS"),
            "codex": HostDoctorSummary(schema_status="PASS"),
        },
        findings=(),
        surface_summary={},
    )


def _cfg(host: str, entries: dict[str, bool]) -> HostConfigResult:
    plugins = {pid: ParsedPluginEntry(id=pid, enabled=en) for pid, en in entries.items()}
    return HostConfigResult(host=host, schema_status="PASS", plugins=plugins, findings=())


class UpgradeUnitTests(unittest.TestCase):
    def test_is_active_managed_record_filters_failed_and_removed(self) -> None:
        self.assertFalse(is_active_managed_record(None))
        self.assertFalse(
            is_active_managed_record(
                OwnershipRecord("claude", "plugin", "autopilot@autopilot-marketplace", "autopilot", False, SHA_NEW, status="FAIL", detail="err")
            )
        )
        self.assertFalse(
            is_active_managed_record(
                OwnershipRecord("claude", "plugin", "autopilot@autopilot-marketplace", "autopilot", False, SHA_OLD, status="PASS", detail="removed")
            )
        )
        self.assertFalse(
            is_active_managed_record(
                OwnershipRecord("claude", "plugin", "autopilot@autopilot-marketplace", "autopilot", True, None, status="PASS", detail="installed")
            )
        )
        self.assertFalse(
            is_active_managed_record(
                OwnershipRecord("claude", "plugin", "autopilot@autopilot-marketplace", "autopilot", True, "main", status="PASS", detail="installed")
            )
        )
        self.assertFalse(
            is_active_managed_record(
                OwnershipRecord("claude", "plugin", "autopilot@autopilot-marketplace", "autopilot", True, SHA_OLD + "\n", status="PASS", detail="installed")
            )
        )
        self.assertTrue(
            is_active_managed_record(
                OwnershipRecord("claude", "plugin", "autopilot@autopilot-marketplace", "autopilot", True, SHA_OLD, status="PASS", detail="installed")
            )
        )

    def test_plan_upgrade_classifies_all_statuses(self) -> None:
        manifest = _sample_manifest(SHA_NEW)
        cfgs = {
            "agy": _cfg("agy", {"autopilot": True, "agent-skills": True}),
            "claude": _cfg("claude", {"autopilot@autopilot-marketplace": True, "agent-skills@agent-skills": False}),
            "codex": _cfg("codex", {"autopilot@autopilot-marketplace": True}),
        }
        records = [
            # Managed & outdated on agy -> upgrade
            OwnershipRecord("agy", "plugin", "autopilot", "autopilot", True, SHA_OLD, status="PASS", detail="installed"),
            # Managed & matching on agy -> up_to_date
            OwnershipRecord("agy", "plugin", "agent-skills", "agent-skills", True, SHA_NEW, status="PASS", detail="installed"),
            # Managed & outdated on claude WITH managed marketplace -> upgrade
            OwnershipRecord(
                "claude", "marketplace", "autopilot-marketplace", "autopilot", True, SHA_OLD,
                source_slot=f"<home>/.kelva/sources/autopilot/{SHA_OLD}", status="PASS", detail="added",
            ),
            OwnershipRecord("claude", "plugin", "autopilot@autopilot-marketplace", "autopilot", True, SHA_OLD, status="PASS", detail="installed"),
            # Managed & outdated on codex WITHOUT managed marketplace -> manual_migration_required
            OwnershipRecord("codex", "plugin", "autopilot@autopilot-marketplace", "autopilot", True, SHA_OLD, status="PASS", detail="installed"),
        ]
        plan = plan_plugin_upgrade(
            manifest,
            _ok_doctor(),
            target_hosts=("agy", "claude", "codex"),
            skipped_hosts=(),
            host_configs=cfgs,
            ownership_records=records,
            cli_versions={"arch-harness": "present"},
            adopt=False,
        )
        by_key = {(item.host, item.component_id): item for item in plan.items}
        self.assertEqual(by_key[("agy", "autopilot")].status, "upgrade")
        self.assertEqual(by_key[("agy", "agent-skills")].status, "up_to_date")
        self.assertEqual(by_key[("claude", "autopilot")].status, "upgrade")
        self.assertEqual(by_key[("claude", "agent-skills")].status, "skipped_disabled")
        self.assertEqual(by_key[("codex", "autopilot")].status, "manual_migration_required")
        self.assertIn("codex plugin marketplace remove", by_key[("codex", "autopilot")].manual_command or "")
        self.assertEqual(len(plan.plugin_ops), 2)
        self.assertEqual(len(plan.manual_cli_steps), 1)
        rendered = render_upgrade_plan_text(plan)
        self.assertIn("autopilot", rendered)
        self.assertIn("待升级（已纳管，SHA 落后）", rendered)
        self.assertNotIn("待纳管升级", rendered)
        self.assertIn("需手工迁移", rendered)
        self.assertEqual(plan.to_dict()["schema"], "kelva.upgrade_plan/v1")

    def test_adopt_unmanaged_agy_vs_claude_without_managed_marketplace(self) -> None:
        manifest = _sample_manifest(SHA_NEW)
        cfgs = {
            "agy": _cfg("agy", {"agent-skills": True}),
            "claude": _cfg("claude", {"agent-skills@agent-skills": True}),
            "codex": _cfg("codex", {}),
        }
        plan_no_adopt = plan_plugin_upgrade(
            manifest, _ok_doctor(), target_hosts=("agy", "claude"), skipped_hosts=(),
            host_configs=cfgs, ownership_records=(), cli_versions={}, adopt=False,
        )
        self.assertTrue(all(i.status == "skipped_unmanaged" for i in plan_no_adopt.items))
        self.assertEqual(len(plan_no_adopt.plugin_ops), 0)

        plan_adopt = plan_plugin_upgrade(
            manifest, _ok_doctor(), target_hosts=("agy", "claude"), skipped_hosts=(),
            host_configs=cfgs, ownership_records=(), cli_versions={}, adopt=True,
        )
        by_key = {(i.host, i.component_id): i for i in plan_adopt.items}
        self.assertEqual(by_key[("agy", "agent-skills")].status, "adopt_upgrade")
        self.assertEqual(by_key[("claude", "agent-skills")].status, "manual_migration_required")
        self.assertEqual(len(plan_adopt.plugin_ops), 1)
        rendered_adopt = render_upgrade_plan_text(plan_adopt)
        self.assertIn("待纳管升级（手工存量 --adopt）", rendered_adopt)
        self.assertNotIn("待升级（已纳管，SHA 落后）", rendered_adopt)

        # Managed Claude marketplace allows adopt_upgrade directly.
        plan_adopt_mkt = plan_plugin_upgrade(
            manifest, _ok_doctor(), target_hosts=("claude",), skipped_hosts=(),
            host_configs=cfgs,
            ownership_records=[
                OwnershipRecord(
                    "claude", "marketplace", "agent-skills", "agent-skills", True, SHA_OLD,
                    source_slot=f"<home>/.kelva/sources/agent-skills/{SHA_OLD}", status="PASS", detail="added",
                )
            ],
            cli_versions={}, adopt=True,
        )
        self.assertEqual(plan_adopt_mkt.items[0].status, "adopt_upgrade")
        self.assertEqual(len(plan_adopt_mkt.plugin_ops), 1)

    def test_upgrade_blocks_on_preflight_red_and_rejects_unknown_id(self) -> None:
        manifest = _sample_manifest(SHA_NEW)
        red = DoctorReport(
            kelva_version="1.2.0",
            offline=True,
            read_only_verified=True,
            severity="RED_BLOCK",
            exit_code=2,
            profile="upgrade",
            hosts={},
            findings=(),
            surface_summary={},
        )
        blocked = plan_plugin_upgrade(
            manifest, red, target_hosts=("agy",), skipped_hosts=(),
            host_configs={}, ownership_records=(), cli_versions={},
        )
        self.assertFalse(blocked.proceed)
        self.assertEqual(blocked.exit_code, 2)
        self.assertIn("RED_BLOCK", render_upgrade_plan_text(blocked))

        with self.assertRaises(KelvaError) as ctx:
            plan_plugin_upgrade(
                manifest, _ok_doctor(), target_hosts=("agy",), skipped_hosts=(),
                host_configs={}, ownership_records=(), cli_versions={}, ids_filter=("nonexistent",),
            )
        self.assertEqual(ctx.exception.code, "MF_SCHEMA_INVALID")

    def test_upgrade_up_to_date_only_summary(self) -> None:
        manifest = _sample_manifest(SHA_NEW)
        plan = plan_plugin_upgrade(
            manifest, _ok_doctor(), target_hosts=("agy",), skipped_hosts=("codex:cli_missing",),
            host_configs={"agy": _cfg("agy", {"agent-skills": True})},
            ownership_records=[OwnershipRecord("agy", "plugin", "agent-skills", "agent-skills", True, SHA_NEW, status="PASS", detail="installed")],
            cli_versions={}, ids_filter=("agent-skills",),
        )
        self.assertEqual(len(plan.plugin_ops), 0)
        self.assertEqual(plan.items[0].expected_tag, "0.6.21")
        self.assertEqual(plan.items[0].status, "up_to_date")
        self.assertIn("幂等零变更", plan.message)
        self.assertIn("跳过宿主", render_upgrade_plan_text(plan))
